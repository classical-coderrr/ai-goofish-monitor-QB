"""本地复核闲鱼搜索结果的商品发布时间。"""

from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple


PUBLISH_AGE_LIMITS_DAYS = {
    "1天内": 1,
    "3天内": 3,
    "7天内": 7,
    "14天内": 14,
}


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

    accepted: List[Dict[str, Any]] = []
    excluded_count = 0
    for item in items:
        try:
            publish_time = datetime.strptime(item.get("发布时间"), "%Y-%m-%d %H:%M")
        except (AttributeError, TypeError, ValueError):
            excluded_count += 1
            continue

        if cutoff_time <= publish_time <= current_time:
            accepted.append(item)
        else:
            excluded_count += 1

    return accepted, excluded_count
