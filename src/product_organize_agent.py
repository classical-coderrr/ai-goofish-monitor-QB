"""固定工作范围的商品整理 Agent，复用分组、用户状态及后台生命周期。"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime

from filelock import FileLock, Timeout
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src import duplicate_review as review
from src import duplicate_review_jobs as jobs
from src import product_organize as organize
from src import product_organize_agent_ai as ai
from src import result_cleaning as cleaning

logger = logging.getLogger(__name__)
KIND = "organize_agent"
ACTIVE = {"queued", "running", "cancelling"}


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    all_tasks: bool = True
    task_keys: list[str] = Field(default_factory=list, max_length=200)
    threshold: int = Field(default=80, ge=50, le=100, strict=True)
    daily_time: str = ""
    instructions: str = Field(default=ai.DEFAULT_INSTRUCTIONS, min_length=1, max_length=8000)
    goals: dict[str, str] = Field(default_factory=dict, max_length=1000)

    @field_validator("daily_time")
    @classmethod
    def valid_time(cls, value):
        if value and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
            raise ValueError("每日时间须为北京时间 HH:MM")
        return value

    @field_validator("instructions")
    @classmethod
    def valid_instructions(cls, value):
        if not value.strip():
            raise ValueError("请填写工作说明")
        return value.strip()

    @field_validator("goals")
    @classmethod
    def valid_goals(cls, value):
        if any(not key or len(key) > 300 or len(goal) > 4000 for key, goal in value.items()):
            raise ValueError("任务目标最长 4000 字")
        return {key: goal.strip() for key, goal in value.items() if goal.strip()}


def state(owner):
    return jobs.state(owner).get("organize_agent", {})


def task_key(task):
    # 本地 UI 的数字下标会随排序改变，不能用于绑定目标。
    return str(task.get("stable_task_id") or (task.get("id") if isinstance(task.get("id"), str) else None)
               or "name:" + task["task_name"])


def task_choices(owner):
    return [{"key": task_key(task), "name": task["task_name"],
             "suggested_goal": "\n".join(str(task.get(key) or "").strip() for key in ("keyword", "description")).strip()}
            for task in jobs.get_storage().get_tasks(owner_id=owner)]


def get_settings(owner):
    value = state(owner)
    return {"settings": Settings.model_validate(value.get("settings") or {}).model_dump(),
            "revision": value.get("revision", 0), "tasks": task_choices(owner), "scheduling_retired": True}


def selected_tasks(owner, settings):
    choices = task_choices(owner)
    selected = choices if settings.all_tasks else [task for task in choices if task["key"] in settings.task_keys]
    missing = set(settings.task_keys) - {task["key"] for task in choices} if not settings.all_tasks else set()
    warnings = ["所选任务已不存在，已跳过：" + key for key in sorted(missing)]
    ready = []
    for task in selected:
        goal = settings.goals.get(task["key"], "")
        if goal:
            ready.append({**task, "target": goal})
        else:
            warnings.append("任务未配置商品目标，已跳过：" + task["name"])
    return ready, warnings


def save_settings(owner, settings, revision):
    if not settings.all_tasks and not settings.task_keys:
        raise ValueError("请至少选择一个任务")
    tasks, warnings = selected_tasks(owner, settings)
    if settings.enabled and (not settings.daily_time or not tasks or warnings):
        raise ValueError("启用前请配置所选任务的商品目标及每日北京时间")
    root = jobs.directory(owner)
    root.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(str(root / ".agent-action.lock"), timeout=5):
            def update(value):
                record = value.setdefault("organize_agent", {})
                if record.get("revision", 0) != revision:
                    raise cleaning.CleaningConflict("Agent 设置已变化，请刷新后保存")
                record.update(settings=settings.model_dump(), revision=revision + 1)
            jobs.mutate(owner, update)
    except Timeout:
        raise cleaning.CleaningConflict("正在执行原始记录写入，请稍后保存设置") from None
    return get_settings(owner)


def allowed(owner):
    from src.web.auth import can_access_page
    from src.web.result_cleaning import can_review
    if not hasattr(jobs.get_storage(), "get_session"):
        return owner == "local_admin"
    user = jobs.get_storage().get_user_by_id(owner)
    return bool(user and user.get("is_active") and can_access_page(user, "results") and can_review(user))


def admission():
    from src.portable.app_paths import get_portable_runtime_paths
    if get_portable_runtime_paths() is not None:
        from src.portable.web_runtime import portable_scheduler_start_allowed
        if not portable_scheduler_start_allowed():
            raise cleaning.CleaningConflict("便携服务正在维护或停止，未启动 Agent")


def get_run(owner, run_id):
    record = jobs.get_job(owner, run_id)
    if record["kind"] != KIND:
        raise FileNotFoundError("Agent 运行记录不存在或无权访问")
    # 不把内部原始记录、配置快照和删除清单返回到历史列表。
    return {key: value for key, value in record.items() if key not in {"config_snapshot", "resolved_tasks", "delete_manifest"}}


def history(owner, page, limit):
    rows = sorted((row for row in jobs.state(owner).get("jobs", {}).values() if row["kind"] == KIND),
                  key=lambda row: row["created_at"], reverse=True)
    return {"items": [get_run(owner, row["id"]) for row in rows[(page - 1) * limit:page * limit]], "total_items": len(rows)}


async def start(owner, request_id, actor, *, scheduled=False, expected_revision=None):
    if scheduled:
        raise cleaning.CleaningConflict("旧 Agent 定时运行已停用，请使用商品清理手动入口")
    admission()
    if not await asyncio.to_thread(allowed, owner):
        raise PermissionError("没有运行商品整理 Agent 的权限")
    run_id = str(uuid.UUID(request_id))
    current = await asyncio.to_thread(jobs.state, owner)
    existing = current.get("jobs", {}).get(run_id)
    if existing:
        return await asyncio.to_thread(get_run, owner, run_id)
    for row in current.get("jobs", {}).values():
        if row["status"] in ACTIVE:
            await asyncio.to_thread(jobs.get_job, owner, row["id"])
    config = current.get("organize_agent", {})
    settings = Settings.model_validate(config.get("settings") or {})
    revision = config.get("revision", 0)
    if scheduled and (not settings.enabled or expected_revision != revision):
        raise cleaning.CleaningConflict("自动运行设置已关闭或变化，未启动本轮")
    tasks, warnings = await asyncio.to_thread(selected_tasks, owner, settings)
    if not tasks:
        raise ValueError("没有已配置商品目标的任务，请先保存 Agent 设置")
    created = False

    def claim(value):
        nonlocal created
        records = value.setdefault("jobs", {})
        if run_id in records:
            if records[run_id]["kind"] != KIND:
                raise cleaning.CleaningConflict("请求编号已用于其他分析")
            return
        if any(row["status"] in ACTIVE | {"awaiting_keywords"} for row in records.values()):
            raise cleaning.CleaningConflict("当前用户已有后台分析，请等待完成或取消")
        if any(row.get("kind") == KIND and row.get("delete_chunk", {}).get("status") in {"executing", "unknown"}
               and not row.get("deletion_acknowledged") for row in records.values()):
            raise cleaning.CleaningConflict("历史 Agent 删除结果未确认，请先核查并在该轮记录中确认，不会自动重复删除")
        if value.get("organize_agent", {}).get("revision", 0) != revision:
            raise cleaning.CleaningConflict("Agent 设置已变化，请重新运行")
        records[run_id] = {"id": run_id, "kind": KIND, "options": {"tasks": [task["name"] for task in tasks],
            "threshold": settings.threshold, "min_group_size": 2}, "status": "queued", "stage": "等待处理",
            "processed": 0, "total": 0, "created_at": cleaning.now(), "updated_at": cleaning.now(), "runtime_id": jobs.RUNTIME_ID,
            "created_by": actor, "scheduled": scheduled, "config_revision": revision,
            "config_snapshot": settings.model_dump(), "resolved_tasks": tasks, "warnings": warnings, "summary": {}}
        created = True
    await asyncio.to_thread(jobs.mutate, owner, claim)
    if created:
        stop = threading.Event()
        jobs._stops[(owner, run_id)] = stop
        task = asyncio.create_task(_run(owner, run_id, stop))
        jobs._tasks.add(task)
        task.add_done_callback(jobs._tasks.discard)
        from src.portable.web_runtime import register_portable_background_task
        register_portable_background_task(task)
    return await asyncio.to_thread(get_run, owner, run_id)


def guard(owner, run_id, stop):
    if stop.is_set():
        raise jobs.AnalysisCancelled()
    admission()
    record = jobs.get_job(owner, run_id)
    current = state(owner)
    if record.get("cancel_requested"):
        raise jobs.AnalysisCancelled()
    if current.get("revision", 0) != record["config_revision"]:
        raise jobs.AnalysisCancelled("设置已变化，本轮停止后续操作")
    if not allowed(owner):
        raise jobs.AnalysisCancelled("权限已失效，本轮停止后续操作")
    expected = {task["key"]: task["name"] for task in record["resolved_tasks"]}
    actual = {task["key"]: task["name"] for task in task_choices(owner)}
    if any(actual.get(key) != name for key, name in expected.items()):
        raise jobs.AnalysisCancelled("任务已删除或更名，请重新配置并运行")


def read_snapshot(owner, tasks, progress):
    names = {task["name"] for task in tasks}
    rows = []
    for index, ref in enumerate(cleaning.iter_rows(owner)):
        if ref["record"].get("任务名称") in names:
            rows.append(copy.deepcopy(ref))
        if index % 100 == 0:
            progress("读取商品快照", index, 0)
    documents = review.catalog(owner, sorted(names), progress, rows=rows)
    return rows, documents


def entries_for(owner, result, raw, tasks):
    task_map = {task["name"]: task for task in tasks}
    manual = jobs.state(owner).get("organize_manual", {})
    singles = set(result["single_ids"])
    entries = {}
    protected = set()
    for ref in raw:
        if ref["item_id"] not in singles:
            continue
        info = ref["record"]["商品信息"]
        task = task_map[ref["record"]["任务名称"]]
        document = {"item_id": ref["item_id"], "title": str(info.get("商品标题") or ""), "description": str(info.get("商品描述") or "")}
        mark = manual.get(organize.manual_key(document), {})
        # 人工复核或提词已经处理的商品不由自动流程覆盖。
        if mark.get("status") in {"extracted", "skipped"} or any(
            isinstance(info.get(key), dict) and info[key].get("status") not in {None, "pending"}
            for key in ("_duplicate_review", "_result_cleaning_review")):
            protected.add(ref["item_id"])
        identity = review.digest([ref["item_id"], task["key"], document["title"], document["description"]])
        entries.setdefault(identity, {**document, "id": identity, "task_key": task["key"], "task": task["name"],
            "target": task["target"], "link": str(info.get("商品链接") or "")})
    return list(entries.values()), protected


def summary(result, decisions):
    by_item = {}
    rank = {"irrelevant": 0, "error": 1, "uncertain": 2, "related": 3, "manual": 4}
    for row in decisions:
        item = row["item_id"]
        if rank[row["conclusion"]] >= rank.get(by_item.get(item), -1):
            by_item[item] = row["conclusion"]
    return {"products": result["total_documents"], "groups": len(result["groups"]),
            "keyword_groups": sum(bool(group["keywords"]) for group in result["groups"]),
            "keywords": sum(len(group["keywords"]) for group in result["groups"]), "singles": len(result["single_ids"]),
            **{key: sum(value == key for value in by_item.values()) for key in rank},
            "cached": sum(row.get("cached", False) for row in decisions)}


async def decide(owner, run_id, entries, protected, instructions, checkpoint):
    decisions, waiting = [], []
    for entry in entries:
        if entry["item_id"] in protected:
            decisions.append({**entry, "conclusion": "manual", "reason": "已有人工处理结果，保留原记录", "evidence": [], "cached": False})
        elif not review.normalize(entry["title"]) and not review.normalize(entry["description"]):
            decisions.append({**entry, "conclusion": "uncertain", "reason": "没有有效文案，保留待人工处理", "evidence": [], "cached": False})
        else:
            waiting.append(entry)
    if not waiting:
        return decisions
    async with ai.runtime(owner) as context:
        cache = state(owner).get("cache", {})
        pending = []
        for entry in waiting:
            key = ai.cache_key(entry, instructions, context["identity"])
            if key in cache:
                # 持久缓存再次通过证据校验，不把旧的损坏状态用于删除。
                cached = ai.parse_response(json.dumps({"results": [{**cache[key], "id": entry["id"]}]}), [entry])[0]
                if cached["conclusion"] != "error":
                    decisions.append({**entry, **cached, "cached": True})
                    continue
            pending.append({**entry, "cache_key": key})
        for batch in ai.batches(pending, instructions):
            checkpoint()
            if batch[0].get("too_long"):
                outcomes = [ai.failure(batch[0], "文案超过单次分析长度，未截断，保留待人工处理")]
            else:
                call = asyncio.create_task(ai.classify(context, batch, instructions, checkpoint))
                try:
                    while not call.done():
                        await asyncio.wait({call}, timeout=.25)
                        checkpoint()
                    outcomes = await call
                finally:
                    if not call.done():
                        call.cancel()
                        await asyncio.gather(call, return_exceptions=True)
            fresh = []
            for entry, outcome in zip(batch, outcomes):
                decisions.append({**entry, **outcome})
                if outcome["conclusion"] != "error":
                    fresh.append((entry["cache_key"], {key: outcome[key] for key in ("conclusion", "reason", "evidence")}))
            if fresh:
                def remember(value):
                    saved = value.setdefault("organize_agent", {}).setdefault("cache", {})
                    saved.update(fresh)
                await asyncio.to_thread(jobs.mutate, owner, remember)
            await asyncio.to_thread(jobs.patch, owner, run_id, stage="AI 判断单条商品", processed=len(decisions), total=len(entries))
    return decisions


async def _run(owner, run_id, stop):
    lock = None
    last_check = last_save = 0.0

    def checkpoint(force=False):
        nonlocal last_check
        if stop.is_set():
            raise jobs.AnalysisCancelled()
        if force or time.monotonic() - last_check >= 1:
            guard(owner, run_id, stop)
            last_check = time.monotonic()

    def progress(stage, done, total):
        nonlocal last_save
        checkpoint()
        if time.monotonic() - last_save >= .8:
            jobs.patch(owner, run_id, stage=stage, processed=done, total=total)
            last_save = time.monotonic()

    async def thread_work(function, *args):
        # 取消请求及停机不能把写文件的线程留在后台继续运行。
        thread = asyncio.create_task(asyncio.to_thread(function, *args))
        try:
            return await asyncio.shield(thread)
        except asyncio.CancelledError:
            stop.set()
            await thread
            raise

    try:
        root = jobs.directory(owner)
        await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True)
        lock = FileLock(str(root / ".worker.lock"), timeout=0, thread_local=False)
        await asyncio.to_thread(lock.acquire)
        record = jobs.state(owner)["jobs"][run_id]
        if record["status"] not in ACTIVE or record.get("runtime_id") != jobs.RUNTIME_ID:
            return
        await asyncio.to_thread(jobs.patch, owner, run_id, status="running", stage="读取商品快照")
        checkpoint(True)
        raw, documents = await thread_work(read_snapshot, owner, record["resolved_tasks"], progress)
        options = review.AnalysisOptions.model_validate(record["options"])
        result = await thread_work(organize.analyze, owner, documents, options, progress)
        result.update(owner_digest=review.digest(owner), options=options.model_dump(), created_at=record["created_at"])
        entries, protected = await thread_work(entries_for, owner, result, raw, record["resolved_tasks"])
        decisions = await decide(owner, run_id, entries, protected, record["config_snapshot"]["instructions"], checkpoint)
        checkpoint(True)
        from src import product_organize_agent_reports as reports
        await thread_work(jobs.write_json, jobs.directory(owner, run_id) / "analysis.json", result)
        await thread_work(jobs.write_json, jobs.directory(owner, run_id) / "decisions.json", {"owner_digest": review.digest(owner), "items": decisions})
        stats = summary(result, decisions)
        await asyncio.to_thread(jobs.patch, owner, run_id, summary=stats, stage="保存并校验表格")
        export = await thread_work(reports.export, owner, run_id, result, decisions)
        checkpoint(True)
        await thread_work(reports.archive, owner, run_id, raw, result, decisions, export)
        checkpoint(True)
        await thread_work(reports.delete, owner, run_id, stop)
        checkpoint(True)
        def finish(value):
            organize.publish(value, run_id, result)
            batch = value["organize_batches"][run_id]
            removed = set(value["jobs"][run_id].get("deletion", {}).get("removed_items", []))
            batch["deleted_groups"] = [group["id"] for group in result["groups"] if set(group["members"]) <= removed]
            batch["deleted_singles"] = sorted(set(result["single_ids"]) & removed)
            batch["delete_incomplete"] = bool(value["jobs"][run_id].get("deletion", {}).get("errors"))
            batch["agent_decisions"] = {item: [row for row in decisions if row["item_id"] == item] for item in result["single_ids"]}
            value["jobs"][run_id].update(status="complete", stage="处理完成", processed=len(documents), total=len(documents), updated_at=cleaning.now())
        await asyncio.to_thread(jobs.mutate, owner, finish)
    except (jobs.AnalysisCancelled, asyncio.CancelledError) as exc:
        await asyncio.to_thread(jobs.patch, owner, run_id, status="cancelled", stage="已取消", message=str(exc) or "已停止后续处理；已完成的删除请查看运行记录")
    except Exception as exc:
        message = str(exc) if isinstance(exc, (ai.ConfigurationError, ai.CallFailure, ValueError, cleaning.CleaningConflict)) else "本轮处理失败，请查看服务日志；不会自动重复删除"
        # 只记录经过边界转换的安全原因，不输出 SDK 原始响应或凭据。
        logger.error("商品整理 Agent 本轮处理失败（%s，批次 %s）：%s", type(exc).__name__, run_id, message,
                     extra={"event": "organize_agent_failed"})
        await asyncio.to_thread(jobs.patch, owner, run_id, status="failed", stage="处理失败", message=message)
    finally:
        if lock is not None and lock.is_locked:
            await asyncio.to_thread(lock.release)
        jobs._stops.pop((owner, run_id), None)


def decisions_page(owner, run_id, page, limit):
    import json
    from src.storage.result_cleaning_state import validate_path
    record = get_run(owner, run_id)
    if record["status"] in ACTIVE:
        raise cleaning.CleaningConflict("本轮尚未完成，暂不发布部分判断")
    path = jobs.directory(owner, run_id) / "decisions.json"
    validate_path(path)
    value = json.loads(path.read_text(encoding="utf-8"))
    if value.get("owner_digest") != review.digest(owner):
        raise ValueError("判断记录归属无效")
    rows = value["items"]
    return {"items": [{key: val for key, val in row.items() if key != "cache_key"}
                      for row in rows[(page - 1) * limit:page * limit]], "total_items": len(rows)}


def acknowledge_deletion(owner, run_id, actor):
    record = get_run(owner, run_id)
    if record["status"] in ACTIVE:
        raise cleaning.CleaningConflict("本轮仍在运行，不能确认中断结果")
    def update(value):
        row = value["jobs"][run_id]
        if row.get("delete_chunk", {}).get("status") not in {"executing", "unknown"}:
            raise cleaning.CleaningConflict("该轮没有结果未知的删除")
        row.update(deletion_acknowledged={"by": actor, "at": cleaning.now()})
    jobs.mutate(owner, update)
    return get_run(owner, run_id)
