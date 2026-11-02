"""按整理快照预览并删除原始记录；锁内核验，失败不自动重试。"""

from __future__ import annotations

import copy
import json
import logging
import uuid
from collections import defaultdict
from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta

from filelock import FileLock, Timeout

from src import duplicate_review as review
from src import duplicate_review_jobs as jobs
from src import product_organize as organize
from src import result_cleaning as cleaning
from src.storage.result_cleaning_state import validate_path

logger = logging.getLogger(__name__)


def row_digest(info, observed_at):
    return review.digest([info, observed_at or ""])


def selected_units(result, batch, selection):
    kind, ids, excluded = selection["kind"], set(selection["ids"]), set(selection["exclude_ids"])
    if selection["all_filtered"] and ids:
        raise ValueError("全选和指定记录不能同时提交")
    if not selection["all_filtered"] and excluded:
        raise ValueError("取消个别记录只适用于全选模式")
    if kind == "groups":
        available = {row["id"]: row["members"] for row in organize.active_groups(result, batch)}
    else:
        available = {item: [item] for item in organize.active_singles(result, batch)
                     if selection["status"] == "all" or batch["singles"][item]["status"] == selection["status"]}
    if not (ids | excluded) <= available.keys():
        raise cleaning.CleaningConflict("选择中包含不属于当前列表的记录，请刷新后重选")
    chosen = (available.keys() - excluded) if selection["all_filtered"] else ids
    if not chosen:
        raise ValueError("请先勾选要删除的记录")
    return {key: available[key] for key in sorted(chosen)}


def preview(owner, actor, job_id, request_id, selection):
    result, batch = organize.load(owner, job_id), organize.batch_state(owner, job_id)
    if batch.get("delete_active"):
        raise cleaning.CleaningConflict("当前批次正在删除，请等待完成；上次删除中断时请核查并重新分析")
    if batch["version"] != selection["expected_version"]:
        raise cleaning.CleaningConflict("批次处理状态已变化，请刷新后重新选择")
    units = selected_units(result, batch, selection)
    wanted = {item for members in units.values() for item in members}
    documents = {row["item_id"]: row for row in result["documents"] if row["item_id"] in wanted}
    known = defaultdict(set)
    for item, document in documents.items():
        for ref in document["refs"]:
            known[(ref["source"], item)].add(ref["fingerprint"])
    targets = {}
    tasks = set()
    for ref in cleaning.iter_rows(owner):
        key = (ref["source"], ref["item_id"])
        if key not in known:
            continue
        record, item = ref["record"], ref["item_id"]
        if result["options"]["tasks"] and record.get("任务名称") not in result["options"]["tasks"]:
            continue
        info = record["商品信息"]
        if review.evidence(info) not in known[key]:
            raise cleaning.CleaningConflict("所选商品内容已变化，请重新分析后删除：" + item)
        task = str(record.get("任务名称") or "")
        target_key = review.digest([*key, task])
        target = targets.setdefault(target_key, {"source": key[0], "item_id": item, "task": task, "digests": []})
        target["digests"].append(row_digest(info, record.get("公开信息浏览时间")))
        tasks.add(task)
    payload = {"id": str(uuid.UUID(request_id)), "job_id": job_id, "selection": selection, "units": units,
               "targets": list(targets.values()), "status": "prepared", "created_at": cleaning.now(), "created_by": actor,
               "expires_at": (datetime.now(cleaning.BEIJING) + timedelta(minutes=10)).isoformat(),
               "unit_count": len(units), "product_count": len(wanted), "record_count": sum(len(row["digests"]) for row in targets.values()),
               "tasks": sorted(tasks)}
    saved = None
    def update(value):
        nonlocal saved
        current = value["organize_batches"][job_id]
        if current["version"] != selection["expected_version"] or current.get("delete_active"):
            raise cleaning.CleaningConflict("批次已变化，请刷新后重选")
        entries = value.setdefault("organize_deletions", {})
        if payload["id"] in entries:
            old = entries[payload["id"]]
            if old["job_id"] != job_id or old["selection"] != selection:
                raise cleaning.CleaningConflict("请求编号已用于不同的删除选择")
            saved = copy.deepcopy(old)
        else:
            entries[payload["id"]] = payload
            saved = copy.deepcopy(payload)
    jobs.mutate(owner, update)
    return public_preview(saved)


def public_preview(record):
    return {key: record[key] for key in ("id", "unit_count", "product_count", "record_count", "tasks", "expires_at")}


def _target_key(target):
    return target["source"], target["item_id"], target["task"]


def _protection_results(targets, records, financial_rules):
    from src import product_cleaning_rules as rules
    grouped = defaultdict(list)
    for ref in records:
        grouped[(ref["record"].get("任务名称", ""), ref["item_id"])].append(ref)
    values, protected = {}, {}
    for target in targets:
        if target.get("reason") not in {"keyword", "duplicate"}:
            continue
        product_key = target["task"], target["item_id"]
        if not grouped[product_key]:
            continue  # 原记录已经不存在，由原删除回执记录“已不存在”。
        if product_key not in values:
            if target["task"] not in financial_rules:
                raise ValueError("缺少本任务的财务保护规则，停止删除")
            values[product_key] = rules.financial_product(grouped[product_key], financial_rules[target["task"]])
        if values[product_key]["status"] != "failed":
            protected[_target_key(target)] = {**values[product_key], "current_records": copy.deepcopy(grouped[product_key])}
    return protected


def _guarded_local_delete(targets, counts, financial_rules, protections):
    """同时持有全部现有来源文件锁，保护检查和原始版本核验处于同一临界区。"""
    from src import article_recognition as recognition
    from src.jsonl_result_lock import sync_jsonl_result_lock
    try:
        paths = {path.name: path for path in recognition._local_files()}
        records = []
        wanted = {(entry["task"], entry["item_id"]) for entry in targets
                  if entry.get("reason") in {"keyword", "duplicate"}}
        with ExitStack() as stack:
            for path in sorted(paths.values(), key=lambda value: str(value.absolute())):
                validate_path(path.absolute())
                stack.enter_context(sync_jsonl_result_lock(str(path)))
            for source, path in paths.items():
                if not path.exists():
                    continue
                for line in path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    record = json.loads(line)
                    if not isinstance(record, dict) or not isinstance(record.get("商品信息"), dict):
                        raise ValueError("结果文件存在无效商品记录")
                    item = recognition.build_result_dedup_item_id(record)
                    if (record.get("任务名称", ""), item) in wanted:
                        records.append({"source": source, "item_id": item, "record": record})
            protected = _protection_results(targets, records, financial_rules)
            if protections is not None:
                protections.update(protected)
            return _delete_local_sources([entry for entry in targets if _target_key(entry) not in protected],
                                         counts=counts, _locked_paths=paths)
    except Exception:
        logger.exception("锁内财务保护检查失败，未继续删除本地商品")
        return set(), {_target_key(entry): "读写原始记录失败，财务状态未确认，请核查日志" for entry in targets}, 0


def _local_delete(targets, *, counts=None, financial_rules=None, protections=None):
    if financial_rules is not None and any(entry.get("reason") in {"keyword", "duplicate"} for entry in targets):
        return _guarded_local_delete(targets, counts, financial_rules, protections)
    return _delete_local_sources(targets, counts=counts)


def _delete_local_sources(targets, *, counts=None, _locked_paths=None):
    from src import article_recognition as recognition
    from src.jsonl_result_lock import sync_jsonl_result_lock

    paths = _locked_paths if _locked_paths is not None else {path.name: path for path in recognition._local_files()}
    by_source, removed, failed = defaultdict(list), set(), {}
    deleted_count = 0
    for target in targets:
        by_source[target["source"]].append(target)
    # 与采集、比较、人工编辑使用同一锁；持有文件锁时不再获取用户状态锁。
    for source, entries in sorted(by_source.items()):
        path = paths.get(source)
        if path is None:
            removed.update(_target_key(entry) for entry in entries)
            continue
        try:
            validate_path(path.absolute())
            with nullcontext() if _locked_paths is not None else sync_jsonl_result_lock(str(path)):
                if not path.exists():
                    removed.update(_target_key(entry) for entry in entries)
                    continue
                lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
                parsed = [(line, json.loads(line)) if line.strip() else (line, None) for line in lines]
                current = defaultdict(list)
                for _, record in parsed:
                    if record is None:
                        continue
                    if not isinstance(record, dict) or not isinstance(record.get("商品信息"), dict):
                        raise ValueError("结果文件存在无效商品记录")
                    item = recognition.build_result_dedup_item_id(record)
                    current[(source, item, str(record.get("任务名称") or ""))].append(row_digest(record["商品信息"], record.get("公开信息浏览时间")))
                valid = set()
                for entry in entries:
                    key = _target_key(entry)
                    if not current[key]:
                        removed.add(key)
                    elif sorted(current[key]) == sorted(entry["digests"]):
                        valid.add(key)
                    else:
                        failed[key] = "原始记录已变化，未删除，请重新分析"
                kept = [line for line, record in parsed if record is None or
                        (source, recognition.build_result_dedup_item_id(record), str(record.get("任务名称") or "")) not in valid]
                if valid:
                    recognition._rewrite_lines(path, kept)
                    removed.update(valid)
                    deleted_count += sum(len(current[key]) for key in valid)
                    if counts is not None:
                        counts.update({key: len(current[key]) for key in valid})
        except Exception:
            logger.exception("删除整理商品的本地原始记录失败：%s", source)
            for entry in entries:
                key = _target_key(entry)
                if key not in removed:
                    failed[key] = "读写原始记录失败，请检查服务日志"
    return removed, failed, deleted_count


def _postgres_delete(owner, targets, job_id, *, counts=None, financial_rules=None, protections=None):
    from src.storage.models import MonitoringResult, Task, AuditLog
    removed, failed, deleted_count = set(), {}, 0
    storage = jobs.get_storage()
    committed_counts = {}
    try:
        with storage.get_session() as session:
            expected = {entry["source"]: entry for entry in targets}
            sources = sorted(expected)
            guarded_rows, protected = None, {}
            if financial_rules is not None and any(entry.get("reason") in {"keyword", "duplicate"} for entry in targets):
                # 锁住同用户同商品的全部现有来源，随后只删除固定清单中的行。
                guarded_rows = session.query(MonitoringResult).filter(MonitoringResult.owner_id == owner,
                    MonitoringResult.item_id.in_({entry["item_id"] for entry in targets})).order_by(MonitoringResult.id).with_for_update().all()
                records = []
                for row in guarded_rows:
                    task = session.get(Task, row.task_id) if row.task_id else None
                    records.append({"source": str(row.id), "item_id": row.item_id,
                        "record": {"任务名称": task.task_name if task else "", "商品信息": row.product_info or {}}})
                protected = _protection_results(targets, records, financial_rules)
            for offset in range(0, len(sources), 500):
                ids = [uuid.UUID(source) for source in sources[offset:offset + 500]]
                rows = ([row for row in guarded_rows if row.id in ids] if guarded_rows is not None else
                        session.query(MonitoringResult).filter(MonitoringResult.owner_id == owner,
                        MonitoringResult.id.in_(ids)).order_by(MonitoringResult.id).with_for_update().all())
                found = set()
                for row in rows:
                    source = str(row.id)
                    target = expected[source]
                    key = _target_key(target)
                    found.add(source)
                    task = session.get(Task, row.task_id) if row.task_id else None
                    digest = row_digest(row.product_info or {}, row.crawled_at.isoformat() if row.crawled_at else "")
                    if key in protected:
                        continue
                    if row.item_id != target["item_id"] or (task.task_name if task else "") != target["task"] or [digest] != target["digests"]:
                        failed[key] = "原始记录已变化，未删除，请重新分析"
                    else:
                        session.delete(row)
                        removed.add(key)
                        deleted_count += 1
                        committed_counts[key] = 1
                removed.update(_target_key(expected[source]) for source in sources[offset:offset + 500] if source not in found)
            if deleted_count:
                session.add(AuditLog(user_id=owner, action="organize_results_deleted", resource_type="monitoring_results",
                    resource_id=job_id, details={"count": deleted_count, "batch_id": job_id}))
        if counts is not None:
            counts.update(committed_counts)
        if protections is not None:
            protections.update(protected)
    except Exception:
        logger.exception("删除整理商品的 PostgreSQL 原始记录失败")
        removed.clear()
        deleted_count = 0
        failed = {_target_key(entry): "数据库删除未确认，请核查日志并重新分析" for entry in targets}
    return removed, failed, deleted_count


def execute(owner, job_id, preview_id, actor):
    organize.load(owner, job_id)
    root = jobs.directory(owner)
    try:
        with FileLock(str(root / ".organize-delete.lock"), timeout=0):
            prepared = None
            previous = None
            def claim(value):
                nonlocal prepared, previous
                record = (value.get("organize_deletions") or {}).get(preview_id)
                if record is None or record["job_id"] != job_id:
                    raise FileNotFoundError("删除预览不存在或无权访问")
                if record["status"] in {"complete", "partial"}:
                    previous = copy.deepcopy(record["result"])
                    return
                if record["status"] != "prepared":
                    raise cleaning.CleaningConflict("上次删除结果尚未确认，请核查原始记录并重新分析，不会自动重复删除")
                if datetime.fromisoformat(record["expires_at"]) < datetime.now(cleaning.BEIJING):
                    raise cleaning.CleaningConflict("删除预览已过期，请重新选择并预览")
                batch = value["organize_batches"][job_id]
                if batch.get("delete_active") or batch["version"] != record["selection"]["expected_version"]:
                    raise cleaning.CleaningConflict("批次已变化，请刷新后重新选择")
                record.update(status="executing", executed_by=actor)
                batch["delete_active"] = preview_id
                prepared = copy.deepcopy(record)
            jobs.mutate(owner, claim)
            if previous is not None:
                return previous
            targets = prepared["targets"]
            if hasattr(jobs.get_storage(), "get_session"):
                removed, failed, deleted_count = _postgres_delete(owner, targets, job_id)
            else:
                if owner != "local_admin":
                    raise PermissionError("无权删除本地商品")
                removed, failed, deleted_count = _local_delete(targets)
            by_item = defaultdict(set)
            for target in targets:
                by_item[target["item_id"]].add(_target_key(target))
            succeeded = [unit for unit, members in prepared["units"].items()
                         if all(by_item[item] <= removed for item in members)]
            errors = [{"id": unit, "error": "；".join(sorted({failed[key] for item in members for key in by_item[item] if key in failed})) or "部分原始记录未删除，请重新分析"}
                      for unit, members in prepared["units"].items() if unit not in succeeded]
            deleted_items = {item for unit in succeeded for item in prepared["units"][unit]}
            partial = any(by_item[item] & removed and not by_item[item] <= removed for members in prepared["units"].values() for item in members)
            # 整组部分成员已删也不能把旧词频继续导出，要求重新分析得到可靠结果。
            partial = bool(failed) or partial or any(unit not in succeeded and any(by_item[item] and by_item[item] <= removed for item in members)
                                     for unit, members in prepared["units"].items())
            outcome = {"id": preview_id, "deleted_units": len(succeeded), "deleted_products": len(deleted_items),
                       "deleted_records": deleted_count,
                       "already_absent_records": sum(len(target["digests"]) for target in targets if _target_key(target) in removed) - deleted_count,
                       "errors": errors, "requires_reanalysis": partial}
            snapshot = organize.load(owner, job_id)
            def finish(value):
                batch = value["organize_batches"][job_id]
                field = "deleted_groups" if prepared["selection"]["kind"] == "groups" else "deleted_singles"
                batch[field] = sorted(set(batch.get(field, [])) | set(succeeded))
                batch["version"] += 1
                batch.pop("delete_active", None)
                pending = batch.setdefault("delete_pending", {"groups": [], "singles": []})
                kind = prepared["selection"]["kind"]
                pending[kind] = sorted((set(pending.get(kind, [])) | {row["id"] for row in errors}) - set(succeeded))
                batch["delete_incomplete"] = bool(any(pending.values()))
                outcome["requires_reanalysis"] = batch["delete_incomplete"]
                for document in snapshot["documents"]:
                    if document["item_id"] in deleted_items:
                        value.get("organize_manual", {}).pop(organize.manual_key(document), None)
                record = value["organize_deletions"][preview_id]
                record.update(status="partial" if errors else "complete", completed_at=cleaning.now(), result=outcome)
            jobs.mutate(owner, finish)
            return outcome
    except Timeout:
        raise cleaning.CleaningConflict("当前用户正在执行删除，请等待完成") from None
