"""Agent 固定报表、原始证据归档及归档后的受限删除。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from collections import defaultdict
from datetime import datetime

from filelock import FileLock, Timeout
from openpyxl import load_workbook

from src import data_tables
from src import duplicate_review as review
from src import duplicate_review_jobs as jobs
from src import product_organize_agent as agent
from src import product_organize_deletion as deletion
from src import result_cleaning as cleaning
from src.duplicate_review_exports import workbook
from src.storage.result_cleaning_state import validate_path
from src.storage.utils import decrypt_sensitive, encrypt_sensitive

logger = logging.getLogger(__name__)
HEADERS = ["批次", "来源类型", "组号或商品 ID", "任务", "关键词", "命中商品数", "组内商品数", "覆盖率（%）",
           "标题", "描述或原文示例", "商品链接", "相关性结论", "判断依据", "处理动作（归档计划）", "处理时间"]
LABELS = {"related": "相关", "irrelevant": "无关", "uncertain": "无法判断", "error": "调用或格式错误", "manual": "已有人工处理"}


def file_digest(path):
    validate_path(path)
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def eligible_items(result, decisions):
    wanted = {item for group in result["groups"] if group["keywords"] for item in group["members"]}
    by_item = defaultdict(list)
    for row in decisions:
        by_item[row["item_id"]].append(row["conclusion"])
    wanted.update(item for item, conclusions in by_item.items() if conclusions and all(value == "irrelevant" for value in conclusions))
    return wanted


def rows(run_id, result, decisions):
    documents = {row["item_id"]: row for row in result["documents"]}
    wanted = eligible_items(result, decisions)
    for group in result["groups"]:
        for term in group["keywords"] or [None]:
            example = documents[term["example_id"] if term else group["representative_id"]]
            tasks = sorted({task for item in group["members"] for task in documents[item]["tasks"]})
            yield [run_id, "重复商品", group["number"], "；".join(tasks), term["word"] if term else "",
                   term["hit_count"] if term else 0, group["size"], term["coverage"] if term else None,
                   example["title"], term["example"] if term else example["description"], example.get("link", ""), "",
                   "规则自动提词" if term else "未发现共同关键词", "归档后删除" if term else "保留待人工处理", result["created_at"]]
    for row in decisions:
        evidence = "；".join(("标题：" if entry["field"] == "title" else "描述：") + entry["quote"] for entry in row["evidence"])
        yield [run_id, "单条商品", row["item_id"], row["task"], "", 0, 1, None, row["title"], row["description"], row["link"],
               LABELS[row["conclusion"]], row["reason"] + ("；原文依据：" + evidence if evidence else ""),
               "归档后删除" if row["item_id"] in wanted else "保留", result["created_at"]]


def read_json(owner, run_id, filename):
    path = jobs.directory(owner, run_id) / filename
    validate_path(path)
    result = json.loads(path.read_text(encoding="utf-8"))
    if result.get("owner_digest") != review.digest(owner):
        raise ValueError("Agent 文件归属无效")
    return result


def validate_workbook(path, count):
    validate_path(path)
    book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    try:
        if len(book.worksheets) != 1:
            raise ValueError("Agent 报表工作表数量无效")
        sheet = book.worksheets[0]
        if sheet.max_row != count + 1 or list(next(sheet.values)) != HEADERS:
            raise ValueError("Agent 报表表头或行数校验失败")
    finally:
        book.close()


def export(owner, run_id, result=None, decisions=None):
    record = agent.get_run(owner, run_id)
    if result is None:
        if record["status"] in agent.ACTIVE:
            raise cleaning.CleaningConflict("本轮尚未完整归档，请等待完成")
        result = read_json(owner, run_id, "analysis.json")
        decisions = read_json(owner, run_id, "decisions.json")["items"]
    count = sum(max(1, len(group["keywords"])) for group in result["groups"]) + len(decisions)
    if count > 1048575:
        raise ValueError("Agent 报表超过 Excel 单表行数限制，未截断且不会删除原始记录")
    export_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"organize-agent:{owner}:{run_id}"))
    stamp = datetime.fromisoformat(record["created_at"]).strftime("%Y%m%d_%H%M%S")
    filename = f"Agent商品整理_{stamp}_{run_id[:8]}.xlsx"
    root = jobs.directory(owner, run_id)
    target = root / filename
    validate_path(target)
    try:
        with FileLock(str(root / ".agent-export.lock"), timeout=0):
            existing = jobs.state(owner).get("exports", {}).get(export_id)
            if target.exists():
                validate_workbook(target, count)
                if existing and existing.get("sha256") != file_digest(target):
                    raise ValueError("已登记的 Agent 表格内容变化，停止使用")
            else:
                if existing:
                    raise FileNotFoundError("已登记的 Agent 报表文件缺失，保留历史索引，请核查文件")
                root.mkdir(parents=True, exist_ok=True)
                stage = root / ("." + uuid.uuid4().hex + ".xlsx")
                try:
                    workbook(stage, HEADERS, rows(run_id, result, decisions), "Agent商品整理")
                    validate_workbook(stage, count)
                    with stage.open("r+b") as stream:
                        os.fsync(stream.fileno())
                    os.replace(stage, target)
                finally:
                    stage.unlink(missing_ok=True)
            digest = file_digest(target)
            def register(value):
                value.setdefault("exports", {}).setdefault(export_id, {"job_id": run_id, "filename": filename, "kind": agent.KIND,
                    "created_at": cleaning.now(), "rows": count, "group_count": len(result["groups"]),
                    "task_count": len(record["options"]["tasks"]), "sha256": digest})
                value["jobs"][run_id]["export_id"] = export_id
            jobs.mutate(owner, register)
            # 自动删除要求目录真实登记成功，不能仅依赖旧模块的容错登记。
            descriptor = data_tables.legacy_records(owner, jobs.get_storage().get_result_cleaning_state(owner))[
                data_tables.table_id(owner, "duplicate", export_id)]
            data_tables.register(owner, descriptor)
            table = data_tables.get_record(owner, descriptor["id"])
            data_tables.resolve(owner, table)
            return {"id": export_id, "filename": filename, "sha256": digest, "table_id": descriptor["id"]}
    except Timeout:
        raise cleaning.CleaningConflict("Agent 表格正在生成，请稍后重试") from None


def archive(owner, run_id, raw, result, decisions, exported):
    wanted = eligible_items(result, decisions)
    refs = [ref for ref in raw if ref["item_id"] in wanted]
    targets = {}
    for ref in refs:
        record = ref["record"]
        task = str(record.get("任务名称") or "")
        key = (ref["source"], ref["item_id"], task)
        target = targets.setdefault(key, {"source": ref["source"], "item_id": ref["item_id"], "task": task, "digests": []})
        target["digests"].append(deletion.row_digest(record["商品信息"], record.get("公开信息浏览时间")))
    value = {"owner_digest": review.digest(owner), "run_id": run_id, "export": exported,
             "raw_records": refs, "targets": list(targets.values()), "decisions": decisions, "created_at": cleaning.now()}
    path = jobs.directory(owner, run_id) / "deletion-archive.json"
    jobs.write_json(path, {"owner_digest": review.digest(owner), "encrypted": encrypt_sensitive(owner, json.dumps(value, ensure_ascii=False))})
    verified = load_archive(owner, run_id)
    if verified != value:
        raise ValueError("原始记录归档校验失败，未开始删除")
    jobs.patch(owner, run_id, archive_sha256=file_digest(path), delete_phase="prepared",
               planned_records=sum(len(target["digests"]) for target in targets.values()),
               deletion={"deleted_records": 0, "already_absent_records": 0, "errors": [], "confirmed_chunks": 0})


def load_archive(owner, run_id):
    wrapper = read_json(owner, run_id, "deletion-archive.json")
    value = json.loads(decrypt_sensitive(owner, wrapper["encrypted"]))
    if value.get("owner_digest") != review.digest(owner) or value.get("run_id") != run_id:
        raise ValueError("原始归档归属无效")
    return value


def delete(owner, run_id, stop):
    record = jobs.state(owner)["jobs"][run_id]
    if record.get("delete_phase") != "prepared":
        raise cleaning.CleaningConflict("删除结果尚未确认，禁止自动重复执行")
    root = jobs.directory(owner)
    try:
        with FileLock(str(root / ".organize-delete.lock"), timeout=0):
            agent.guard(owner, run_id, stop)
            snapshot = load_archive(owner, run_id)
            if record["archive_sha256"] != file_digest(jobs.directory(owner, run_id) / "deletion-archive.json"):
                raise ValueError("归档内容发生变化，未开始删除")
            exported = snapshot["export"]
            path, _ = data_tables.resolve(owner, data_tables.get_record(owner, exported["table_id"]))
            if file_digest(path) != exported["sha256"]:
                raise ValueError("表格内容发生变化，未开始删除")
            by_source = defaultdict(list)
            for target in snapshot["targets"]:
                by_source[target["source"]].append(target)
            is_postgres = hasattr(jobs.get_storage(), "get_session")
            if is_postgres:
                targets = snapshot["targets"]
                chunks = [targets[index:index + 500] for index in range(0, len(targets), 500)]
            else:
                chunks = [by_source[source] for source in sorted(by_source)]
            outcome = record["deletion"]
            singles = {row["item_id"] for row in snapshot["decisions"]}
            archived_by_item = defaultdict(list)
            for ref in snapshot["raw_records"]:
                archived_by_item[ref["item_id"]].append(ref)
            jobs.patch(owner, run_id, stage="归档后删除原始记录", delete_phase="deleting", processed=0, total=len(chunks))
            for index, chunk in enumerate(chunks):
                # 与设置保存共用动作锁，设置变化不能穿过本次写入边界。
                with FileLock(str(root / ".agent-action.lock"), timeout=5):
                    agent.guard(owner, run_id, stop)
                    # 已归档不等于永久可用，逐块写入前复核正式报表仍存在。
                    if file_digest(path) != exported["sha256"]:
                        raise ValueError("正式报表已缺失或变化，停止后续删除")
                    manual = jobs.state(owner).get("organize_manual", {})
                    blocked = set()
                    from src.product_organize import manual_key
                    for target in chunk:
                        if target["item_id"] not in singles:
                            continue
                        for ref in archived_by_item[target["item_id"]]:
                            info = ref["record"]["商品信息"]
                            key = manual_key({"item_id": ref["item_id"], "title": str(info.get("商品标题") or ""),
                                              "description": str(info.get("商品描述") or "")})
                            if manual.get(key, {}).get("status") in {"extracted", "skipped"}:
                                blocked.add(target["item_id"])
                    blocked_targets = [target for target in chunk if target["item_id"] in blocked]
                    ready = [target for target in chunk if target["item_id"] not in blocked]
                    jobs.patch(owner, run_id, delete_chunk={"index": index, "status": "executing"})
                    removed, failed, count = deletion._postgres_delete(owner, ready, run_id) if is_postgres else deletion._local_delete(ready)
                    failed.update({deletion._target_key(target): "已新增人工处理结果，保留原始记录" for target in blocked_targets})
                    outcome["deleted_records"] += count
                    outcome["already_absent_records"] += sum(len(target["digests"]) for target in chunk
                        if deletion._target_key(target) in removed) - count
                    outcome["errors"].extend({"source": source, "item_id": item, "task": task, "error": message}
                                             for (source, item, task), message in failed.items())
                    unknown = any("未确认" in message or "读写原始记录失败" in message for message in failed.values())
                    if unknown:
                        jobs.patch(owner, run_id, deletion=outcome, delete_phase="unknown", delete_chunk={"index": index, "status": "unknown"})
                        raise cleaning.CleaningConflict("本批原始记录写入结果尚未确认，请核查；已停止后续删除，不会自动重试")
                    outcome["confirmed_chunks"] += 1
                    jobs.patch(owner, run_id, deletion=outcome, delete_chunk={"index": index, "status": "confirmed"}, processed=index + 1)
            failed_items = {error["item_id"] for error in outcome["errors"]}
            outcome["removed_items"] = sorted({target["item_id"] for target in snapshot["targets"]} - failed_items)
            jobs.patch(owner, run_id, delete_phase="partial" if outcome["errors"] else "complete", deletion=outcome)
    except Timeout:
        raise cleaning.CleaningConflict("原始记录正在执行其他删除或设置正在保存，本轮未重复执行") from None
