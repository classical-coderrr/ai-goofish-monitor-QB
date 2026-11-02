"""当前用户的业务表格目录：统一索引，文件仍由原模块管理。"""

from __future__ import annotations

import logging
import math
import uuid
from datetime import date, datetime
from functools import lru_cache

from src import result_cleaning as cleaning

logger = logging.getLogger(__name__)


def get_storage():
    from src.storage import get_storage as current_storage
    return current_storage()

MODULES = {"cleaning": "数据清洗与导出", "duplicates": "重复文案审核", "keyword_library": "假货关键词库", "organize": "商品分组与提词",
           "product_cleaning": "商品清理"}
CATEGORIES = {"approved": ("cleaning", "通过商品表"), "rejected": ("cleaning", "不通过商品表"),
              "review_details": ("duplicates", "商品审核明细表"), "group_keywords": ("duplicates", "分组共同关键词表"),
              "keyword_library": ("keyword_library", "关键词库表"), "keyword_summary": ("organize", "关键词整理表"),
              "agent_summary": ("organize", "Agent 整理表"), "task_keywords": ("product_cleaning", "任务累计假货词表"),
              "cleaning_run": ("product_cleaning", "商品清理记录表")}


def table_id(owner: str, provider: str, source: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "data-table:" + owner + ":" + provider + ":" + source))


def descriptor(owner: str, provider: str, source: str, category: str, filename: str, **fields) -> dict:
    module, label = CATEGORIES[category]
    return {"id": table_id(owner, provider, source), "provider": provider, "source": source, "category": category,
            "module": module, "module_label": MODULES[module], "category_label": label, "filename": filename,
            "created_at": None, "rows": None, "task_count": None, "group_count": None, **fields}


def legacy_records(owner: str, state: dict) -> dict:
    records = {}
    for batch_id, batch in (state.get("batches") or {}).items():
        uuid.UUID(batch_id)
        for file in batch.get("files") or []:
            category = file["category"]
            if category not in {"approved", "rejected"}:
                continue
            row = descriptor(owner, "cleaning", batch_id + ":" + category, category, file["filename"],
                             batch_id=batch_id, rows=file.get("rows"))
            records[row["id"]] = row
    for export_id, file in ((state.get("duplicate_review") or {}).get("exports") or {}).items():
        uuid.UUID(export_id)
        kind = file.get("kind")
        if kind is None:
            kind = "library" if file["filename"].startswith("假货关键词库_") else "groups" if file["filename"].startswith("重复文案审核_") else None
        category = {"groups": "review_details", "library": "keyword_library", "group_keywords": "group_keywords", "organize": "keyword_summary",
                    "organize_agent": "agent_summary"}.get(kind)
        if category:
            row = descriptor(owner, "duplicate", export_id, category, file["filename"], batch_id=file.get("job_id") or export_id,
                             created_at=file.get("created_at"), rows=file.get("rows"), group_count=file.get("group_count"), task_count=file.get("task_count"))
            records[row["id"]] = row
    return records


def records(owner: str) -> dict:
    state = get_storage().get_result_cleaning_state(owner)
    rows = legacy_records(owner, state)
    from src.product_cleaning_reports import records as cleaning_records
    rows.update(cleaning_records(owner, state))
    # 原导出记录才是文件授权来源，孤立索引不能扩大下载权限。
    for identity, record in (state.get("data_tables") or {}).items():
        if identity in rows and rows[identity]["provider"] != "product_cleaning":
            rows[identity].update(record)
    return rows


def register(owner: str, record: dict, *, replace=False):
    def update(state):
        records = state.setdefault("data_tables", {})
        if replace:
            records[record["id"]] = record
        else:
            records.setdefault(record["id"], record)
    get_storage().mutate_result_cleaning_state(owner, update)


def register_cleaning(owner: str, batch: dict, task_counts: dict):
    for file in batch["files"]:
        row = descriptor(owner, "cleaning", batch["id"] + ":" + file["category"], file["category"], file["filename"],
                         batch_id=batch["id"], rows=file["rows"], task_count=task_counts[file["category"]], created_at=cleaning.now())
        try:
            register(owner, row)
        except Exception:
            # 原模块登记已成功，目录仍能从原记录恢复，不把索引失败当成文件丢失。
            logger.exception("清洗表格目录登记失败，将沿用原导出记录")


def register_duplicate(owner: str, export_id: str):
    try:
        state = get_storage().get_result_cleaning_state(owner)
        candidates = legacy_records(owner, state)
        identity = table_id(owner, "duplicate", export_id)
        register(owner, candidates[identity])
    except Exception:
        logger.exception("重复文案表格目录登记失败，将沿用原导出记录")


def get_record(owner: str, identity: str) -> dict:
    identity = str(uuid.UUID(identity))
    row = records(owner).get(identity)
    if row is None:
        raise FileNotFoundError("表格不存在或无权访问")
    return row


def resolve(owner: str, record: dict):
    if record["provider"] == "cleaning":
        from src.result_cleaning_reports import download_path
        batch, category = record["source"].split(":")
        if category not in {"approved", "rejected"}:
            raise ValueError("表格类别无效")
        return download_path(owner, str(uuid.UUID(batch)), category)
    if record["provider"] == "duplicate":
        from src.duplicate_review_exports import download
        return download(owner, str(uuid.UUID(record["source"])))
    if record["provider"] == "product_cleaning":
        from src.product_cleaning_reports import download_record
        return download_record(owner, record)
    raise ValueError("表格来源无效")


@lru_cache(maxsize=128)
def dimensions(filename: str, size: int, modified: int) -> int:
    from openpyxl import load_workbook
    book = load_workbook(filename, read_only=True, data_only=False, keep_links=False)
    try:
        return max(0, (book.worksheets[0].max_row or 1) - 1)
    finally:
        book.close()


def describe(owner: str, row: dict, *, inspect_rows=False) -> dict:
    result = dict(row)
    result.update(status="available", bytes=None, time_source=row.get("time_source") or ("record" if row.get("created_at") else "unknown"))
    try:
        path, _ = resolve(owner, row)
        stat = path.stat()
        result["bytes"] = stat.st_size
        if not result.get("created_at"):
            result.update(created_at=datetime.fromtimestamp(stat.st_mtime, cleaning.BEIJING).isoformat(), time_source="file_mtime")
        if inspect_rows and result.get("rows") is None:
            result["rows"] = dimensions(str(path), stat.st_size, stat.st_mtime_ns)
    except FileNotFoundError:
        result.update(status="missing", message="文件缺失")
    except Exception:
        logger.exception("读取业务表格信息失败")
        result.update(status="unavailable", message="文件无法安全读取，请查看服务日志")
    return result


def list_tables(owner: str, module: str, category: str, query: str, start: date | None, end: date | None, page: int, limit: int):
    if module and module not in MODULES or category and category not in CATEGORIES:
        raise ValueError("表格分类无效")
    if start and end and start > end:
        raise ValueError("开始日期不能晚于结束日期")
    rows = []
    for record in records(owner).values():
        if record.get("hidden"):
            continue
        if module and record["module"] != module or category and record["category"] != category:
            continue
        if query.strip().casefold() not in record["filename"].casefold():
            continue
        row = describe(owner, record)
        day = datetime.fromisoformat(row["created_at"]).astimezone(cleaning.BEIJING).date() if row.get("created_at") else None
        if start and (day is None or day < start) or end and (day is None or day > end):
            continue
        rows.append(row)
    rows.sort(key=lambda row: (row.get("created_at") or "", row["id"]), reverse=True)
    selected = [describe(owner, row, inspect_rows=True) for row in rows[(page - 1) * limit:page * limit]]
    return {"items": selected, "total_items": len(rows), "page": page,
            "modules": MODULES, "categories": {key: {"module": value[0], "label": value[1]} for key, value in CATEGORIES.items()}}


def json_cell(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value if value is None or isinstance(value, (str, int, float, bool)) else str(value)


def preview(owner: str, identity: str, page: int):
    from openpyxl import load_workbook
    row = get_record(owner, identity)
    path, _ = resolve(owner, row)
    book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    try:
        sheet = book.worksheets[0]
        total = max(0, (sheet.max_row or 1) - 1)
        headers = [json_cell(value) for value in next(sheet.iter_rows(min_row=1, max_row=1, values_only=True), [])]
        values = [[json_cell(value) for value in line] for line in sheet.iter_rows(min_row=2 + (page - 1) * 100,
                   max_row=min(1 + page * 100, 1 + total), values_only=True)] if (page - 1) * 100 < total else []
        return {"table": describe(owner, row), "headers": headers, "rows": values, "page": page, "page_size": 100, "total_items": total}
    finally:
        book.close()


def download(owner: str, identity: str):
    return resolve(owner, get_record(owner, identity))
