"""已完成批次的待处理商品：显式人工删除，固定范围、先归档后删除。"""

import asyncio
import copy
import uuid
from collections import defaultdict

from src import duplicate_review as review
from src import duplicate_review_jobs as jobs
from src import product_cleaning as flow
from src import product_cleaning_keywords as keywords
from src import product_cleaning_rules as rules
from src import product_organize_deletion as deletion
from src import result_cleaning as cleaning


def current_financials(task, rule):
    by_item = defaultdict(list)
    for ref in task["raw"]:
        if not ref.get("absent_at_preview"):
            by_item[ref["item_id"]].append(ref)
    return {doc["item_id"]: rules.financial_product(by_item[doc["item_id"]], rule) for doc in task["documents"]}


def current_selection(owner, snapshot, rows, configs):
    """仅刷新批次原有的所选来源；以当前预览固定新版本，不扩大商品或来源范围。"""
    originals, current = defaultdict(list), defaultdict(list)
    for task in snapshot["tasks"]:
        for ref in task["raw"]:
            originals[(task["task_name"], ref["source"], ref["item_id"])].append(ref)
    for ref in cleaning.iter_rows(owner):
        key = (ref["record"].get("任务名称") or "", ref["source"], ref["item_id"])
        if key in originals:
            if ref.get("owner_id") and ref["owner_id"] != owner:
                raise PermissionError("所选原始记录归属已变化")
            current[key].append(ref)
    changed = set()
    for key, original in originals.items():
        latest = current[key]
        if len(latest) > len(original):
            raise cleaning.CleaningConflict("所选商品在原来源内新增了记录，请重新分析后选择，未扩大删除范围：" + key[2])
        old_versions = sorted(deletion.row_digest(ref["record"]["商品信息"], ref["record"].get("公开信息浏览时间")) for ref in original)
        new_versions = sorted(deletion.row_digest(ref["record"]["商品信息"], ref["record"].get("公开信息浏览时间")) for ref in latest)
        if old_versions != new_versions:
            changed.add((key[0], key[2]))
    previous = {(row["task_key"], row["item_id"]): copy.deepcopy(row) for row in rows}
    updated = []
    for task in snapshot["tasks"]:
        raw = []
        for key, original in originals.items():
            if key[0] == task["task_name"]:
                # 已不存在的原来源仍保留旧身份以取得“不存在”回执，绝不匹配新增来源。
                raw.extend(copy.deepcopy(current[key]) if current[key] else [{**ref, "absent_at_preview": True} for ref in original])
        task["raw"] = raw
        task.pop("financial_records_by_item", None)
        task["documents"] = review.catalog(owner, [task["task_name"]], rows=raw)
        financials = current_financials(task, configs[task["task_key"]])
        by_item = defaultdict(list)
        for ref in raw:
            by_item[ref["item_id"]].append(ref)
        for document in task["documents"]:
            row = previous[(task["task_key"], document["item_id"])]
            prior = {key: row.get(key) for key in ("title", "description", "link", "reason", "message", "financial")}
            refs = by_item[document["item_id"]]
            row.update({key: document.get(key, "") for key in ("title", "description", "link")})
            row.update(previous_snapshot=prior, changed_since_analysis=(task["task_name"], row["item_id"]) in changed,
                       financial=financials[row["item_id"]], profit_cents=financials[row["item_id"]].get("profit_cents"),
                       sales=financials[row["item_id"]].get("sales", {}),
                       absent_at_preview=all(ref.get("absent_at_preview") for ref in refs),
                       current_versions=[{"source": ref["source"], "title": str(ref["record"]["商品信息"].get("商品标题") or ""),
                           "description": str(ref["record"]["商品信息"].get("商品描述") or ""),
                           "link": str(ref["record"]["商品信息"].get("商品链接") or ""),
                           "absent": bool(ref.get("absent_at_preview"))} for ref in refs])
            updated.append(row)
    return updated


def selection(owner, parent_id, task_key, selected_ids, all_matching, excluded_ids, expected_revision):
    parent = flow.get_record(owner, parent_id)
    if parent.get("parent_id") or parent["status"] != "complete" or not parent.get("export"):
        raise cleaning.CleaningConflict("请等待本轮清理完成，再手动删除待处理商品")
    if parent["revision"] != expected_revision:
        raise cleaning.CleaningConflict("本轮结果已变化，请刷新后重新选择")
    keywords.ensure_idle(owner, parent)
    flow.guard(owner, parent_id)
    for row in jobs.state(owner).get("jobs", {}).values():
        row = keywords.current_operation(owner, row)
        if row["status"] in flow.ACTIVE:
            raise cleaning.CleaningConflict("当前用户还有活动任务，请等待完成后删除")
        if row.get("delete_chunk", {}).get("status") in {"executing", "unknown"} and not row.get("deletion_acknowledged"):
            raise cleaning.CleaningConflict("历史删除结果未知，请先核查清理记录")
    rows = flow.result_page(owner, parent_id, "pending", task_key, limit=None)["items"]
    available = {row["selection_id"] for row in rows}
    selected, excluded = set(selected_ids), set(excluded_ids)
    if (all_matching and selected) or (not all_matching and excluded):
        raise ValueError("指定选择和跨分页全选不能混用")
    if (selected | excluded) - available:
        raise cleaning.CleaningConflict("所选商品已不在当前待处理范围，请刷新")
    chosen = available - excluded if all_matching else selected
    if not chosen:
        raise ValueError("请至少选择一件待处理商品")
    rows = [row for row in rows if row["selection_id"] in chosen]
    wanted = {(row["task_key"], row["item_id"]) for row in rows}
    removed = {(target["source"], target["task_key"], target["item_id"])
               for operation in [parent, *keywords.operations(owner, parent)] for target in operation.get("removed_targets", [])}
    snapshot = copy.deepcopy(flow.working_snapshot(owner, parent_id))
    tasks = []
    for task in snapshot["tasks"]:
        task["raw"] = [ref for ref in task["raw"] if (task["task_key"], ref["item_id"]) in wanted
                       and (ref["source"], task["task_key"], ref["item_id"]) not in removed]
        ids = {ref["item_id"] for ref in task["raw"]}
        if ids:
            task["documents"] = [doc for doc in task["documents"] if doc["item_id"] in ids]
            task["groups"], task["terms"] = [], []
            tasks.append(task)
    snapshot["tasks"] = tasks
    present = {(task["task_key"], doc["item_id"]) for task in tasks for doc in task["documents"]}
    if present != wanted:
        raise cleaning.CleaningConflict("部分商品已没有可删除的快照来源，请刷新或重新分析")
    rows = current_selection(owner, snapshot, rows, {task["key"]: task["rule"] for task in parent["tasks"]})
    token = review.digest({"parent": parent_id, "revision": expected_revision, "chosen": sorted(chosen), "snapshot": snapshot})
    return parent, snapshot, rows, token


def preview(owner, parent_id, task_key, selected_ids, all_matching, excluded_ids, expected_revision, page=1, limit=30):
    with flow.action_lock(owner):
        _, snapshot, rows, token = selection(owner, parent_id, task_key, selected_ids, all_matching, excluded_ids, expected_revision)
        return {"preview_version": 2, "preview_token": token, "products": len(rows),
                "records": sum(len(task["raw"]) for task in snapshot["tasks"]),
                "present_records": sum(not ref.get("absent_at_preview", False) for task in snapshot["tasks"] for ref in task["raw"]),
                "absent_records": sum(bool(ref.get("absent_at_preview")) for task in snapshot["tasks"] for ref in task["raw"]),
                "changed_products": sum(row["changed_since_analysis"] for row in rows),
                "items": [{key: row.get(key) for key in ("task", "item_id", "title", "description", "link", "current_versions", "financial",
                    "changed_since_analysis", "absent_at_preview")} for row in rows[(page - 1) * limit:page * limit]],
                "total_items": len(rows), "tasks": sorted({row["task"] for row in rows})}


async def start(owner, parent_id, task_key, selected_ids, all_matching, excluded_ids, expected_revision, preview_token, request_id, actor):
    operation_id = str(uuid.UUID(request_id))
    intent = review.digest([parent_id, task_key, sorted(set(selected_ids)), all_matching, sorted(set(excluded_ids)), expected_revision, preview_token])
    def claim():
        with flow.action_lock(owner):
            existing = jobs.state(owner).get("jobs", {}).get(operation_id)
            if existing:
                if existing.get("pending_delete_intent") != intent:
                    raise cleaning.CleaningConflict("请求编号已用于其他操作")
                return keywords.public(existing), False
            parent, snapshot, rows, token = selection(owner, parent_id, task_key, selected_ids, all_matching, excluded_ids, expected_revision)
            if not preview_token or preview_token != token:
                raise cleaning.CleaningConflict("所选记录在预览后又有变化，请重新核对当前记录，未开始删除")
            record = {"id": operation_id, "kind": flow.KIND, "parent_id": parent_id, "operation_type": "pending_delete",
                      "pending_delete_intent": intent, "status": "queued", "stage": "等待归档所选待处理商品", "revision": 0,
                      "processed": 0, "total": len(rows), "created_at": cleaning.now(), "updated_at": cleaning.now(),
                      "created_by": actor, "runtime_id": jobs.RUNTIME_ID, "config_revision": parent["config_revision"],
                      "settings_snapshot": parent["settings_snapshot"], "libraries_snapshot": parent["libraries_snapshot"],
                      "tasks": [task for task in parent["tasks"] if task["key"] in {row["task_key"] for row in rows}],
                      "term_actions": {}, "summary": {"products": len(rows)}, "parent_revision": expected_revision,
                      "manual_preview_version": 2, "confirmed_preview_token": preview_token}
            configs = {task["key"]: task["rule"] for task in parent["tasks"]}
            financials = {task["task_key"]: current_financials(task, configs[task["task_key"]]) for task in snapshot["tasks"]}
            outcomes = [{**row, "action": "delete", "reason": "manual_pending", "message": "用户明确选择删除待处理商品；归档后清理原始记录",
                         "evidence": {"previous_reason": row.get("reason"), "previous_message": row.get("message"),
                                      "previous_snapshot": row.get("previous_snapshot"), "actor": actor, "preview_version": 2},
                         "financial": financials[row["task_key"]][row["item_id"]],
                         "profit_cents": financials[row["task_key"]][row["item_id"]].get("profit_cents"),
                         "sales": financials[row["task_key"]][row["item_id"]].get("sales", {}), "processed_at": record["created_at"]}
                        for row in rows]
            flow.write_payload(owner, operation_id, "snapshot.json", snapshot)
            flow.write_payload(owner, operation_id, "manual-outcomes.json", outcomes)
            def save(value):
                value.setdefault("jobs", {})[operation_id] = record
                value["jobs"][parent_id].setdefault("result_operations", []).append(operation_id)
                value["jobs"][parent_id]["revision"] += 1
            jobs.mutate(owner, save)
            return keywords.public(record), True
    result, created = await asyncio.to_thread(claim)
    if created:
        flow.launch(owner, operation_id, "pending_delete")
    return result


async def process(owner, operation_id, checkpoint, stop):
    checkpoint()
    snapshot = await asyncio.to_thread(flow.read_payload, owner, operation_id, "snapshot.json")
    outcomes = await asyncio.to_thread(flow.read_payload, owner, operation_id, "manual-outcomes.json")
    await flow.thread_work(flow.archive_and_export, owner, operation_id, snapshot, outcomes)
    checkpoint()
    await flow.thread_work(flow.execute_deletion, owner, operation_id, stop)
    receipt = flow.get_record(owner, operation_id).get("deletion", {})
    stage = "待处理商品删除结束（部分记录未删除）" if receipt.get("errors") else "待处理商品删除完成"
    jobs.patch(owner, operation_id, status="complete", stage=stage, processed=len(outcomes), total=len(outcomes))


def finish(owner, operation_id):
    with flow.action_lock(owner):
        operation = flow.get_record(owner, operation_id)
        if operation["status"] in flow.ACTIVE or operation.get("working_published"):
            return
        def publish(value):
            value["jobs"][operation["parent_id"]]["revision"] += 1
            value["jobs"][operation_id].update(working_published=True, refresh_failed=False)
        jobs.mutate(owner, publish)


def get_operation(owner, parent_id, operation_id):
    parent = flow.get_record(owner, parent_id)
    operation = flow.get_record(owner, operation_id)
    if operation_id not in parent.get("result_operations", []) or operation.get("parent_id") != parent_id:
        raise FileNotFoundError("待处理商品删除操作不存在或无权访问")
    if operation["status"] not in flow.ACTIVE:
        finish(owner, operation_id)
    return keywords.public(flow.get_record(owner, operation_id))


def cancel(owner, parent_id, operation_id):
    get_operation(owner, parent_id, operation_id)
    with flow.action_lock(owner):
        if flow.get_record(owner, operation_id)["status"] in flow.ACTIVE:
            jobs.cancel(owner, operation_id)
    return keywords.public(flow.get_record(owner, operation_id))
