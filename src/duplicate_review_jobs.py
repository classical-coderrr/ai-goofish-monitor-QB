"""重复文案后台分析：按用户持久化快照、进度和词库。"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from filelock import FileLock, Timeout

from src import duplicate_review as review
from src import result_cleaning as cleaning
from src.storage import get_storage
from src.storage.result_cleaning_state import data_root, validate_path

logger = logging.getLogger(__name__)
RUNTIME_ID = uuid.uuid4().hex
_tasks: set[asyncio.Task] = set()
_stops: dict[tuple[str, str], threading.Event] = {}


class AnalysisCancelled(Exception):
    pass


def mutate(owner: str, callback):
    def update(state):
        callback(state.setdefault("duplicate_review", {}))
    return get_storage().mutate_result_cleaning_state(owner, update).get("duplicate_review", {})


def state(owner: str) -> dict:
    return get_storage().get_result_cleaning_state(owner).get("duplicate_review", {})


def directory(owner: str, job_id: str | None = None) -> Path:
    path = data_root(get_storage()) / "state" / "result_cleaning" / "duplicates" / review.digest(owner)
    if job_id:
        path /= str(uuid.UUID(job_id))
    validate_path(path)
    return path


def write_json(path: Path, payload: dict):
    validate_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    stage = path.with_name("." + uuid.uuid4().hex + ".tmp")
    try:
        with stage.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stage, path)
    finally:
        if stage.exists():
            stage.unlink()


def patch(owner: str, job_id: str, **fields) -> dict:
    def update(value):
        value["jobs"][job_id].update(copy.deepcopy(fields), updated_at=cleaning.now())
        if fields.get("status") in {"failed", "cancelled", "interrupted"}:
            from src.group_keywords import release
            release(value, job_id)
    return mutate(owner, update)["jobs"][job_id]


def get_job(owner: str, job_id: str) -> dict:
    job_id = str(uuid.UUID(job_id))
    record = (state(owner).get("jobs") or {}).get(job_id)
    if record is None:
        raise FileNotFoundError("分析任务不存在或无权访问")
    if record["status"] in {"queued", "running", "cancelling"} and record.get("runtime_id") != RUNTIME_ID:
        # 其他进程持有锁时不能把活动任务误判成中断。
        if (datetime.now(cleaning.BEIJING) - datetime.fromisoformat(record["created_at"])).total_seconds() > 5:
            root = directory(owner)
            root.mkdir(parents=True, exist_ok=True)
            try:
                with FileLock(str(root / ".worker.lock"), timeout=0):
                    record = patch(owner, job_id, status="interrupted", message="上次分析未完成，请重新分析")
            except Timeout:
                pass
    return record


def load_result(owner: str, job_id: str) -> dict:
    metadata = get_job(owner, job_id)
    if metadata["status"] != "complete":
        raise cleaning.CleaningConflict("分析尚未完整完成，不能读取部分结果")
    path = directory(owner, job_id) / "analysis.json"
    validate_path(path)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("owner_digest") != review.digest(owner):
            raise ValueError("分析快照归属校验失败")
        return value
    except Exception:
        logger.exception("读取重复文案分析快照失败")
        raise


def _execute(owner: str, job_id: str, options: review.AnalysisOptions, kind: str, parent: str | None,
             stop: threading.Event):
    root = directory(owner)
    root.mkdir(parents=True, exist_ok=True)
    last_poll = last_save = 0.0

    def progress(stage, done, total):
        nonlocal last_poll, last_save
        if stop.is_set():
            raise AnalysisCancelled()
        moment = time.monotonic()
        if moment - last_poll >= .3:
            current = get_job(owner, job_id)
            last_poll = moment
            if current.get("cancel_requested"):
                raise AnalysisCancelled()
        if moment - last_save >= .8:
            patch(owner, job_id, stage=stage, processed=done, total=total)
            last_save = moment

    try:
        with FileLock(str(root / ".worker.lock"), timeout=0):
            patch(owner, job_id, status="running", stage="读取商品")
            documents = review.catalog(owner, options.tasks, progress)
            write_json(directory(owner, job_id) / "snapshot.json", {
                "owner_digest": review.digest(owner), "options": options.model_dump(), "documents": documents})
            if kind == "organize":
                from src import product_organize
                result = product_organize.analyze(owner, documents, options, progress)
                summary = {"group_count": len(result["groups"]), "total_documents": len(documents),
                           "grouped_documents": result["grouped_documents"], "single_count": len(result["single_ids"])}
            elif kind == "duplicates":
                result = review.group_documents(documents, options, progress)
                summary = {key: result[key] for key in ("total_documents", "grouped_documents", "empty_documents")}
                summary["group_count"] = len(result["groups"])
            elif kind == "group_keywords":
                from src import group_keywords
                result = group_keywords.execute(owner, job_id, parent, documents, progress)
                summary = {"group_count": len(result["extraction_groups"]),
                           "keyword_count": sum(group["keyword_count"] for group in result["extraction_groups"])}
            else:
                original = load_result(owner, parent)
                if review.signature(documents) != original["data_signature"]:
                    raise cleaning.CleaningConflict("商品数据已变化，请重新分组后提取关键词")
                result = review.keyword_candidates(documents, original["groups"], progress)
                summary = {"candidate_count": len(result["candidates"]), "fake_documents": result["fake_documents"]}
            progress("保存完整结果", len(documents), len(documents))
            result.update(owner_digest=review.digest(owner), options=options.model_dump(), created_at=cleaning.now())
            write_json(directory(owner, job_id) / "analysis.json", result)

            def publish(value):
                record = value["jobs"][job_id]
                if record.get("cancel_requested") or stop.is_set():
                    raise AnalysisCancelled()
                if kind == "group_keywords":
                    from src.group_keywords import publish as publish_groups
                    publish_groups(value, job_id, result)
                elif kind == "organize":
                    from src.product_organize import publish as publish_organize
                    publish_organize(value, job_id, result)
                record.update(status="complete", stage="分析完成", processed=len(documents), total=len(documents),
                              summary=summary, updated_at=cleaning.now())
            mutate(owner, publish)
    except AnalysisCancelled:
        patch(owner, job_id, status="cancelled", message="分析已取消，未发布部分结果")
    except cleaning.CleaningConflict as exc:
        patch(owner, job_id, status="failed", message=str(exc))
    except Exception as exc:
        logger.error("重复文案后台分析失败", extra={"error_type": type(exc).__name__}, exc_info=True)
        patch(owner, job_id, status="failed", message="分析失败，请查看服务日志后重试")


async def _run(owner, job_id, options, kind, parent, stop):
    thread = asyncio.create_task(asyncio.to_thread(_execute, owner, job_id, options, kind, parent, stop))
    try:
        await asyncio.shield(thread)
    except asyncio.CancelledError:
        stop.set()
        await thread
        raise
    finally:
        _stops.pop((owner, job_id), None)


async def start_job(owner: str, request_id: str, options: review.AnalysisOptions, *, kind="duplicates", parent=None, selection=None, actor=""):
    job_id = str(uuid.UUID(request_id))
    if kind in {"keywords", "group_keywords"}:
        original = await asyncio.to_thread(load_result, owner, parent)
        options = review.AnalysisOptions.model_validate(original["options"])
        if "groups" not in original:
            raise ValueError("请选择重复文案分析作为提词来源")
    # 先复核其他运行时留下的记录；独立的工作锁保护多进程。
    records = await asyncio.to_thread(state, owner)
    for record in (records.get("jobs") or {}).values():
        if record["status"] in {"queued", "running", "cancelling"}:
            await asyncio.to_thread(get_job, owner, record["id"])
    groups = []
    selection_value = selection.model_dump() if selection is not None else None
    if kind == "group_keywords":
        existing = (records.get("jobs") or {}).get(job_id)
        if existing:
            if (existing["kind"], existing.get("parent"), existing.get("selection")) != (kind, parent, selection_value):
                raise cleaning.CleaningConflict("请求编号已用于不同的提取")
            return await asyncio.to_thread(get_job, owner, job_id)
        from src.group_keywords import prepare
        groups = await asyncio.to_thread(prepare, owner, parent, selection)
    created = False

    def claim(value):
        nonlocal created
        records = value.setdefault("jobs", {})
        if job_id in records:
            old = records[job_id]
            if (old["options"], old["kind"], old.get("parent")) != (options.model_dump(), kind, parent):
                raise cleaning.CleaningConflict("请求编号已用于不同的分析")
            if old.get("selection") != selection_value:
                raise cleaning.CleaningConflict("请求编号已用于不同的组选择")
            return
        if any(record["status"] in {"queued", "running", "cancelling", "awaiting_keywords"} for record in records.values()):
            raise cleaning.CleaningConflict("当前用户已有分析任务，请等待完成或取消")
        selected = []
        if kind == "group_keywords":
            from src.group_keywords import reserve
            selected = reserve(value, job_id, groups, selection.all_filtered)
        records[job_id] = {"id": job_id, "kind": kind, "parent": parent, "options": options.model_dump(),
                           "status": "queued", "stage": "等待分析", "processed": 0, "total": 0,
                           "created_at": cleaning.now(), "updated_at": cleaning.now(), "runtime_id": RUNTIME_ID}
        if kind == "group_keywords":
            records[job_id].update(selection=selection_value, group_ids=[group["id"] for group in selected], created_by=actor)
        created = True

    claimed = await asyncio.to_thread(mutate, owner, claim)
    if created:
        stop = threading.Event()
        _stops[(owner, job_id)] = stop
        task = asyncio.create_task(_run(owner, job_id, options, kind, parent, stop))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
        from src.portable.web_runtime import register_portable_background_task
        register_portable_background_task(task)
    return claimed["jobs"][job_id]


def cancel(owner: str, job_id: str) -> dict:
    get_job(owner, job_id)
    def update(value):
        record = value["jobs"][job_id]
        if record["status"] in {"queued", "running", "cancelling"}:
            record.update(cancel_requested=True, status="cancelling", updated_at=cleaning.now())
    result = mutate(owner, update)["jobs"][job_id]
    stop = _stops.get((owner, job_id))
    if stop:
        stop.set()
    return result


async def shutdown():
    for stop in list(_stops.values()):
        stop.set()
    if _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)


def live_documents(owner: str, result: dict) -> dict[str, dict]:
    return {row["item_id"]: row for row in review.catalog(owner, result["options"]["tasks"])}


def annotate(document: dict, live: dict) -> dict:
    result = copy.deepcopy(document)
    current = live.get(document["item_id"])
    changed = current is None or current["fingerprint"] != document["fingerprint"]
    result.update(review_status="pending" if changed else current["review_status"],
                  review_stale=changed or current.get("review_stale", False),
                  review_reason="" if changed else current["review_reason"],
                  reviewed_by="" if changed else current["reviewed_by"],
                  reviewed_at="" if changed else current["reviewed_at"])
    return result


def group_page(owner: str, job_id: str, status: str, page: int, limit: int) -> dict:
    from src.group_keywords import lock_info, identity
    result = load_result(owner, job_id)
    if "groups" not in result:
        raise ValueError("该任务不是重复文案分析")
    live = live_documents(owner, result)
    documents = {row["item_id"]: annotate(row, live) for row in result["documents"]}
    groups = []
    value = state(owner)
    # 读取页面时也清理重启遗留占用，不需要先发起新任务。
    for record in (value.get("jobs") or {}).values():
        if record.get("kind") == "group_keywords" and record["status"] in {"queued", "running", "cancelling"}:
            get_job(owner, record["id"])
    value = state(owner)
    for group in result["groups"]:
        states = [documents[item]["review_status"] for item in group["members"]]
        label = "fake" if all(value == "fake" for value in states) else "deferred" if all(value == "deferred" for value in states) else "pending"
        if status != "all" and status != label:
            continue
        groups.append({**group, "review_status": label, "fake_count": states.count("fake"),
                       "extraction": lock_info(value, identity(owner, group["members"])),
                       "review_versions": {item: review.review_revision(documents[item]) for item in group["members"]},
                       "representative": documents[group["representative_id"]]})
    return {"items": groups[(page - 1) * limit:page * limit], "total_items": len(groups),
            "extractable_groups": sum(group["extraction"]["status"] == "unextracted" for group in groups),
            "data_changed": review.signature(list(live.values())) != result["data_signature"]}


def group_members(owner: str, job_id: str, group_id: str, page: int, limit: int) -> dict:
    result = load_result(owner, job_id)
    group = next((entry for entry in result.get("groups", []) if entry["id"] == group_id), None)
    if group is None:
        raise FileNotFoundError("审核组不存在")
    by_id = {row["item_id"]: row for row in result["documents"]}
    live = live_documents(owner, result)
    representative = by_id[group["representative_id"]]
    rows = []
    for item in group["members"][(page - 1) * limit:page * limit]:
        document = annotate(by_id[item], live)
        document.update(similarity=group["scores"][item], title_diff=review.diff_parts(representative["title"], document["title"]),
                        description_diff=review.diff_parts(representative["description"], document["description"]))
        rows.append(document)
    return {"group": group, "items": rows, "total_items": len(group["members"])}


def library(owner: str) -> list[dict]:
    return sorted((state(owner).get("library") or {}).values(), key=lambda row: (row["status"], row["word"]))


def save_word(owner: str, actor: str, word: str, status: str, original_word: str | None = None, *, source_job=None) -> dict:
    word = word.strip()
    if not word or len(word) > 120 or any(ord(character) < 32 for character in word):
        raise ValueError("词条须为 1～120 字的单行文字")
    def update(value):
        entries = value.setdefault("library", {})
        if original_word and normalize_key(original_word) != normalize_key(word):
            previous = entries.get(normalize_key(original_word))
            if previous is None:
                if not source_job:
                    raise cleaning.CleaningConflict("原词条不存在，请刷新词库")
                previous = {"word": original_word, "source_job": source_job, "source": "candidate"}
                entries[normalize_key(original_word)] = previous
            previous.update(status="ignored", updated_at=cleaning.now(), updated_by=actor)
        entries[normalize_key(word)] = {"word": word, "status": status, "updated_at": cleaning.now(), "updated_by": actor,
                                       "source_job": source_job, "source": "candidate" if source_job else "manual"}
    result = mutate(owner, update)
    return result["library"][normalize_key(word)]


def normalize_key(word: str) -> str:
    from src.keyword_exclusion import normalize_exclusion_text
    return review.digest(normalize_exclusion_text(word))
