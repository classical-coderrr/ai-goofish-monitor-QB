"""独立审核表与词库表；业务产物永久保留，不纳入临时清理。"""

from __future__ import annotations

import os
import uuid
from urllib.parse import urlsplit

from src import duplicate_review_jobs as jobs
from src.result_cleaning_reports import safe_text

LABELS = {"pending": "待审核", "fake": "已确认假货", "deferred": "暂不处理", "confirmed": "已入库", "ignored": "已忽略"}


def workbook(path, headers, rows, sheet_name):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    book = Workbook()
    try:
        sheet = book.active
        sheet.title = sheet_name
        sheet.append(headers)
        sheet.freeze_panes = "A2"
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="245B45")
        for values in rows:
            # Excel 单元格存在硬上限，拒绝整份导出，不能静默丢失文案。
            if any(isinstance(value, str) and len(value) > 32767 for value in values):
                raise ValueError("有文案超过 Excel 单元格 32767 字上限，无法完整导出；请在页面查看原文")
            sheet.append([safe_text(value) if isinstance(value, str) else value for value in values])
            for cell, value in zip(sheet[sheet.max_row], values):
                if isinstance(value, str):
                    cell.data_type = "s"
                    parsed = urlsplit(value) if value.startswith(("https://", "http://")) else None
                    if parsed and parsed.netloc:
                        cell.hyperlink = value
                        cell.style = "Hyperlink"
        sheet.auto_filter.ref = sheet.dimensions
        for index in range(1, len(headers) + 1):
            sheet.column_dimensions[get_column_letter(index)].width = 36
        book.save(path)
    finally:
        book.close()


def export(owner: str, job_id: str | None, kind: str):
    result = jobs.load_result(owner, job_id) if job_id else None
    if kind == "groups" and result is None:
        raise ValueError("请先完成重复文案分析")
    root = jobs.directory(owner, job_id) if job_id else jobs.directory(owner) / "library_exports"
    from src.storage.result_cleaning_state import validate_path
    validate_path(root)
    root.mkdir(parents=True, exist_ok=True)
    export_id = str(uuid.uuid4())
    filename = ("重复文案审核" if kind == "groups" else "假货关键词库") + "_" + export_id + ".xlsx"
    target = root / filename
    stage = root / ("." + export_id + ".xlsx")
    if kind == "groups":
        live = jobs.live_documents(owner, result)
        if "groups" not in result:
            raise ValueError("请选择重复文案分析任务")
        by_id = {row["item_id"]: jobs.annotate(row, live) for row in result["documents"]}
        row_count = sum(group["size"] for group in result["groups"])
        group_count = len(result["groups"])
        headers = ["组号", "商品 ID", "代表商品 ID", "与代表文案相似度（%）", "比较口径", "标题", "描述", "来源任务", "卖家", "商品链接", "图片链接", "审核状态", "原因", "审核时间", "操作人", "内容变化需复核"]
        rows = ([group["number"], item, group["representative_id"], group["scores"][item], "标题与描述" if group["mode"] == "combined" else "仅标题比较",
                 by_id[item]["title"], by_id[item]["description"], "；".join(by_id[item]["tasks"]), by_id[item]["seller"], by_id[item]["link"], by_id[item]["image_link"],
                 LABELS[by_id[item]["review_status"]], by_id[item]["review_reason"], by_id[item]["reviewed_at"], by_id[item]["reviewed_by"], "是" if by_id[item]["review_stale"] else "否"]
                for group in result["groups"] for item in group["members"])
    else:
        headers = ["关键词", "状态", "更新人", "更新时间"]
        library_rows = jobs.library(owner)
        row_count, group_count = len(library_rows), None
        rows = ([row["word"], LABELS[row["status"]], row["updated_by"], row["updated_at"]] for row in library_rows)
    try:
        workbook(stage, headers, rows, "重复文案审核" if kind == "groups" else "假货关键词库")
        os.replace(stage, target)
        from src.result_cleaning import now
        jobs.mutate(owner, lambda state: state.setdefault("exports", {}).__setitem__(export_id,
                    {"job_id": job_id, "filename": filename, "kind": kind, "created_at": now(), "rows": row_count, "group_count": group_count}))
        from src.data_tables import register_duplicate
        register_duplicate(owner, export_id)
        return {"id": export_id, "filename": filename}
    finally:
        stage.unlink(missing_ok=True)


def download(owner: str, export_id: str):
    export_id = str(uuid.UUID(export_id))
    record = (jobs.state(owner).get("exports") or {}).get(export_id)
    if record is None:
        raise FileNotFoundError("导出不存在或无权访问")
    if record["job_id"]:
        jobs.get_job(owner, record["job_id"])
    root = jobs.directory(owner, record["job_id"]) if record["job_id"] else jobs.directory(owner) / "library_exports"
    path = root / record["filename"]
    from src.storage.result_cleaning_state import validate_path
    validate_path(path)
    if path.parent != root or not path.is_file():
        raise FileNotFoundError("导出文件不存在")
    return path, record["filename"]
