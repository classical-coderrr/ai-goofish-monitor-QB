"""结果清洗与人工复核。只使用已保存的比较数据，不调用 AI 或得物查询。"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src import dewu_comparison as comparison
from src.config import STORAGE_BACKEND
from src.storage import get_storage

logger = logging.getLogger(__name__)
REVIEW_KEY = "_result_cleaning_review"
BEIJING = timezone(timedelta(hours=8))


class CleaningConflict(ValueError):
    pass


class CleaningRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tasks: list[str] = Field(default_factory=list, max_length=200)
    min_profit: Decimal | None = Field(default=None, ge=0, decimal_places=2, allow_inf_nan=False)
    sales_days: Literal[7, 30, 60] = 7
    min_sales: int | None = Field(default=None, ge=0, strict=True)

    @property
    def ready(self) -> bool:
        return self.min_profit is not None and self.min_sales is not None


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["once", "daily", "weekly"] = "daily"
    times: list[str] = Field(default_factory=lambda: ["09:00"], min_length=1, max_length=24)
    weekdays: list[int] = Field(default_factory=lambda: [0], min_length=1, max_length=7)
    once_at: datetime | None = None

    @field_validator("times")
    @classmethod
    def valid_times(cls, values):
        import re
        if any(not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value) for value in values):
            raise ValueError("发送时间必须使用 HH:MM 格式")
        return sorted(set(values))

    @field_validator("weekdays")
    @classmethod
    def valid_days(cls, values):
        if any(type(day) is not int or day not in range(7) for day in values):
            raise ValueError("星期必须在周一至周日范围内")
        return sorted(set(values))

    @model_validator(mode="after")
    def valid_once(self):
        if self.once_at is not None and self.once_at.tzinfo is None:
            self.once_at = self.once_at.replace(tzinfo=BEIJING)
        return self


class WecomSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    config_id: str = Field(default="", max_length=128)
    webhook_url: str = Field(default="", max_length=2048)


class FeishuSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    app_id: str = Field(default="", max_length=128)
    app_secret: str = Field(default="", max_length=512)
    receive_id_type: Literal["chat_id", "open_id", "user_id", "email"] = "chat_id"
    receive_id: str = Field(default="", max_length=255)


class DeliverySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["off", "manual", "scheduled"] = "off"
    schedule: Schedule = Field(default_factory=Schedule)
    wecom: WecomSettings = Field(default_factory=WecomSettings)
    feishu: FeishuSettings = Field(default_factory=FeishuSettings)

    @model_validator(mode="after")
    def valid_schedule(self):
        if self.mode == "scheduled" and self.schedule.kind == "once" and self.schedule.once_at is None:
            raise ValueError("请选择单次发送时间")
        return self


def now() -> str:
    return datetime.now(BEIJING).isoformat(timespec="seconds")


def get_rule(owner: str) -> CleaningRule:
    return CleaningRule.model_validate(get_storage().get_result_cleaning_state(owner).get("rule") or {})


def save_rule(owner: str, rule: CleaningRule) -> dict:
    def update(state):
        state["rule"] = rule.model_dump(mode="json")
    get_storage().mutate_result_cleaning_state(owner, update)
    return rule.model_dump(mode="json")


def fingerprint(info: dict) -> str:
    values = comparison.inputs(info)
    # 查询时间、价格及销量不属于人工核对证据；货号/鞋码/规格属于证据。
    fields = {key: info.get(key) for key in ("商品标题", "商品描述", "商品图片列表", "商品主图链接", "商品链接")}
    fields.update({key: values.get(key) for key in ("article_no", "size", "sku_id")})
    fields["matched_sku_id"] = ((info.get(comparison.STATE_KEY) or {}).get("result") or {}).get("sku_id")
    raw = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def iter_rows(owner: str):
    """完整读取；文件不可读或记录损坏时停止，避免静默生成不完整报表。"""
    if STORAGE_BACKEND() == "postgres":
        yield from comparison.iter_rows(owner)
        return
    if owner != "local_admin":
        raise PermissionError("无权读取本地结果")
    from src.article_recognition import _local_files
    from src.jsonl_result_lock import sync_jsonl_result_lock
    for path in _local_files():
        with sync_jsonl_result_lock(str(path)):
            lines = path.read_text(encoding="utf-8").splitlines()
        for line in lines:
            if not line.strip():
                continue
            record = json.loads(line)
            if not isinstance(record, dict) or not isinstance(record.get("商品信息"), dict):
                raise ValueError("结果文件中存在无效商品记录，请检查日志")
            yield comparison._ref(record, path.name)


def classify(ref: dict, rule: CleaningRule) -> dict | None:
    record = ref["record"]
    info = record.get("商品信息") or {}
    if rule.tasks and record.get("任务名称") not in rule.tasks:
        return None
    if (info.get(comparison.STATE_KEY) or {}).get("status") == "manual":
        return None
    data = comparison.comparison(info)
    current_fingerprint = fingerprint(info)
    saved_review = copy.deepcopy(info.get(REVIEW_KEY) or {})
    review = saved_review if saved_review.get("fingerprint") == current_fingerprint else {}
    review_status = review.get("status", "pending")
    reasons = []
    sales = (data.get("sales") or {}).get(str(rule.sales_days), (data.get("sales") or {}).get(rule.sales_days))
    if rule.ready:
        if not data:
            reasons.append("数据不足：缺少有效利润数据")
        elif data["profit_cents"] < int(rule.min_profit * 100):
            reasons.append(f"利润未达标：最低 {rule.min_profit:.2f} 元")
        if type(sales) is not int or sales < 0:
            reasons.append(f"数据不足：缺少 {rule.sales_days} 天销量")
        elif sales < rule.min_sales:
            reasons.append(f"销量未达标：{rule.sales_days} 天至少 {rule.min_sales} 单")
    threshold = "unconfigured" if not rule.ready else "failed" if reasons else "passed"
    category = "unconfigured" if not rule.ready else "rejected" if reasons or review_status == "rejected" else "approved" if review_status == "approved" else "pending"
    images = info.get("商品图片列表") or []
    values = comparison.inputs(info)
    return {
        "source": ref["source"], "item_id": ref["item_id"], "fingerprint": current_fingerprint,
        "task": record.get("任务名称") or "", "title": str(info.get("商品标题") or ""),
        "description": str(info.get("商品描述") or ""), "article_no": values["article_no"], "size": values["size"],
        "price_cents": values["price_cents"], "net_price_cents": data.get("net_price_cents"),
        "profit_cents": data.get("profit_cents"), "sales_days": rule.sales_days, "sales": sales,
        "queried_at": data.get("queried_at") or "", "category": category, "threshold": threshold,
        "threshold_reason": "；".join(reasons), "review_status": review_status,
        "review_reason": str(review.get("reason") or ""), "reviewed_at": review.get("reviewed_at") or "",
        "reviewed_by": review.get("reviewed_by") or "", "review_stale": bool(saved_review and not review),
        "reason": "；".join(reasons + ([review["reason"]] if review_status == "rejected" and review.get("reason") else [])),
        "link": str(info.get("商品链接") or ""),
        "image_link": str(images[0] if isinstance(images, list) and images else info.get("商品主图链接") or ""),
    }


def collect(owner: str, rule: CleaningRule | None = None) -> dict:
    rule = rule or get_rule(owner)
    items, tasks = [], set()
    counts = {"pending": 0, "approved": 0, "rejected": 0, "unconfigured": 0, "excluded_manual": 0}
    try:
        for ref in iter_rows(owner):
            task = ref["record"].get("任务名称")
            if task:
                tasks.add(task)
            if rule.tasks and task not in rule.tasks:
                continue
            row = classify(ref, rule)
            if row is None:
                counts["excluded_manual"] += 1
            else:
                counts[row["category"]] += 1
                items.append(row)
        return {"items": items, "counts": counts, "tasks": sorted(tasks), "ready": rule.ready}
    except Exception:
        logger.exception("读取清洗结果失败，已停止生成不完整列表")
        raise


def review_items(owner: str, actor: str, items: list[dict], status: str, reason: str = "") -> dict:
    """每条锁内重新验证；批量部分失败逐条报告，不掩盖已经保存的操作。"""
    rule = get_rule(owner)
    if not rule.ready:
        raise ValueError("请先完整保存利润与销量门槛")
    outcomes = []
    for item in items:
        try:
            ref = comparison.find_row(item["source"], item["item_id"], owner)
            if ref is None:
                raise CleaningConflict("商品不存在或无权访问")

            def update(info):
                current = {**ref, "record": {**ref["record"], "商品信息": info}}
                row = classify(current, rule)
                if row is None:
                    raise CleaningConflict("商品已进入人工处理或已离开任务范围")
                if row["fingerprint"] != item["fingerprint"]:
                    raise CleaningConflict("商品内容已变化，请刷新后重新核对")
                if status == "approved" and row["threshold"] != "passed":
                    raise CleaningConflict("当前利润或销量未达标，不能标记通过")
                info[REVIEW_KEY] = {"status": status, "reason": reason if status == "rejected" else "",
                                    "fingerprint": row["fingerprint"], "reviewed_at": now(), "reviewed_by": actor}
                return True

            if not comparison.mutate(ref, update):
                raise CleaningConflict("商品已变化，请刷新重试")
            outcomes.append({**item, "success": True})
        except CleaningConflict as exc:
            outcomes.append({**item, "success": False, "error": str(exc)})
        except Exception:
            logger.exception("保存人工复核失败")
            outcomes.append({**item, "success": False, "error": "保存失败，请查看服务日志后重试"})
    return {"items": outcomes, "saved": sum(row["success"] for row in outcomes)}
