"""任务级商品清理：固定快照、人工关键词关口、归档后受限删除。"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import threading
import time
import uuid
from collections import Counter, defaultdict
from contextvars import ContextVar

from filelock import FileLock, Timeout
from pydantic import BaseModel, ConfigDict, Field

from src import duplicate_review as review
from src import duplicate_review_jobs as jobs
from src import product_organize_agent as legacy
from src import product_organize_agent_ai as ai
from src import product_organize_deletion as deletion
from src import result_cleaning as cleaning
from src import product_cleaning_rules as rules
from src import product_cleaning_terms as vocabulary
from src.product_cleaning_rules import TaskRule
from src.keyword_exclusion import normalize_exclusion_text
from src.storage.utils import decrypt_sensitive, encrypt_sensitive

logger = logging.getLogger(__name__)
KIND = "product_cleaning"
ACTIVE = {"queued", "running", "awaiting_keywords", "cancelling"}
_worker_stop = ContextVar("product_cleaning_stop", default=None)
REASONS = {"duplicate": "重复文案", "keyword": "已确认假货词", "irrelevant": "与商品目标无关",
           "profit": "差价不足", "sales": "销量不足", "missing": "数据待补全", "uncertain": "无法判断", "error": "判断失败"}


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    all_tasks: bool = True
    task_keys: list[str] = Field(default_factory=list, max_length=1000)
    threshold: int = Field(default=80, ge=50, le=100, strict=True)
    instructions: str = Field(default=ai.DEFAULT_INSTRUCTIONS, min_length=1, max_length=8000)
    rules: dict[str, TaskRule] = Field(default_factory=dict, max_length=1000)


def state(owner):
    return jobs.state(owner).get("cleaning_workflow", {})


def mutate(owner, callback):
    def update(value):
        callback(value.setdefault("cleaning_workflow", {}))
    return jobs.mutate(owner, update).get("cleaning_workflow", {})


def action_lock(owner):
    root = jobs.directory(owner)
    root.mkdir(parents=True, exist_ok=True)
    return FileLock(str(root / ".cleaning-action.lock"), timeout=15)


def get_settings(owner):
    value = state(owner)
    return {"settings": Settings.model_validate(value.get("settings") or {}).model_dump(mode="json"),
            "revision": value.get("revision", 0), "tasks": legacy.task_choices(owner),
            "financial_protection_version": rules.FINANCIAL_PROTECTION_VERSION, "pending_deletion_version": 2,
            "keyword_version": dict(vocabulary.VERSION)}


def save_settings(owner, settings, expected_revision):
    if not settings.all_tasks and not settings.task_keys:
        raise ValueError("请至少选择一个任务")
    if not settings.instructions.strip():
        raise ValueError("请填写商品判断说明")
    with action_lock(owner):
        if any(row.get("kind") == KIND and row["status"] in ACTIVE for row in jobs.state(owner).get("jobs", {}).values()):
            raise cleaning.CleaningConflict("当前还有活动清理批次，请先完成或取消，再修改规则")
        def update(value):
            if value.get("revision", 0) != expected_revision:
                raise cleaning.CleaningConflict("规则已变化，请刷新后保存")
            value.update(settings=settings.model_dump(mode="json"), revision=expected_revision + 1)
        mutate(owner, update)
    return get_settings(owner)


def selected_tasks(owner, settings):
    choices = legacy.task_choices(owner)
    tasks = choices if settings.all_tasks else [task for task in choices if task["key"] in settings.task_keys]
    if not tasks or (not settings.all_tasks and set(settings.task_keys) - {task["key"] for task in tasks}):
        raise ValueError("所选任务不存在，请重新选择")
    if any(task["key"].startswith("name:") for task in tasks):
        raise ValueError("所选旧版本地任务缺少稳定标识，请先完成本地任务身份升级，避免任务更名后关联错误词表")
    missing = [task["name"] for task in tasks if task["key"] not in settings.rules]
    if missing:
        raise ValueError("请先配置商品目标、最低差价和销量门槛：" + "、".join(missing))
    return [{**task, "target": settings.rules[task["key"]].target,
             "rule": settings.rules[task["key"]].model_dump(mode="json")} for task in tasks]


def write_payload(owner, run_id, name, value):
    path = jobs.directory(owner, run_id) / name
    jobs.write_json(path, {"owner_digest": review.digest(owner),
                          "encrypted": encrypt_sensitive(owner, json.dumps(value, ensure_ascii=False))})


def read_payload(owner, run_id, name):
    path = jobs.directory(owner, run_id) / name
    from src.storage.result_cleaning_state import validate_path
    validate_path(path)
    value = json.loads(path.read_text(encoding="utf-8"))
    if value.get("owner_digest") != review.digest(owner):
        raise PermissionError("清理快照归属无效")
    return json.loads(decrypt_sensitive(owner, value["encrypted"]))


def get_record(owner, run_id):
    record = jobs.get_job(owner, str(uuid.UUID(run_id)))
    if record.get("kind") != KIND:
        raise FileNotFoundError("清理批次不存在或无权访问")
    return record


def get_run(owner, run_id):
    record = get_record(owner, run_id)
    hidden = {"settings_snapshot", "libraries_snapshot", "term_actions", "previews", "continue_request", "target_results", "removed_targets", "pending_delete_intent", "confirmed_preview_token"}
    result = {**{key: value for key, value in record.items() if key not in hidden},
            "financial_protection_version": rules.FINANCIAL_PROTECTION_VERSION, "pending_deletion_version": 2,
            "has_snapshot": "keywords" in record.get("summary", {}),
            "has_outcomes": bool(record.get("export"))}
    if not record.get("parent_id"):
        from src import product_cleaning_keyword_refresh as refresh
        result.update(keyword_refresh=refresh.latest(owner, record),
                      keyword_refresh_needed=record["status"] == "awaiting_keywords" and result["has_snapshot"] and record.get("keyword_version") != vocabulary.VERSION,
                      keyword_rules_legacy=result["has_snapshot"] and record.get("keyword_version") != vocabulary.VERSION)
        from src import product_cleaning_keywords as keywords
        result.update(keywords.parent_status(owner, record))
        if record.get("result_operations") and record.get("export"):
            manual_planned = sum(row.get("summary", {}).get("products", 0) for row in keywords.operations(owner, record)
                                 if row.get("operation_type") == "pending_delete")
            result["summary"] = {**result.get("summary", {}),
                                 "by_reason": {**result.get("summary", {}).get("by_reason", {}), "manual_pending": manual_planned},
                                 "pending": result_page(owner, run_id, "pending")["total_items"],
                                 "retained": result_page(owner, run_id, "retained")["total_items"]}
        if result["has_snapshot"]:
            terms = ranked_terms(record, working_snapshot(owner, run_id))
            result["summary"] = {**result["summary"], "keywords": len(terms),
                                 "pending_keywords": sum(row["status"] == "pending" for row in terms)}
    if "deletion" in result:
        result["deletion"] = public_deletion(result["deletion"])
    return result


def public_deletion(deletion):
    result = copy.deepcopy(deletion)
    for receipt in result.get("financial_protections", {}).values():
        receipt.get("financial", {}).pop("current_records", None)
    return result


def history(owner, page=1, limit=20):
    records = sorted((row for row in jobs.state(owner).get("jobs", {}).values() if row.get("kind") == KIND and not row.get("parent_id")),
                     key=lambda row: row["created_at"], reverse=True)
    return {"items": [get_run(owner, row["id"]) for row in records[(page - 1) * limit:page * limit]], "total_items": len(records)}


def guard(owner, run_id, stop=None):
    if stop is not None and stop.is_set():
        raise jobs.AnalysisCancelled()
    legacy.admission()
    record = get_record(owner, run_id)
    if record.get("cancel_requested") or record["status"] in {"cancelled", "interrupted"}:
        raise jobs.AnalysisCancelled("本轮已停止")
    if not legacy.allowed(owner):
        raise PermissionError("当前用户已没有商品清理权限")
    if state(owner).get("revision", 0) != record["config_revision"]:
        raise cleaning.CleaningConflict("任务清理规则已变化，请取消本轮后重新分析")
    choices = {task["key"]: task["name"] for task in legacy.task_choices(owner)}
    if any(choices.get(task["key"]) != task["name"] for task in record["tasks"]):
        raise cleaning.CleaningConflict("所选任务已删除或更名，请重新分析")
    return record


def launch(owner, run_id, phase):
    stop = threading.Event()
    jobs._stops[(owner, run_id)] = stop
    task = asyncio.create_task(worker(owner, run_id, phase, stop))
    jobs._tasks.add(task)
    task.add_done_callback(jobs._tasks.discard)
    from src.portable.web_runtime import register_portable_background_task
    register_portable_background_task(task)


async def start(owner, request_id, actor):
    legacy.admission()
    if not await asyncio.to_thread(legacy.allowed, owner):
        raise PermissionError("没有商品清理权限")
    run_id = str(uuid.UUID(request_id))
    for row in (await asyncio.to_thread(jobs.state, owner)).get("jobs", {}).values():
        if row["status"] in {"running", "queued", "cancelling"}:
            await asyncio.to_thread(jobs.get_job, owner, row["id"])
    def claim():
        with action_lock(owner):
            current = jobs.state(owner)
            old = current.get("jobs", {}).get(run_id)
            if old:
                return get_record(owner, run_id), False
            for row in current.get("jobs", {}).values():
                if row.get("delete_chunk", {}).get("status") in {"executing", "unknown"} and not row.get("deletion_acknowledged"):
                    raise cleaning.CleaningConflict("历史删除结果未确认，请先核查清理记录")
                if row["status"] in ACTIVE:
                    if row.get("kind") == KIND:
                        return row, False
                    raise cleaning.CleaningConflict("已有分析正在处理，请等待完成或取消")
            config = state(owner)
            settings = Settings.model_validate(config.get("settings") or {})
            tasks = selected_tasks(owner, settings)
            record = {"id": run_id, "kind": KIND, "status": "queued", "stage": "等待读取商品", "revision": 0,
                      "processed": 0, "total": 0, "created_at": cleaning.now(), "created_by": actor,
                      "updated_at": cleaning.now(), "runtime_id": jobs.RUNTIME_ID, "config_revision": config.get("revision", 0),
                      "settings_snapshot": settings.model_dump(mode="json"), "tasks": tasks,
                      "libraries_snapshot": copy.deepcopy(config.get("libraries", {})), "term_actions": {}, "summary": {}}
            def insert(value):
                records = value.setdefault("jobs", {})
                if any(row["status"] in ACTIVE for row in records.values()):
                    raise cleaning.CleaningConflict("已有分析占用当前用户，请刷新后继续已有批次")
                records[run_id] = record
            jobs.mutate(owner, insert)
            return record, True
    record, created = await asyncio.to_thread(claim)
    if created:
        launch(owner, run_id, "analyze")
    return await asyncio.to_thread(get_run, owner, record["id"])


def term_status(record, task_key, term):
    action = record.get("term_actions", {}).get(task_key, {}).get(term["id"])
    if action:
        return {"confirm": "confirmed", "ignore": "ignored", "restore": "pending"}[action["action"]]
    word = record.get("libraries_snapshot", {}).get(task_key, {}).get("words", {}).get(term["id"], {})
    return "confirmed" if word.get("status") == "enabled" else "ignored" if word.get("status") == "ignored" else "pending"


def all_terms(record, snapshot):
    rows = []
    for task in snapshot["tasks"]:
        original_ids = {row["id"] for row in task["terms"]} | set(task.get("automatic_term_ids", []))
        # 已确认词继续进入归档，不因排行榜长度限制丢失此前人工确认的证据。
        terms = {row["id"]: row for row in task["terms"]
                 if rules.ranked_phrase(row["word"]) or term_status(record, task["task_key"], row) == "confirmed"}
        for identity, action in record.get("term_actions", {}).get(task["task_key"], {}).items():
            if identity not in terms and (identity not in original_ids or action["action"] == "confirm"):
                hits = rules.word_hits(task["documents"], action["word"])
                if hits:
                    example = next(variant for doc in task["documents"] for variant in doc.get("variants", [doc])
                                   if doc["item_id"] in hits and review.matches(variant, [action["word"]]))
                    terms[identity] = {**action["term"], "hit_ids": hits, "hit_count": len(hits),
                        "coverage": round(100 * len(hits) / max(1, len(task["documents"])), 2),
                        "group_count": sum(bool(set(group["members"]) & set(hits)) for group in task["groups"]),
                        "example": example["title"] + "\n" + example["description"], "example_id": example["item_id"],
                        "example_link": example.get("link", "")}
        for term in terms.values():
            rows.append({**term, "task_key": task["task_key"], "task": task["task_name"], "total_documents": len(task["documents"]),
                         "status": term_status(record, task["task_key"], term)})
    return sorted(rows, key=lambda row: (-row["hit_count"], -len(row["word"]), row["word"], row["task_key"]))


def ranked_terms(record, snapshot):
    """排行榜及其统计统一过滤；人工长词仍由 all_terms 保留用于归档。"""
    candidates = {(task["task_key"], row["id"]) for task in snapshot["tasks"] for row in task["terms"]}
    semantic = snapshot.get("keyword_version") == vocabulary.VERSION
    return [row for row in all_terms(record, snapshot) if rules.ranked_phrase(row["word"])
            and (not semantic or (row["task_key"], row["id"]) in candidates)]


def working_snapshot(owner, run_id):
    record = get_record(owner, run_id)
    return read_payload(owner, run_id, record.get("working_snapshot") or "snapshot.json")


def term_page(owner, run_id, task_key="", status="pending", page=1, limit=50):
    record = get_record(owner, run_id)
    if "keywords" not in record.get("summary", {}):
        return {"items": [], "total_items": 0, "revision": record["revision"]}
    snapshot = working_snapshot(owner, run_id)
    rows = [row for row in ranked_terms(record, snapshot) if (not task_key or row["task_key"] == task_key)
            and (status == "all" or row["status"] == status)]
    selected = rows[(page - 1) * limit:page * limit]
    configs = {task["key"]: task for task in record["tasks"]}
    financials = {task["task_key"]: rules.task_financials(task, configs[task["task_key"]]["rule"])
                  for task in snapshot["tasks"] if any(row["task_key"] == task["task_key"] for row in selected)}
    return {"items": [{**row, "financial_counts": rules.financial_counts(row["hit_ids"], financials[row["task_key"]])}
                      for row in selected], "total_items": len(rows), "revision": record["revision"]}


def task_snapshot(snapshot, task_key):
    task = next((row for row in snapshot["tasks"] if row["task_key"] == task_key), None)
    if task is None:
        raise FileNotFoundError("任务不属于当前批次")
    return task


def preview(owner, run_id, task_key, word, page=1, limit=100):
    record = get_record(owner, run_id)
    word = word.strip()
    if not word or len(word) > 120:
        raise ValueError("请输入 1～120 字且原文中存在的关键词")
    snapshot = working_snapshot(owner, run_id)
    task = task_snapshot(snapshot, task_key)
    ids = rules.word_hits(task["documents"], word)
    config = next(item for item in record["tasks"] if item["key"] == task_key)
    financials = rules.task_financials(task, config["rule"])
    groups = {item: group for group in task["groups"] for item in group["members"]}
    duplicate_ids = set(groups)
    token = review.digest([run_id, record["revision"], task_key, normalize_exclusion_text(word), ids])
    rows = [{**{key: doc.get(key, "") for key in ("item_id", "title", "description", "link", "image_link", "variants")},
             "duplicate": doc["item_id"] in duplicate_ids, "financial": financials[doc["item_id"]],
             "group_number": groups.get(doc["item_id"], {}).get("number"),
             "mode": groups.get(doc["item_id"], {}).get("mode"),
             "similarity": groups.get(doc["item_id"], {}).get("scores", {}).get(doc["item_id"])}
            for doc in task["documents"] if doc["item_id"] in ids]
    return {"items": rows[(page - 1) * limit:page * limit], "total_items": len(rows), "hit_ids": ids,
            "duplicate_ids": sorted(duplicate_ids & set(ids)), "preview_token": token,
            "financial_counts": rules.financial_counts(ids, financials)}


def verify_evidence(owner, snapshot, task_key, ids, *, source_scope=False):
    task = task_snapshot(snapshot, task_key)
    expected = defaultdict(Counter)
    for ref in task["raw"]:
        if ref["item_id"] in ids:
            expected[(ref["source"], ref["item_id"])][review.evidence(ref["record"]["商品信息"])] += 1
    actual = defaultdict(Counter)
    for ref in cleaning.iter_rows(owner):
        if ref["record"].get("任务名称") == task["task_name"] and ref["item_id"] in ids:
            if source_scope and (ref["source"], ref["item_id"]) not in expected:
                continue
            actual[(ref["source"], ref["item_id"])][review.evidence(ref["record"]["商品信息"])] += 1
    if expected != actual:
        raise cleaning.CleaningConflict("所选命中商品已变化，请重新分析后确认；没有修改词表")


def update_term(owner, run_id, task_key, word, action, excluded_ids, expected_revision, preview_token, actor, *, cleanup_id=None):
    from src import product_cleaning_reports as reports
    if action not in {"confirm", "ignore", "restore"}:
        raise ValueError("关键词操作无效")
    with action_lock(owner):
        record = get_record(owner, run_id)
        from src import product_cleaning_keywords as keywords
        keywords.ensure_idle(owner, record, allowed=cleanup_id)
        if record["status"] != "awaiting_keywords" or record["revision"] != expected_revision:
            raise cleaning.CleaningConflict("本轮已继续或审核状态已变化，请刷新")
        guard(owner, run_id)
        checked = preview(owner, run_id, task_key, word)
        if action == "confirm" and checked["preview_token"] != preview_token:
            raise cleaning.CleaningConflict("请先预览当前词的命中商品再确认")
        if not checked["hit_ids"]:
            raise ValueError("该词未在本任务的原文中出现")
        excluded = set(excluded_ids)
        if not excluded <= set(checked["hit_ids"]) or excluded & set(checked["duplicate_ids"]):
            raise ValueError("只能排除命中的非重复组商品；重复组按规则全部清理")
        snapshot = working_snapshot(owner, run_id)
        verify_evidence(owner, snapshot, task_key, set(checked["hit_ids"]), source_scope=cleanup_id is not None)
        task = task_snapshot(snapshot, task_key)
        identity = review.digest(normalize_exclusion_text(word))
        example = next(doc for doc in task["documents"] if doc["item_id"] in checked["hit_ids"])
        term = {"id": identity, "word": word.strip(), "hit_ids": checked["hit_ids"], "hit_count": len(checked["hit_ids"]),
                "coverage": round(100 * len(checked["hit_ids"]) / max(1, len(task["documents"])), 2),
                "group_count": sum(bool(set(group["members"]) & set(checked["hit_ids"])) for group in task["groups"]),
                "example": example["title"] + "\n" + example["description"], "example_id": example["item_id"], "example_link": example.get("link", "")}
        library = copy.deepcopy(state(owner).get("libraries", {}).get(task_key, {"name": task["task_name"], "revision": 0, "words": {}}))
        library["name"] = task["task_name"]
        old = library["words"].get(identity, {})
        if action == "restore":
            if old.get("first_confirmed_at"):
                library["words"][identity] = {**old, "status": "paused"}
            else:
                library["words"].pop(identity, None)
        else:
            library["words"][identity] = {**old, "id": identity, "word": word.strip(),
                "status": "enabled" if action == "confirm" else "ignored", "updated_by": actor,
                "example": term["example"], "example_link": term["example_link"]}
            if action == "confirm":
                library["words"][identity].update(first_confirmed_at=old.get("first_confirmed_at") or cleaning.now(),
                    last_seen_at=cleaning.now(), hit_ids=sorted(set(old.get("hit_ids", [])) | set(checked["hit_ids"])))
        library["revision"] += 1
        exported = reports.export_library(owner, task_key, library, publish_current=False)
        def commit(value):
            flow = value.setdefault("cleaning_workflow", {})
            flow.setdefault("libraries", {})[task_key] = library
            reports.publish_library(flow, exported)
            row = value["jobs"][run_id]
            row.setdefault("term_actions", {}).setdefault(task_key, {})[identity] = {
                "action": action, "word": word.strip(), "excluded_ids": sorted(excluded), "term": term}
            row.update(revision=row["revision"] + 1, updated_at=cleaning.now())
            row.setdefault("library_tables", {})[task_key] = exported["table_id"]
        jobs.mutate(owner, commit)
    return get_run(owner, run_id)


async def continue_run(owner, run_id, expected_revision, request_id):
    token = str(uuid.UUID(request_id))
    def claim():
        with action_lock(owner):
            record = get_record(owner, run_id)
            from src import product_cleaning_keywords as keywords
            keywords.ensure_idle(owner, record)
            if record.get("continue_request") == token:
                return False
            if record["status"] != "awaiting_keywords" or record["revision"] != expected_revision:
                raise cleaning.CleaningConflict("本轮已继续或审核已变化，请刷新")
            guard(owner, run_id)
            jobs.patch(owner, run_id, status="queued", stage="等待后续筛选", continue_request=token,
                       runtime_id=jobs.RUNTIME_ID, revision=expected_revision + 1)
            return True
    if await asyncio.to_thread(claim):
        launch(owner, run_id, "process")
    return await asyncio.to_thread(get_run, owner, run_id)


def cancel(owner, run_id):
    with action_lock(owner):
        record = get_record(owner, run_id)
        from src import product_cleaning_keyword_refresh as refresh
        if refresh.busy(owner, record):
            jobs.cancel(owner, record["keyword_refresh_id"])
            jobs.patch(owner, run_id, status="cancelled", cancel_requested=True, stage="已取消本轮及词榜更新，原快照保留")
            return get_run(owner, run_id)
        from src import product_cleaning_keywords as keywords
        keywords.ensure_idle(owner, record)
        if record["status"] == "awaiting_keywords":
            jobs.patch(owner, run_id, status="cancelled", cancel_requested=True,
                       stage="已取消后续筛选，已完成的关键词清理保留" if record.get("keyword_operations") else "已取消，未删除商品")
        elif record["status"] in ACTIVE:
            jobs.cancel(owner, run_id)
    return get_run(owner, run_id)


def libraries(owner, task_key="", status="all", page=1, limit=100):
    choices = legacy.task_choices(owner)
    value = state(owner)
    library = value.get("libraries", {}).get(task_key, {})
    rows = [row for row in library.get("words", {}).values() if status == "all" or row["status"] == status]
    rows.sort(key=lambda row: (-len(row.get("hit_ids", [])), row["word"]))
    from src import data_tables
    table_id = data_tables.table_id(owner, "product_cleaning", "library:" + task_key)
    return {"items": [{**row, "hit_count": len(row.get("hit_ids", []))} for row in rows[(page - 1) * limit:page * limit]],
            "total_items": len(rows), "revision": library.get("revision", 0), "task_key": task_key,
            "table_id": table_id if task_key in value.get("library_reports", {}) else None, "tasks": choices}


def update_library(owner, task_key, word, action, expected_revision):
    from src import product_cleaning_reports as reports
    statuses = {"pause": "paused", "enable": "enabled", "remove": "removed", "restore": "paused"}
    if action not in statuses:
        raise ValueError("词表操作无效")
    with action_lock(owner):
        library = copy.deepcopy(state(owner).get("libraries", {}).get(task_key))
        if library is None:
            raise FileNotFoundError("任务词表不存在")
        if library["revision"] != expected_revision:
            raise cleaning.CleaningConflict("词表已变化，请刷新")
        identity = review.digest(normalize_exclusion_text(word))
        entry = library["words"].get(identity)
        if entry is None:
            raise FileNotFoundError("词条不存在")
        if not entry.get("first_confirmed_at"):
            if action != "restore":
                raise ValueError("未确认词只能恢复为待审核候选")
            library["words"].pop(identity)
        else:
            entry["status"] = statuses[action]
        library["revision"] += 1
        exported = reports.export_library(owner, task_key, library, publish_current=False)
        def commit(value):
            value.setdefault("libraries", {})[task_key] = library
            reports.publish_library(value, exported)
        mutate(owner, commit)
    return libraries(owner, task_key)


def read_snapshot(owner, record, progress):
    names = {task["name"] for task in record["tasks"]}
    raw = []
    for index, ref in enumerate(cleaning.iter_rows(owner)):
        if ref["record"].get("任务名称") in names:
            raw.append(copy.deepcopy(ref))
        if index % 100 == 0:
            progress("读取当前用户完整商品快照", index, 0)
    tasks = []
    for task in record["tasks"]:
        refs = [ref for ref in raw if ref["record"].get("任务名称") == task["name"]]
        analyzed = rules.analyze_task(owner, refs, task, record["settings_snapshot"]["threshold"], progress)
        analyzed.pop("records_by_item", None)
        analyzed["raw"] = refs
        for term in analyzed["terms"]:
            term["id"] = review.digest(normalize_exclusion_text(term["word"]))
        tasks.append(analyzed)
    return {"created_at": record["created_at"], "tasks": tasks}


async def analyze(owner, run_id, progress, checkpoint):
    snapshot = await thread_work(read_snapshot, owner, get_record(owner, run_id), progress)
    snapshot["keyword_version"] = dict(vocabulary.VERSION)
    record = get_record(owner, run_id)
    terms = ranked_terms(record, snapshot)
    pending = [row for row in terms if row["status"] == "pending"]
    checkpoint()
    await thread_work(write_payload, owner, run_id, "snapshot.json", snapshot)
    total = sum(len(task["documents"]) for task in snapshot["tasks"])
    stats = {"products": total, "groups": sum(len(task["groups"]) for task in snapshot["tasks"]),
             "duplicate_products": sum(sum(len(group["members"]) for group in task["groups"]) for task in snapshot["tasks"]),
             "keywords": len(terms), "pending_keywords": len(pending)}
    await asyncio.to_thread(jobs.patch, owner, run_id, summary=stats, processed=total, total=total, keyword_version=dict(vocabulary.VERSION),
                            status="awaiting_keywords" if pending else "running", stage="等待关键词审核" if pending else "继续筛选")
    return bool(pending)


def effective_words(record, task_key):
    words = {identity: {"word": row["word"], "excluded_ids": []} for identity, row in
             record["libraries_snapshot"].get(task_key, {}).get("words", {}).items() if row["status"] == "enabled"}
    for identity, action in record.get("term_actions", {}).get(task_key, {}).items():
        if action["action"] == "confirm":
            words[identity] = action
        else:
            words.pop(identity, None)
    return words


async def classify_entries(owner, entries, instructions, checkpoint, progress):
    decisions, waiting = {}, []
    for entry in entries:
        if not review.normalize(entry["title"]) and not review.normalize(entry["description"]):
            decisions[entry["id"]] = {**ai.failure(entry, "没有有效文案，保留待处理"), "conclusion": "uncertain"}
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
                result = ai.parse_response(json.dumps({"results": [{**cache[key], "id": entry["id"]}]}, ensure_ascii=False), [entry])[0]
                if result["conclusion"] != "error":
                    decisions[entry["id"]] = {**result, "cached": True}
                    continue
            pending.append({**entry, "cache_key": key})
        for batch in ai.batches(pending, instructions):
            checkpoint()
            progress("Agent 判断商品相关性", len(decisions), len(entries))
            if any(row.get("too_long") for row in batch):
                result = [ai.failure(row, "商品原文过长，未截断判断，保留待处理") for row in batch]
            else:
                try:
                    result = await ai.classify(context, batch, instructions, checkpoint)
                except ai.CallFailure as exc:
                    result = [ai.failure(row, str(exc)) for row in batch]
            for entry, conclusion in zip(batch, result):
                decisions[entry["id"]] = conclusion
                if conclusion["conclusion"] != "error":
                    def save(value, key=entry["cache_key"], answer=conclusion):
                        value.setdefault("cache", {})[key] = answer
                    await asyncio.to_thread(mutate, owner, save)
    return decisions


async def plan_outcomes(owner, run_id, snapshot, checkpoint, progress):
    record = get_record(owner, run_id)
    configs = {task["key"]: task for task in record["tasks"]}
    outcomes, entries = [], []
    for task in snapshot["tasks"]:
        financials = rules.task_financials(task, configs[task["task_key"]]["rule"])
        grouped = {item: group["number"] for group in task["groups"] for item in group["members"]}
        no_terms = {item for group in task["groups"] if group.get("keyword_count", 0) == 0 for item in group["members"]}
        words = effective_words(record, task["task_key"])
        exemptions = {item for word in words.values() for item in word.get("excluded_ids", [])}
        for document in task["documents"]:
            item = document["item_id"]
            row = {key: document.get(key, "") for key in ("item_id", "title", "description", "link")}
            row.update(task_key=task["task_key"], task=task["task_name"], action="pending", reason="", message="",
                       decision_ids=[], processed_at=cleaning.now(), group=grouped.get(item), evidence=[],
                       financial=financials[item], profit_cents=financials[item].get("profit_cents"), sales=financials[item].get("sales", {}))
            if item in grouped:
                row.update(action="delete", reason="duplicate", message=("未提取关键词；" if item in no_terms else "") + "达到文案重复门槛且财务明确不达标，归档后清理")
            else:
                matched = [word["word"] for word in words.values() if item not in exemptions
                           and rules.word_hits([document], word["word"])]
                if matched:
                    row.update(action="delete", reason="keyword", message="命中已确认词：" + "、".join(matched))
            if row["action"] == "delete" and financials[item]["status"] != "failed":
                row["protected_step"] = row["reason"]
                row.update(action="pending", reason="financial_protected" if financials[item]["status"] == "passed" else "missing",
                           message="重复组／关键词步骤保留；" + financials[item]["message"])
            if row["action"] != "delete":
                for variant in document.get("variants") or [document]:
                    identity = review.digest([task["task_key"], item, variant["title"], variant["description"]])
                    row["decision_ids"].append(identity)
                    entries.append({"id": identity, "item_id": item, "task_key": task["task_key"],
                                    "target": configs[task["task_key"]]["target"],
                                    "title": variant["title"], "description": variant["description"]})
            outcomes.append(row)
    decisions = await classify_entries(owner, entries, record["settings_snapshot"]["instructions"], checkpoint, progress)
    for row in outcomes:
        if row["action"] == "delete":
            continue
        answers = [decisions[identity] for identity in row["decision_ids"]]
        row["cached"] = sum(answer.get("cached", False) for answer in answers)
        row["evidence"] = [quote for answer in answers for quote in answer.get("evidence", [])]
        row["judgments"] = answers
        if answers and all(answer["conclusion"] == "irrelevant" for answer in answers):
            row.update(action="delete", reason="irrelevant", conclusion="irrelevant", message="；".join(answer["reason"] for answer in answers))
        elif not answers or any(answer["conclusion"] in {"error", "uncertain"} for answer in answers):
            reason = "error" if any(answer["conclusion"] == "error" for answer in answers) else "uncertain"
            row.update(reason=reason, conclusion=reason, message="；".join(answer["reason"] for answer in answers) or "缺少有效判断")
        else:
            chosen = row["financial"]
            row.update(conclusion="related", profit_cents=chosen.get("profit_cents"), sales=chosen.get("sales", {}),
                       action="retain" if chosen["status"] == "passed" else "pending" if chosen["status"] == "unknown" else "delete",
                       reason=chosen.get("reason") or "passed", message=chosen.get("message") or "相关且差价、销量达标")
    return outcomes


def archive_and_export(owner, run_id, snapshot, outcomes):
    from src import product_cleaning_reports as reports
    record = get_record(owner, run_id)
    with action_lock(owner):
        guard(owner, run_id)
        library_exports = {}
        for task in snapshot["tasks"]:
            key = task["task_key"]
            library = copy.deepcopy(state(owner).get("libraries", {}).get(key, {"name": task["task_name"], "revision": 0, "words": {}}))
            library["name"] = task["task_name"]
            changed = False
            for entry in library["words"].values():
                if entry.get("first_confirmed_at") and entry["status"] == "enabled":
                    hits = rules.word_hits(task["documents"], entry["word"])
                    if hits:
                        entry.update(hit_ids=sorted(set(entry.get("hit_ids", [])) | set(hits)), last_seen_at=cleaning.now())
                        changed = True
            if changed:
                library["revision"] += 1
            library_exports[key] = reports.export_library(owner, key, library, publish_current=False)
            def commit(value, key=key, library=library):
                value.setdefault("libraries", {})[key] = library
                reports.publish_library(value, library_exports[key])
            mutate(owner, commit)
        evidence_tasks = (read_payload(owner, run_id, "snapshot.json")["tasks"] if record.get("working_snapshot") else snapshot["tasks"])
        policy = {"version": rules.FINANCIAL_PROTECTION_VERSION,
                  "scope": ["keyword", "duplicate"], "rules": {task["name"]: task["rule"] for task in record["tasks"]},
                  "aggregation": "同任务同商品：任一达标保护，否则任一待补全保护，全部明确失败才清理"}
        payload = {"created_at": record["created_at"], "tasks": record["tasks"], "financial_protection": policy, "terms": all_terms(record, snapshot),
                   "groups": [{**group, "task_key": task["task_key"], "task": task["task_name"],
                               "documents": [doc for doc in task["documents"] if doc["item_id"] in group["members"]]}
                              for task in evidence_tasks for group in task["groups"]], "outcomes": outcomes}
        exported = reports.export_run(owner, run_id, payload)
        wanted = {(row["task_key"], row["item_id"]): row for row in outcomes if row["action"] == "delete"}
        targets, raw = {}, []
        for task in snapshot["tasks"]:
            for ref in task["raw"]:
                choice = wanted.get((task["task_key"], ref["item_id"]))
                if choice is None:
                    continue
                key = (ref["source"], ref["item_id"], task["task_name"])
                target = targets.setdefault(key, {"source": ref["source"], "item_id": ref["item_id"], "task": task["task_name"],
                    "task_key": task["task_key"], "reason": choice["reason"], "digests": []})
                target["digests"].append(deletion.row_digest(ref["record"]["商品信息"], ref["record"].get("公开信息浏览时间")))
                raw.append(ref)
        archived = {"run_id": run_id, "export": exported, "libraries": library_exports, "financial_protection": policy,
                    "targets": list(targets.values()), "raw_records": raw, "outcomes": outcomes,
                    "protected_records": [ref for task in snapshot["tasks"] for ref in task["raw"]
                                          if (task["task_key"], ref["item_id"]) not in wanted]}
        write_payload(owner, run_id, "deletion-archive.json", archived)
        if read_payload(owner, run_id, "deletion-archive.json") != archived:
            raise ValueError("原始归档校验失败，未开始删除")
        write_payload(owner, run_id, "outcomes.json", outcomes)
        jobs.patch(owner, run_id, export=exported, library_tables={key: value["table_id"] for key, value in library_exports.items()},
                   archive_sha256=reports.file_digest(jobs.directory(owner, run_id) / "deletion-archive.json"), delete_phase="prepared",
                   deletion={"deleted_records": 0, "already_absent_records": 0, "errors": [], "by_reason": {}}, target_results={})


def execute_deletion(owner, run_id, stop):
    from src import product_cleaning_reports as reports
    from src import data_tables
    record = get_record(owner, run_id)
    if record.get("delete_phase") != "prepared":
        raise cleaning.CleaningConflict("本轮删除已执行或结果未知，不会自动重试")
    archive_path = jobs.directory(owner, run_id) / "deletion-archive.json"
    with FileLock(str(jobs.directory(owner) / ".organize-delete.lock"), timeout=0):
        if reports.file_digest(archive_path) != record["archive_sha256"]:
            raise ValueError("原始归档已变化，停止删除")
        archive = read_payload(owner, run_id, "deletion-archive.json")
        policy = archive.get("financial_protection") or {}
        if policy.get("version") != rules.FINANCIAL_PROTECTION_VERSION:
            raise cleaning.CleaningConflict("旧删除清单缺少财务保护校验，请重新分析；未执行删除")
        financial_rules = {task["name"]: task["rule"] for task in record["tasks"]}
        if policy.get("rules") != financial_rules:
            raise cleaning.CleaningConflict("归档财务规则不一致，停止删除")
        by_source = defaultdict(list)
        for target in archive["targets"]:
            by_source[target["source"]].append(target)
        chunks = ([archive["targets"][index:index + 200] for index in range(0, len(archive["targets"]), 200)]
                  if hasattr(jobs.get_storage(), "get_session") else [by_source[key] for key in sorted(by_source)])
        outcome, target_results = record["deletion"], {}
        removed_targets = list(record.get("removed_targets", []))
        for index, chunk in enumerate(chunks):
            with action_lock(owner):
                guard(owner, run_id, stop)
                for exported in [archive["export"], *archive["libraries"].values()]:
                    path, _ = data_tables.resolve(owner, data_tables.get_record(owner, exported.get("version_table_id") or exported["table_id"]))
                    if reports.file_digest(path) != exported["sha256"]:
                        raise ValueError("表格内容缺失或变化，停止删除")
                jobs.patch(owner, run_id, stage="归档后清理原始记录", delete_phase="deleting",
                           delete_chunk={"index": index, "status": "executing"}, processed=index, total=len(chunks))
                counts, protections = {}, {}
                if hasattr(jobs.get_storage(), "get_session"):
                    removed, failed, count = deletion._postgres_delete(owner, chunk, run_id, counts=counts,
                        financial_rules=financial_rules, protections=protections)
                else:
                    removed, failed, count = deletion._local_delete(chunk, counts=counts,
                        financial_rules=financial_rules, protections=protections)
                outcome["deleted_records"] += count
                for target in chunk:
                    key = deletion._target_key(target)
                    unit = review.digest([target["task_key"], target["item_id"]])
                    item_result = target_results.setdefault(unit, {"deleted_records": 0, "absent_records": 0, "errors": []})
                    if key in protections:
                        item_result["financial_protection"] = protections[key]
                        outcome.setdefault("financial_protections", {})[unit] = {
                            "item_id": target["item_id"], "task": target["task"], "financial": protections[key]}
                    elif key in failed:
                        error = failed[key]
                        if target.get("reason") == "manual_pending" and "原始记录已变化" in error:
                            error = "预览后原始记录已变化，未删除；请重新预览当前记录后再删除"
                        item_result["errors"].append(error)
                        outcome["errors"].append({"item_id": target["item_id"], "task": target["task"], "error": error})
                    elif key in removed:
                        removed_targets.append(target)
                        actual = counts.get(key, 0)
                        absent = len(target["digests"]) - actual
                        item_result["deleted_records"] += actual
                        item_result["absent_records"] += absent
                        outcome["already_absent_records"] += absent
                        outcome["by_reason"][target["reason"]] = outcome["by_reason"].get(target["reason"], 0) + actual
                unknown = any("未确认" in error or "读写原始记录失败" in error for error in failed.values())
                jobs.patch(owner, run_id, deletion=outcome, target_results=target_results, removed_targets=removed_targets,
                           delete_chunk={"index": index, "status": "unknown" if unknown else "confirmed"})
                if unknown:
                    raise cleaning.CleaningConflict("本批删除结果未知，已停止；请核查原始记录后再进行新的清理")
        jobs.patch(owner, run_id, delete_phase="partial" if outcome["errors"] else "complete")


async def process(owner, run_id, checkpoint, progress, stop):
    snapshot = await asyncio.to_thread(working_snapshot, owner, run_id)
    outcomes = await plan_outcomes(owner, run_id, snapshot, checkpoint, progress)
    checkpoint()
    before = get_record(owner, run_id)
    planned_summary = {**before["summary"], "retained": sum(row["action"] == "retain" for row in outcomes),
                       "pending": sum(row["action"] == "pending" for row in outcomes),
                       "planned_products": sum(row["action"] == "delete" for row in outcomes),
                       "cached": sum(row.get("cached", 0) for row in outcomes),
                       "by_reason": dict(Counter(row["reason"] for row in outcomes if row["action"] == "delete"))}
    await asyncio.to_thread(jobs.patch, owner, run_id, summary=planned_summary, stage="保存并校验完整清理记录")
    await thread_work(archive_and_export, owner, run_id, snapshot, outcomes)
    checkpoint()
    await thread_work(execute_deletion, owner, run_id, stop)
    record = get_record(owner, run_id)
    summary = {**planned_summary, "pending": result_page(owner, run_id, "pending")["total_items"]}
    jobs.patch(owner, run_id, status="complete", stage="清理完成", summary=summary, processed=summary["products"], total=summary["products"])


async def thread_work(function, *args):
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        stop = _worker_stop.get()
        if stop is not None:
            stop.set()
        await task
        raise


async def worker(owner, run_id, phase, stop):
    stop_token = _worker_stop.set(stop)
    lock, last = None, 0.0
    def checkpoint():
        guard(owner, run_id, stop)
    def progress(stage, done, total):
        nonlocal last
        if stop.is_set():
            raise jobs.AnalysisCancelled()
        moment = time.monotonic()
        if moment - last > .8:
            checkpoint()
            jobs.patch(owner, run_id, stage=stage, processed=done, total=total)
            last = moment
    try:
        lock = FileLock(str(jobs.directory(owner) / ".worker.lock"), timeout=0, thread_local=False)
        await asyncio.to_thread(lock.acquire)
        checkpoint()
        stage = ("读取商品快照" if phase == "analyze" else "归档所选待处理商品" if phase == "pending_delete" else
                 "确认关键词并归档" if phase == "keyword_cleanup" else "继续筛选")
        await asyncio.to_thread(jobs.patch, owner, run_id, status="running", stage=stage)
        if phase == "pending_delete":
            from src import product_cleaning_pending as pending
            await pending.process(owner, run_id, checkpoint, stop)
            return
        if phase == "keyword_cleanup":
            from src import product_cleaning_keywords as keywords
            await keywords.process(owner, run_id, checkpoint, progress, stop)
            return
        if phase == "analyze" and await analyze(owner, run_id, progress, checkpoint):
            return
        await process(owner, run_id, checkpoint, progress, stop)
    except (jobs.AnalysisCancelled, asyncio.CancelledError):
        stop.set()
        await asyncio.to_thread(jobs.patch, owner, run_id, status="cancelled", stage="已取消", message="后续操作已停止，实际删除结果请查看清理记录")
    except Exception as exc:
        safe = str(exc) if isinstance(exc, (ValueError, PermissionError, ai.ConfigurationError, ai.CallFailure)) else "处理失败，请查看日志；不会自动重复删除"
        logger.error("商品清理失败（%s，批次 %s）：%s", type(exc).__name__, run_id, safe)
        await asyncio.to_thread(jobs.patch, owner, run_id, status="failed", stage="处理失败", message=safe)
    finally:
        if phase == "pending_delete":
            from src import product_cleaning_pending as pending
            try:
                await thread_work(pending.finish, owner, run_id)
            except Exception:
                logger.exception("待处理商品删除后的结果更新失败")
                await asyncio.to_thread(jobs.patch, owner, run_id, refresh_failed=True)
        if phase == "keyword_cleanup":
            from src import product_cleaning_keywords as keywords
            try:
                await thread_work(keywords.finish, owner, run_id)
            except Exception:
                logger.exception("关键词清理后的排行榜更新失败")
                await asyncio.to_thread(jobs.patch, owner, run_id, refresh_failed=True)
        if lock and lock.is_locked:
            await asyncio.to_thread(lock.release)
        jobs._stops.pop((owner, run_id), None)
        _worker_stop.reset(stop_token)


def result_page(owner, run_id, category="retained", task_key="", page=1, limit=100):
    record = get_record(owner, run_id)
    try:
        rows = read_payload(owner, run_id, "outcomes.json")
    except FileNotFoundError:
        if not record.get("export"):
            rows = []
        else:
            raise
    for row in rows:
        row["_result_run"] = run_id
    if not record.get("parent_id"):
        from src import product_cleaning_keywords as keywords
        for operation in keywords.operations(owner, record):
            if operation.get("export"):
                child_rows = read_payload(owner, operation["id"], "outcomes.json")
                for row in child_rows:
                    row["_result_run"] = operation["id"]
                rows.extend(child_rows)
    records = {run_id: record}
    combined = {}
    for row in rows:
        source_run = row.pop("_result_run")
        if source_run not in records:
            records[source_run] = get_record(owner, source_run)
        actual = records[source_run].get("target_results", {}).get(review.digest([row["task_key"], row["item_id"]]), {})
        actual = copy.deepcopy(actual)
        actual.get("financial_protection", {}).pop("current_records", None)
        item = {**row, "deletion": actual, "selection_id": review.digest([row["task_key"], row["item_id"]])}
        bucket = "retained" if row["action"] == "retain" else "pending"
        if row["action"] == "delete" and actual and not actual.get("errors") and not actual.get("financial_protection"):
            bucket = "deleted"
        if row["action"] == "delete" and bucket == "pending":
            protection = actual.get("financial_protection")
            item["message"] = ("删除前财务检查保留；" + protection["message"] if protection else
                               "；".join(actual.get("errors", [])) or "尚未执行删除，原始记录保留")
            if protection:
                item.update(financial=protection, profit_cents=protection.get("profit_cents"), sales=protection.get("sales", {}))
        key = (row["task_key"], row["item_id"])
        previous = combined.get(key)
        totals = {name: actual.get(name, 0) + (previous["item"]["deletion"].get(name, 0) if previous else 0)
                  for name in ("deleted_records", "absent_records")}
        if previous and previous["source"] == run_id and records[source_run].get("operation_type") != "pending_delete":
            previous["item"]["deletion"] = {**previous["item"]["deletion"], **totals}
        else:
            item["deletion"] = {**actual, **totals}
            combined[key] = {"item": item, "bucket": bucket, "source": source_run}
    selected = [entry["item"] for entry in combined.values() if (category == "all" or category == entry["bucket"])
                and (not task_key or entry["item"]["task_key"] == task_key)]
    return {"items": selected if limit is None else selected[(page - 1) * limit:page * limit], "total_items": len(selected)}


def acknowledge_deletion(owner, run_id, actor):
    """只解除后续批次的拦截，不补执行这轮状态未知的删除。"""
    with action_lock(owner):
        record = get_record(owner, run_id)
        if record["status"] in ACTIVE:
            raise cleaning.CleaningConflict("本轮仍在运行，请等待停止")
        if record.get("delete_chunk", {}).get("status") not in {"executing", "unknown"}:
            raise cleaning.CleaningConflict("没有需要人工核查的未知删除")
        jobs.patch(owner, run_id, deletion_acknowledged={"by": actor, "at": cleaning.now()})
    return get_run(owner, run_id)
