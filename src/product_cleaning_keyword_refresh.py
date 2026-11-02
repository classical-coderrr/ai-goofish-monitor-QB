"""待审核批次的提词版本更新。只发布新的工作快照，不进入筛选或删除。"""

import asyncio
import copy
import logging
import threading
import time
import uuid

from filelock import FileLock

from src import duplicate_review_jobs as jobs
from src import product_cleaning as flow
from src import product_cleaning_rules as rules
from src import product_cleaning_terms as vocabulary
from src import result_cleaning as cleaning

logger = logging.getLogger(__name__)
KIND = "product_cleaning_keyword_refresh"
ACTIVE = {"queued", "running", "cancelling"}


def latest(owner, parent):
    identity = parent.get("keyword_refresh_id")
    if not identity:
        return None
    record = jobs.get_job(owner, identity)
    if record.get("kind") != KIND or record.get("parent_id") != parent["id"]:
        raise ValueError("词榜更新记录归属无效")
    return {key: copy.deepcopy(record[key]) for key in ("id", "status", "stage", "message", "processed", "total", "created_at", "updated_at", "keyword_version") if key in record}


def busy(owner, parent):
    value = latest(owner, parent)
    return bool(value and value["status"] in ACTIVE)


def ensure_idle(owner, parent):
    if busy(owner, parent):
        raise cleaning.CleaningConflict("正在更新关键词榜单，请等待完成或取消更新")


async def start(owner, parent_id, expected_revision, request_id):
    operation_id = str(uuid.UUID(request_id))
    def claim():
        with flow.action_lock(owner):
            parent = flow.get_record(owner, parent_id)
            old = jobs.state(owner).get("jobs", {}).get(operation_id)
            if old:
                if old.get("kind") != KIND or old.get("parent_id") != parent_id or old.get("source_revision") != expected_revision:
                    raise cleaning.CleaningConflict("请求编号已用于其他操作")
                return False
            if busy(owner, parent):
                return False
            from src import product_cleaning_keywords as keywords
            keywords.ensure_idle(owner, parent)
            if parent["status"] != "awaiting_keywords" or parent["revision"] != expected_revision:
                raise cleaning.CleaningConflict("批次已变化或不在关键词审核阶段，请刷新")
            flow.guard(owner, parent_id)
            if parent.get("keyword_version") == vocabulary.VERSION:
                return False
            record = {"id": operation_id, "kind": KIND, "parent_id": parent_id, "status": "queued", "stage": "等待更新词榜",
                      "source_revision": expected_revision, "source_snapshot": parent.get("working_snapshot") or "snapshot.json",
                      "keyword_version": dict(vocabulary.VERSION), "created_at": cleaning.now(), "updated_at": cleaning.now(),
                      "runtime_id": jobs.RUNTIME_ID, "processed": 0, "total": 0}
            def save(value):
                value.setdefault("jobs", {})[operation_id] = record
                value["jobs"][parent_id]["keyword_refresh_id"] = operation_id
            jobs.mutate(owner, save)
            return True
    if await asyncio.to_thread(claim):
        launch(owner, operation_id)
    return await asyncio.to_thread(flow.get_run, owner, parent_id)


def launch(owner, operation_id):
    stop = threading.Event()
    jobs._stops[(owner, operation_id)] = stop
    task = asyncio.create_task(_run(owner, operation_id, stop))
    jobs._tasks.add(task)
    task.add_done_callback(jobs._tasks.discard)
    from src.portable.web_runtime import register_portable_background_task
    register_portable_background_task(task)


def _execute(owner, operation_id, stop):
    last = 0.0
    record = jobs.get_job(owner, operation_id)
    parent_id = record["parent_id"]
    def checkpoint():
        if stop.is_set() or jobs.get_job(owner, operation_id).get("cancel_requested"):
            raise jobs.AnalysisCancelled()
        parent = flow.guard(owner, parent_id, stop)
        if parent["status"] != "awaiting_keywords" or parent["revision"] != record["source_revision"] or (parent.get("working_snapshot") or "snapshot.json") != record["source_snapshot"]:
            raise cleaning.CleaningConflict("更新期间批次已变化，未发布新词榜")
        return parent
    def progress(stage, done, total):
        nonlocal last
        if stop.is_set():
            raise jobs.AnalysisCancelled()
        moment = time.monotonic()
        if moment - last >= .8:
            checkpoint()
            jobs.patch(owner, operation_id, stage=stage, processed=done, total=total)
            last = moment
    try:
        with FileLock(str(jobs.directory(owner) / ".worker.lock"), timeout=0):
            parent = checkpoint()
            jobs.patch(owner, operation_id, status="running", stage="读取本轮剩余快照")
            snapshot = flow.read_payload(owner, parent_id, record["source_snapshot"])
            total = sum(len(task["documents"]) for task in snapshot["tasks"])
            for task in snapshot["tasks"]:
                checkpoint()
                old_ids = {row["id"] for row in task["terms"]} | set(task.get("automatic_term_ids", []))
                task["terms"] = rules.task_terms(task["documents"], task["groups"], progress)
                task.update(automatic_term_ids=sorted(old_ids), keyword_version=dict(vocabulary.VERSION))
            snapshot["keyword_version"] = dict(vocabulary.VERSION)
            checkpoint()
            name = "working-keywords-" + operation_id + ".json"
            flow.write_payload(owner, parent_id, name, snapshot)
            if flow.read_payload(owner, parent_id, name) != snapshot:
                raise ValueError("新词榜快照校验失败，未发布")
            with flow.action_lock(owner):
                parent = checkpoint()
                terms = flow.ranked_terms(parent, snapshot)
                def publish(value):
                    current, operation = value["jobs"][parent_id], value["jobs"][operation_id]
                    if stop.is_set() or operation.get("cancel_requested") or current["status"] != "awaiting_keywords" or current["revision"] != record["source_revision"] or (current.get("working_snapshot") or "snapshot.json") != record["source_snapshot"]:
                        raise jobs.AnalysisCancelled()
                    current.update(working_snapshot=name, keyword_version=dict(vocabulary.VERSION), revision=current["revision"] + 1,
                                   updated_at=cleaning.now(), stage="等待关键词审核")
                    current["summary"].update(keywords=len(terms), pending_keywords=sum(row["status"] == "pending" for row in terms))
                    operation.update(status="complete", stage="词榜更新完成，等待人工审核", processed=total, total=total, updated_at=cleaning.now())
                jobs.mutate(owner, publish)
    except jobs.AnalysisCancelled:
        jobs.patch(owner, operation_id, status="cancelled", stage="更新已取消", message="原词榜及归档保留，未执行筛选或删除")
    except Exception as exc:
        logger.exception("关键词榜单更新失败（操作 %s）", operation_id)
        message = str(exc) if isinstance(exc, (ValueError, PermissionError, cleaning.CleaningConflict)) else "更新失败，请查看日志后重试；原词榜保留"
        jobs.patch(owner, operation_id, status="failed", stage="更新失败", message=message)


async def _run(owner, operation_id, stop):
    worker = asyncio.create_task(asyncio.to_thread(_execute, owner, operation_id, stop))
    try:
        await asyncio.shield(worker)
    except asyncio.CancelledError:
        stop.set()
        await worker
        raise
    finally:
        jobs._stops.pop((owner, operation_id), None)


def cancel(owner, parent_id, operation_id):
    with flow.action_lock(owner):
        parent = flow.get_record(owner, parent_id)
        record = jobs.get_job(owner, operation_id)
        if record.get("kind") != KIND or record.get("parent_id") != parent_id or parent.get("keyword_refresh_id") != operation_id:
            raise FileNotFoundError("词榜更新操作不存在或无权访问")
        if not flow.legacy.allowed(owner):
            raise PermissionError("没有商品清理权限")
        if record["status"] in ACTIVE:
            jobs.cancel(owner, operation_id)
    return flow.get_run(owner, parent_id)
