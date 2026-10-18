"""本地复核闲鱼搜索结果的商品发布时间。"""

from datetime import datetime, timedelta
import logging
from typing import Any, Dict, Iterable, List, Optional, Tuple


PUBLISH_AGE_LIMITS_DAYS = {
    "1天内": 1,
    "3天内": 3,
    "7天内": 7,
    "14天内": 14,
}

_logger = logging.getLogger(__name__)


def filter_items_by_publish_age(
    items: Iterable[Dict[str, Any]],
    option: Optional[str],
    *,
    now: Optional[datetime] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """按商品展示的发布时间本地过滤，并返回保留项和排除数量。

    解析器将发布时间格式化为本地时间，精确到分钟；因此这里也按本地时间和分钟精度比较。
    选择了时间范围但发布时间缺失或无法解析的商品会被排除，避免误标为通过。
    """
    selected_option = str(option or "").strip()
    if not selected_option:
        return list(items), 0

    days = PUBLISH_AGE_LIMITS_DAYS.get(selected_option)
    if days is None:
        raise ValueError(f"不支持的新发布时间筛选条件: {selected_option}")

    current_time = now or datetime.now()
    current_time = current_time.replace(second=0, microsecond=0)
    cutoff_time = current_time - timedelta(days=days)
    detail = {"diagnostic": "detail", "stage": "发布时间复核", "event": "publish_time_check"}
    _logger.debug(
        "本地发布时间复核边界：条件=%s，最早允许=%s，当前时间=%s，时区=%s，规则=包含边界的最近%d小时",
        selected_option, cutoff_time.isoformat(sep=" "), current_time.isoformat(sep=" "),
        current_time.astimezone().strftime("%Z %z"), days * 24, extra=detail,
    )
    counts = {"通过": 0, "超期": 0, "时间缺失或未知": 0, "时间格式无效": 0, "未来时间": 0}

    accepted: List[Dict[str, Any]] = []
    excluded_count = 0
    for item in items:
        raw_time = None
        context = {**detail, "item_id": "未知"}
        try:
            raw_time = item.get("发布时间")
            context["item_id"] = str(item.get("商品ID") or "未知")
            publish_time = datetime.strptime(raw_time, "%Y-%m-%d %H:%M")
        except (AttributeError, TypeError, ValueError):
            reason = "时间缺失或未知" if raw_time is None or (isinstance(raw_time, str) and raw_time.strip() in {"", "未知时间"}) else "时间格式无效"
            counts[reason] += 1
            value = repr(raw_time)[:160] if raw_time is None or isinstance(raw_time, (str, int, float, bool)) else f"<{type(raw_time).__name__}>"
            _logger.debug("商品发布时间复核：结论=排除，原因=%s，待解析值=%s，期望格式=YYYY-MM-DD HH:MM",
                          reason, value, extra=context)
            excluded_count += 1
            continue

        if cutoff_time <= publish_time <= current_time:
            accepted.append(item)
            reason = "通过"
        else:
            excluded_count += 1
            reason = "超期" if publish_time < cutoff_time else "未来时间"
        counts[reason] += 1
        _logger.debug("商品发布时间复核：结论=%s，原因=%s，发布时间=%s，距当前时间小时=%.3f，允许范围=%s 至 %s",
                      "保留" if reason == "通过" else "排除", reason, publish_time.isoformat(sep=" "),
                      (current_time - publish_time).total_seconds() / 3600,
                      cutoff_time.isoformat(sep=" "), current_time.isoformat(sep=" "), extra=context)

    _logger.debug("本地发布时间复核汇总：条件=%s，总数=%d，通过=%d，超期=%d，时间缺失或未知=%d，时间格式无效=%d，未来时间=%d",
                  selected_option, len(accepted) + excluded_count, counts["通过"], counts["超期"],
                  counts["时间缺失或未知"], counts["时间格式无效"], counts["未来时间"], extra=detail)
    return accepted, excluded_count
