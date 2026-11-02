"""统一商品清理的固定批次报表及每任务累计词表；正式文件长期保留。"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import uuid
from datetime import datetime

from filelock import FileLock, Timeout
from openpyxl import load_workbook

from src import data_tables
from src import duplicate_review_jobs as jobs
from src import result_cleaning as cleaning
from src.duplicate_review_exports import workbook
from src.result_cleaning_reports import safe_text
from src.storage.result_cleaning_state import validate_path

logger = logging.getLogger(__name__)
MAX_ROWS = 1048575
MAX_COLUMNS = 16384
MAX_CELL_CHARS = 32767
LIBRARY_HEADERS = ["任务", "关键词", "首次确认时间", "最近命中时间", "累计命中商品数", "示例原文", "示例商品链接", "启用状态"]
RUN_HEADERS = ["批次", "记录类型", "任务", "组号或商品 ID", "关键词", "命中商品数", "商品数量", "占比（%）",
               "标题", "描述或原文示例", "商品链接", "关键词状态", "比较口径", "与代表文案相似度（%）", "代表商品 ID",
               "相关性结论", "判定原因", "原文依据", "差价（元，未扣额外费用）", "7 天销量", "30 天销量", "60 天销量",
               "处理动作（归档计划）", "处理时间"]
WORD_LABELS = {"enabled": "已启用", "paused": "已暂停", "removed": "已移除", "ignored": "已忽略", "pending": "待审核", "confirmed": "已确认"}
LABELS = {"related": "相关", "irrelevant": "无关", "uncertain": "无法判断", "error": "调用或格式错误",
          "delete": "归档后删除", "keep": "保留", "retain": "保留", "pending": "待补全／无法判断", "duplicate": "重复商品",
          "keyword": "命中已确认假货词", "financial_protected": "财务达标保护（仍待后续筛选）", "missing": "财务数据待补全",
          "profit": "差价不足", "sales": "销量不足", "manual_pending": "人工删除待处理商品", "title": "仅标题比较", "combined": "标题与描述"}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def file_digest(path):
    validate_path(path)
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def _workflow(owner):
    return jobs.state(owner).get("cleaning_workflow") or {}


def _source(record):
    return "library-version:" + record["id"] if record["kind"] == "library" else "run:" + record["run_id"]


def _descriptor(owner, record, current=False):
    library = record["kind"] == "library"
    source = "library:" + record["task_key"] if current else _source(record)
    return data_tables.descriptor(owner, "product_cleaning", source, "task_keywords" if library else "cleaning_run",
        record["filename"], batch_id=record.get("run_id") or record["task_key"], created_at=record["created_at"],
        rows=record["rows"], task_count=record["task_count"], group_count=record.get("group_count"),
        export_id=record["id"], version=record["version"], hidden=library and not current,
        task_name=record.get("task_name"), task_key=record.get("task_key"))


def records(owner, state):
    """真实导出元数据构成授权来源；历史词表仅隐藏列表，不取消访问。"""
    workflow = (state.get("duplicate_review") or {}).get("cleaning_workflow") or {}
    exported = workflow.get("reports") or {}
    values = {}
    for record in exported.values():
        row = _descriptor(owner, record)
        values[row["id"]] = row
    for task_key, entry in (workflow.get("library_reports") or {}).items():
        record = exported.get(entry.get("current"))
        if record and record["kind"] == "library" and record["task_key"] == task_key:
            row = _descriptor(owner, record, current=True)
            values[row["id"]] = row
    return values


def _path(owner, record):
    root = (jobs.directory(owner) / "workflow-libraries" / fingerprint(record["task_key"])) if record["kind"] == "library" else jobs.directory(owner, record["run_id"])
    path = root / record["filename"]
    validate_path(path)
    if path.parent != root:
        raise ValueError("报表文件路径无效")
    return path


def _validate_file(path, headers, count, version):
    validate_path(path)
    book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    try:
        if len(book.worksheets) != 1 or book.worksheets[0].max_row != count + 1:
            raise ValueError("商品清理报表工作表数量或数据行数校验失败")
        if list(next(book.worksheets[0].values)) != headers:
            raise ValueError("商品清理报表表头校验失败")
        if book.properties.identifier != version:
            raise ValueError("已保存报表与本次内容不一致，不能复用")
    finally:
        book.close()


def _checked_rows(headers, rows):
    if len(headers) > MAX_COLUMNS:
        raise ValueError("报表超过 Excel 列数限制，未截断数据")
    for number, row in enumerate(rows, 1):
        if number > MAX_ROWS:
            raise ValueError("报表超过 Excel 单表行数限制，未截断数据")
        if len(row) != len(headers):
            raise ValueError("报表数据列数与表头不一致")
        for value in row:
            if isinstance(value, str):
                if len(value) > MAX_CELL_CHARS:
                    raise ValueError("文案超过 Excel 单元格 32767 字上限，无法完整导出")
                if safe_text(value) != value:
                    raise ValueError("文案包含 Excel 无法保存的控制字符，无法完整导出")
        yield row


def _write_workbook(path, headers, rows, record):
    workbook(path, headers, _checked_rows(headers, rows), "任务假货词表" if record["kind"] == "library" else "商品清理")
    book = load_workbook(path, data_only=False, keep_links=False)
    try:
        book.properties.identifier = record["version"]
        if record["kind"] == "run":
            for row in book.worksheets[0].iter_rows(min_row=2):
                row[18].number_format = '0.00'
                row[7].number_format = '0.00"%"'
        book.save(path)
    finally:
        book.close()


def publish_library(workflow, record):
    """供业务状态事务同时发布词条和文件版本，避免表格先于确认状态生效。"""
    entry = workflow.setdefault("library_reports", {}).setdefault(record["task_key"], {"versions": []})
    if record["id"] not in entry["versions"]:
        entry["versions"].append(record["id"])
    entry["current"] = record["id"]


def _persist(owner, proposed, headers, rows, *, publish_current=True):
    """保存、验证并严格登记；目录登记异常必须向调用方抛出。"""
    root = jobs.directory(owner)
    validate_path(root)
    root.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(str(root / ".cleaning-reports.lock"), timeout=5):
            existing = (_workflow(owner).get("reports") or {}).get(proposed["id"])
            record = copy.deepcopy(existing or proposed)
            if record["version"] != proposed["version"]:
                raise cleaning.CleaningConflict("本轮已保存不同内容的固定报表，请使用新批次")
            target = _path(owner, record)
            if target.exists():
                _validate_file(target, headers, record["rows"], record["version"])
                if existing and file_digest(target) != existing["sha256"]:
                    raise ValueError("已登记报表内容发生变化，请核查文件")
            else:
                if existing:
                    raise FileNotFoundError("已登记报表文件缺失，保留历史索引，请核查文件")
                target.parent.mkdir(parents=True, exist_ok=True)
                stage = target.with_name("." + uuid.uuid4().hex + ".xlsx")
                try:
                    _write_workbook(stage, headers, rows, record)
                    _validate_file(stage, headers, record["rows"], record["version"])
                    with stage.open("r+b") as stream:
                        os.fsync(stream.fileno())
                    os.replace(stage, target)
                finally:
                    stage.unlink(missing_ok=True)
            record["sha256"] = file_digest(target)

            def publish(state):
                workflow = state.setdefault("cleaning_workflow", {})
                workflow.setdefault("reports", {}).setdefault(record["id"], copy.deepcopy(record))
                if record["kind"] == "library" and publish_current:
                    publish_library(workflow, record)
            jobs.mutate(owner, publish)
            descriptor = _descriptor(owner, record)
            data_tables.register(owner, descriptor)
            version_table_id = descriptor["id"]
            if record["kind"] == "library" and publish_current:
                descriptor = _descriptor(owner, record, current=True)
                data_tables.register(owner, descriptor, replace=True)
            # 读取实际文件，确认目录身份可解析且校验仍一致，才允许上游进入删除阶段。
            registered = data_tables.get_record(owner, descriptor["id"])
            actual, _ = data_tables.resolve(owner, registered)
            if file_digest(actual) != record["sha256"]:
                raise ValueError("报表登记后校验失败")
            result = {**record, "table_id": descriptor["id"]}
            if record["kind"] == "library":
                result.update(table_id=_descriptor(owner, record, current=True)["id"], version_table_id=version_table_id)
            return result
    except Timeout:
        raise cleaning.CleaningConflict("商品清理表格正在生成，请稍后重试") from None
    except Exception:
        logger.exception("商品清理报表保存或登记失败")
        raise


def export_library(owner: str, task_key: str, library: dict, *, publish_current=True):
    words = []
    for value in (library.get("words") or {}).values():
        if not value.get("first_confirmed_at") or value.get("status") not in {"enabled", "paused", "removed", "ignored"}:
            continue
        words.append({"id": str(value.get("id") or value["word"]), "word": value["word"], "status": value["status"],
            "first_confirmed_at": value.get("first_confirmed_at", ""), "last_seen_at": value.get("last_seen_at", ""),
            "hit_ids": sorted(set(str(item) for item in value.get("hit_ids") or [])),
            "example": value.get("example", ""), "example_link": value.get("example_link", "")})
    words.sort(key=lambda row: (row["first_confirmed_at"], row["word"], row["id"]))
    snapshot = {"task_key": task_key, "name": library.get("name") or task_key, "words": words}
    version = fingerprint(snapshot)
    export_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"product-cleaning-library:{owner}:{task_key}:{version}"))
    label = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(snapshot["name"]))[:60].rstrip(" .") or "未命名任务"
    record = {"id": export_id, "kind": "library", "task_key": task_key, "task_name": snapshot["name"],
        "version": version, "created_at": cleaning.now(), "filename": f"任务假货词表_{label}_{version[:12]}.xlsx",
        "rows": len(words), "task_count": 1, "group_count": None}
    rows = ([snapshot["name"], row["word"], row["first_confirmed_at"], row["last_seen_at"], len(row["hit_ids"]),
             row["example"], row["example_link"], WORD_LABELS[row["status"]]] for row in words)
    return _persist(owner, record, LIBRARY_HEADERS, rows, publish_current=publish_current)


def library_versions(owner: str, task_key: str):
    workflow = _workflow(owner)
    entry = (workflow.get("library_reports") or {}).get(task_key) or {}
    exported = workflow.get("reports") or {}
    result = []
    for identity in reversed(entry.get("versions") or []):
        record = exported.get(identity)
        if record and record.get("task_key") == task_key:
            result.append({**copy.deepcopy(record), "table_id": _descriptor(owner, record)["id"], "current": identity == entry.get("current")})
    return result


def _download(owner, record):
    if record is None:
        raise FileNotFoundError("表格不存在或无权访问")
    path = _path(owner, record)
    if not path.is_file():
        raise FileNotFoundError("报表文件缺失")
    if file_digest(path) != record["sha256"]:
        raise ValueError("已登记报表内容发生变化，请核查文件")
    return path, record["filename"]


def download_library(owner: str, task_key: str, version: str | None = None):
    entries = library_versions(owner, task_key)
    record = next((row for row in entries if row["version"] == version or row["id"] == version), None) if version else next((row for row in entries if row["current"]), None)
    return _download(owner, record)


def download_run(owner: str, run_id: str):
    run_id = str(uuid.UUID(run_id))
    record = next((row for row in (_workflow(owner).get("reports") or {}).values() if row["kind"] == "run" and row["run_id"] == run_id), None)
    return _download(owner, record)


def download_record(owner, row):
    """仅根据当前用户真实元数据解析，不信任调用方传来的文件路径。"""
    allowed = records(owner, jobs.get_storage().get_result_cleaning_state(owner)).get(row["id"])
    if allowed is None:
        raise FileNotFoundError("表格不存在或无权访问")
    record = (_workflow(owner).get("reports") or {}).get(allowed["export_id"])
    return _download(owner, record)


def _text(value):
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False, sort_keys=True) if isinstance(value, (dict, list, tuple)) else str(value)


def _label(value):
    return LABELS.get(value, value) if isinstance(value, str) else _text(value)


def run_rows(run_id, payload):
    tasks = {str(row["key"]): row["name"] for row in payload.get("tasks") or []}
    stamp = payload.get("created_at") or ""
    for term in payload.get("terms") or []:
        yield [run_id, "关键词排行榜", term.get("task") or tasks.get(term.get("task_key"), ""), term.get("id", ""), term.get("word", ""),
            term.get("hit_count", len(term.get("hit_ids") or [])), term.get("total", term.get("total_documents")), term.get("coverage"),
            "", term.get("example", ""), term.get("example_link", ""), WORD_LABELS.get(term.get("status"), term.get("status") or "待审核"),
            "", None, "", "", (term.get("annotation") or {}).get("reason") or term.get("hint") or term.get("reason") or "",
            (term.get("annotation") or {}).get("quote") or _text(term.get("evidence")), None, None, None, None,
            "词表候选记录", stamp]
    for group in payload.get("groups") or []:
        documents = group.get("documents") or []
        by_id = {str(row["item_id"]): row for row in documents}
        members = group.get("members") or list(by_id) or [""]
        for item in members:
            member = item if isinstance(item, dict) else by_id.get(str(item), {"item_id": str(item)})
            item_id = str(member.get("item_id") or "")
            scores = group.get("scores") or {}
            yield [run_id, "重复组证据", group.get("task") or tasks.get(group.get("task_key"), ""),
                f"{group.get('number', group.get('id', ''))} / {item_id}", "", None,
                group.get("size", len(members)), None, member.get("title", ""), member.get("description", ""), member.get("link", ""), "",
                _label(group.get("mode", "")), scores.get(item_id), group.get("representative_id", ""), "",
                "未提取关键词，仍检查财务保护" if group.get("keyword_count") == 0 else "达到重复文案门槛，仍检查财务保护", "", None, None, None, None,
                "分组证据（实际处理见商品判定）", stamp]
        for term in group.get("keywords") or []:
            example = by_id.get(str(term.get("example_id")), {})
            yield [run_id, "重复组关键词", group.get("task") or tasks.get(group.get("task_key"), ""),
                group.get("number", group.get("id", "")), term.get("word", ""), term.get("hit_count"), group.get("size", len(members)),
                term.get("coverage"), example.get("title", ""), term.get("example", ""), term.get("example_link") or example.get("link", ""), "",
                _label(group.get("mode", "")), None, group.get("representative_id", ""), "", "规则提取的重复组关键词", "", None, None, None, None,
                "分组证据（实际处理见商品判定）", stamp]
    for row in payload.get("outcomes") or []:
        financial = row.get("financial") or {}
        sales = row.get("sales") or financial.get("sales") or {}
        cents = row.get("profit_cents", financial.get("profit_cents"))
        yield [run_id, "商品判定", row.get("task") or tasks.get(row.get("task_key"), ""), row.get("item_id", ""), row.get("word", ""),
            None, 1, None, row.get("title", ""), row.get("description", ""), row.get("link", ""), "", "", None, "",
            _label(row.get("conclusion", "")), "；".join(filter(None, [_label(row.get("reason", "")), row.get("message", "")])),
            _text({"原文依据": row.get("evidence"), "财务保护": financial}) if financial else _text(row.get("evidence")), cents / 100 if cents is not None else None,
            sales.get("7", sales.get(7)), sales.get("30", sales.get(30)), sales.get("60", sales.get(60)), _label(row.get("action", "")), row.get("processed_at") or stamp]


def export_run(owner: str, run_id: str, payload: dict):
    run_id = str(uuid.UUID(run_id))
    version = fingerprint(payload)
    export_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"product-cleaning-run:{owner}:{run_id}"))
    count = len(payload.get("terms") or []) + len(payload.get("outcomes") or []) + sum(
        max(1, len(group.get("members") or group.get("documents") or [])) + len(group.get("keywords") or [])
        for group in payload.get("groups") or [])
    if count > MAX_ROWS:
        raise ValueError("报表超过 Excel 单表行数限制，未截断数据")
    stamp = datetime.fromisoformat(payload["created_at"]).strftime("%Y%m%d_%H%M%S")
    record = {"id": export_id, "kind": "run", "run_id": run_id, "version": version, "created_at": payload["created_at"],
        "filename": f"商品清理_{stamp}_{run_id[:8]}.xlsx", "rows": count,
        "task_count": len(payload.get("tasks") or []), "group_count": len(payload.get("groups") or [])}
    return _persist(owner, record, RUN_HEADERS, run_rows(run_id, payload))
