"""关键词确认后的独立归档清理；父批次始终保留人工审核关口。"""

import asyncio
import copy
import uuid
from collections import Counter, defaultdict

from src import duplicate_review as review
from src import duplicate_review_jobs as jobs
from src import product_cleaning as flow
from src import product_cleaning_rules as rules
from src import product_organize_deletion as deletion
from src import result_cleaning as cleaning


def operations(owner, parent):
    records = jobs.state(owner).get("jobs", {})
    return [records[identity] for identity in [*parent.get("keyword_operations", []), *parent.get("result_operations", [])]
            if identity in records and records[identity].get("parent_id") == parent["id"]]


def current_operation(owner, record):
    if record["status"] in {"queued", "running", "cancelling"} and record.get("runtime_id") != jobs.RUNTIME_ID:
        return jobs.get_job(owner, record["id"])
    return record


def ensure_idle(owner, parent, allowed=None):
    from src import product_cleaning_keyword_refresh as refresh
    refresh.ensure_idle(owner, parent)
    for record in operations(owner, parent):
        if record["id"] == allowed:
            continue
        record = current_operation(owner, record)
        if record["status"] in flow.ACTIVE:
            raise cleaning.CleaningConflict("正在清理商品，请等待完成或取消该操作")
        if record.get("delete_chunk", {}).get("status") in {"executing", "unknown"} and not record.get("deletion_acknowledged"):
            raise cleaning.CleaningConflict("商品删除结果未知，请先核查并确认清理记录")
        if record.get("refresh_failed"):
            raise cleaning.CleaningConflict("清理后的排行榜尚未更新，请重试刷新清理操作状态")
        if not record.get("working_published"):
            raise cleaning.CleaningConflict("正在更新清理后的排行榜，请刷新清理操作状态")


def parent_status(owner, parent):
    records = [current_operation(owner, row) for row in operations(owner, parent)]
    total = copy.deepcopy(parent.get("deletion") or {"deleted_records": 0, "already_absent_records": 0, "errors": [], "by_reason": {}})
    for row in records:
        result = row.get("deletion", {})
        for key in ("deleted_records", "already_absent_records"):
            total[key] = total.get(key, 0) + result.get(key, 0)
        total.setdefault("errors", []).extend(result.get("errors", []))
        total.setdefault("financial_protections", {}).update(result.get("financial_protections", {}))
        for reason, count in result.get("by_reason", {}).items():
            total.setdefault("by_reason", {})[reason] = total.get("by_reason", {}).get(reason, 0) + count
    keyword_rows = [row for row in records if row.get("operation_type") != "pending_delete"]
    manual_rows = [row for row in records if row.get("operation_type") == "pending_delete"]
    latest = public(keyword_rows[-1]) if keyword_rows else None
    return {"keyword_cleanup": latest, "keyword_cleanup_history": [public(row) for row in reversed(keyword_rows)], "deletion": total,
            "result_cleanup": public(manual_rows[-1]) if manual_rows else None,
            "result_cleanup_history": [public(row) for row in reversed(manual_rows)],
            "keyword_cleanup_busy": any(row["status"] in flow.ACTIVE or not row.get("working_published") for row in records),
            "keyword_cleanup_blocked": any(row.get("refresh_failed") or (row.get("delete_chunk", {}).get("status") in {"executing", "unknown"}
                and not row.get("deletion_acknowledged")) for row in records)}


def public(record):
    result = {key: copy.deepcopy(record[key]) for key in ("id", "parent_id", "operation_type", "word", "task_key", "status", "stage", "message",
              "processed", "total", "deletion", "summary", "export", "created_at", "updated_at", "library_saved", "refresh_failed", "working_published") if key in record}
    result["needs_acknowledgement"] = record.get("delete_chunk", {}).get("status") in {"executing", "unknown"} and not record.get("deletion_acknowledged")
    if "deletion" in result:
        result["deletion"] = flow.public_deletion(result["deletion"])
    from src import product_cleaning_exclusions as exclusions
    result["sync_exclude_keywords"] = record.get("sync_exclude_keywords", False)
    result["exclude_keyword_sync"] = exclusions.public_receipt(record)
    return result


def get_operation(owner, parent_id, operation_id):
    parent = flow.get_record(owner, parent_id)
    record = jobs.get_job(owner, operation_id)
    if record.get("parent_id") != parent["id"] or operation_id not in parent.get("keyword_operations", []):
        raise FileNotFoundError("关键词清理操作不存在或无权访问")
    if record["status"] not in flow.ACTIVE:
        finish(owner, operation_id)
        record = jobs.get_job(owner, operation_id)
    return public(record)


async def start(owner, parent_id, task_key, word, expected_revision, request_id, actor, sync_exclude_keywords=False):
    if sync_exclude_keywords:
        from src import product_cleaning_exclusions as exclusions
        if not exclusions.allowed(owner):
            raise PermissionError("同步排除关键词需要任务管理权限")
    operation_id = str(uuid.UUID(request_id))
    word = word.strip()
    if not word or len(word) > 120:
        raise ValueError("请输入 1～120 字且原文中存在的关键词")
    def claim():
        with flow.action_lock(owner):
            parent = flow.get_record(owner, parent_id)
            existing = jobs.state(owner).get("jobs", {}).get(operation_id)
            if existing:
                if (existing.get("parent_id"), existing.get("task_key"), existing.get("word"), existing.get("sync_exclude_keywords", False)) != (parent_id, task_key, word, sync_exclude_keywords):
                    raise cleaning.CleaningConflict("请求编号已用于其他操作")
                return public(existing), False
            ensure_idle(owner, parent)
            if parent["status"] != "awaiting_keywords" or parent["revision"] != expected_revision:
                raise cleaning.CleaningConflict("审核状态已变化，请刷新后确认")
            flow.guard(owner, parent_id)
            preview = flow.preview(owner, parent_id, task_key, word)
            if not preview["hit_ids"]:
                raise ValueError("该词未命中本轮剩余商品")
            snapshot = flow.working_snapshot(owner, parent_id)
            flow.verify_evidence(owner, snapshot, task_key, set(preview["hit_ids"]), source_scope=True)
            task = copy.deepcopy(flow.task_snapshot(snapshot, task_key))
            hits = set(preview["hit_ids"])
            task["documents"] = [doc for doc in task["documents"] if doc["item_id"] in hits]
            task["raw"] = [ref for ref in task["raw"] if ref["item_id"] in hits]
            task["groups"], task["terms"] = [], []
            record = {"id": operation_id, "kind": flow.KIND, "parent_id": parent_id, "task_key": task_key, "word": word,
                "status": "queued", "stage": "等待确认及归档", "revision": 0, "processed": 0, "total": len(hits),
                "created_at": cleaning.now(), "updated_at": cleaning.now(), "created_by": actor, "runtime_id": jobs.RUNTIME_ID,
                "config_revision": parent["config_revision"], "settings_snapshot": parent["settings_snapshot"],
                "tasks": [item for item in parent["tasks"] if item["key"] == task_key], "libraries_snapshot": parent["libraries_snapshot"],
                "term_actions": {}, "summary": {}, "parent_revision": expected_revision,
                "sync_exclude_keywords": sync_exclude_keywords,
                "exclude_keyword_sync": {"status": "pending" if sync_exclude_keywords else "not_requested",
                    "message": "等待假货词确认后同步" if sync_exclude_keywords else "本次未选择同步排除词"}}
            flow.write_payload(owner, operation_id, "snapshot.json", {"created_at": record["created_at"], "tasks": [task]})
            def save(value):
                value.setdefault("jobs", {})[operation_id] = record
                value["jobs"][parent_id].setdefault("keyword_operations", []).append(operation_id)
                value["jobs"][parent_id]["revision"] += 1
            jobs.mutate(owner, save)
            return public(record), True
    result, created = await asyncio.to_thread(claim)
    if created:
        flow.launch(owner, operation_id, "keyword_cleanup")
    return result


async def process(owner, operation_id, checkpoint, progress, stop):
    record = flow.get_record(owner, operation_id)
    parent_id, task_key, word = record["parent_id"], record["task_key"], record["word"]
    checkpoint()
    def confirm():
        parent = flow.get_record(owner, parent_id)
        preview = flow.preview(owner, parent_id, task_key, word)
        flow.update_term(owner, parent_id, task_key, word, "confirm", [], parent["revision"],
                         preview["preview_token"], record["created_by"], cleanup_id=operation_id)
        jobs.patch(owner, operation_id, library_saved=True, stage="词表已保存，正在归档")
    await flow.thread_work(confirm)
    checkpoint()
    if record.get("sync_exclude_keywords"):
        from src import product_cleaning_exclusions as exclusions
        await flow.thread_work(exclusions.process_sync, owner, parent_id, operation_id)
    checkpoint()
    snapshot = await asyncio.to_thread(flow.read_payload, owner, operation_id, "snapshot.json")
    task = snapshot["tasks"][0]
    financials = rules.task_financials(task, record["tasks"][0]["rule"])
    outcomes = [{**{key: doc.get(key, "") for key in ("item_id", "title", "description", "link")},
        "task_key": task_key, "task": task["task_name"], "word": word,
        "action": "delete" if financials[doc["item_id"]]["status"] == "failed" else "pending",
        "reason": "keyword" if financials[doc["item_id"]]["status"] == "failed" else
                  "financial_protected" if financials[doc["item_id"]]["status"] == "passed" else "missing",
        "financial": financials[doc["item_id"]], "profit_cents": financials[doc["item_id"]].get("profit_cents"),
        "sales": financials[doc["item_id"]].get("sales", {}),
        "message": ("命中确认词；" + financials[doc["item_id"]]["message"] +
                    ("；归档后清理" if financials[doc["item_id"]]["status"] == "failed" else "；本步骤保留，仍待后续筛选")),
        "processed_at": cleaning.now()} for doc in task["documents"]]
    jobs.patch(owner, operation_id, summary={"financial_counts": rules.financial_counts(financials, financials)})
    await flow.thread_work(flow.archive_and_export, owner, operation_id, snapshot, outcomes)
    checkpoint()
    await flow.thread_work(flow.execute_deletion, owner, operation_id, stop)
    jobs.patch(owner, operation_id, status="complete", stage="关键词清理完成", processed=len(outcomes), total=len(outcomes))


def finish(owner, operation_id):
    """仅排除有明确成功回执的快照记录；生成新工作版本，不覆盖原始证据。"""
    with flow.action_lock(owner):
        operation = flow.get_record(owner, operation_id)
        if operation["status"] in flow.ACTIVE or operation.get("working_published"):
            return
        if operation.get("library_saved") and operation["status"] != "complete" and not operation.get("message", "").startswith("词表已保存，清理未完成"):
            jobs.patch(owner, operation_id, message="词表已保存，清理未完成。" + operation.get("message", ""))
        parent = flow.get_record(owner, operation["parent_id"])
        if not operation.get("removed_targets") and not operation.get("deletion", {}).get("financial_protections"):
            jobs.patch(owner, operation_id, working_published=True, refresh_failed=False)
            return
        snapshot = flow.read_payload(owner, parent["id"], "snapshot.json")
        removed = defaultdict(Counter)
        financial_records = defaultdict(dict)
        for row in operations(owner, parent):
            for target in row.get("removed_targets", []):
                removed[(target["source"], target["task"], target["item_id"])].update(target["digests"])
            for receipt in row.get("deletion", {}).get("financial_protections", {}).values():
                if receipt["financial"].get("current_records"):
                    financial_records[receipt["task"]][receipt["item_id"]] = receipt["financial"]["current_records"]
        for task in snapshot["tasks"]:
            remaining = []
            for ref in task["raw"]:
                key = (ref["source"], task["task_name"], ref["item_id"])
                fingerprint = deletion.row_digest(ref["record"]["商品信息"], ref["record"].get("公开信息浏览时间"))
                if removed[key][fingerprint]:
                    removed[key][fingerprint] -= 1
                else:
                    remaining.append(ref)
            config = next(item for item in parent["tasks"] if item["key"] == task["task_key"])
            refreshed = rules.analyze_task(owner, remaining, config, parent["settings_snapshot"]["threshold"], lambda *_: None)
            # 分组证据不重建；原重复组的剩余成员仍有原来的清理依据。
            refreshed.pop("records_by_item", None)
            refreshed.update(raw=remaining, groups=task["groups"], automatic_term_ids=[term["id"] for term in task["terms"]],
                             financial_records_by_item=financial_records[task["task_name"]])
            membership = {item: group["id"] for group in task["groups"] for item in group["members"]}
            for term in refreshed["terms"]:
                term["group_count"] = len({membership[item] for item in term["hit_ids"] if item in membership})
            task.clear()
            task.update(refreshed)
        name = "working-" + operation_id + ".json"
        flow.write_payload(owner, parent["id"], name, snapshot)
        if flow.read_payload(owner, parent["id"], name) != snapshot:
            raise ValueError("剩余商品快照校验失败")
        def publish(value):
            value["jobs"][parent["id"]].update(working_snapshot=name, revision=parent["revision"] + 1)
            value["jobs"][operation_id].update(working_published=True, refresh_failed=False)
        jobs.mutate(owner, publish)


def cancel(owner, parent_id, operation_id):
    get_operation(owner, parent_id, operation_id)
    with flow.action_lock(owner):
        record = flow.get_record(owner, operation_id)
        if record["status"] in flow.ACTIVE:
            jobs.cancel(owner, operation_id)
    return public(flow.get_record(owner, operation_id))
