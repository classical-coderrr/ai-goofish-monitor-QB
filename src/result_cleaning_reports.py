"""固定报表快照、Excel 导出及按用户隔离的发送记录。"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import re
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from src import result_cleaning as cleaning
from src.portable.backup_archive import _assert_no_reparse_ancestry
from src.storage import get_storage
from src.storage.result_cleaning_state import data_root, validate_path

logger = logging.getLogger(__name__)
HEADERS = ["任务", "商品标题", "货号", "鞋码", "闲鱼价格", "得物到手价", "利润（差价）",
           "销量周期（天）", "销量", "门槛判断", "人工复核状态", "原因", "复核时间", "复核人",
           "数据查询时间", "商品链接", "图片链接"]


def get_delivery(owner: str) -> cleaning.DeliverySettings:
    state = get_storage().get_result_cleaning_state(owner)
    return cleaning.DeliverySettings.model_validate(state.get("delivery") or {})


def public_delivery(owner: str) -> dict:
    value = get_delivery(owner).model_dump(mode="json")
    value["wecom"]["has_webhook_url"] = bool(value["wecom"].pop("webhook_url"))
    value["feishu"]["has_app_secret"] = bool(value["feishu"].pop("app_secret"))
    return value


def wecom_url(owner: str, settings: cleaning.WecomSettings) -> str:
    url = settings.webhook_url
    if not url:
        for config in get_storage().get_user_notification_configs(owner):
            if config.get("channel_type") == "wx_bot" and (not settings.config_id or str(config.get("id")) == settings.config_id):
                payload = config.get("config") or {}
                url = str(payload.get("url") or payload.get("wx_bot_url") or "")
                if url:
                    break
    if not url and owner == "local_admin" and settings.config_id in {"", "wx_bot"}:
        from src.config import WX_BOT_URL
        url = WX_BOT_URL() or ""
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc != "qyapi.weixin.qq.com"
            or parsed.path != "/cgi-bin/webhook/send" or not parse_qs(parsed.query).get("key")):
        raise ValueError("请配置有效的企业微信群机器人地址，或选择现有配置")
    return url


def save_delivery(owner: str, payload: cleaning.DeliverySettings) -> dict:
    def update(state):
        previous = cleaning.DeliverySettings.model_validate(state.get("delivery") or {})
        settings = payload.model_copy(deep=True)
        # 页面从不回显密钥，空输入表示保留；关闭渠道可停止使用凭据。
        if not settings.wecom.webhook_url and settings.wecom.config_id == previous.wecom.config_id:
            settings.wecom.webhook_url = previous.wecom.webhook_url
        if not settings.feishu.app_secret:
            settings.feishu.app_secret = previous.feishu.app_secret
        if settings.wecom.enabled:
            wecom_url(owner, settings.wecom)
        if settings.feishu.enabled and not all((settings.feishu.app_id.strip(), settings.feishu.app_secret.strip(), settings.feishu.receive_id.strip())):
            raise ValueError("请填写飞书 App ID、App Secret 和接收目标")
        if settings.mode != "off" and not (settings.wecom.enabled or settings.feishu.enabled):
            raise ValueError("请至少启用一个发送渠道")
        if settings.mode == "scheduled":
            rule = cleaning.CleaningRule.model_validate(state.get("rule") or {})
            if not rule.ready:
                raise ValueError("请先完整保存清洗门槛，再启用定时发送")
            when = settings.schedule.once_at
            if settings.schedule.kind == "once" and when <= datetime.now(cleaning.BEIJING):
                raise ValueError("单次发送时间必须晚于当前时间")
        state["delivery"] = settings.model_dump(mode="json")
        state["delivery_revision"] = int(state.get("delivery_revision", 0)) + 1
    get_storage().mutate_result_cleaning_state(owner, update)
    return public_delivery(owner)


def report_directory(owner: str, batch_id: str) -> Path:
    uuid.UUID(batch_id)
    owner_key = hashlib.sha256(owner.encode("utf-8")).hexdigest()
    path = data_root(get_storage()) / "state" / "result_cleaning" / "reports" / owner_key / batch_id
    validate_path(path)
    return path


def batches(owner: str) -> list[dict]:
    records = get_storage().get_result_cleaning_state(owner).get("batches") or {}
    return sorted(records.values(), key=lambda row: row["created_at"], reverse=True)


def get_batch(owner: str, batch_id: str) -> dict:
    uuid.UUID(batch_id)
    row = (get_storage().get_result_cleaning_state(owner).get("batches") or {}).get(batch_id)
    if row is None:
        raise FileNotFoundError("报表不存在或无权访问")
    return row


def patch_batch(owner: str, batch_id: str, **fields) -> dict:
    def update(state):
        state["batches"][batch_id].update(copy.deepcopy(fields), updated_at=cleaning.now())
    return get_storage().mutate_result_cleaning_state(owner, update)["batches"][batch_id]


def safe_text(value) -> str:
    # 显式文本单元格，同时移除 Excel XML 不允许的控制符。
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(value or ""))[:32767]


def write_workbook(path: Path, rows: list[dict], category: str) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    book = Workbook()
    try:
        sheet = book.active
        sheet.title = "通过商品" if category == "approved" else "不通过商品"
        sheet.append(HEADERS)
        sheet.freeze_panes = "A2"
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="245B45")
        statuses = {"pending": "待复核", "approved": "通过", "rejected": "不通过"}
        for row in rows:
            cents = lambda key: Decimal(row[key]) / 100 if row.get(key) is not None else None
            values = [row["task"], row["title"], row["article_no"], row["size"], cents("price_cents"),
                      cents("net_price_cents"), cents("profit_cents"), row["sales_days"], row["sales"],
                      "达标" if row["threshold"] == "passed" else "不达标", statuses[row["review_status"]],
                      row["reason"], row["reviewed_at"], row["reviewed_by"], row["queried_at"], row["link"], row["image_link"]]
            sheet.append(values)
            for cell, value in zip(sheet[sheet.max_row], values):
                if isinstance(value, str):
                    cell.value = safe_text(value)
                    cell.data_type = "s"
                if cell.column in (5, 6, 7):
                    cell.number_format = '0.00'
                if cell.column in (16, 17) and isinstance(value, str):
                    parsed = urlsplit(value)
                    if parsed.scheme in {"http", "https"} and parsed.netloc:
                        cell.hyperlink = value
                        cell.style = "Hyperlink"
        sheet.auto_filter.ref = sheet.dimensions
        for column in range(1, len(HEADERS) + 1):
            sheet.column_dimensions[get_column_letter(column)].width = 48 if column in (2, 12, 16, 17) else 22
        book.save(path)
    finally:
        book.close()


def generate(owner: str, batch_id: str, rule: cleaning.CleaningRule) -> dict:
    report = cleaning.collect(owner, rule)
    root = report_directory(owner, batch_id)
    root.mkdir(parents=True, exist_ok=False)
    snapshot = {"rule": rule.model_dump(mode="json"), "created_at": cleaning.now(), **report}
    (root / "snapshot.json").write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    stamp = datetime.now(cleaning.BEIJING).strftime("%Y%m%d_%H%M%S")
    files = []
    for category, label in (("approved", "通过商品"), ("rejected", "不通过商品")):
        name = f"{label}_{stamp}.xlsx"
        rows = [row for row in report["items"] if row["category"] == category]
        write_workbook(root / name, rows, category)
        files.append({"category": category, "filename": name, "rows": len(rows), "bytes": (root / name).stat().st_size})
    batch = patch_batch(owner, batch_id, status="generated", files=files, counts=report["counts"])
    from src.data_tables import register_cleaning
    task_counts = {category: len({row["task"] for row in report["items"] if row["category"] == category})
                   for category in ("approved", "rejected")}
    register_cleaning(owner, batch, task_counts)
    return batch


def download_path(owner: str, batch_id: str, category: str) -> tuple[Path, str]:
    batch = get_batch(owner, batch_id)
    descriptor = next((item for item in batch.get("files", []) if item["category"] == category), None)
    if descriptor is None:
        raise FileNotFoundError("该报表文件尚未生成")
    filename = descriptor["filename"]
    if Path(filename).name != filename or "/" in filename or "\\" in filename:
        raise ValueError("报表文件名无效")
    path = report_directory(owner, batch_id) / filename
    _assert_no_reparse_ancestry(path, Path(path.anchor))
    if not path.is_file():
        raise FileNotFoundError("报表文件不存在，请重新生成")
    return path, filename


async def run_batch(owner: str, batch_id: str, *, send: bool = False, scheduled: bool = False,
                    expected_delivery_revision: int | None = None) -> dict:
    batch_id = str(uuid.UUID(batch_id))
    storage = get_storage()
    claimed = False
    rule, delivery = None, None

    def claim(state):
        nonlocal claimed, rule, delivery
        records = state.setdefault("batches", {})
        if batch_id in records:
            if records[batch_id]["send_requested"] != send:
                raise cleaning.CleaningConflict("请求编号已用于不同操作")
            return
        rule = cleaning.CleaningRule.model_validate(state.get("rule") or {})
        if not rule.ready:
            raise ValueError("请先完整保存利润与销量门槛")
        delivery = cleaning.DeliverySettings.model_validate(state.get("delivery") or {})
        if expected_delivery_revision is not None and state.get("delivery_revision") != expected_delivery_revision:
            raise ValueError("发送设置已变化，跳过旧定时任务")
        if send and (delivery.mode == "off" or (scheduled and delivery.mode != "scheduled")):
            raise ValueError("报表发送已关闭")
        records[batch_id] = {"id": batch_id, "created_at": cleaning.now(), "updated_at": cleaning.now(),
                             "status": "generating", "send_requested": send, "files": [], "channels": {},
                             "rule": rule.model_dump(mode="json")}
        claimed = True

    state = await asyncio.to_thread(storage.mutate_result_cleaning_state, owner, claim)
    if not claimed:
        return state["batches"][batch_id]
    export_task = None
    try:
        export_task = asyncio.create_task(asyncio.to_thread(generate, owner, batch_id, rule))
        # 取消协程不能停止线程；必须等待 Excel 写入收尾再放行便携版停机。
        batch = await asyncio.shield(export_task)
        if send:
            from src.result_cleaning_delivery import send_batch
            batch = await send_batch(owner, batch_id, delivery)
        return batch
    except asyncio.CancelledError:
        if export_task is not None:
            try:
                await export_task
            except Exception as exc:
                logger.error("中断后的报表生成收尾失败", extra={"error_type": type(exc).__name__})
        await asyncio.to_thread(patch_batch, owner, batch_id, status="unknown", error="操作中断；发送结果请核查渠道")
        raise
    except Exception as exc:
        logger.error("生成或发送清洗报表失败", extra={"error_type": type(exc).__name__})
        return await asyncio.to_thread(patch_batch, owner, batch_id, status="failed", error="生成或发送失败，请查看服务日志；已生成文件仍可下载")
