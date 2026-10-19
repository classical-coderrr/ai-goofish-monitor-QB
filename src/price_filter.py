"""价格准入规则：只比较明确的售价，不猜测区间、面议或其他数字。"""

from decimal import Decimal, InvalidOperation
import re


def parse_price_amount(value):
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().replace("当前价", "").strip()
    match = re.fullmatch(
        r"[¥￥]?\s*((?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?)\s*(万)?\s*元?",
        text,
    )
    if not match:
        return None
    try:
        amount = Decimal(match.group(1).replace(",", ""))
        return amount * 10000 if match.group(2) else amount
    except InvalidOperation:
        return None


def price_rejection_reason(value, min_price=None, max_price=None):
    """无价格条件时维持原行为；有条件时未知、无效或越界售价不准入。"""
    bounds = [None if v is None or str(v).strip() == "" else parse_price_amount(v)
              for v in (min_price, max_price)]
    for raw, bound in zip((min_price, max_price), bounds):
        if raw is not None and str(raw).strip() and bound is None:
            raise ValueError("价格筛选边界必须是非负数字")
    lower, upper = bounds
    if lower is not None and upper is not None and lower > upper:
        raise ValueError("最低价不能高于最高价")
    if lower is None and upper is None:
        return None
    amount = parse_price_amount(value)
    if amount is None:
        return "售价缺失或无法明确解析"
    if lower is not None and amount < lower:
        return f"售价 {amount} 元低于最低价 {lower} 元"
    if upper is not None and amount > upper:
        return f"售价 {amount} 元高于最高价 {upper} 元"
    return None
