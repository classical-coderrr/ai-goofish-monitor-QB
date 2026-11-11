"""同一份结果生成 Excel、CSV 和 JSON；仅下载链接携带短期签名。"""

from __future__ import annotations

import csv
import hashlib
import hmac
import json
import os
import re
import time
import uuid

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from src.result_cleaning_reports import safe_text

from .common import logger
from .report_images import embed, prepare

EXCEL_REPORT_VERSION = 3

LABELS = {"pass": "通过", "exclude": "排除", "review": "待复核"}
HEADERS = ["商品ID", "标题", "描述", "价格", "商品链接", "图片链接", "结果", "成色结论", "成色等级",
           "真伪风险结论", "判断理由", "证据", "缺失信息", "错误", "参考版本", "模型", "提示词指纹", "正品判定方式"]


def rows(batch):
    output = []
    for item in batch["items"]:
        result = batch["results"].get(item["item_id"], {})
        condition, auth = result.get("condition", {}), result.get("authenticity", {})
        output.append([item["item_id"], item["title"], item["description"], str(item["price"]), item["link"],
                       "\n".join(item["images"]), LABELS.get(result.get("decision"), "待复核"),
                       condition.get("status", "未单独返回" if result else "未分析"), condition.get("grade", ""), auth.get("status", "未单独返回" if result else "未分析"),
                       result.get("reason", "未分析"), "\n".join(condition.get("evidence", []) + auth.get("evidence", []) + result.get("evidence", [])),
                       "\n".join(condition.get("missing", []) + auth.get("missing", []) + result.get("missing", [])), result.get("error", ""),
                       batch.get("reference_id", ""), batch["model"]["model"], batch["prompt_hash"],
                       "图片条件筛选（非正品鉴定）" if batch.get("authenticity_mode") == "visual_rules" else "已确认正品参考比对"])
    return output


def export(store, batch, format_name):
    if batch["status"] not in {"completed", "cancelled"}:
        raise ValueError("请等待批次完成或取消后再导出")
    formats = {"Excel": "xlsx", "CSV": "csv", "JSON": "json", "xlsx": "xlsx", "csv": "csv", "json": "json"}
    extension = formats.get(format_name)
    if extension is None:
        raise ValueError("请选择 Excel、CSV 或 JSON")
    export_id = str(uuid.uuid4())
    path = store.path("exports", export_id, ".data." + extension)
    path.parent.mkdir(parents=True, exist_ok=True)
    stage = path.with_name(path.name + ".pending")
    data = rows(batch)
    try:
        if extension == "xlsx":
            galleries = prepare(batch["items"])
            book = Workbook()
            try:
                book.remove(book.active)
                # 默认第一页显示全部商品，避免“通过”为零时看起来像空报表。
                for label in ["全部结果", *LABELS.values()]:
                    sheet = book.create_sheet(label)
                    sheet.append([*HEADERS[:5], "商品图片", *HEADERS[6:]])
                    for cell in sheet[1]:
                        cell.font = Font(bold=True, color="FFFFFF")
                        cell.fill = PatternFill("solid", fgColor="245B45")
                    for row in data:
                        if label != "全部结果" and row[6] != label:
                            continue
                        if any(len(str(value)) > 32767 for value in row):
                            raise ValueError("字段超过 Excel 单元格上限，请改用 JSON 导出")
                        # Excel 内嵌图片，CSV / JSON 继续保留原始图片地址。
                        sheet.append([safe_text(str(value)) for value in [*row[:5], "", *row[6:]]])
                        for cell in sheet[sheet.max_row]:
                            cell.data_type = "s"
                            cell.alignment = Alignment(vertical="top", wrap_text=True)
                        embed(sheet, sheet.max_row, galleries[row[0]])
                        if row[4].startswith(("https://", "http://")):
                            sheet.cell(sheet.max_row, 5).hyperlink = row[4]
                    sheet.freeze_panes = "A2"
                    sheet.auto_filter.ref = sheet.dimensions
                    for column in sheet.columns:
                        sheet.column_dimensions[column[0].column_letter].width = 30
                    sheet.column_dimensions["F"].width = 78
                book.save(stage)
            finally:
                book.close()
        elif extension == "csv":
            with stage.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(HEADERS)
                writer.writerows([[safe_text(str(value)) for value in row] for row in data])
        else:
            with stage.open("w", encoding="utf-8", newline="\n") as stream:
                json.dump({"batch_id": batch["id"], "counts": counts(batch), "headers": HEADERS, "rows": data,
                           "items": batch["items"], "results": batch["results"], "model": batch["model"],
                           "reference_id": batch["reference_id"], "prompt_hash": batch["prompt_hash"],
                           "condition_mode": batch.get("condition_mode", "model"),
                           "authenticity_mode": batch.get("authenticity_mode", "reference")},
                          stream, ensure_ascii=False, indent=2, allow_nan=False)
        os.replace(stage, path)
        label = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(batch.get("task_name") or "Mardi卫衣"))[:60].strip(" .") or "监控筛选"
        store.put("exports", {"id": export_id, "batch_id": batch["id"], "extension": extension,
                               "filename": label + "_" + batch["id"][:8] + "." + extension})
        return export_id
    except (OSError, ValueError):
        logger.exception("Mardi 报表导出失败")
        raise
    finally:
        if stage.exists():
            try:
                stage.unlink()
            except OSError:
                logger.warning("Mardi 导出暂存文件清理失败")


def counts(batch):
    result = {key: 0 for key in LABELS}
    for row in batch["results"].values():
        result[row["decision"]] += 1
    return {"total": len(batch["items"]), "processed": len(batch["results"]), **result}


def signature(token, export_id, expires):
    return hmac.new(token.encode(), f"{export_id}:{expires}".encode(), hashlib.sha256).hexdigest()


def download_url(token, export_id):
    expires = int(time.time()) + 3600
    return f"http://127.0.0.1:18081/download/{export_id}?expires={expires}&signature={signature(token, export_id, expires)}"


def verify_download(token, export_id, expires, supplied):
    if not int(time.time()) <= expires <= int(time.time()) + 3601:
        raise PermissionError("下载链接已过期，请重新导出")
    if not hmac.compare_digest(signature(token, export_id, expires), supplied):
        raise PermissionError("下载签名无效")
