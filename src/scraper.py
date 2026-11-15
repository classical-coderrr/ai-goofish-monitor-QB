import asyncio
import json
import os
import random
import hashlib
import re
from datetime import datetime
from urllib.parse import urlencode, urlparse
from typing import Optional, Dict, Any, List, Tuple

from playwright.async_api import (
    Response,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

from src.bayes import build_bayes_precalc
from src.log_context import product_scope, set_item_context, contextual_print as print
from src.logging_config import get_logger
from src.ai_handler import (
    get_ai_analysis,
    send_all_notifications,
    cleanup_task_images,
    AICallFailureException,
)
from src.config import (
    AI_DEBUG_MODE,
    API_URL_PATTERN,
    DB_DEDUP_ENABLED,
    DETAIL_API_URL_PATTERN,
    LOGIN_IS_EDGE,
    RUN_HEADLESS,
    RUNNING_IN_DOCKER,
    SKIP_AI_ANALYSIS,
    STORAGE_BACKEND,
)
from src.parsers import (
    attach_product_description,
    _parse_search_results_json,
    _parse_user_items_data,
    calculate_reputation_from_ratings,
    extract_shoe_size,
    parse_ratings_data,
    parse_user_head_data,
)
from src.publish_time_filter import PUBLISH_AGE_LIMITS_DAYS, filter_items_by_publish_age
from src.keyword_filter import missing_product_keywords
from src.keyword_exclusion import KeywordExclusionTaskSettings, matching_excluded_keywords
from src.price_filter import price_rejection_reason
from src.detail_requests import load_detail_response
from src.search_diagnostics import SearchDiagnostics
from src.xianyu_login import XianyuLoginRequired, require_page_login
from src.utils import (
    build_result_dedup_item_id,
    extract_result_product_item_id,
    format_registration_days,
    random_sleep,
    safe_get,
    save_to_jsonl,
    log_time,
)
from src.portable.app_paths import get_portable_runtime_paths, portable_browser_executable
from src.jsonl_result_lock import FileLockTimeout, async_jsonl_result_lock
from src.search_requests import (
    advance_search_page,
    build_extra_headers as _build_extra_headers,
    capture_new_request_response as _capture_new_request_response,
    expect_new_search_response as _expect_new_search_response,
    is_search_request as _is_search_request,
    mtop_response_succeeded as _mtop_response_succeeded,
    search_request_publish_days as _search_request_publish_days,
    search_request_matches_price_range as _search_request_matches_price_range,
)

# 新结构下推荐等级的推荐集合（与运行期口径一致）
RECOMMENDED_LEVELS = {"STRONG_BUY", "CAUTIOUS_BUY", "CONDITIONAL_BUY"}
_detail_logger = get_logger(__name__, service="collector")


def _passes_product_keyword_rule(keyword, item, item_do, task_name=None):
    missing = missing_product_keywords(keyword, item, item_do)
    if missing:
        log_time(
            f"关键词校验未通过，跳过商品 #{item.get('商品ID', '未知')}：缺少关键词 {'、'.join(missing)}。",
            task_name=task_name,
        )
        return False
    return True


def _passes_keyword_exclusion(settings, item, item_do=None, task_name=None):
    matched = matching_excluded_keywords(settings, item, item_do)
    if matched:
        log_time(
            f"排除关键词命中，跳过商品 #{item.get('商品ID', '未知')}：标题或描述包含 {'、'.join(matched)}。",
            task_name=task_name,
        )
        return False
    return True


class PriceSortApplyError(Exception):
    """价格排序应用失败（严格失败模式）。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


async def _click_unique_visible_text(page, label: str, timeout_ms: int = 8000) -> None:
    """Click one visible, exact text match; reject ambiguous or hidden matches."""
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    while True:
        matches = page.get_by_text(label, exact=True)
        visible_matches = []
        for index in range(await matches.count()):
            candidate = matches.nth(index)
            if await candidate.is_visible():
                visible_matches.append(candidate)
        if len(visible_matches) > 1:
            raise RuntimeError(
                f"筛选项“{label}”需要唯一可见匹配，实际为 {len(visible_matches)} 个。"
            )
        if visible_matches:
            await visible_matches[0].click(timeout=timeout_ms)
            return
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise RuntimeError(f"筛选项“{label}”在 {timeout_ms} ms 内没有变为可见。")
        await asyncio.sleep(min(0.1, remaining))


def _parse_price_to_number(price_text: Any) -> Optional[float]:
    """将价格文本解析为数值，无法解析或不可比较价格返回 None。"""
    if price_text is None:
        return None

    text = str(price_text).strip()
    if not text:
        return None

    compact = (
        text.replace("当前价", "")
        .replace("¥", "")
        .replace("￥", "")
        .replace("元", "")
        .replace(",", "")
        .replace(" ", "")
        .strip()
    )
    if not compact:
        return None
    if any(token in compact for token in ("面议", "议价", "待议", "咨询")):
        return None

    number_matches = re.findall(r"\d+(?:\.\d+)?", compact)
    if not number_matches:
        return None

    numbers = [float(value) for value in number_matches]
    # 区间价格取均值，避免单边值造成方向误判
    parsed = sum(numbers) / len(numbers)
    if "万" in compact:
        parsed *= 10000

    if parsed <= 0:
        return None
    return parsed


def _normalize_price_bound_value(raw_value: Any) -> Optional[str]:
    """规范化价格筛选值，避免 800.0 在站点输入框中被输入成 8000。"""
    if raw_value is None:
        return None

    text = str(raw_value).strip()
    if not text:
        return None

    int_like_match = re.fullmatch(r"(\d+)\.0+", text)
    if int_like_match:
        return int_like_match.group(1)
    return text


def _extract_price_values_from_search_json(json_data: Any, sample_limit: int = 12) -> List[float]:
    """从搜索响应中抽样提取价格数值序列。"""
    prices: List[float] = []
    if not isinstance(json_data, dict):
        return prices

    result_list = ((json_data.get("data") or {}).get("resultList") or [])
    if not isinstance(result_list, list):
        return prices

    for row in result_list:
        if len(prices) >= sample_limit:
            break
        if not isinstance(row, dict):
            continue
        row_data = row.get("data") or {}
        item_data = row_data.get("item") or {}
        main_data = item_data.get("main") or {}
        ex_content = main_data.get("exContent") or {}

        price_text = ""
        price_parts = ex_content.get("price")
        if isinstance(price_parts, list):
            part_texts = []
            for part in price_parts:
                if isinstance(part, dict):
                    part_text = str(part.get("text") or "").strip()
                    if part_text:
                        part_texts.append(part_text)
            price_text = "".join(part_texts).strip()
        elif isinstance(price_parts, (str, int, float)):
            price_text = str(price_parts).strip()

        parsed_price = _parse_price_to_number(price_text)
        if parsed_price is None:
            continue
        # 忽略异常高价，减少广告位/异常数据对排序方向校验的干扰
        if parsed_price > 5_000_000:
            continue
        prices.append(parsed_price)

    return prices


def _check_price_monotonic(
    prices: List[float],
    order: str,
    tolerance: float = 0.01,
    max_violations: int = 1,
) -> Tuple[bool, int]:
    """校验价格序列是否符合目标单调方向，返回(是否通过, 违例次数)。"""
    if len(prices) < 2:
        return False, 0

    violations = 0
    for prev, curr in zip(prices, prices[1:]):
        if order == "asc":
            if curr + tolerance < prev:
                violations += 1
        else:
            if curr - tolerance > prev:
                violations += 1

    return violations <= max_violations, violations


def _is_ai_recommended(ai_analysis: Optional[Dict[str, Any]]) -> bool:
    """优先基于recommendation_level判断是否推荐，缺失时回退到is_recommended。"""
    from src.visual_filters import is_analysis_recommended
    return is_analysis_recommended(ai_analysis)


def _default_context_options() -> dict:
    return {
        "user_agent": "Mozilla/5.0 (Linux; Android 6.0; Nexus 5 Build/MRA58N) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36",
        "viewport": {"width": 412, "height": 915},
        "device_scale_factor": 2.625,
        "is_mobile": True,
        "has_touch": True,
        "locale": "zh-CN",
        "timezone_id": "Asia/Shanghai",
        "permissions": ["geolocation"],
        "geolocation": {"longitude": 121.4737, "latitude": 31.2304},
        "color_scheme": "light",
    }


def _default_desktop_context_options() -> dict:
    """桌面上下文兜底：当移动端命中完整登录页时使用。"""
    return {
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "viewport": {"width": 1366, "height": 768},
        "device_scale_factor": 1,
        "is_mobile": False,
        "has_touch": False,
        "locale": "zh-CN",
        "timezone_id": "Asia/Shanghai",
        "permissions": ["geolocation"],
        "geolocation": {"longitude": 121.4737, "latitude": 31.2304},
        "color_scheme": "light",
    }


def _clean_kwargs(options: dict) -> dict:
    return {k: v for k, v in options.items() if v is not None}


def _looks_like_mobile(ua: str) -> Optional[bool]:
    if not ua:
        return None
    ua_lower = ua.lower()
    if "mobile" in ua_lower or "android" in ua_lower or "iphone" in ua_lower:
        return True
    if "windows" in ua_lower or "macintosh" in ua_lower:
        return False
    return None


def _get_snapshot_user_agent(snapshot: dict) -> Optional[str]:
    if not snapshot:
        return None
    env = snapshot.get("env") or {}
    headers = snapshot.get("headers") or {}
    navigator = env.get("navigator") or {}
    return headers.get("User-Agent") or headers.get("user-agent") or navigator.get("userAgent")


def _should_use_snapshot_env(snapshot: dict) -> bool:
    ua = _get_snapshot_user_agent(snapshot)
    mobile_flag = _looks_like_mobile(ua or "")
    return mobile_flag is not False


def _build_mobile_first_context_overrides(snapshot: dict, allow_device_overrides: bool) -> dict:
    env = snapshot.get("env") or {}
    headers = snapshot.get("headers") or {}
    navigator = env.get("navigator") or {}
    screen = env.get("screen") or {}
    intl = env.get("intl") or {}

    overrides = {}
    ua = _get_snapshot_user_agent(snapshot)
    if allow_device_overrides and ua:
        overrides["user_agent"] = ua

    accept_language = headers.get("Accept-Language") or headers.get("accept-language")
    locale = None
    if accept_language:
        locale = accept_language.split(",")[0].strip()
    elif navigator.get("language"):
        locale = navigator["language"]
    if locale:
        overrides["locale"] = locale

    tz = intl.get("timeZone")
    if tz:
        overrides["timezone_id"] = tz

    if allow_device_overrides:
        width = screen.get("width")
        height = screen.get("height")
        if isinstance(width, (int, float)) and isinstance(height, (int, float)):
            overrides["viewport"] = {"width": int(width), "height": int(height)}

        dpr = screen.get("devicePixelRatio")
        if isinstance(dpr, (int, float)):
            overrides["device_scale_factor"] = float(dpr)

        touch_points = navigator.get("maxTouchPoints")
        if isinstance(touch_points, (int, float)):
            overrides["has_touch"] = touch_points > 0

        mobile_flag = _looks_like_mobile(ua or "")
        if mobile_flag is not None:
            overrides["is_mobile"] = mobile_flag

    return _clean_kwargs(overrides)


def _filter_headers_for_mobile_first(headers: dict, allow_ua_headers: bool) -> dict:
    if allow_ua_headers:
        return headers
    drop_keys = {"user-agent", "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform"}
    return {key: value for key, value in headers.items() if key.lower() not in drop_keys}


def _build_mobile_init_script(snapshot: Optional[dict]) -> str:
    snapshot_env = (snapshot or {}).get("env") or {}
    navigator = snapshot_env.get("navigator") or {}
    screen = snapshot_env.get("screen") or {}
    intl = snapshot_env.get("intl") or {}
    use_snapshot_env = _should_use_snapshot_env(snapshot or {})

    payload = {
        "useSnapshot": bool(use_snapshot_env),
        "navigator": {
            "platform": navigator.get("platform"),
            "language": navigator.get("language"),
            "languages": navigator.get("languages"),
            "hardwareConcurrency": navigator.get("hardwareConcurrency"),
            "deviceMemory": navigator.get("deviceMemory"),
            "maxTouchPoints": navigator.get("maxTouchPoints"),
            "doNotTrack": navigator.get("doNotTrack"),
            "userAgentData": navigator.get("userAgentData"),
        },
        "screen": {
            "width": screen.get("width"),
            "height": screen.get("height"),
            "devicePixelRatio": screen.get("devicePixelRatio"),
            "colorDepth": screen.get("colorDepth"),
            "pixelDepth": screen.get("pixelDepth"),
        },
        "intl": {
            "timeZone": intl.get("timeZone"),
            "locale": intl.get("locale"),
        },
    }

    payload_json = json.dumps(payload, ensure_ascii=False)

    return f"""
        // 移除webdriver标识
        Object.defineProperty(navigator, 'webdriver', {{get: () => undefined}});

        // 模拟真实移动设备的navigator属性
        Object.defineProperty(navigator, 'plugins', {{get: () => [1, 2, 3, 4, 5]}});
        Object.defineProperty(navigator, 'languages', {{get: () => ['zh-CN', 'zh', 'en-US', 'en']}});

        // 添加chrome对象
        window.chrome = {{runtime: {{}}, loadTimes: function() {{}}, csi: function() {{}}}};

        // 模拟触摸支持
        Object.defineProperty(navigator, 'maxTouchPoints', {{get: () => 5}});

        // 覆盖permissions查询，避免暴露自动化
        const originalQuery = window.navigator.permissions.query;
        window.navigator.permissions.query = (parameters) => (
            parameters.name === 'notifications' ?
                Promise.resolve({{state: Notification.permission}}) :
                originalQuery(parameters)
        );

        // 优先模拟移动端，再按快照补充环境细节
        const snapshot = {payload_json};
        if (snapshot && snapshot.useSnapshot) {{
            const nav = snapshot.navigator || {{}};
            if (nav.languages) {{
                Object.defineProperty(navigator, 'languages', {{get: () => nav.languages}});
            }}
            if (nav.language) {{
                Object.defineProperty(navigator, 'language', {{get: () => nav.language}});
            }}
            if (nav.platform) {{
                Object.defineProperty(navigator, 'platform', {{get: () => nav.platform}});
            }}
            if (typeof nav.hardwareConcurrency === 'number') {{
                Object.defineProperty(navigator, 'hardwareConcurrency', {{get: () => nav.hardwareConcurrency}});
            }}
            if (typeof nav.deviceMemory === 'number') {{
                Object.defineProperty(navigator, 'deviceMemory', {{get: () => nav.deviceMemory}});
            }}
            if (typeof nav.maxTouchPoints === 'number') {{
                Object.defineProperty(navigator, 'maxTouchPoints', {{get: () => nav.maxTouchPoints}});
            }}
            if (nav.doNotTrack !== undefined && nav.doNotTrack !== null) {{
                Object.defineProperty(navigator, 'doNotTrack', {{get: () => nav.doNotTrack}});
            }}
            if (nav.userAgentData) {{
                Object.defineProperty(navigator, 'userAgentData', {{get: () => nav.userAgentData}});
            }}

            const scr = snapshot.screen || {{}};
            if (typeof scr.width === 'number') {{
                Object.defineProperty(screen, 'width', {{get: () => scr.width}});
            }}
            if (typeof scr.height === 'number') {{
                Object.defineProperty(screen, 'height', {{get: () => scr.height}});
            }}
            if (typeof scr.devicePixelRatio === 'number') {{
                Object.defineProperty(screen, 'devicePixelRatio', {{get: () => scr.devicePixelRatio}});
            }}
            if (typeof scr.colorDepth === 'number') {{
                Object.defineProperty(screen, 'colorDepth', {{get: () => scr.colorDepth}});
            }}
            if (typeof scr.pixelDepth === 'number') {{
                Object.defineProperty(screen, 'pixelDepth', {{get: () => scr.pixelDepth}});
            }}
        }}
    """


COOKIE_ALLOWED_DOMAINS = ("goofish.com",)

def _normalize_same_site_value(raw_value):
    if raw_value is None:
        return "Lax"
    if isinstance(raw_value, str):
        value = raw_value.strip().lower()
        if value in ("none", "lax", "strict"):
            return value.capitalize() if value != "none" else "None"
    return "Lax"

def _is_allowed_cookie_domain(domain: str) -> bool:
    if not domain:
        return False
    domain = domain.lstrip(".").lower()
    for allowed in COOKIE_ALLOWED_DOMAINS:
        allowed_domain = allowed.lstrip(".").lower()
        if domain == allowed_domain or domain.endswith(f".{allowed_domain}"):
            return True
    return False

def _filter_cookies_for_state(raw_cookies):
    """过滤并标准化Cookie，避免混入无关数据。"""
    cleaned_map = {}
    for cookie in raw_cookies or []:
        name = str(cookie.get("name", "")).strip()
        value = cookie.get("value")
        domain = cookie.get("domain", "")
        if not name or value in (None, ""):
            continue
        if not _is_allowed_cookie_domain(domain):
            continue
        expires = cookie.get("expires")
        if not isinstance(expires, (int, float)):
            expires = -1
        clean_cookie = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": cookie.get("path", "/"),
            "expires": expires,
            "httpOnly": bool(cookie.get("httpOnly")),
            "secure": bool(cookie.get("secure")),
            "sameSite": _normalize_same_site_value(cookie.get("sameSite")),
        }
        key = (clean_cookie["name"], clean_cookie["domain"], clean_cookie["path"])
        existing = cleaned_map.get(key)
        if not existing or (existing.get("expires", 0) or 0) < (clean_cookie.get("expires", 0) or 0):
            cleaned_map[key] = clean_cookie
    cleaned_list = list(cleaned_map.values())
    cleaned_list.sort(key=lambda item: (item.get("domain", ""), item.get("name", ""), item.get("path", "")))
    return cleaned_list

def _cookie_fingerprint(cookies) -> str:
    payload = json.dumps(
        [
            {
                "name": cookie.get("name"),
                "value": cookie.get("value"),
                "domain": cookie.get("domain"),
                "path": cookie.get("path"),
                "expires": cookie.get("expires"),
            }
            for cookie in cookies
        ],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()

def _load_account_state(state_file_path: Optional[str]) -> dict:
    if not state_file_path or not os.path.exists(state_file_path):
        return {}
    try:
        with open(state_file_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"LOG: 读取账号状态文件失败: {e}")
        return {}

def _save_account_state(state_file_path: str, state_data: dict) -> bool:
    try:
        with open(state_file_path, "w", encoding="utf-8") as f:
            json.dump(state_data, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        print(f"LOG: 写入账号状态文件失败: {e}")
        return False


def _parse_storage_cookies(raw_cookies: Any) -> list:
    """解析存储层返回的 cookies，兼容 list/JSON字符串/dict 三种结构。"""
    if raw_cookies is None:
        return []
    if isinstance(raw_cookies, list):
        return raw_cookies
    if isinstance(raw_cookies, str):
        try:
            loaded = json.loads(raw_cookies)
            if isinstance(loaded, list):
                return loaded
            if isinstance(loaded, dict):
                value = loaded.get("cookies", [])
                return value if isinstance(value, list) else []
        except Exception:
            return []
    if isinstance(raw_cookies, dict):
        value = raw_cookies.get("cookies", [])
        return value if isinstance(value, list) else []
    return []


def _parse_storage_account_snapshot(account_data: Dict[str, Any]) -> dict:
    """从数据库账号记录还原完整浏览器快照，兼容旧版仅 cookies 的存储。"""
    if not isinstance(account_data, dict):
        return {"cookies": []}

    raw_cookies = account_data.get("cookies")
    snapshot: Dict[str, Any] = {}

    if isinstance(raw_cookies, str):
        try:
            loaded = json.loads(raw_cookies)
            if isinstance(loaded, dict):
                snapshot.update(loaded)
            elif isinstance(loaded, list):
                snapshot["cookies"] = loaded
        except Exception:
            snapshot["cookies"] = []
    elif isinstance(raw_cookies, dict):
        snapshot.update(raw_cookies)
    elif isinstance(raw_cookies, list):
        snapshot["cookies"] = raw_cookies

    if not isinstance(snapshot.get("cookies"), list):
        snapshot["cookies"] = _parse_storage_cookies(raw_cookies)

    for key in ("env", "headers", "page", "storage", "origins"):
        if key not in snapshot and account_data.get(key) is not None:
            snapshot[key] = account_data.get(key)

    return snapshot


def _is_cookie_valid_for_task(cookies: list, current_time: float) -> bool:
    """预检登录会话 Cookie；真正登录状态还需在采集页面确认。"""
    from src.xianyu_login import has_session_cookies
    return has_session_cookies(cookies, current_time)

async def refresh_account_cookies(context, state_file_path: str, last_fingerprint: Optional[str],
                                  account_name: Optional[str], task_name: Optional[str]) -> Optional[str]:
    """每处理一个商品尝试刷新Cookie，仅在发生变化时落盘。"""
    try:
        storage_state = await context.storage_state()
    except Exception as e:
        print(f"LOG: 获取运行中Cookie失败: {e}")
        return last_fingerprint

    filtered_cookies = _filter_cookies_for_state(storage_state.get("cookies", []))
    fingerprint = _cookie_fingerprint(filtered_cookies)
    if last_fingerprint and fingerprint == last_fingerprint:
        return last_fingerprint

    state_data = _load_account_state(state_file_path)
    state_data["cookies"] = filtered_cookies
    state_data["last_cookie_refresh_at"] = datetime.now().isoformat()

    if _save_account_state(state_file_path, state_data):
        if account_name:
            log_time(f"[Cookie刷新] 账号 {account_name} 的Cookie已写回", task_name=task_name)
    return fingerprint


# 统计数据存储目录
_portable_runtime_paths = get_portable_runtime_paths()
STATS_DIR = str(
    _portable_runtime_paths.data_path("state", "task_stats")
    if _portable_runtime_paths is not None
    else "task_stats"
)
os.makedirs(STATS_DIR, exist_ok=True)

def get_task_stats_file(task_name):
    """获取任务统计数据文件名"""
    safe_task_name = "".join(c for c in task_name if c.isalnum() or c in "_-")
    return os.path.join(STATS_DIR, f"{safe_task_name}_stats.json")

def save_task_stats(task_name, processed_count, recommended_count):
    """保存任务统计数据到文件"""
    stats_file = get_task_stats_file(task_name)
    try:
        stats_data = {
            "processed_count": processed_count,
            "recommended_count": recommended_count,
            "timestamp": datetime.now().isoformat()
        }
        with open(stats_file, 'w', encoding='utf-8') as f:
            json.dump(stats_data, f, ensure_ascii=False)
        return True
    except Exception as e:
        print(f"保存任务统计数据失败: {e}")
        return False

def get_task_stats(task_name):
    """从文件中获取任务统计数据"""
    stats_file = get_task_stats_file(task_name)
    try:
        if os.path.exists(stats_file):
            with open(stats_file, 'r', encoding='utf-8') as f:
                stats_data = json.load(f)
            return stats_data["processed_count"], stats_data["recommended_count"]
    except Exception as e:
        print(f"读取任务统计数据失败: {e}")
    return 0, 0

def delete_task_stats_file(task_name):
    """删除任务统计数据文件"""
    stats_file = get_task_stats_file(task_name)
    try:
        if os.path.exists(stats_file):
            os.remove(stats_file)
        return True
    except Exception as e:
        print(f"删除任务统计数据文件失败: {e}")
    return False


def record_risk_control(account_name: Optional[str], reason: str, task_name: Optional[str] = None) -> None:
    if not account_name:
        return
    state_dir = str(_portable_runtime_paths.data_path("state")) if _portable_runtime_paths is not None else "state"
    state_file_path = os.path.join(state_dir, f"{account_name}.json")
    if not os.path.exists(state_file_path):
        return
    try:
        with open(state_file_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        data["risk_control_count"] = data.get("risk_control_count", 0) + 1
        history = data.get("risk_control_history", [])
        history.append({
            "timestamp": datetime.now().isoformat(),
            "reason": reason,
            "task_name": task_name
        })
        data["risk_control_history"] = history[-50:]
        with open(state_file_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print(f"LOG: 账号 {account_name} 触发风控：{reason}（任务：{task_name or '未知'}）")
    except Exception as e:
        print(f"LOG: 记录风控次数失败: {e}")


class MonitorWindowError(RuntimeError):
    """采集浏览器窗口无法按要求隐藏或显示。"""


async def _set_monitor_window_state(page, window_state: str, task_name: Optional[str]) -> None:
    """仅控制当前 Playwright 页面所在的 Chromium 窗口。"""
    session = await page.context.new_cdp_session(page)
    try:
        window = await session.send("Browser.getWindowForTarget")
        window_id = window["windowId"]
        await session.send("Browser.setWindowBounds", {
            "windowId": window_id,
            "bounds": {"windowState": window_state},
        })
        if window_state == "normal":
            # 隐藏模式从屏幕外创建窗口；风控时再把原窗口移回可见区域。
            await session.send("Browser.setWindowBounds", {
                "windowId": window_id,
                "bounds": {"left": 40, "top": 40},
            })
        bounds = await session.send("Browser.getWindowBounds", {"windowId": window_id})
        if bounds.get("bounds", {}).get("windowState") != window_state:
            raise MonitorWindowError(f"浏览器窗口未切换到 {window_state} 状态")
        if window_state == "normal" and (
            bounds.get("bounds", {}).get("left", -1) < 0
            or bounds.get("bounds", {}).get("top", -1) < 0
        ):
            raise MonitorWindowError("验证窗口仍在屏幕外")
    finally:
        try:
            await session.detach()
        except Exception as e:
            log_time(f"释放浏览器窗口控制会话失败: {e}", task_name=task_name or "", level="warning")
    if window_state == "normal":
        await page.bring_to_front()


async def _new_monitor_page(context, hide_window: bool, task_name: Optional[str]):
    """新页面在访问站点前先隐藏，失败时不留下可见空窗口。"""
    try:
        page = await context.new_page()
    except Exception as e:
        if hide_window:
            raise MonitorWindowError("无法创建隐藏的采集页面，已停止本次任务") from e
        raise
    if hide_window:
        try:
            await _set_monitor_window_state(page, "minimized", task_name)
        except Exception as e:
            try:
                await page.close()
            except Exception as close_error:
                log_time(f"关闭未隐藏的浏览器页面失败: {close_error}", task_name=task_name or "", level="warning")
            raise MonitorWindowError("无法隐藏新建采集页面，已停止本次任务") from e
    return page


async def _wait_for_manual_risk_verification(
    playwright, source_context, source_page, launch_kwargs: dict,
    context_kwargs: dict, init_script: str, task_name: Optional[str],
    headless_mode: bool, hidden_headed_mode: bool = False, window_control=None,
) -> Optional[dict]:
    """风控时暂停抓取，等待用户关闭验证窗口。"""
    task_label = task_name or ""
    log_time(
        "检测到风控，抓取任务已暂停。请在浏览器中完成人工验证后手动关闭窗口。",
        task_name=task_label, level="warning",
    )
    if not headless_mode:
        if window_control is not None:
            window_control.verification_page = source_page
        if hidden_headed_mode:
            try:
                await _set_monitor_window_state(source_page, "normal", task_name)
            except Exception as e:
                log_time(f"显示原验证页面失败: {e}", task_name=task_label, level="error")
                raise MonitorWindowError("无法显示原验证页面，已停止本次任务") from e
            log_time("原采集页面已显示，等待手动关闭窗口。", task_name=task_label)
        latest_state = None
        try:
            latest_state = await source_context.storage_state()
        except Exception as e:
            log_time(f"读取验证前会话失败，窗口仍等待手动关闭: {e}", task_name=task_label, level="warning")
        snapshot_error_logged = latest_state is None
        while not source_page.is_closed():
            try:
                latest_state = await source_context.storage_state()
                snapshot_error_logged = False
            except Exception as e:
                if not source_page.is_closed() and not snapshot_error_logged:
                    log_time(f"读取人工验证会话失败: {e}", task_name=task_label, level="warning")
                    snapshot_error_logged = True
            await asyncio.sleep(1)
        try:
            latest_state = await source_context.storage_state()
        except Exception:
            pass  # 浏览器关闭后保留轮询取得的最后一份会话。
        return latest_state

    try:
        current_state = await source_context.storage_state()
        source_url = source_page.url
        parsed_url = urlparse(source_url)
        host = parsed_url.hostname
        target_url = (
            source_url if parsed_url.scheme == "https"
            and host and (host == "goofish.com" or host.endswith(".goofish.com"))
            else "https://www.goofish.com/"
        )
        visible_browser = await playwright.chromium.launch(headless=False, **launch_kwargs)
    except Exception as e:
        log_time(f"启动人工验证窗口失败: {e}", task_name=task_label, level="error")
        return None

    latest_state = current_state
    try:
        visible_context = await visible_browser.new_context(
            storage_state=current_state, **context_kwargs
        )
        await visible_context.add_init_script(init_script)
        visible_page = await visible_context.new_page()
        if window_control is not None:
            window_control.verification_page = visible_page
        try:
            await visible_page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            log_time(
                f"验证窗口打开页面失败，可在窗口中手动访问: {e}",
                task_name=task_label, level="warning",
            )
        while any(not page.is_closed() for page in visible_context.pages):
            try:
                latest_state = await visible_context.storage_state()
            except Exception as e:
                log_time(f"读取人工验证会话失败: {e}", task_name=task_label, level="warning")
                break
            await asyncio.sleep(1)
        try:
            latest_state = await visible_context.storage_state()
        except Exception:
            pass  # 窗口关闭过程中读取失败时，保留轮询阶段取得的最后一份会话。
    except Exception as e:
        log_time(f"人工验证窗口运行失败: {e}", task_name=task_label, level="error")
    finally:
        try:
            await visible_browser.close()
        except Exception as e:
            log_time(f"关闭人工验证浏览器失败: {e}", task_name=task_label, level="warning")
    return latest_state


def _goofish_origins(raw_origins) -> list:
    """只保存闲鱼站点的页面存储，避免带入人工访问的其他站点。"""
    origins = []
    for item in raw_origins if isinstance(raw_origins, list) else []:
        if not isinstance(item, dict):
            continue
        parsed = urlparse(str(item.get("origin") or ""))
        host = parsed.hostname
        if parsed.scheme == "https" and host and (host == "goofish.com" or host.endswith(".goofish.com")):
            origins.append(item)
    return origins


def _replace_goofish_origins(existing_origins, verified_origins) -> list:
    """更新闲鱼页面存储，同时保留账号原有的其他站点存储。"""
    existing = existing_origins if isinstance(existing_origins, list) else []
    preserved = [
        item for item in existing if isinstance(item, dict) and not _goofish_origins([item])
    ]
    return preserved + verified_origins


def _save_manual_verification_cookies(
    verified_state: Optional[dict], original_snapshot: Optional[dict],
    owner_id: Optional[str], account_id: Optional[str], owner_storage,
    state_file_path: Optional[str], task_name: Optional[str],
) -> None:
    """同一账号的有效会话发生变化时写回登录状态。"""
    if not isinstance(verified_state, dict):
        return
    task_label = task_name or ""
    try:
        cookies = _filter_cookies_for_state(verified_state.get("cookies", []))
        if not _is_cookie_valid_for_task(cookies, datetime.now().timestamp()):
            log_time(
                "验证窗口未取得有效登录 Cookie，原账号状态保持不变。",
                task_name=task_label, level="warning",
            )
            return
        previous = _filter_cookies_for_state((original_snapshot or {}).get("cookies", []))
        previous_origins = _goofish_origins((original_snapshot or {}).get("origins"))
        origins = (
            _goofish_origins(verified_state["origins"])
            if isinstance(verified_state.get("origins"), list) else previous_origins
        )
        if (_cookie_fingerprint(cookies) == _cookie_fingerprint(previous)
                and json.dumps(origins, sort_keys=True) == json.dumps(previous_origins, sort_keys=True)):
            log_time(
                "验证后的会话状态没有变化；如仍需验证，请确认账号后重新登录。",
                task_name=task_label,
            )
            return
        if owner_id and account_id and owner_storage is not None:
            accounts = owner_storage.get_user_platform_accounts(owner_id) or []
            account = next(
                (item for item in accounts if str(item.get("id")) == str(account_id)),
                None,
            )
            if account is None:
                raise RuntimeError("原账号已不存在，拒绝写入验证会话")
            snapshot = _parse_storage_account_snapshot(account)
            snapshot["cookies"] = cookies
            snapshot["origins"] = _replace_goofish_origins(snapshot.get("origins") or [], origins)
            saved = owner_storage.update_platform_account_cookies(
                str(account_id), owner_id, json.dumps(snapshot, ensure_ascii=False),
            )
            if not saved:
                raise RuntimeError("数据库未确认账号会话已保存")
        elif state_file_path:
            snapshot = _load_account_state(state_file_path)
            if not snapshot:
                raise RuntimeError("原账号状态文件不存在，拒绝覆盖")
            snapshot["cookies"] = cookies
            snapshot["origins"] = _replace_goofish_origins(snapshot.get("origins") or [], origins)
            if not _save_account_state(state_file_path, snapshot):
                raise RuntimeError("账号状态文件写入失败")
        else:
            raise RuntimeError("缺少账号保存信息，拒绝写入验证会话")
        log_time(
            "人工验证后的会话已保存到原账号，后续任务仍使用原窗口设置。",
            task_name=task_label,
        )
    except Exception as e:
        log_time(f"保存人工验证会话失败: {e}", task_name=task_label, level="error")


async def fetch_user_profile(context, user_id: str, hide_window: bool = False,
                             task_name: Optional[str] = None) -> dict:
    """
    【新版】访问指定用户的个人主页，按顺序采集其摘要信息、商品列表和最多80条评价。
    """
    print(f"   -> 开始采集用户ID: {user_id} 的完整信息...")
    profile_data = {}
    page = await _new_monitor_page(context, hide_window, task_name)

    # 为各项异步任务准备Future和数据容器
    head_api_future = asyncio.get_event_loop().create_future()

    item_page_received = asyncio.Event()
    item_response_error = None
    max_ratings = 80
    max_idle_rating_scrolls = 2
    rating_page_timeout = 8
    item_page_timeout = 30
    item_collection_timeout = 300

    all_items, all_ratings = [], []
    stop_item_scrolling, stop_rating_scrolling = asyncio.Event(), asyncio.Event()
    rating_page_received = asyncio.Event()
    seen_rating_ids = set()
    rating_stop_reason = None
    rating_response_error = None

    async def handle_response(response: Response):
        nonlocal item_response_error, rating_stop_reason, rating_response_error

        # 捕获头部摘要API
        if "mtop.idle.web.user.page.head" in response.url and not head_api_future.done():
            try:
                head_api_future.set_result(await response.json())
                print(f"      [API捕获] 用户头部信息... 成功")
            except Exception as e:
                if not head_api_future.done(): head_api_future.set_exception(e)

        # 捕获商品列表API
        elif "mtop.idle.web.xyh.item.list" in response.url:
            try:
                data = await response.json()
                item_data = data.get('data', {})
                all_items.extend(item_data.get('cardList', []))
                print(f"      [API捕获] 商品列表... 当前已捕获 {len(all_items)} 件")
                item_page_received.set()
                if not item_data.get('nextPage', True):
                    stop_item_scrolling.set()
            except Exception as e:
                item_response_error = type(e).__name__
                item_page_received.set()
                stop_item_scrolling.set()
                print(f"      [API错误] 商品列表响应解析失败（{item_response_error}）。")

        # 捕获评价列表API
        elif "mtop.idle.web.trade.rate.list" in response.url:
            try:
                data = await response.json()
                rating_data = data.get('data', {})
                for card in rating_data.get('cardList', []):
                    if len(all_ratings) >= max_ratings:
                        break

                    card_data = card.get('cardData', {}) if isinstance(card, dict) else {}
                    rate_id = card_data.get('rateId') if isinstance(card_data, dict) else None
                    if rate_id is not None:
                        rate_key = str(rate_id)
                        if rate_key in seen_rating_ids:
                            continue
                        seen_rating_ids.add(rate_key)
                    all_ratings.append(card)

                print(f"      [API捕获] 评价列表... 当前已捕获 {len(all_ratings)} 条")
                if len(all_ratings) >= max_ratings:
                    rating_stop_reason = "limit_reached"
                    print(f"      [采集限制] 评价已达到 {max_ratings} 条上限，停止追踪后续评价。")
                    stop_rating_scrolling.set()
                elif not rating_data.get('nextPage', True):
                    rating_stop_reason = "no_next_page"
                    stop_rating_scrolling.set()
                rating_page_received.set()
            except Exception as e:
                rating_response_error = type(e).__name__
                rating_stop_reason = "response_error"
                print(f"      [API错误] 评价列表响应解析失败（{rating_response_error}）。")
                stop_rating_scrolling.set()
                rating_page_received.set()

    page.on("response", handle_response)

    try:
        # --- 任务1: 导航并采集头部信息 ---
        await page.goto(f"https://www.goofish.com/personal?userId={user_id}", wait_until="domcontentloaded", timeout=20000)
        head_data = await asyncio.wait_for(head_api_future, timeout=15)
        profile_data = await parse_user_head_data(head_data)

        # --- 任务2: 滚动加载所有商品 (默认页面) ---
        print("      [采集阶段] 开始采集该用户的商品列表...")
        item_collection_started = asyncio.get_running_loop().time()
        item_collection_fused = False
        try:
            await asyncio.wait_for(item_page_received.wait(), timeout=item_page_timeout)
        except asyncio.TimeoutError:
            item_collection_fused = True
            print(
                f"      [商品列表熔断] 等待首个商品分页超过 {item_page_timeout} 秒，"
                "未能确认列表完整。"
            )

        if item_response_error:
            print(
                f"      [商品列表未确认完整] 响应解析失败（{item_response_error}），"
                f"已采集 {len(all_items)} 件。"
            )

        while not stop_item_scrolling.is_set() and not item_collection_fused:
            remaining_time = item_collection_timeout - (
                asyncio.get_running_loop().time() - item_collection_started
            )
            if remaining_time <= 0:
                print(
                    f"      [商品列表熔断] 采集超过 {item_collection_timeout} 秒，"
                    f"已采集 {len(all_items)} 件，列表未确认完整。"
                )
                break

            item_page_received.clear()
            await page.evaluate('window.scrollTo(0, document.body.scrollHeight)')
            try:
                await asyncio.wait_for(
                    item_page_received.wait(),
                    timeout=min(item_page_timeout, remaining_time),
                )
            except asyncio.TimeoutError:
                elapsed_time = asyncio.get_running_loop().time() - item_collection_started
                if remaining_time <= item_page_timeout or elapsed_time >= item_collection_timeout:
                    print(
                        f"      [商品列表熔断] 采集超过 {item_collection_timeout} 秒，"
                        f"已采集 {len(all_items)} 件，列表未确认完整。"
                    )
                else:
                    print(
                        f"      [商品列表熔断] 连续 {item_page_timeout} 秒未收到新分页，"
                        f"已采集 {len(all_items)} 件，列表未确认完整。"
                    )
                break

            if item_response_error:
                print(
                    f"      [商品列表未确认完整] 响应解析失败（{item_response_error}），"
                    f"已采集 {len(all_items)} 件。"
                )
                break

        if stop_item_scrolling.is_set() and not item_response_error:
            print(f"      [商品采集完成] 接口已确认没有下一页，共采集 {len(all_items)} 件。")
        profile_data["卖家发布的商品列表"] = await _parse_user_items_data(all_items)

        # --- 任务3: 点击并采集所有评价 ---
        print("      [采集阶段] 开始采集该用户的评价列表...")
        rating_tab_locator = page.locator("//div[text()='信用及评价']/ancestor::li")
        if await rating_tab_locator.count() > 0:
            await rating_tab_locator.click()
            await random_sleep(3, 5) # 等待第一页评价API完成

            idle_rating_scrolls = 0
            while not stop_rating_scrolling.is_set():
                rating_page_received.clear()
                ratings_before_scroll = len(all_ratings)
                await page.evaluate('window.scrollTo(0, document.body.scrollHeight)')
                try:
                    await asyncio.wait_for(rating_page_received.wait(), timeout=rating_page_timeout)
                except asyncio.TimeoutError:
                    idle_rating_scrolls += 1
                    if idle_rating_scrolls >= max_idle_rating_scrolls:
                        rating_stop_reason = "idle_timeout"
                        print(
                            f"      [评价列表未确认完整] 连续 {idle_rating_scrolls} 次滚动未收到新评价，"
                            f"当前已采集 {len(all_ratings)} 条。"
                        )
                        break
                    print(
                        f"      [评价列表等待] 滚动后 {rating_page_timeout} 秒未收到新评价，"
                        "将再次尝试滚动。"
                    )
                    continue

                if rating_response_error:
                    break
                if stop_rating_scrolling.is_set():
                    break

                if len(all_ratings) > ratings_before_scroll:
                    idle_rating_scrolls = 0
                    await random_sleep(1, 2)  # 等待新一页渲染后再滚动触发下一页
                else:
                    idle_rating_scrolls += 1
                    if idle_rating_scrolls >= max_idle_rating_scrolls:
                        rating_stop_reason = "no_new_data"
                        print(
                            f"      [评价列表未确认完整] 连续 {idle_rating_scrolls} 次响应没有新增评价，"
                            f"当前已采集 {len(all_ratings)} 条。"
                        )
                        break

            if rating_stop_reason == "no_next_page":
                print(f"      [评价采集完成] 接口已确认没有下一页，共采集 {len(all_ratings)} 条。")
            elif rating_stop_reason == "limit_reached":
                print(f"      [评价采集完成] 已达到 {max_ratings} 条上限。")
            elif rating_stop_reason == "response_error":
                print(f"      [评价列表未确认完整] 响应解析失败（{rating_response_error}），已采集 {len(all_ratings)} 条。")

            profile_data['卖家收到的评价列表'] = await parse_ratings_data(all_ratings)
            reputation_stats = await calculate_reputation_from_ratings(all_ratings)
            profile_data.update(reputation_stats)
        else:
            print("      [警告] 未找到评价选项卡，跳过评价采集。")

    except Exception as e:
        print(f"   [错误] 采集用户 {user_id} 信息时发生错误: {e}")
    finally:
        page.remove_listener("response", handle_response)
        await page.close()
        print(f"   -> 用户 {user_id} 信息采集完成。")

    return profile_data


async def _detect_passport_page_state(page) -> str:
    """识别 passport 页面状态：quick_entry/full_login/none/passport_unknown。"""
    current_url = page.url or ""
    quick_entry_btn = page.locator("text=快速进入").first

    try:
        if await quick_entry_btn.count():
            await quick_entry_btn.wait_for(state="visible", timeout=1200)
            return "quick_entry"
    except PlaywrightTimeoutError:
        pass
    except Exception:
        pass

    if "passport.goofish.com" not in current_url:
        return "none"

    # mini_login 是完整登录页入口；同时兼容页面文案判断。
    if "mini_login" in current_url:
        return "full_login"

    full_login_locators = [
        page.locator("text=请输入手机号").first,
        page.locator("text=获取验证码").first,
        page.locator("text=账号密码登录").first,
        page.locator("input[placeholder*='手机号']").first,
    ]
    for locator in full_login_locators:
        try:
            if await locator.count():
                return "full_login"
        except Exception:
            continue
    return "passport_unknown"


async def _try_passport_quick_entry(page, task_name: str) -> str:
    """仅在“快速进入”确认页执行点击，返回 handled/full_login/none/passport_unknown。"""
    try:
        page_state = await _detect_passport_page_state(page)
        if page_state != "quick_entry":
            return page_state

        log_time("检测到登录确认页，准备点击“快速进入”...", task_name=task_name)
        await random_sleep(1, 3)
        quick_entry_btn = page.locator("text=快速进入").first
        try:
            await quick_entry_btn.click(timeout=5000)
        except PlaywrightTimeoutError:
            # 按钮可能短暂不可点，退化为坐标点击兜底
            box = await quick_entry_btn.bounding_box()
            if box:
                await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        await page.wait_for_load_state("domcontentloaded", timeout=20000)
        await random_sleep(1, 2)
        log_time("已尝试通过“快速进入”返回站点，继续原流程...", task_name=task_name)
        return "handled"
    except Exception as e:
        print(f"LOG: 处理登录确认页时出错（忽略继续）：{e}")
        return "passport_unknown"


def _build_cookie_only_storage_state(snapshot_data: Optional[dict], state_file_path: Optional[str]):
    """构造仅含 Cookie 的 storage_state，避免把移动端环境参数带入桌面重试。"""
    if isinstance(snapshot_data, dict):
        snapshot_cookies = _filter_cookies_for_state(snapshot_data.get("cookies", []))
        return {"cookies": snapshot_cookies}
    if state_file_path:
        return state_file_path
    return {"cookies": []}


async def _switch_to_desktop_context_once(
    browser,
    context,
    page,
    snapshot_data: Optional[dict],
    state_file_path: Optional[str],
    task_name: str,
    hide_window: bool = False,
):
    """关闭当前上下文并切到桌面上下文，供登录页兜底重试使用。"""
    log_time("检测到完整登录页，切换桌面上下文重试一次...", task_name=task_name)
    try:
        current_state = await context.storage_state()
    except Exception as exc:
        log_time(f"读取当前会话失败，拒绝回退旧快照：{type(exc).__name__}", task_name=task_name, level="error")
        raise XianyuLoginRequired("XIANYU_LOGIN_REQUIRED:无法接续当前闲鱼登录会话，请重新登录。") from exc
    try:
        await page.close()
    except Exception:
        pass
    try:
        await context.close()
    except Exception:
        pass

    desktop_kwargs = _clean_kwargs(_default_desktop_context_options())
    desktop_state = current_state
    new_context = await browser.new_context(storage_state=desktop_state, **desktop_kwargs)
    try:
        new_page = await new_context.new_page()
        if hide_window:
            await _set_monitor_window_state(new_page, "minimized", task_name)
    except Exception as e:
        try:
            await new_context.close()
        except Exception as close_error:
            log_time(f"关闭桌面重试窗口失败: {close_error}", task_name=task_name, level="warning")
        if hide_window:
            raise MonitorWindowError("无法隐藏桌面重试窗口，已停止本次任务") from e
        raise
    return new_context, new_page


@product_scope("采集")
async def fetch_xianyu(task_config: dict, debug_limit: int = 0, bound_account: str = None):
    """
    【核心执行器】
    根据单个任务配置，异步浏览闲鱼商品数据，并对每个新发现的商品进行实时的、独立的AI分析和通知。
    
    Args:
        task_config: 任务配置
        debug_limit: 调试模式下的商品处理限制
    bound_account: 绑定的账号名，如果指定则从 state/{bound_account}.json 加载
    """
    owner_id = (os.getenv("GOOFISH_OWNER_ID") or "").strip() or None
    keyword = task_config['keyword']
    task_name = task_config.get('task_name', keyword)
    try:
        exclusion_settings = KeywordExclusionTaskSettings.model_validate(task_config).model_dump()
    except ValueError as exc:
        log_time(f"排除关键词配置无效，停止任务: {exc}", task_name=task_name, level="error")
        return 0, 0, "INVALID_KEYWORD_EXCLUSION"
    max_pages = task_config.get('max_pages', 1)
    personal_only = task_config.get('personal_only', False)
    min_price = _normalize_price_bound_value(task_config.get('min_price'))
    max_price = _normalize_price_bound_value(task_config.get('max_price'))
    ai_prompt_text = task_config.get('ai_prompt_text', '')
    free_shipping = bool(task_config.get('free_shipping', False))
    inspection_service = bool(task_config.get('inspection_service', False))
    account_assurance = bool(task_config.get('account_assurance', False))
    super_shop = bool(task_config.get('super_shop', False))
    brand_new = bool(task_config.get('brand_new', False))
    from src.visual_filters import VisualFilterSettings
    from src.image_prefilter import (
        PrefilterItemRejected, PrefilterRiskControl, prefilter_analysis, prefilter_page, recognize_product_images,
    )
    visual_settings = VisualFilterSettings.model_validate(task_config).model_dump()
    recommendation_enabled = visual_settings["ai_recommendation_enabled"] and not SKIP_AI_ANALYSIS()
    if os.environ.get("GOOFISH_WORKFLOW_SESSION_ID"):
        recommendation_enabled = False
    strict_selected = bool(task_config.get('strict_selected', False))
    resale = bool(task_config.get('resale', False))
    raw_new_publish = task_config.get('new_publish_option') or ''
    new_publish_option = raw_new_publish.strip()
    no_publish_filter_selected = new_publish_option == '不限'
    if new_publish_option == '__none__':
        new_publish_option = ''
    elif no_publish_filter_selected:
        new_publish_option = ''
    expected_publish_days = PUBLISH_AGE_LIMITS_DAYS.get(new_publish_option) if new_publish_option else None
    raw_price_sort_order = str(task_config.get("price_sort_order") or "").strip().lower()
    price_sort_order = raw_price_sort_order if raw_price_sort_order in {"asc", "desc", "default"} else "desc"
    region_filter = (task_config.get('region') or '').strip()

    processed_item_count = 0
    recommended_item_count = 0
    stop_scraping = False
    end_reason = "完成了全部设置商品分析"
    if owner_id and STORAGE_BACKEND() == "postgres" and not DB_DEDUP_ENABLED():
        log_time("数据库去重开关已关闭；本任务要求持久去重，停止抓取。", task_name=task_name, level="error")
        return processed_item_count, recommended_item_count, "DEDUP_DISABLED"
    db_dedup_enabled = bool(owner_id) and STORAGE_BACKEND() == "postgres" and DB_DEDUP_ENABLED()
    checkpoint_to_jsonl = not (bool(owner_id) and STORAGE_BACKEND() == "postgres")

    processed_item_ids = set()
    jsonl_dir = (
        str(_portable_runtime_paths.data_path("results", "jsonl"))
        if _portable_runtime_paths is not None
        else "jsonl"
    )
    output_filename = os.path.join(jsonl_dir, f"{keyword.replace(' ', '_')}_full_data.jsonl")
    if db_dedup_enabled:
        print("LOG: 已启用数据库去重主路径，启动阶段跳过jsonl历史预加载。")
    elif os.path.exists(output_filename):
        print(f"LOG: 发现已存在文件 {output_filename}，正在加载历史记录以去重...")
        try:
            async with async_jsonl_result_lock(output_filename):
                if os.path.exists(output_filename):
                    with open(output_filename, 'r', encoding='utf-8') as f:
                        for line in f:
                            try:
                                record = json.loads(line)
                                item_id = build_result_dedup_item_id(record)
                                if item_id:
                                    processed_item_ids.add(item_id)
                            except json.JSONDecodeError:
                                print(f"   [警告] 文件中有一行无法解析为JSON，已跳过。")
            print(f"LOG: 加载完成，已记录 {len(processed_item_ids)} 个已处理过的商品。")
        except FileLockTimeout as e:
            log_time(f"等待历史结果文件锁超时，停止任务以避免遗漏去重记录: {e}", task_name=task_name, level="error")
            return processed_item_count, recommended_item_count, "RESULT_HISTORY_LOCK_TIMEOUT"
        except IOError as e:
            print(f"   [警告] 读取历史文件时发生错误: {e}")
    else:
        print(f"LOG: 输出文件 {output_filename} 不存在，将创建新文件。")

    async with async_playwright() as p:
        # 访问策略适配启动参数
        launch_args = [
            '--disable-blink-features=AutomationControlled',
            '--disable-dev-shm-usage',
            '--no-sandbox',
            '--disable-setuid-sandbox',
            '--disable-web-security',
            '--disable-features=IsolateOrigins,site-per-process'
        ]

        launch_kwargs = {"args": launch_args}
        portable_browser = portable_browser_executable()
        if portable_browser is not None:
            launch_kwargs["executable_path"] = str(portable_browser)
        elif LOGIN_IS_EDGE():
            launch_kwargs["channel"] = "msedge"
        elif not RUNNING_IN_DOCKER():
            launch_kwargs["channel"] = "chrome"
        headless_mode = RUN_HEADLESS()
        hidden_headed_mode = False
        try:
            browser = await p.chromium.launch(headless=headless_mode, **launch_kwargs)
        except Exception as e:
            log_time(f"启动采集浏览器失败: {e}", task_name=task_name, level="error")
            return processed_item_count, recommended_item_count, "BROWSER_START_FAILED"

        # 确定要使用的账号快照（多用户模式优先走存储层，本地模式走 state 文件）
        state_file_path: Optional[str] = None
        snapshot_data = None
        selected_account_data = None
        current_account_name = None
        current_time = datetime.now().timestamp()
        owner_storage = None

        if owner_id:
            try:
                from src.storage import get_storage
                owner_storage = get_storage()
            except Exception as e:
                print(f"LOG: 初始化存储层失败，将回退本地 state 文件: {e}")
        use_storage_dedup = bool(db_dedup_enabled and owner_storage is not None)
        if use_storage_dedup:
            try:
                if not owner_storage.processed_history_available():
                    log_time("当前数据库尚未升级独立去重历史，停止任务以避免重复处理。", task_name=task_name, level="error")
                    await browser.close()
                    return processed_item_count, recommended_item_count, "DEDUP_SCHEMA_UPGRADE_REQUIRED"
            except Exception as e:
                log_time(f"核验去重历史失败，停止任务: {e}", task_name=task_name, level="error")
                await browser.close()
                return processed_item_count, recommended_item_count, "DEDUP_STORAGE_UNAVAILABLE"
        if db_dedup_enabled and not use_storage_dedup:
            log_time("数据库去重历史不可用，停止任务以避免重复处理商品。", task_name=task_name, level="error")
            try:
                await browser.close()
            except Exception as e:
                log_time(f"关闭浏览器失败: {e}", task_name=task_name, level="warning")
            return processed_item_count, recommended_item_count, "DEDUP_STORAGE_UNAVAILABLE"

        if owner_id and owner_storage is not None:
            try:
                storage_accounts = owner_storage.get_user_platform_accounts(owner_id) or []
            except Exception as e:
                print(f"LOG: 读取用户账号失败，将回退本地 state 文件: {e}")
                storage_accounts = []

            if bound_account:
                selected_account_data = next(
                    (acc for acc in storage_accounts if str(acc.get("id")) == str(bound_account)),
                    None
                )
                if selected_account_data is None:
                    print("\n==================== 绑定账号不存在 ====================")
                    print(f"未找到绑定账号 '{bound_account}'，任务无法执行。")
                    print("====================================================")
                    await browser.close()
                    return 0, 0, f"NO_ACCOUNT:绑定账号不存在({bound_account})"

                selected_snapshot = _parse_storage_account_snapshot(selected_account_data)
                selected_cookies = _parse_storage_cookies(selected_snapshot.get("cookies"))
                if not _is_cookie_valid_for_task(selected_cookies, current_time):
                    print("\n==================== 绑定账号Cookie无效 ====================")
                    print(f"绑定账号 '{bound_account}' 的Cookie已过期或缺失，任务无法执行。")
                    print("请在账号管理页面更新Cookie后重试。")
                    print("========================================================")
                    await browser.close()
                    return 0, 0, f"NO_VALID_COOKIE:绑定账号Cookie无效({bound_account})"

                snapshot_data = selected_snapshot
                current_account_name = str(
                    selected_account_data.get("display_name")
                    or selected_account_data.get("id")
                    or bound_account
                )
                print(f"LOG: 使用绑定账号 '{current_account_name}' 的数据库快照")

                try:
                    selected_account_data["last_used_at"] = datetime.now().isoformat()
                    owner_storage.save_user_platform_account(owner_id, selected_account_data)
                except Exception as e:
                    print(f"LOG: 更新绑定账号使用时间失败: {e}")
            else:
                available_accounts = []
                valid_accounts = []
                for account_data in storage_accounts:
                    account_id = str(account_data.get("id") or "").strip()
                    if not account_id:
                        continue
                    available_accounts.append(account_data)
                    cookies = _parse_storage_cookies(account_data.get("cookies"))
                    if _is_cookie_valid_for_task(cookies, current_time):
                        valid_accounts.append(account_data)

                if valid_accounts:
                    selected_account_data = random.choice(valid_accounts)
                    selected_snapshot = _parse_storage_account_snapshot(selected_account_data)
                    snapshot_data = selected_snapshot
                    current_account_name = str(
                        selected_account_data.get("display_name")
                        or selected_account_data.get("id")
                        or "unknown_account"
                    )
                    print(f"LOG: 随机选择有效数据库账号 '{current_account_name}'")
                    try:
                        selected_account_data["last_used_at"] = datetime.now().isoformat()
                        owner_storage.save_user_platform_account(owner_id, selected_account_data)
                    except Exception as e:
                        print(f"LOG: 更新数据库账号使用时间失败: {e}")
                elif available_accounts:
                    print("\n==================== 无有效Cookie ====================")
                    print("所有账号的Cookie均已过期，任务无法执行。")
                    print("请在账号管理页面更新Cookie后重试。")
                    print("==================================================")
                    await browser.close()
                    return 0, 0, "NO_VALID_COOKIE:所有账号Cookie已过期"
                else:
                    print("\n==================== 无可用账号 ====================")
                    print("未找到任何可用账号，任务无法执行。")
                    print("请在账号管理页面添加账号后重试。")
                    print("==================================================")
                    await browser.close()
                    return 0, 0, "NO_ACCOUNT:无可用账号"
        elif bound_account:
            state_dir = str(_portable_runtime_paths.data_path("state")) if _portable_runtime_paths is not None else "state"
            state_file_path = os.path.join(state_dir, f"{bound_account}.json")
            current_account_name = bound_account
            print(f"LOG: 使用绑定账号 '{bound_account}' 的状态文件: {state_file_path}")
        else:
            # 本地模式默认随机选择一个有效账号
            state_dir = str(_portable_runtime_paths.data_path("state")) if _portable_runtime_paths is not None else "state"
            available_accounts = []
            valid_accounts = []

            if os.path.exists(state_dir):
                for filename in os.listdir(state_dir):
                    if filename.endswith(".json") and not filename.startswith("_"):
                        account_name = filename[:-5]
                        account_file = os.path.join(state_dir, filename)
                        available_accounts.append(account_name)

                        # 检查账号Cookie是否有效
                        try:
                            with open(account_file, "r", encoding="utf-8") as f:
                                account_data = json.load(f)

                            cookies = account_data.get("cookies", [])
                            if _is_cookie_valid_for_task(cookies, current_time):
                                valid_accounts.append(account_name)
                        except Exception as e:
                            print(f"LOG: 检查账号 {account_name} 有效性时出错: {e}")

            # 优先选择有效账号
            if valid_accounts:
                selected_account = random.choice(valid_accounts)
                state_file_path = os.path.join(state_dir, f"{selected_account}.json")
                current_account_name = selected_account
                print(f"LOG: 随机选择有效账号 '{selected_account}': {state_file_path}")

                # 更新账号最后使用时间
                try:
                    with open(state_file_path, "r", encoding="utf-8") as f:
                        account_data = json.load(f)
                    account_data["last_used_at"] = datetime.now().isoformat()
                    with open(state_file_path, "w", encoding="utf-8") as f:
                        json.dump(account_data, f, indent=2, ensure_ascii=False)
                except Exception as e:
                    print(f"LOG: 更新账号使用时间失败: {e}")

            elif available_accounts:
                # 没有有效账号但有账号存在
                print("\n==================== 无有效Cookie ====================")
                print("所有账号的Cookie均已过期，任务无法执行。")
                print("请在账号管理页面更新Cookie后重试。")
                print("==================================================")

                await browser.close()
                return 0, 0, "NO_VALID_COOKIE:所有账号Cookie已过期"
            else:
                # 没有任何账号
                print("\n==================== 无可用账号 ====================")
                print("未找到任何可用账号，任务无法执行。")
                print("请在账号管理页面添加账号后重试。")
                print("==================================================")

                await browser.close()
                return 0, 0, "NO_ACCOUNT:无可用账号"

        cookie_fingerprint = None
        try:
            if snapshot_data is None and state_file_path and os.path.exists(state_file_path):
                with open(state_file_path, "r", encoding="utf-8") as f:
                    snapshot_data = json.load(f)
            elif snapshot_data is None and state_file_path:
                print(f"警告：登录状态文件不存在: {state_file_path}")
        except Exception as e:
            print(f"警告：读取登录状态文件失败，将使用默认配置: {e}")

        context_kwargs = _default_context_options()
        storage_state_arg = state_file_path if state_file_path else {"cookies": []}

        if isinstance(snapshot_data, dict):
            snapshot_cookies = _filter_cookies_for_state(snapshot_data.get("cookies", []))
            cookie_fingerprint = _cookie_fingerprint(snapshot_cookies) if snapshot_cookies else None
            snapshot_data = snapshot_data.copy()
            snapshot_data["cookies"] = snapshot_cookies
            use_snapshot_env = _should_use_snapshot_env(snapshot_data)
            # 新版扩展导出的增强快照，包含环境和Header
            if any(key in snapshot_data for key in ("env", "headers", "page", "storage")):
                snapshot_source = state_file_path if state_file_path else "storage_account"
                print(f"检测到增强浏览器快照，应用环境参数: {snapshot_source}")
                storage_state_arg = {"cookies": snapshot_cookies, "origins": snapshot_data.get("origins") or []}
                context_kwargs.update(_build_mobile_first_context_overrides(snapshot_data, use_snapshot_env))
                extra_headers = _build_extra_headers(snapshot_data.get("headers"))
                extra_headers = _filter_headers_for_mobile_first(extra_headers, use_snapshot_env)
                if extra_headers:
                    context_kwargs["extra_http_headers"] = extra_headers
            else:
                storage_state_arg = snapshot_data

        context_kwargs = _clean_kwargs(context_kwargs)
        context = await browser.new_context(storage_state=storage_state_arg, **context_kwargs)
        search_diagnostics = SearchDiagnostics(API_URL_PATTERN, keyword, task_name)
        search_diagnostics.attach(context)

        # 增强访问策略适配脚本（移动端优先，按快照补充）
        init_script = _build_mobile_init_script(snapshot_data if isinstance(snapshot_data, dict) else None)
        await context.add_init_script(init_script)
        page = await context.new_page()
        desktop_context_retry_used = False

        from src.monitor_browser_control import MonitorBrowserClient, focus_browser_page, goofish_url

        async def _browser_snapshot():
            if window_control.verification_pending:
                verification_page = window_control.verification_page
                if verification_page is None or verification_page.is_closed():
                    return {"status": "not_ready", "message": "人工验证窗口正在准备，请稍后重试"}
                await focus_browser_page(verification_page)
                return {"status": "focused", "message": "已显示人工验证窗口，任务仍暂停等待验证"}
            live_pages = [candidate for candidate in context.pages if not candidate.is_closed()]
            if not live_pages:
                return {"status": "not_ready", "message": "任务浏览器尚未就绪，请稍后重试"}
            current_page = next((candidate for candidate in reversed(live_pages)
                                 if goofish_url(candidate.url) == candidate.url), live_pages[0])
            return {
                "status": "snapshot",
                "account_key": str((selected_account_data or {}).get("id") or current_account_name or state_file_path or "default"),
                "storage_state": await context.storage_state(),
                "context_options": _clean_kwargs(_default_desktop_context_options()) if desktop_context_retry_used else context_kwargs,
                "init_script": "" if desktop_context_retry_used else init_script,
                "launch_options": launch_kwargs,
                "url": goofish_url(current_page.url),
            }

        window_control = MonitorBrowserClient(_browser_snapshot).start()

        async def _handle_manual_verification(challenge_page):
            window_control.verification_pending = True
            try:
                verified_state = await _wait_for_manual_risk_verification(
                    p, context, challenge_page, launch_kwargs, context_kwargs,
                    init_script, task_name, headless_mode, hidden_headed_mode, window_control,
                )
            finally:
                window_control.verification_page = None
                window_control.verification_pending = False
            _save_manual_verification_cookies(
                verified_state, snapshot_data, owner_id,
                str(selected_account_data.get("id")) if selected_account_data else None,
                owner_storage, state_file_path, task_name,
            )

        try:
            if hidden_headed_mode:
                try:
                    await _set_monitor_window_state(page, "minimized", task_name)
                except Exception as e:
                    raise MonitorWindowError("无法隐藏采集浏览器，已停止本次任务") from e
            # 步骤 0 - 模拟真实用户：先访问首页（重要的访问策略适配措施）
            log_time("步骤 0 - 模拟真实用户访问首页...", task_name=task_name)
            await page.goto("https://www.goofish.com/", wait_until="domcontentloaded", timeout=30000)
            # 手动导入Cookie可能进入passport，区分“快速进入确认页”和“完整登录页”
            passport_result = await _try_passport_quick_entry(page, task_name)
            if passport_result == "full_login" and not desktop_context_retry_used:
                context, page = await _switch_to_desktop_context_once(
                    browser,
                    context,
                    page,
                    snapshot_data,
                    state_file_path,
                    task_name,
                    hide_window=hidden_headed_mode,
                )
                desktop_context_retry_used = True
                search_diagnostics.attach(context)
                await page.goto("https://www.goofish.com/", wait_until="domcontentloaded", timeout=30000)
                passport_result = await _try_passport_quick_entry(page, task_name)
            if passport_result == "full_login":
                await require_page_login(page, task_name)

            log_time("[请求间隔优化] 在首页停留，模拟浏览...", task_name=task_name)
            await random_sleep(3, 6)

            # 模拟随机滚动（移动设备的触摸滚动）
            await page.evaluate("window.scrollBy(0, Math.random() * 500 + 200)")
            await random_sleep(1, 2)

            log_time("步骤 1 - 导航到搜索结果页...", task_name=task_name)
            # 使用 'q' 参数构建正确的搜索URL，并进行URL编码
            params = {'q': keyword}
            search_url = f"https://www.goofish.com/search?{urlencode(params)}"
            log_time(f"学习用公开平台URL: {search_url}", task_name=task_name)

            # 绑定本次导航新发出的搜索请求，避免前次在途响应抢占。
            # 若被引导到登录确认页导致超时，则尝试“快速进入”后重试一次
            initial_response = None
            for attempt in (1, 2):
                try:
                    async with _expect_new_search_response(
                        page, API_URL_PATTERN, timeout_ms=30000,
                        expected_keyword=keyword, expected_page_number=1,
                    ) as response_info:
                        await page.goto(search_url, wait_until="domcontentloaded", timeout=60000)
                    initial_response = await response_info.value
                    break
                except PlaywrightTimeoutError as e:
                    log_time(
                        f"搜索页导航等待响应超时（第{attempt}次），尝试处理登录确认页...",
                        task_name=task_name,
                    )
                    passport_result = await _try_passport_quick_entry(page, task_name)
                    if attempt == 1:
                        if passport_result == "handled":
                            log_time("已处理登录确认页，准备重试搜索页导航...", task_name=task_name)
                            await random_sleep(2, 4)
                            continue
                        if passport_result == "full_login" and not desktop_context_retry_used:
                            context, page = await _switch_to_desktop_context_once(
                                browser,
                                context,
                                page,
                                snapshot_data,
                                state_file_path,
                                task_name,
                                hide_window=hidden_headed_mode,
                            )
                            desktop_context_retry_used = True
                            search_diagnostics.attach(context)
                            log_time("已切换桌面上下文，准备重试搜索页导航...", task_name=task_name)
                            await random_sleep(2, 4)
                            continue
                    raise e

            # 等待页面加载出关键筛选元素，以确认已成功进入搜索结果页
            await page.wait_for_selector('text=新发布', timeout=15000)

            # 模拟真实用户行为：页面加载后的初始停留和浏览
            log_time("[请求间隔优化] 模拟用户查看页面...", task_name=task_name)
            await random_sleep(5, 10)

            # --- 新增：检查是否存在验证弹窗 ---
            baxia_dialog = page.locator("div.baxia-dialog-mask")
            middleware_widget = page.locator("div.J_MIDDLEWARE_FRAME_WIDGET")
            try:
                # 等待弹窗在2秒内出现。如果出现，则执行块内代码。
                await baxia_dialog.wait_for(state='visible', timeout=2000)
                print("\n==================== 风控触发 ====================")
                print("检测到页面验证弹窗 (baxia-dialog)，触发风控保护。")
                print(f"任务 '{keyword}' 将在此处中止。")
                print("==================================================")
                end_reason = "RISK_CONTROL:BAXIA_DIALOG"
                record_risk_control(current_account_name, "BAXIA_DIALOG", task_name)
                await _handle_manual_verification(page)
                return processed_item_count, recommended_item_count, end_reason
            except PlaywrightTimeoutError:
                # 2秒内弹窗未出现，这是正常情况，继续执行
                pass
            
            # 检查是否有J_MIDDLEWARE_FRAME_WIDGET覆盖层
            try:
                await middleware_widget.wait_for(state='visible', timeout=2000)
                print("\n==================== 风控触发 ====================")
                print("检测到页面验证弹窗 (J_MIDDLEWARE_FRAME_WIDGET)，触发风控保护。")
                print(f"任务 '{keyword}' 将在此处中止。")
                print("==================================================")
                end_reason = "RISK_CONTROL:MIDDLEWARE_WIDGET"
                record_risk_control(current_account_name, "MIDDLEWARE_WIDGET", task_name)
                await _handle_manual_verification(page)
                return processed_item_count, recommended_item_count, end_reason
            except PlaywrightTimeoutError:
                # 2秒内弹窗未出现，这是正常情况，继续执行
                pass
            # --- 结束新增 ---

            try:
                await page.click("div[class*='closeIconBg']", timeout=3000)
                print("LOG: 已关闭广告弹窗。")
            except PlaywrightTimeoutError:
                print("LOG: 未检测到广告弹窗。")

            final_response = None
            def _last_search_request():
                return getattr(final_response or initial_response, "request", None)

            await require_page_login(page, task_name)
            log_time("步骤 2 - 应用筛选条件...", task_name=task_name)
            if new_publish_option:
                search_diagnostics.phase = "新发布选项"
                new_publish_filter_applied = False
                observed_publish_days = []
                try:
                    if expected_publish_days is None:
                        raise ValueError(f"不支持的新发布时间筛选条件: {new_publish_option}")
                    await _click_unique_visible_text(page, "新发布")
                    await random_sleep(1, 2)

                    def _observe_publish_filter_request(request):
                        if not _is_search_request(request, API_URL_PATTERN):
                            return
                        days = _search_request_publish_days(request)
                        if len(observed_publish_days) < 5:
                            observed_publish_days.append(str(days) if days is not None else "未识别")

                    page.on("request", _observe_publish_filter_request)
                    try:
                        async with _expect_new_search_response(
                            page, API_URL_PATTERN, timeout_ms=20000,
                            expected_keyword=keyword, expected_page_number=1,
                            filters_changed_from=_last_search_request(),
                            expected_publish_days=expected_publish_days,
                        ) as response_info:
                            await _click_unique_visible_text(page, new_publish_option)
                            await random_sleep(2, 4)
                    finally:
                        page.remove_listener("request", _observe_publish_filter_request)
                    final_response = await response_info.value
                    response_payload = await final_response.json() if final_response else None
                    new_publish_filter_applied = bool(
                        final_response
                        and final_response.ok
                        and _mtop_response_succeeded(response_payload)
                    )
                    if new_publish_filter_applied:
                        log_time(
                            f"新发布时间筛选已确认：请求载荷包含 publishDays={expected_publish_days}，闲鱼业务响应成功。",
                            task_name=task_name,
                        )
                    else:
                        log_time(
                            f"新发布时间筛选未确认：{new_publish_option} 请求的 HTTP 或闲鱼业务响应失败。",
                            task_name=task_name,
                            level="error",
                        )
                except PlaywrightTimeoutError:
                    observed = ", ".join(observed_publish_days) or "未观察到搜索请求"
                    log_time(
                        f"新发布筛选 '{new_publish_option}' 请求超时；监听到的 publishDays={observed}。",
                        task_name=task_name,
                        level="error",
                    )
                except Exception as e:
                    log_time(f"应用新发布筛选失败: {e}", task_name=task_name, level="error")
                if not new_publish_filter_applied:
                    end_reason = "操作终止-结束原因：新发布时间筛选未确认"
                    log_time(
                        "未能确认新发布时间筛选已生效，为避免使用未筛选结果，本次任务停止。",
                        task_name=task_name,
                        level="error",
                    )
                    await browser.close()
                    return processed_item_count, recommended_item_count, end_reason
            elif not no_publish_filter_selected:
                search_diagnostics.phase = "最新排序"
                await page.click('text=新发布')
                await random_sleep(2, 4) # 原来是 (1.5, 2.5)
                async with _expect_new_search_response(
                    page, API_URL_PATTERN, timeout_ms=20000,
                    expected_keyword=keyword, expected_page_number=1,
                    filters_changed_from=_last_search_request(),
                ) as response_info:
                    await page.click('text=最新')
                    # --- 修改: 增加排序后的等待时间 ---
                    await random_sleep(4, 7) # 原来是 (3, 5)
                final_response = await response_info.value

            if personal_only:
                search_diagnostics.phase = "个人闲置"
                async with _expect_new_search_response(
                    page, API_URL_PATTERN, timeout_ms=20000,
                    expected_keyword=keyword, expected_page_number=1,
                    filters_changed_from=_last_search_request(),
                ) as response_info:
                    await page.click('text=个人闲置')
                    # --- 修改: 将固定等待改为随机等待，并加长 ---
                    await random_sleep(4, 6) # 原来是 asyncio.sleep(5)
                final_response = await response_info.value

            if free_shipping:
                search_diagnostics.phase = "包邮"
                try:
                    free_shipping_trigger = page.get_by_text("包邮", exact=True)
                    if await free_shipping_trigger.count():
                        async with _expect_new_search_response(
                            page, API_URL_PATTERN, timeout_ms=20000,
                            expected_keyword=keyword, expected_page_number=1,
                            filters_changed_from=_last_search_request(),
                        ) as response_info:
                            await free_shipping_trigger.first.click()
                            await random_sleep(2, 4)
                        final_response = await response_info.value
                    else:
                        print("LOG: 未找到包邮筛选按钮，跳过。")
                except PlaywrightTimeoutError:
                    log_time("包邮筛选请求超时，继续执行。", task_name=task_name)
                except Exception as e:
                    print(f"LOG: 应用包邮筛选失败: {e}")

            async def apply_extra_filter(label: str, enabled: bool) -> None:
                nonlocal final_response
                if not enabled:
                    return
                search_diagnostics.phase = label
                try:
                    trigger = page.get_by_text(label, exact=True)
                    if await trigger.count():
                        async with _expect_new_search_response(
                            page, API_URL_PATTERN, timeout_ms=20000,
                            expected_keyword=keyword, expected_page_number=1,
                            filters_changed_from=_last_search_request(),
                        ) as response_info:
                            await trigger.first.click()
                            await random_sleep(2, 4)
                        final_response = await response_info.value
                    else:
                        print(f"LOG: 未找到{label}筛选按钮，跳过。")
                except PlaywrightTimeoutError:
                    log_time(f"{label}筛选请求超时，继续执行。", task_name=task_name)
                except Exception as e:
                    print(f"LOG: 应用{label}筛选失败: {e}")

            await apply_extra_filter("验货宝", inspection_service)
            await apply_extra_filter("验号担保", account_assurance)
            await apply_extra_filter("超赞鱼小铺", super_shop)
            await apply_extra_filter("全新", brand_new)
            await apply_extra_filter("严选", strict_selected)
            await apply_extra_filter("转卖", resale)

            if region_filter:
                search_diagnostics.phase = "区域"
                try:
                    area_trigger = page.get_by_text("区域", exact=True)
                    if await area_trigger.count():
                        await area_trigger.first.click()
                        await random_sleep(1.5, 2)
                        popover_candidates = page.locator("div.ant-popover")
                        popover = popover_candidates.filter(has=page.locator(".areaWrap--FaZHsn8E, [class*='areaWrap']")).last
                        if not await popover.count():
                            popover = popover_candidates.filter(has=page.get_by_text("重新定位")).last
                        if not await popover.count():
                            popover = popover_candidates.filter(has=page.get_by_text("查看")).last
                        if not await popover.count():
                            print("LOG: 未找到区域弹窗，跳过区域筛选。")
                            raise PlaywrightTimeoutError("region-popover-not-found")
                        await popover.wait_for(state="visible", timeout=5000)

                        # 列表容器：第一层 children 即省/市/区三列，不再强依赖具体类名，提升鲁棒性
                        area_wrap = popover.locator(".areaWrap--FaZHsn8E, [class*='areaWrap']").first
                        await area_wrap.wait_for(state="visible", timeout=3000)
                        columns = area_wrap.locator(":scope > div")
                        col_prov = columns.nth(0)
                        col_city = columns.nth(1)
                        col_dist = columns.nth(2)

                        region_parts = [p.strip() for p in region_filter.split('/') if p.strip()]
                        city_first_regions = {"北京", "上海", "天津", "重庆"}
                        if region_parts and region_parts[0] in city_first_regions:
                            region_parts = region_parts[:2]

                        async def _click_in_column(column_locator, text_value: str, desc: str) -> None:
                            option = column_locator.locator(".provItem--QAdOx8nD", has_text=text_value).first
                            if await option.count():
                                await option.click()
                                await random_sleep(1.5, 2)
                                try:
                                    await option.wait_for(state="attached", timeout=1500)
                                    await option.wait_for(state="visible", timeout=1500)
                                except PlaywrightTimeoutError:
                                    pass
                            else:
                                print(f"LOG: 未找到{desc} '{text_value}'，跳过。")

                        if len(region_parts) >= 1:
                            await _click_in_column(col_prov, region_parts[0], "省份")
                            await random_sleep(1, 2)
                        if len(region_parts) >= 2:
                            await _click_in_column(col_city, region_parts[1], "城市/区域")
                            await random_sleep(1, 2)
                        if len(region_parts) >= 3:
                            if await col_dist.count():
                                await _click_in_column(col_dist, region_parts[2], "区/县")
                                await random_sleep(1, 2)

                        search_btn = popover.locator("div.searchBtn--Ic6RKcAb").first
                        if await search_btn.count():
                            try:
                                async with _expect_new_search_response(
                                    page, API_URL_PATTERN, timeout_ms=20000,
                                    expected_keyword=keyword, expected_page_number=1,
                                    filters_changed_from=_last_search_request(),
                                ) as response_info:
                                    await search_btn.click()
                                    await random_sleep(2, 3)
                                final_response = await response_info.value
                            except PlaywrightTimeoutError:
                                log_time("区域筛选提交超时，继续执行。", task_name=task_name)
                        else:
                            print("LOG: 未找到区域弹窗的“查看XX件宝贝”按钮，跳过提交。")
                    else:
                        print("LOG: 未找到区域筛选触发器。")
                except PlaywrightTimeoutError:
                    log_time(f"区域筛选 '{region_filter}' 请求超时，继续执行。", task_name=task_name)
                except Exception as e:
                    print(f"LOG: 应用区域筛选 '{region_filter}' 失败: {e}")

            search_diagnostics.phase = "价格排序"
            price_sort_target_label = "价格从低到高" if price_sort_order == "asc" else "价格从高到低"
            price_sort_retry = 0 if price_sort_order == "default" else 3
            price_sort_applied = False
            if price_sort_order == "default":
                log_time("保留当前搜索结果顺序，跳过价格排序操作。", task_name=task_name)
            price_sort_last_stage = "init"
            price_sort_last_ui_text = ""
            price_sort_last_detail = ""
            price_sort_sample_size = 12
            sort_bar_debug_snapshot: List[Dict[str, Any]] = []
            sort_trigger_debug_snapshot: List[Dict[str, Any]] = []

            def _compact_text(raw_text: str) -> str:
                return (raw_text or "").replace("\n", "").replace("\t", "").replace(" ", "").strip()

            def _state_from_trigger_text(raw_text: str) -> str:
                compact = _compact_text(raw_text)
                has_asc = "价格从低到高" in compact
                has_desc = "价格从高到低" in compact
                # 下拉展开时可能把触发器文本和菜单文本拼在一起，优先按前缀判当前态
                if has_asc and has_desc:
                    if compact.startswith("价格从低到高"):
                        return "asc"
                    if compact.startswith("价格从高到低"):
                        return "desc"
                    if compact.startswith("价格"):
                        return "neutral"
                    asc_idx = compact.find("价格从低到高")
                    desc_idx = compact.find("价格从高到低")
                    return "asc" if asc_idx <= desc_idx else "desc"
                if has_asc:
                    return "asc"
                if has_desc:
                    return "desc"
                if compact.startswith("价格") or compact == "价格":
                    return "neutral"
                return "unknown"

            def _format_simple_debug(items: List[Dict[str, Any]], limit: int = 3) -> str:
                if not items:
                    return "none"
                parts = []
                for index, item in enumerate(items[:limit], start=1):
                    parts.append(
                        f"{index}:{item.get('class', '')}:{item.get('text', '')}@({int(item.get('x', 0))},{int(item.get('y', 0))}) h={int(item.get('h', 0))} score={item.get('score', 0):.2f}"
                    )
                return " | ".join(parts)

            async def _find_sort_bar():
                nonlocal sort_bar_debug_snapshot
                sort_bar_debug_snapshot = []
                bar_candidates = page.locator("div,section,ul,nav")
                count = await bar_candidates.count()
                best_bar = None
                best_score = None
                for index in range(min(count, 160)):
                    bar = bar_candidates.nth(index)
                    try:
                        if not await bar.is_visible():
                            continue
                        text = _compact_text(await bar.inner_text())
                        if "综合" not in text:
                            continue
                        if "新发布" not in text and "新降价" not in text:
                            continue
                        box = await bar.bounding_box()
                        if not box:
                            continue
                        h = float(box.get("height", 0))
                        w = float(box.get("width", 0))
                        if h < 20 or h > 140:
                            continue
                        class_name = str(await bar.get_attribute("class") or "")
                    except Exception:
                        continue

                    score = abs(h - 40) * 1.2 + w * 0.002
                    if "价格" in text:
                        score -= 20
                    if "search-filter-select-container" in class_name:
                        score -= 45
                    if "search-filter-up-container" in class_name:
                        score -= 35
                    if "search-container" in class_name and "search-filter" not in class_name:
                        score += 30

                    candidate_meta = {
                        "class": class_name[:60],
                        "text": text[:30],
                        "x": float(box.get("x", 0)),
                        "y": float(box.get("y", 0)),
                        "h": h,
                        "score": score,
                    }
                    sort_bar_debug_snapshot.append(candidate_meta)

                    if best_bar is None or (best_score is not None and score < best_score):
                        best_bar = bar
                        best_score = score
                sort_bar_debug_snapshot.sort(key=lambda item: item["score"])
                return best_bar

            async def _find_sort_trigger_in_bar(sort_bar):
                nonlocal sort_trigger_debug_snapshot
                sort_trigger_debug_snapshot = []
                if sort_bar is None:
                    return None, ""
                queries = [
                    "[class*='search-select-container'],[class*='search-select-title']",
                    "li,button,div,span,a,p",
                ]
                best_node = None
                best_text = ""
                best_score = None
                seen_keys = set()

                for query in queries:
                    nodes = sort_bar.locator(query)
                    count = await nodes.count()
                    for index in range(min(count, 200)):
                        node = nodes.nth(index)
                        try:
                            if not await node.is_visible():
                                continue
                            text = _compact_text(await node.inner_text())
                            state = _state_from_trigger_text(text)
                            if state == "unknown":
                                continue
                            if "价格" not in text:
                                continue
                            box = await node.bounding_box()
                            if not box:
                                continue
                            class_name = str(await node.get_attribute("class") or "")
                        except Exception:
                            continue

                        key = (int(box.get("x", 0)), int(box.get("y", 0)), text)
                        if key in seen_keys:
                            continue
                        seen_keys.add(key)

                        score = min(len(text), 24) * 0.15 + float(box.get("width", 0)) * 0.002
                        if state == "neutral":
                            score -= 6
                        if text == "价格":
                            score -= 8
                        if text.startswith("价格从低到高") or text.startswith("价格从高到低"):
                            score -= 12
                        # 触发器应是短文本，包含两种排序文本的大块节点通常是“触发器+菜单”拼接文本
                        if "价格从低到高" in text and "价格从高到低" in text:
                            score += 80
                        if len(text) > 18:
                            score += 25
                        h = float(box.get("height", 0))
                        if h > 65:
                            score += 40
                        if "search-select-container" in class_name:
                            score -= 20
                        if "search-select-title" in class_name:
                            score -= 10
                        if "search-filter-select-container" in class_name:
                            score += 30

                        sort_trigger_debug_snapshot.append(
                            {
                                "class": class_name[:60],
                                "text": text[:30],
                                "x": float(box.get("x", 0)),
                                "y": float(box.get("y", 0)),
                                "h": float(box.get("height", 0)),
                                "score": score,
                            }
                        )

                        if best_node is None or (best_score is not None and score < best_score):
                            best_node = node
                            best_text = text
                            best_score = score

                sort_trigger_debug_snapshot.sort(key=lambda item: item["score"])
                return best_node, best_text

            async def _get_trigger_state_and_text():
                sort_bar = await _find_sort_bar()
                trigger, trigger_text = await _find_sort_trigger_in_bar(sort_bar)
                return _state_from_trigger_text(trigger_text), trigger_text, trigger, sort_bar

            async def _release_focus_after_new_publish():
                try:
                    await page.evaluate(
                        "() => { const el = document.activeElement; if (el && typeof el.blur === 'function') el.blur(); }"
                    )
                except Exception:
                    pass
                try:
                    await page.mouse.click(8, 8)
                except Exception:
                    pass
                await random_sleep(0.2, 0.4)

            async def _find_sort_menu(trigger_node):
                menu_candidates = page.locator(
                    "xpath=//*[self::div or self::ul or self::section][contains(normalize-space(.), '价格从低到高') and contains(normalize-space(.), '价格从高到低')]"
                )
                count = await menu_candidates.count()
                trigger_box = None
                if trigger_node is not None:
                    try:
                        trigger_box = await trigger_node.bounding_box()
                    except Exception:
                        trigger_box = None

                best_menu = None
                best_score = None
                for index in range(min(count, 24)):
                    menu = menu_candidates.nth(index)
                    try:
                        if not await menu.is_visible():
                            continue
                        text = _compact_text(await menu.inner_text())
                        if "价格从低到高" not in text or "价格从高到低" not in text:
                            continue
                        box = await menu.bounding_box()
                        if not box:
                            continue
                    except Exception:
                        continue

                    score = float(box.get("width", 0)) * float(box.get("height", 0)) * 0.001
                    if trigger_box:
                        trigger_x = float(trigger_box.get("x", 0)) + float(trigger_box.get("width", 0)) / 2
                        trigger_y = float(trigger_box.get("y", 0)) + float(trigger_box.get("height", 0))
                        center_x = float(box.get("x", 0)) + float(box.get("width", 0)) / 2
                        center_y = float(box.get("y", 0))
                        if center_y + 3 < trigger_y:
                            continue
                        score += abs(center_x - trigger_x) * 0.03 + abs(center_y - trigger_y) * 0.1
                    if best_menu is None or (best_score is not None and score < best_score):
                        best_menu = menu
                        best_score = score
                return best_menu

            async def _wait_sort_menu(trigger_node, timeout_ms: int = 2500):
                deadline = asyncio.get_event_loop().time() + timeout_ms / 1000
                while asyncio.get_event_loop().time() < deadline:
                    menu = await _find_sort_menu(trigger_node)
                    if menu is not None:
                        return menu
                    await asyncio.sleep(0.12)
                return None

            async def _collect_option_candidates(menu, option_label: str, source: str = "menu", limit: int = 3):
                nodes = menu.locator("li,button,a,span,div,p")
                count = await nodes.count()
                candidates = []
                for strict_mode in (True, False):
                    candidates = []
                    for index in range(min(count, 120)):
                        node = nodes.nth(index)
                        try:
                            if not await node.is_visible():
                                continue
                            text = _compact_text(await node.inner_text())
                            if option_label not in text:
                                continue
                            if strict_mode and len(text) > len(option_label) + 6:
                                continue
                            box = await node.bounding_box()
                            if not box:
                                continue
                        except Exception:
                            continue
                        score = 0.0
                        if text != option_label:
                            score += 6
                        score += min(len(text), 24) * 0.1
                        score += float(box.get("width", 0)) * 0.002
                        candidates.append(
                            {
                                "node": node,
                                "text": text,
                                "x": float(box.get("x", 0)),
                                "y": float(box.get("y", 0)),
                                "score": score,
                                "source": source,
                            }
                        )
                    if candidates:
                        break
                candidates.sort(key=lambda item: item["score"])
                return candidates[:limit]

            def _format_candidate_debug(candidates):
                if not candidates:
                    return "none"
                parts = []
                for index, item in enumerate(candidates, start=1):
                    parts.append(
                        f"{index}:{item['source']}:{item['text']}@({int(item['x'])},{int(item['y'])}) score={item['score']:.2f}"
                    )
                return " | ".join(parts)

            async def _open_price_sort_panel(trigger_node):
                menu = await _find_sort_menu(trigger_node)
                if menu is not None:
                    return menu
                if trigger_node is None:
                    return None
                await trigger_node.click(timeout=3000)
                await random_sleep(0.25, 0.45)
                menu = await _wait_sort_menu(trigger_node, timeout_ms=2500)
                if menu is not None:
                    return menu
                try:
                    await trigger_node.click(timeout=3000, force=True)
                except Exception:
                    pass
                await random_sleep(0.25, 0.45)
                return await _wait_sort_menu(trigger_node, timeout_ms=1800)

            async def _click_sort_option_in_menu(menu, option_label: str, attempt: int, timeout_ms: int = 12000):
                top_candidates = await _collect_option_candidates(menu, option_label, source="menu", limit=3)
                if not top_candidates:
                    preview_nodes = await _collect_option_candidates(menu, "价格从", source="menu_preview", limit=3)
                    raise RuntimeError(
                        f"option_not_found:target_not_found candidates={_format_candidate_debug(preview_nodes)}"
                    )

                chosen = top_candidates[0]
                log_time(
                    f"价格排序第{attempt}/{price_sort_retry}次 stage=click_sent target={option_label} candidate={chosen['text']}",
                    task_name=task_name,
                )
                async with _expect_new_search_response(
                    page, API_URL_PATTERN, timeout_ms=timeout_ms,
                    expected_keyword=keyword, expected_page_number=1,
                    filters_changed_from=_last_search_request(),
                ) as response_info:
                    await chosen["node"].click(timeout=3000)
                    await random_sleep(0.8, 1.2)
                return await response_info.value, top_candidates

            await _release_focus_after_new_publish()

            for attempt in range(1, price_sort_retry + 1):
                try:
                    current_state, trigger_text, trigger_node, sort_bar = await _get_trigger_state_and_text()
                    price_sort_last_ui_text = trigger_text
                    log_time(
                        f"价格排序第{attempt}/{price_sort_retry}次 stage=state_detected state={current_state} trigger={trigger_text or 'n/a'}",
                        task_name=task_name,
                    )
                    if current_state == price_sort_order:
                        price_sort_applied = True
                        log_time(
                            f"价格排序已是目标状态，跳过点击：target={price_sort_target_label} state={current_state}",
                            task_name=task_name,
                        )
                        break

                    if sort_bar is None or trigger_node is None:
                        price_sort_last_stage = "open_panel"
                        price_sort_last_detail = (
                            "未定位到排序条或价格触发器 "
                            f"bar_candidates={_format_simple_debug(sort_bar_debug_snapshot)} "
                            f"trigger_candidates={_format_simple_debug(sort_trigger_debug_snapshot)}"
                        )
                        log_time(
                            f"价格排序第{attempt}/{price_sort_retry}次 stage=open_panel failed detail={price_sort_last_detail}",
                            task_name=task_name,
                        )
                        await random_sleep(1, 2)
                        continue

                    sort_menu = await _open_price_sort_panel(trigger_node)
                    if sort_menu is None:
                        price_sort_last_stage = "open_panel"
                        price_sort_last_detail = "价格排序下拉未展开"
                        log_time(
                            f"价格排序第{attempt}/{price_sort_retry}次 stage=open_panel failed detail={price_sort_last_detail} trigger={trigger_text or 'n/a'}",
                            task_name=task_name,
                        )
                        await random_sleep(1, 2)
                        continue
                    log_time(
                        f"价格排序第{attempt}/{price_sort_retry}次 stage=open_panel success trigger={trigger_text or 'n/a'}",
                        task_name=task_name,
                    )

                    try:
                        sort_response, top_candidates = await _click_sort_option_in_menu(
                            sort_menu,
                            price_sort_target_label,
                            attempt=attempt,
                            timeout_ms=12000,
                        )
                    except RuntimeError as scoped_error:
                        if str(scoped_error).startswith("option_not_found"):
                            price_sort_last_stage = "option_not_found"
                            price_sort_last_detail = str(scoped_error)
                            log_time(
                                f"价格排序第{attempt}/{price_sort_retry}次 stage=option_not_found detail={price_sort_last_detail}",
                                task_name=task_name,
                            )
                            await random_sleep(1, 2)
                            continue
                        raise

                    if not sort_response or not sort_response.ok:
                        price_sort_last_stage = "response_miss"
                        status_code = getattr(sort_response, "status", "unknown")
                        price_sort_last_detail = (
                            f"响应状态异常 status={status_code} candidates={_format_candidate_debug(top_candidates)}"
                        )
                        log_time(
                            f"价格排序第{attempt}/{price_sort_retry}次 stage=response_miss detail={price_sort_last_detail}",
                            task_name=task_name,
                        )
                        await random_sleep(1, 2)
                        continue

                    final_response = sort_response
                    # 关闭下拉焦点后再判状态，避免读取到“触发器+菜单”拼接文本
                    await _release_focus_after_new_publish()
                    current_state, trigger_text, _, _ = await _get_trigger_state_and_text()
                    price_sort_last_ui_text = trigger_text
                    if current_state != price_sort_order:
                        price_sort_last_stage = "ui_not_changed"
                        price_sort_last_detail = f"UI状态未切换到目标值 current_state={current_state}"
                        log_time(
                            f"价格排序第{attempt}/{price_sort_retry}次 stage=ui_not_changed detail={price_sort_last_detail} trigger={trigger_text or 'n/a'}",
                            task_name=task_name,
                        )
                        await random_sleep(1, 2)
                        continue

                    sample_prices: List[float] = []
                    try:
                        response_json = await sort_response.json()
                        sample_prices = _extract_price_values_from_search_json(
                            response_json,
                            sample_limit=price_sort_sample_size,
                        )
                    except Exception as e:
                        price_sort_last_stage = "monotonic_check_failed"
                        price_sort_last_detail = f"读取排序响应JSON失败: {e}"
                        log_time(
                            f"价格排序第{attempt}/{price_sort_retry}次 stage=monotonic_check_failed detail={price_sort_last_detail}",
                            task_name=task_name,
                        )
                        await random_sleep(1, 2)
                        continue

                    monotonic_ok, violations = _check_price_monotonic(sample_prices, price_sort_order)
                    if not monotonic_ok:
                        price_sort_last_stage = "monotonic_check_failed"
                        if len(sample_prices) < 2:
                            price_sort_last_detail = f"可用抽样价格不足 sample_count={len(sample_prices)}"
                        else:
                            price_sort_last_detail = (
                                f"单调性校验失败 sample_count={len(sample_prices)} violations={violations}"
                            )
                        log_time(
                            f"价格排序第{attempt}/{price_sort_retry}次 stage=monotonic_check_failed detail={price_sort_last_detail}",
                            task_name=task_name,
                        )
                        await random_sleep(1, 2)
                        continue

                    price_sort_applied = True
                    first_price = sample_prices[0] if sample_prices else "n/a"
                    last_price = sample_prices[-1] if sample_prices else "n/a"
                    log_time(
                        f"价格排序成功：target={price_sort_order} final_state={current_state} sample_count={len(sample_prices)} first_price={first_price} last_price={last_price}",
                        task_name=task_name,
                    )
                    break
                except PlaywrightTimeoutError as e:
                    price_sort_last_stage = "response_miss"
                    price_sort_last_detail = f"等待搜索响应超时: {e}"
                    log_time(
                        f"价格排序第{attempt}/{price_sort_retry}次 stage=response_miss detail={price_sort_last_detail}",
                        task_name=task_name,
                    )
                except Exception as e:
                    price_sort_last_stage = "exception"
                    price_sort_last_detail = str(e)
                    log_time(
                        f"价格排序第{attempt}/{price_sort_retry}次 stage=exception detail={price_sort_last_detail}",
                        task_name=task_name,
                    )

            if price_sort_order != "default" and not price_sort_applied:
                reason_message = (
                    f"target={price_sort_order} stage={price_sort_last_stage} retries={price_sort_retry} "
                    f"last_ui={price_sort_last_ui_text or 'n/a'} detail={price_sort_last_detail or 'n/a'}"
                )
                log_time(
                    f"价格排序失败并中断任务 code=PRICE_SORT_NOT_APPLIED {reason_message}",
                    task_name=task_name,
                )
                raise PriceSortApplyError("PRICE_SORT_NOT_APPLIED", reason_message)

            search_diagnostics.phase = "价格区间"
            has_min_price = min_price is not None and str(min_price).strip() != ''
            has_max_price = max_price is not None and str(max_price).strip() != ''
            if has_min_price or has_max_price:
                price_container_candidates = page.locator(
                    "div[class*='search-price-input-container'],div[class*='price-input-container']"
                )
                price_container = price_container_candidates.first
                max_price_retry = 3
                price_filter_applied = False

                async def _refresh_price_container(prefer_visible: bool = True) -> bool:
                    nonlocal price_container
                    best_container = None
                    best_score = None
                    candidate_sources = []
                    try:
                        sort_bar = await _find_sort_bar()
                    except Exception:
                        sort_bar = None
                    if sort_bar is not None:
                        candidate_sources.append(
                            (
                                sort_bar.locator(
                                    "div[class*='search-price-input-container'],div[class*='price-input-container']"
                                ),
                                80.0,
                            )
                        )
                    candidate_sources.append((price_container_candidates, 0.0))

                    for source_locator, source_bonus in candidate_sources:
                        try:
                            candidate_count = await source_locator.count()
                        except Exception:
                            candidate_count = 0

                        for idx in range(min(candidate_count, 12)):
                            candidate = source_locator.nth(idx)
                            try:
                                input_nodes = candidate.locator("input")
                                input_count = await input_nodes.count()
                                if input_count < 2:
                                    continue

                                visible_inputs = 0
                                editable_inputs = 0
                                for input_idx in range(min(input_count, 4)):
                                    input_node = input_nodes.nth(input_idx)
                                    try:
                                        if await input_node.is_visible():
                                            visible_inputs += 1
                                        if await input_node.is_editable():
                                            editable_inputs += 1
                                    except Exception:
                                        continue

                                container_visible = await candidate.is_visible()
                                box = await candidate.bounding_box()
                            except Exception:
                                continue

                            score = source_bonus
                            if container_visible:
                                score += 100
                            if prefer_visible and not container_visible:
                                score -= 80
                            score += min(visible_inputs, 2) * 15
                            score += min(editable_inputs, 2) * 20
                            if box:
                                y = float(box.get("y", 0))
                                h = float(box.get("height", 0))
                                if h >= 20:
                                    score += 5
                                # 过滤明显离屏/隐藏布局容器，避免命中错误的同类节点
                                if y < -150 or y > 1800:
                                    score -= 30

                            if best_container is None or (best_score is not None and score > best_score):
                                best_container = candidate
                                best_score = score

                    if best_container is not None:
                        price_container = best_container
                        return True

                    # 兜底：当容器类名变化时，尝试从价格输入框反推父容器
                    fallback_inputs = page.locator("input[class*='search-price-input'], input[placeholder='¥']")
                    try:
                        if await fallback_inputs.count() >= 2:
                            fallback_container = fallback_inputs.first.locator(
                                "xpath=ancestor::div[contains(@class,'search-price-input-container') or contains(@class,'price-input-container')]"
                            ).first
                            if await fallback_container.count() > 0:
                                price_container = fallback_container
                                return True
                    except Exception:
                        pass
                    return False

                async def _open_price_filter_panel() -> bool:
                    await _refresh_price_container(prefer_visible=True)
                    try:
                        if await price_container.is_visible():
                            return True
                    except Exception:
                        pass

                    # 先尝试点“价格”标签展开输入面板，降低定位到隐藏输入框的概率
                    trigger_candidates = [
                        page.get_by_text("价格", exact=True).first,
                        page.locator("div[class*='sort']", has_text="价格").first,
                        page.locator("span", has_text="价格").first,
                    ]
                    for trigger in trigger_candidates:
                        try:
                            if await trigger.count() < 1 or not await trigger.is_visible():
                                continue
                            await trigger.click(timeout=3000)
                            await random_sleep(0.8, 1.5)
                            await _refresh_price_container(prefer_visible=True)
                            try:
                                if await price_container.is_visible():
                                    return True
                            except Exception:
                                continue
                        except Exception:
                            continue

                    try:
                        await _refresh_price_container(prefer_visible=False)
                        await price_container.wait_for(state="visible", timeout=3000)
                        await _refresh_price_container(prefer_visible=True)
                        return True
                    except PlaywrightTimeoutError:
                        return False

                async def _resolve_price_inputs():
                    await _refresh_price_container(prefer_visible=True)
                    # 优先使用语义化占位符，其次回退到可见可编辑输入框
                    min_input = price_container.get_by_placeholder("最低价").first
                    max_input = price_container.get_by_placeholder("最高价").first
                    try:
                        if (
                            await min_input.count() > 0
                            and await max_input.count() > 0
                            and await min_input.is_visible()
                            and await max_input.is_visible()
                            and await min_input.is_editable()
                            and await max_input.is_editable()
                        ):
                            return min_input, max_input
                    except Exception:
                        pass

                    visible_editable_inputs = []
                    input_candidates = price_container.locator("input")
                    candidate_count = await input_candidates.count()
                    if candidate_count < 2:
                        input_candidates = page.locator(
                            "input[class*='search-price-input'], div[class*='search-price-input-container'] input, div[class*='price-input-container'] input"
                        )
                        candidate_count = await input_candidates.count()
                    for idx in range(min(candidate_count, 8)):
                        candidate = input_candidates.nth(idx)
                        try:
                            if await candidate.is_visible() and await candidate.is_editable():
                                visible_editable_inputs.append(candidate)
                        except Exception:
                            continue
                    if len(visible_editable_inputs) >= 2:
                        return visible_editable_inputs[0], visible_editable_inputs[1]
                    return None, None

                def _normalize_price_input_text(text: str) -> str:
                    return re.sub(r"[^\d.]", "", str(text or "").strip())

                async def _fill_price_input(input_node, expected_value, label: str) -> str:
                    expected_text = _normalize_price_bound_value(expected_value) or ""
                    await input_node.click(timeout=3000)
                    # 先清空再填充，避免和历史值拼接
                    await input_node.fill("", timeout=3000)
                    await random_sleep(0.15, 0.35)
                    await input_node.fill(expected_text, timeout=5000)
                    await random_sleep(0.15, 0.35)

                    actual_text = ""
                    try:
                        actual_text = str(await input_node.input_value()).strip()
                    except Exception:
                        actual_text = ""

                    # 回读不一致时，回退到“全选+输入”再尝试一次
                    if _normalize_price_input_text(actual_text) != _normalize_price_input_text(expected_text):
                        try:
                            await input_node.click(timeout=3000)
                            await input_node.press("Control+A", timeout=3000)
                            await input_node.type(expected_text, delay=25, timeout=5000)
                            await random_sleep(0.15, 0.35)
                            actual_text = str(await input_node.input_value()).strip()
                        except Exception:
                            pass

                    log_time(
                        f"价格筛选输入回读 {label}: expected={expected_text} actual={actual_text or 'n/a'}",
                        task_name=task_name,
                    )
                    return actual_text

                async def _submit_price_filter(min_input, max_input, attempt: int):
                    await _refresh_price_container(prefer_visible=True)
                    # 首次优先“确定”按钮；无按钮时直接对输入框回车/失焦触发
                    if attempt == 1:
                        confirm_btn = price_container.get_by_text("确定", exact=True).first
                        if await confirm_btn.count() > 0 and await confirm_btn.is_visible():
                            await confirm_btn.click(timeout=3000)
                            return
                        target = max_input if has_max_price else min_input
                        await target.press("Enter", timeout=3000)
                        return
                    if attempt == 2:
                        target = max_input if has_max_price else min_input
                        await target.press("Enter", timeout=3000)
                        return
                    await page.keyboard.press("Tab")
                    await random_sleep(0.3, 0.8)
                    await page.keyboard.press("Enter")

                for attempt in range(1, max_price_retry + 1):
                    min_input = None
                    max_input = None
                    try:
                        panel_visible = await _open_price_filter_panel()
                        if not panel_visible:
                            log_time(
                                f"价格筛选第{attempt}/{max_price_retry}次：未展开价格输入面板。",
                                task_name=task_name,
                            )
                            await random_sleep(1, 2)
                            continue

                        min_input, max_input = await _resolve_price_inputs()
                        if min_input is None or max_input is None:
                            log_time(
                                f"价格筛选第{attempt}/{max_price_retry}次：未找到可编辑价格输入框。",
                                task_name=task_name,
                            )
                            await random_sleep(1, 2)
                            continue

                        # 输入/失焦可能已自动提交；从填值前开始监听，只接受完整价格区间。
                        # 清空输入及只填最低价产生的中间请求不会被采用。
                        async def _submit_and_wait():
                            if has_min_price:
                                await _fill_price_input(min_input, min_price, "最低价")
                            if has_max_price:
                                await _fill_price_input(max_input, max_price, "最高价")
                            await _submit_price_filter(min_input, max_input, attempt)
                            await random_sleep(1.2, 2.5)

                        price_response = await _capture_new_request_response(
                            page,
                            API_URL_PATTERN,
                            _submit_and_wait,
                            timeout_ms=12000,
                            expected_keyword=keyword,
                            expected_page_number=1,
                            filters_changed_from=_last_search_request(),
                            expected_price_range=(min_price, max_price),
                        )
                        if price_response and price_response.ok and _mtop_response_succeeded(await price_response.json()):
                            final_response = price_response
                            price_filter_applied = True
                            log_time(
                                f"价格筛选提交成功（第{attempt}/{max_price_retry}次）。",
                                task_name=task_name,
                            )
                            break
                        log_time(
                            f"价格筛选第{attempt}/{max_price_retry}次提交完成但响应异常，准备重试。",
                            task_name=task_name,
                        )
                    except (PlaywrightTimeoutError, asyncio.TimeoutError):
                        try:
                            min_actual = await min_input.input_value() if min_input is not None else "n/a"
                        except Exception:
                            min_actual = "n/a"
                        try:
                            max_actual = await max_input.input_value() if max_input is not None else "n/a"
                        except Exception:
                            max_actual = "n/a"
                        log_time(
                            f"价格筛选第{attempt}/{max_price_retry}次超时，准备重试。min_actual={min_actual} max_actual={max_actual}",
                            task_name=task_name,
                        )
                    except Exception as e:
                        log_time(
                            f"价格筛选第{attempt}/{max_price_retry}次失败：{e}",
                            task_name=task_name,
                        )

                if not price_filter_applied:
                    log_time("价格筛选未确认成功，为避免使用未筛选的旧列表，任务停止。", task_name=task_name, level="error")
                    raise RuntimeError("PRICE_FILTER_NOT_APPLIED")

            if expected_publish_days is not None:
                async def _publish_age_response_is_valid(response):
                    if not response or not response.ok:
                        return False
                    if _search_request_publish_days(getattr(response, "request", None)) != str(expected_publish_days):
                        return False
                    try:
                        payload = await response.json()
                    except Exception:
                        return False
                    return _mtop_response_succeeded(payload)

                if not await _publish_age_response_is_valid(final_response):
                    search_diagnostics.phase = "最终重新应用新发布"
                    log_time(
                        f"后续排序或筛选请求未保留 publishDays={expected_publish_days}，最后重新应用发布时间条件。",
                        task_name=task_name,
                        level="warning",
                    )

                    async def _reapply_publish_age_filter():
                        await _click_unique_visible_text(page, "新发布")
                        await random_sleep(1, 2)
                        await _click_unique_visible_text(page, new_publish_option)
                        await random_sleep(2, 4)

                    try:
                        final_response = await _capture_new_request_response(
                            page,
                            API_URL_PATTERN,
                            _reapply_publish_age_filter,
                            timeout_ms=20000,
                            expected_keyword=keyword,
                            expected_page_number=1,
                            filters_changed_from=_last_search_request(),
                            expected_publish_days=expected_publish_days,
                        )
                    except Exception as e:
                        log_time(
                            f"最终发布时间筛选请求未确认：{type(e).__name__}。为避免处理未筛选结果，任务停止。",
                            task_name=task_name,
                            level="error",
                        )
                        raise RuntimeError("PUBLISH_AGE_FILTER_NOT_APPLIED") from e

                    if not await _publish_age_response_is_valid(final_response):
                        log_time(
                            f"最终响应未通过 publishDays={expected_publish_days} 与闲鱼业务状态校验，任务停止。",
                            task_name=task_name,
                            level="error",
                        )
                        raise RuntimeError("PUBLISH_AGE_FILTER_NOT_APPLIED")

                    log_time(
                        f"最终第一页请求已确认 publishDays={expected_publish_days} 且闲鱼业务响应成功。",
                        task_name=task_name,
                    )
                    if price_sort_applied:
                        log_time(
                            "闲鱼最终发布时间筛选重置了价格排序；结果按闲鱼默认最新顺序返回，价格筛选条件保留。",
                            task_name=task_name,
                            level="warning",
                        )

            log_time(
                "Applying filters | "
                f"free_shipping={int(free_shipping)} | "
                f"inspection_service={int(inspection_service)} | "
                f"account_assurance={int(account_assurance)} | "
                f"super_shop={int(super_shop)} | "
                f"brand_new={int(brand_new)} | "
                f"strict_selected={int(strict_selected)} | "
                f"resale={int(resale)} | "
                f"new_publish={new_publish_option or '不限'} | "
                f"price_sort_order={price_sort_order} | "
                f"region={region_filter or '不限'}",
                task_name=task_name
            )

            log_time("所有筛选已完成，开始处理商品列表...", task_name=task_name)

            current_response = final_response if final_response and final_response.ok else initial_response
            for page_num in range(1, max_pages + 1):
                if stop_scraping: break
                log_time(f"开始处理第 {page_num}/{max_pages} 页 ...", task_name=task_name)

                if page_num > 1:
                    search_diagnostics.phase = "翻页"
                    try:
                        current_response = await advance_search_page(
                            page, API_URL_PATTERN, random_sleep, timeout_ms=20000,
                            expected_keyword=keyword, expected_page_number=page_num,
                            previous_request=getattr(current_response, "request", None),
                        )
                        if current_response is None:
                            log_time("未找到可用的下一页按钮或翻页响应，停止翻页。", task_name=task_name)
                            break
                    except (PlaywrightTimeoutError, asyncio.TimeoutError):
                        log_time(f"翻页到第 {page_num} 页超时，停止翻页。", task_name=task_name)
                        end_reason = "操作终止-结束原因：翻页超时，停止翻页"
                        break

                if not (current_response and current_response.ok):
                    log_time(f"第 {page_num} 页响应无效，跳过。", task_name=task_name)
                    continue

                await require_page_login(page, task_name)
                search_diagnostics.selected(current_response, page_num)
                response_payload = await current_response.json()
                if has_min_price or has_max_price:
                    if not _search_request_matches_price_range(
                        getattr(current_response, "request", None), min_price, max_price,
                    ) or not _mtop_response_succeeded(response_payload):
                        log_time(
                            f"第 {page_num} 页请求未保留价格区间 {min_price or '不限'}–{max_price or '不限'}，或闲鱼业务响应失败；任务停止。",
                            task_name=task_name, level="error",
                        )
                        raise RuntimeError("PRICE_FILTER_NOT_APPLIED")
                if new_publish_option:
                    observed_publish_days = _search_request_publish_days(getattr(current_response, "request", None))
                    _detail_logger.debug(
                        "发布时间筛选响应：页=%d/%d，选项=%s，预期 publishDays=%s，实际 publishDays=%s，条件一致=%s，HTTP=%s，闲鱼业务成功=%s",
                        page_num, max_pages, new_publish_option, expected_publish_days, observed_publish_days,
                        observed_publish_days == str(expected_publish_days), getattr(current_response, "status", None),
                        _mtop_response_succeeded(response_payload),
                        extra={"diagnostic": "detail", "stage": "发布时间筛选", "event": "publish_time_response"},
                    )
                basic_items = await _parse_search_results_json(response_payload, f"第 {page_num} 页")
                parsed_item_count = len(basic_items)
                if new_publish_option:
                    basic_items, excluded_by_publish_time = filter_items_by_publish_age(
                        basic_items,
                        new_publish_option,
                    )
                    if excluded_by_publish_time:
                        log_time(
                            f"发布时间本地复核：{new_publish_option}，排除 {excluded_by_publish_time} 件超期、未知或无效时间的商品；各项原因请查看“详细日志”。",
                            task_name=task_name,
                            level="warning",
                        )
                if not basic_items:
                    _detail_logger.debug(
                        "商品列表处理停止：页=%d/%d，接口解析数量=%d，本地复核后数量=0，停止原因=%s，当前流程不再翻页",
                        page_num, max_pages, parsed_item_count,
                        "本地发布时间复核排除了本页全部商品" if parsed_item_count else "接口解析结果为空",
                        extra={"diagnostic": "detail", "stage": "采集", "event": "empty_page_stop"},
                    )
                    break

                if visual_settings["image_prefilter_enabled"]:
                    log_time(f"第 {page_num} 页图片预筛：逐件处理；通过的商品先写入去重历史。", task_name=task_name)

                    class DedupCheckError(RuntimeError):
                        pass

                    async def is_duplicate_for_prefilter(item):
                        key = build_result_dedup_item_id({"商品信息": item})
                        if not key or key in processed_item_ids:
                            return True
                        if use_storage_dedup:
                            item_id = build_result_dedup_item_id({"商品信息": item})
                            if not item_id:
                                return True
                            try:
                                return owner_storage.result_exists(item_id, owner_id=owner_id, task_name=task_name)
                            except Exception as exc:
                                raise DedupCheckError(f"商品 #{item_id} 去重历史查询失败") from exc
                        return False

                    async def collect_prefilter_images(item):
                        nonlocal cookie_fingerprint
                        log_time(f"采集图片预筛资料：商品 #{item.get('商品ID', '未知')}", task_name=task_name)
                        await random_sleep(3, 6)
                        image_page = await _new_monitor_page(context, hidden_headed_mode, task_name)
                        risk_detected = False
                        try:
                            response, detail = await load_detail_response(
                                image_page, item["商品链接"], DETAIL_API_URL_PATTERN,
                            )
                            if not response.ok:
                                raise RuntimeError("商品详情响应无效")
                            if "FAIL_SYS_USER_VALIDATE" in str(detail.get("ret", [])):
                                raise PrefilterRiskControl("FAIL_SYS_USER_VALIDATE")
                            item_do = await safe_get(detail, "data", "itemDO", default={})
                            attach_product_description(item, item_do)
                            if not _passes_product_keyword_rule(keyword, item, item_do, task_name):
                                raise PrefilterItemRejected()
                            if not _passes_keyword_exclusion(exclusion_settings, item, item_do, task_name):
                                raise PrefilterItemRejected()
                            image_infos = item_do.get("imageInfos") or []
                            item["商品图片列表"] = [image["url"] for image in image_infos
                                                       if isinstance(image, dict) and isinstance(image.get("url"), str)]
                            if item["商品图片列表"]:
                                item["商品主图链接"] = item["商品图片列表"][0]
                            return detail
                        except PrefilterRiskControl:
                            risk_detected = True
                            await _handle_manual_verification(image_page)
                            raise
                        finally:
                            try:
                                if not image_page.is_closed():
                                    await image_page.close()
                            except Exception as e:
                                log_time(f"关闭图片预筛页面失败: {e}", task_name=task_name, level="warning")
                            if not risk_detected:
                                if current_account_name and state_file_path:
                                    cookie_fingerprint = await refresh_account_cookies(
                                        context, state_file_path, cookie_fingerprint, current_account_name, task_name,
                                    )
                                await random_sleep(2, 4)
                                await random_sleep(15, 30)

                    async def save_prefilter_entry(entry, candidate=False, count_created=False):
                        nonlocal processed_item_count
                        item = entry["item"]
                        record = {
                            "公开信息浏览时间": datetime.now().isoformat(), "搜索关键字": keyword,
                            "任务名称": task_name, "AI标准": task_config.get("ai_prompt_criteria_file", "N/A"),
                            "商品信息": item, "卖家信息": {}, **visual_settings,
                            "image_prefilter": entry["image_prefilter"], "is_recommended": False,
                            "ai_analysis": prefilter_analysis(entry["image_prefilter"], candidate=candidate),
                        }
                        if candidate:
                            from src.article_recognition import new_recognition_state
                            record["商品信息"] = dict(item)
                            record["商品信息"]["_article_recognition"] = new_recognition_state()
                        meta = await save_to_jsonl(record, keyword, return_meta=True)
                        if meta.get("saved"):
                            item_id = build_result_dedup_item_id({"商品信息": item})
                            if item_id:
                                processed_item_ids.add(item_id)
                                if meta.get("created"):
                                    log_time(f"商品 #{item_id} 已写入结果和去重历史。", task_name=task_name)
                            if meta.get("created") and count_created:
                                processed_item_count += 1
                                save_task_stats(task_name, processed_item_count, recommended_item_count)
                        return meta

                    async def discard_prefilter_entry(entry):
                        nonlocal processed_item_count
                        item = entry["item"]
                        item_id = build_result_dedup_item_id({"商品信息": item})
                        if item_id:
                            processed_item_ids.add(item_id)
                        processed_item_count += 1
                        save_task_stats(task_name, processed_item_count, recommended_item_count)
                        log_time(f"图片预筛排除商品 #{item.get('商品ID', '未知')}：{entry['image_prefilter']['evidence']}", task_name=task_name)

                    def prefilter_progress(index, total, result):
                        log_time(
                            f"[图片预筛 {i}/{total_items_on_page}] {result['status']}：{result['evidence']}",
                            task_name=task_name,
                        )

                total_items_on_page = len(basic_items)
                for i, item_data in enumerate(basic_items, 1):
                    set_item_context(extract_result_product_item_id({"商品信息": item_data}))
                    price_rejection = price_rejection_reason(item_data.get("当前售价"), min_price, max_price)
                    if price_rejection:
                        log_time(
                            f"价格本地复核未通过，跳过商品 #{item_data.get('商品ID', '未知')}：{price_rejection}。",
                            task_name=task_name, level="warning",
                        )
                        continue
                    if debug_limit > 0 and processed_item_count >= debug_limit:
                        log_time(f"已达到调试上限 ({debug_limit})，停止获取新商品。", task_name=task_name)
                        stop_scraping = True
                        end_reason = f"操作终止-结束原因：已达到调试上限 ({debug_limit})"
                        break

                    unique_key = build_result_dedup_item_id({"商品信息": item_data})
                    if not unique_key or unique_key in processed_item_ids:
                        log_time(f"[页内进度 {i}/{total_items_on_page}] 商品 '{item_data['商品标题'][:20]}...' 已存在，跳过。", task_name=task_name)
                        continue

                    dedup_item_id = build_result_dedup_item_id({"商品信息": item_data})
                    if use_storage_dedup:
                        if not dedup_item_id:
                            log_time(
                                f"[页内进度 {i}/{total_items_on_page}] 商品缺少可用去重键，跳过：{item_data.get('商品标题', '')[:20]}...",
                                task_name=task_name,
                                level="warning",
                            )
                            continue
                        try:
                            if owner_storage.result_exists(dedup_item_id, owner_id=owner_id, task_name=task_name):
                                processed_item_ids.add(unique_key)
                                log_time(
                                    f"[页内进度 {i}/{total_items_on_page}] 商品 #{dedup_item_id} 命中数据库去重，跳过。",
                                    task_name=task_name,
                                )
                                continue
                        except Exception as e:
                            log_time(f"商品 #{dedup_item_id} 数据库预去重检查失败，停止任务: {e}", task_name=task_name, level="error")
                            return processed_item_count, recommended_item_count, "DEDUP_CHECK_FAILED"

                    cached_entry = None
                    prefilter_checkpoint = None
                    if visual_settings["image_prefilter_enabled"]:
                        try:
                            accepted_entries = await prefilter_page(
                                [item_data],
                                collect=collect_prefilter_images,
                                recognize=lambda item: recognize_product_images(
                                    item, visual_settings, owner_id=owner_id,
                                ),
                                is_duplicate=is_duplicate_for_prefilter,
                                reject=discard_prefilter_entry,
                                progress=prefilter_progress,
                                limit=1,
                                fatal_exceptions=(MonitorWindowError,),
                            )
                        except PrefilterRiskControl:
                            end_reason = "RISK_CONTROL:FAIL_SYS_USER_VALIDATE"
                            record_risk_control(current_account_name, "FAIL_SYS_USER_VALIDATE", task_name)
                            return processed_item_count, recommended_item_count, end_reason
                        except DedupCheckError as e:
                            log_time(f"图片预筛前去重检查失败，停止任务: {e}", task_name=task_name, level="error")
                            return processed_item_count, recommended_item_count, "DEDUP_CHECK_FAILED"
                        if not accepted_entries:
                            continue
                        cached_entry = accepted_entries[0]
                        official_item_id = extract_result_product_item_id({"商品信息": item_data})
                        if not official_item_id:
                            log_time(
                                "图片预筛通过，但无法从商品信息或链接提取闲鱼商品ID；为避免写入不可去重记录，跳过该商品。",
                                task_name=task_name,
                                level="error",
                            )
                            continue
                        item_data["商品ID"] = official_item_id
                        cached_entry["item"]["商品ID"] = official_item_id
                        log_time(
                            f"[页内进度 {i}/{total_items_on_page}] 商品 #{official_item_id} 图片预筛通过。",
                            task_name=task_name,
                        )
                        if checkpoint_to_jsonl or not recommendation_enabled:
                            log_time("图片预筛通过，立即逐条写入结果历史。", task_name=task_name)
                            prefilter_checkpoint = await save_prefilter_entry(
                                cached_entry,
                                candidate=not recommendation_enabled and not os.environ.get("GOOFISH_WORKFLOW_SESSION_ID"),
                                count_created=not recommendation_enabled and not os.environ.get("GOOFISH_WORKFLOW_SESSION_ID"),
                            )
                            if not prefilter_checkpoint.get("saved"):
                                log_time("图片预筛通过记录写入失败，跳过后续处理以避免丢失去重记录。", task_name=task_name, level="error")
                                continue
                            if not prefilter_checkpoint.get("created"):
                                if unique_key:
                                    processed_item_ids.add(unique_key)
                                log_time("图片预筛通过商品已存在于历史记录，跳过后续处理。", task_name=task_name)
                                continue
                        if not recommendation_enabled and not os.environ.get("GOOFISH_WORKFLOW_SESSION_ID"):
                            continue

                    if cached_entry is None:
                        log_time(f"[页内进度 {i}/{total_items_on_page}] 发现新商品，获取详情: {item_data['商品标题'][:30]}...", task_name=task_name)
                        # --- 修改: 访问详情页前的等待时间，模拟用户在列表页上看了一会儿 ---
                        await random_sleep(3, 6) # 原来是 (2, 4)

                    detail_page = None
                    try:
                        if cached_entry is None:
                            detail_page = await _new_monitor_page(context, hidden_headed_mode, task_name)
                            detail_response, detail_json = await load_detail_response(
                                detail_page, item_data["商品链接"], DETAIL_API_URL_PATTERN,
                            )
                        if cached_entry is not None or detail_response.ok:
                            if cached_entry is not None:
                                detail_json = cached_entry["detail_json"]

                            ret_string = str(await safe_get(detail_json, 'ret', default=[]))
                            if "FAIL_SYS_USER_VALIDATE" in ret_string:
                                print("\n==================== 风控触发 ====================")
                                print("检测到系统验证请求 (FAIL_SYS_USER_VALIDATE)")
                                print("触发风控保护机制，任务将立即终止。")
                                print("==================================================")
                                stop_scraping = True
                                end_reason = "RISK_CONTROL:FAIL_SYS_USER_VALIDATE"
                                record_risk_control(current_account_name, "FAIL_SYS_USER_VALIDATE", task_name)
                                if detail_page is not None:
                                    await _handle_manual_verification(detail_page)
                                else:
                                    await _handle_manual_verification(page)
                                return processed_item_count, recommended_item_count, end_reason


                            # 解析商品详情数据并更新 item_data
                            item_do = await safe_get(detail_json, 'data', 'itemDO', default={})
                            attach_product_description(item_data, item_do)
                            if not _passes_product_keyword_rule(keyword, item_data, item_do, task_name):
                                if current_account_name and state_file_path:
                                    cookie_fingerprint = await refresh_account_cookies(
                                        context, state_file_path, cookie_fingerprint, current_account_name, task_name,
                                    )
                                await random_sleep(15, 30)
                                continue
                            if not _passes_keyword_exclusion(exclusion_settings, item_data, item_do, task_name):
                                if current_account_name and state_file_path:
                                    cookie_fingerprint = await refresh_account_cookies(
                                        context, state_file_path, cookie_fingerprint, current_account_name, task_name,
                                    )
                                await random_sleep(15, 30)
                                continue
                            seller_do = await safe_get(detail_json, 'data', 'sellerDO', default={})

                            reg_days_raw = await safe_get(seller_do, 'userRegDay', default=0)
                            registration_duration_text = format_registration_days(reg_days_raw)

                            # --- START: 新增代码块 ---

                            # 1. 提取该商品的完整图片列表
                            image_infos = await safe_get(item_do, 'imageInfos', default=[])
                            if image_infos:
                                # 使用列表推导式获取所有有效的图片URL
                                all_image_urls = [img.get('url') for img in image_infos if img.get('url')]
                                if all_image_urls:
                                    # 用新的字段存储图片列表，替换掉旧的单个链接
                                    item_data['商品图片列表'] = all_image_urls
                                    # (可选) 仍然保留主图链接，以防万一
                                    item_data['商品主图链接'] = all_image_urls[0]

                            # 2. 提取“已用年限”（优先结构化字段，兜底标签拼接）
                            used_years = ""
                            cpv_labels = await safe_get(item_do, 'cpvLabels', default=[])
                            item_label_ext_list = await safe_get(item_do, 'itemLabelExtList', default=[])
                            if isinstance(cpv_labels, list):
                                for label in cpv_labels:
                                    if not isinstance(label, dict):
                                        continue
                                    if label.get('propertyName') == "已用年限":
                                        used_years = (label.get('valueName') or '').strip()
                                        break
                            if not used_years:
                                if isinstance(item_label_ext_list, list):
                                    for label in item_label_ext_list:
                                        if not isinstance(label, dict):
                                            continue
                                        props = str(label.get('properties') or '')
                                        if "已用年限:" in props:
                                            used_years = props.split("已用年限:", 1)[1].split("##", 1)[0].strip()
                                            break
                            if used_years:
                                item_data['已用年限'] = used_years

                            # 详情页有明确鞋码时保存原值，供结果与货号识别页面展示。
                            shoe_size = extract_shoe_size(cpv_labels, item_label_ext_list)
                            if shoe_size:
                                item_data['商品鞋码'] = shoe_size

                            # --- END: 新增代码块 ---
                            item_data['“想要”人数'] = await safe_get(item_do, 'wantCnt', default=item_data.get('“想要”人数', 'NaN'))
                            item_data['浏览量'] = await safe_get(item_do, 'browseCnt', default='-')
                            # ...[此处可添加更多从详情页解析出的商品信息]...

                            # 调用核心函数采集卖家信息
                            user_profile_data = {}
                            user_id = await safe_get(seller_do, 'sellerId')
                            if user_id and recommendation_enabled:
                                # 新的、高效的调用方式:
                                user_profile_data = await fetch_user_profile(
                                    context, str(user_id), hidden_headed_mode, task_name,
                                )
                            elif not user_id:
                                print("   [警告] 未能从详情API中获取到卖家ID。")
                            seller_credit_level_text = user_profile_data.get('卖家信用等级')
                            if not seller_credit_level_text:
                                seller_credit_level_text = await safe_get(seller_do, 'zhimaLevelInfo', 'levelName')
                                if seller_credit_level_text:
                                    user_profile_data['卖家信用等级'] = seller_credit_level_text
                            user_profile_data['卖家注册时长'] = registration_duration_text

                            # 构建基础记录，包含任务元数据
                            final_record = {
                                "公开信息浏览时间": datetime.now().isoformat(),
                                "搜索关键字": keyword,
                                "任务名称": task_config.get('task_name', 'Untitled Task'),
                                "AI标准": task_config.get('ai_prompt_criteria_file', 'N/A'),
                                "personal_only": personal_only,
                                "free_shipping": free_shipping,
                                "inspection_service": inspection_service,
                                "account_assurance": account_assurance,
                                "super_shop": super_shop,
                                "brand_new": brand_new,
                                **visual_settings,
                                "strict_selected": strict_selected,
                                "resale": resale,
                                "new_publish_option": new_publish_option or None,
                                "price_sort_order": price_sort_order,
                                "region": region_filter or None,
                                "商品信息": item_data,
                                "卖家信息": user_profile_data
                            }
                            if cached_entry is not None:
                                final_record["image_prefilter"] = cached_entry["image_prefilter"]

                            # 当前任务使用的Bayes版本，供预计算与推荐度融合统一使用
                            bayes_profile = task_config.get("bayes_profile", "bayes_v1")

                            # Bayes先验预计算，供后续AI分析使用（失败不影响主流程）
                            try:
                                bayes_precalc = build_bayes_precalc(
                                    final_record,
                                    bayes_profile,
                                    owner_id=owner_id,
                                )
                                if bayes_precalc:
                                    final_record["ml_precalc"] = {"bayes": bayes_precalc}
                            except Exception as e:
                                log_time(f"Bayes预计算失败: {e}", task_name=task_name)

                            # --- START: 实时AI分析和通知 ---
                            should_notify = False
                            notify_item_data = item_data
                            notify_reason = "无"
                            ai_analysis_result = None

                            # 检查是否跳过AI分析
                            if not recommendation_enabled:
                                log_time("未启用AI推荐，仅保存候选。", task_name=task_name)
                                # 跳过AI分析时不需要下载图片，避免无意义的IO开销
                                downloaded_image_paths = []
                                should_notify = False
                                final_record["ai_analysis"] = {
                                    "analysis_stage": "CANDIDATE_ONLY", "is_recommended": False,
                                    "reason": "未启用AI推荐，仅保存候选商品",
                                }
                            else:
                                current_item_id = item_data.get("商品ID", "未知ID")
                                log_time(f"开始对商品 #{current_item_id} 进行实时AI分析...", task_name=task_name)
                                
                                # 方案2：不再注入image_url/base64，避免为多模态下载冗余图片
                                downloaded_image_paths = []

                                # 2. 获取AI分析
                                if ai_prompt_text:
                                    try:
                                        # 注意：这里我们将整个记录传给AI，让它拥有最全的上下文
                                        ai_analysis_result = await get_ai_analysis(
                                            final_record,
                                            downloaded_image_paths,
                                            prompt_text=ai_prompt_text,
                                            owner_id=owner_id,
                                            bayes_profile=bayes_profile,
                                        )
                                        if ai_analysis_result:
                                            if cached_entry is not None:
                                                ai_analysis_result["image_prefilter"] = cached_entry["image_prefilter"]
                                            final_record['ai_analysis'] = ai_analysis_result
                                            level = ai_analysis_result.get("recommendation_level", "未知")
                                            score = ai_analysis_result.get("confidence_score")
                                            score_text = f"{float(score):.2f}" if isinstance(score, (int, float)) else "未知"
                                            recommended_flag = _is_ai_recommended(ai_analysis_result)
                                            log_time(
                                                f"AI分析完成。推荐等级: {level}，置信度: {score_text}，是否推荐: {recommended_flag}",
                                                task_name=task_name,
                                            )
                                        else:
                                            final_record['ai_analysis'] = {'error': 'AI分析经过多次重试后返回None。'}
                                    except AICallFailureException as e:
                                        print(f"\n==================== AI调用失败 ====================")
                                        print(f"AI调用连续失败，任务 '{task_name}' 将停止。")
                                        print(f"失败原因: {e}")
                                        print("==================================================")
                                        # 删除下载的图片文件
                                        for img_path in downloaded_image_paths:
                                            try:
                                                if os.path.exists(img_path):
                                                    os.remove(img_path)
                                                    print(f"   [图片] 已删除临时图片文件: {img_path}")
                                            except Exception as ex:
                                                print(f"   [图片] 删除图片文件时出错: {ex}")
                                        # 发送任务终止通知
                                        from src.notifier import notifier
                                        await notifier.send_task_completion_notification(
                                            task_name,
                                            f"AI调用失败-结束原因：{e}",
                                            processed_item_count,
                                            recommended_item_count,
                                            owner_id=owner_id,
                                            bound_task=task_name,
                                            bound_account=bound_account,
                                        )
                                        # 停止任务
                                        stop_scraping = True
                                        end_reason = f"AI_CALL_FAILURE:{e}"
                                        if detail_page is not None:
                                            await detail_page.close()
                                        await browser.close()
                                        return processed_item_count, recommended_item_count, end_reason
                                    except Exception as e:
                                        print(f"   -> AI分析过程中发生严重错误: {e}")
                                        final_record['ai_analysis'] = {'error': str(e)}
                                else:
                                    print("   -> 任务未配置AI prompt，跳过分析。")

                                # 删除下载的图片文件，节省空间
                                for img_path in downloaded_image_paths:
                                    try:
                                        if os.path.exists(img_path):
                                            os.remove(img_path)
                                            print(f"   [图片] 已删除临时图片文件: {img_path}")
                                    except Exception as e:
                                        print(f"   [图片] 删除图片文件时出错: {e}")

                                # 3. 标记推荐商品，后续仅在落库成功时通知
                                if _is_ai_recommended(ai_analysis_result):
                                    should_notify = True
                                    item_data_with_analysis = item_data.copy()
                                    item_data_with_analysis['ai_analysis'] = ai_analysis_result
                                    notify_item_data = item_data_with_analysis
                                    notify_reason = ai_analysis_result.get("reason", "无")
                            # --- END: 实时AI分析和通知 ---

                            # 4. 先幂等保存，保存成功且首次创建才允许通知
                            if cached_entry is not None and isinstance(final_record.get("ai_analysis"), dict):
                                final_record["ai_analysis"]["image_prefilter"] = cached_entry["image_prefilter"]
                            final_record["is_recommended"] = should_notify
                            # 只有本次完整落库的结果才加入识图队列；历史重复记录不会被覆盖。
                            from src.article_recognition import new_recognition_state
                            final_record.setdefault("商品信息", {})["_article_recognition"] = new_recognition_state()
                            save_meta = await save_to_jsonl(
                                final_record,
                                keyword,
                                return_meta=True,
                                update_existing=bool(prefilter_checkpoint),
                                workflow_ready=True,
                            )
                            if not save_meta.get("saved"):
                                log_time("结果保存失败，跳过通知并继续后续流程。", task_name=task_name, level="warning")
                                continue

                            checkpoint_created = bool(
                                prefilter_checkpoint and prefilter_checkpoint.get("created")
                            )
                            if (
                                not save_meta.get("created")
                                and not save_meta.get("updated")
                                and not checkpoint_created
                            ):
                                processed_item_ids.add(unique_key)
                                log_time("结果命中去重（并发或历史数据），本次不通知。", task_name=task_name)
                                continue

                            log_time("商品已保存", task_name=task_name)
                            if should_notify and not save_meta.get("reprocessed"):
                                log_time("结果首次入库且满足通知条件，开始发送通知。", task_name=task_name)
                                await send_all_notifications(
                                    notify_item_data,
                                    notify_reason,
                                    owner_id=owner_id,
                                    bound_task=task_name,
                                    bound_account=bound_account,
                                )
                            elif should_notify and save_meta.get("reprocessed"):
                                log_time("商品已按用户请求重新处理，本次不重复发送推荐通知。", task_name=task_name)

                            processed_item_ids.add(unique_key)
                            processed_item_count += 1
                            # 首次入库且满足推荐/跳过AI直推时才增加推荐计数
                            if should_notify:
                                recommended_item_count += 1
                            log_time(f"商品处理流程完毕。累计处理 {processed_item_count} 个新商品，其中 {recommended_item_count} 个被推荐。", task_name=task_name)
                            
                            # 保存任务统计数据
                            save_task_stats(task_name, processed_item_count, recommended_item_count)

                            # 每处理一个商品尝试刷新Cookie，保持运行期状态最新
                            if current_account_name and state_file_path:
                                cookie_fingerprint = await refresh_account_cookies(
                                    context,
                                    state_file_path,
                                    cookie_fingerprint,
                                    current_account_name,
                                    task_name,
                                )

                            # --- 修改: 增加单个商品处理后的主要延迟 ---
                            log_time("[请求间隔优化] 执行一次主要的随机延迟以模拟用户浏览间隔...", task_name=task_name)
                            await random_sleep(15, 30) # 原来是 (8, 15)，这是最重要的修改之一
                        else:
                            print(f"   错误: 获取商品详情API响应失败，状态码: {detail_response.status}")
                            if AI_DEBUG_MODE:
                                print(f"--- [DETAIL DEBUG] FAILED RESPONSE from {item_data['商品链接']} ---")
                                try:
                                    print(await detail_response.text())
                                except Exception as e:
                                    print(f"无法读取响应内容: {e}")
                                print("----------------------------------------------------")

                    except MonitorWindowError:
                        raise
                    except (PlaywrightTimeoutError, asyncio.TimeoutError):
                        print(f"   错误: 访问商品详情页或等待API响应超时。")
                    except Exception as e:
                        print(f"   错误: 处理商品详情时发生未知错误: {e}")
                    finally:
                        if detail_page is not None:
                            try:
                                if not detail_page.is_closed():
                                    await detail_page.close()
                            except Exception as e:
                                log_time(f"关闭商品详情页面失败: {e}", task_name=task_name, level="warning")
                        # --- 修改: 增加关闭页面后的短暂整理时间 ---
                        await random_sleep(2, 4) # 原来是 (1, 2.5)

                set_item_context("")
                # --- 新增: 在处理完一页所有商品后，翻页前，增加一个更长的"休息"时间 ---
                if not stop_scraping and page_num < max_pages:
                    print(f"--- 第 {page_num} 页处理完毕，准备翻页。执行一次页面间的长时休息... ---")
                    await random_sleep(25, 50)

        except XianyuLoginRequired as e:
            end_reason = str(e)
            log_time(end_reason, task_name=task_name, level="error")
        except MonitorWindowError as e:
            end_reason = f"BROWSER_WINDOW_ERROR:{e}"
            log_time(end_reason, task_name=task_name, level="error")
        except PriceSortApplyError as e:
            print(f"\n价格排序严格校验失败: {e.code} - {e}")
            end_reason = f"操作终止-结束原因：{e.code}:{e}"
        except PlaywrightTimeoutError as e:
            print(f"\n操作超时错误: 页面元素或网络响应未在规定时间内出现。\n{e}")
            end_reason = f"操作终止-结束原因：操作超时错误: {e}"
        except Exception as e:
            print(f"\n公开信息浏览过程中发生未知错误: {e}")
            end_reason = f"操作终止-结束原因：公开信息浏览过程中发生未知错误: {e}"
        finally:
            await window_control.close()
            await search_diagnostics.close()
            if end_reason.startswith("RISK_CONTROL"):
                log_time("人工验证流程已结束，正在结束任务...", task_name=task_name)
            elif end_reason.startswith("BROWSER_WINDOW_ERROR"):
                log_time("采集浏览器窗口控制失败，正在结束任务...", task_name=task_name, level="error")
            else:
                log_time("任务执行完毕，浏览器将在5秒后自动关闭...", task_name=task_name)
                await asyncio.sleep(5)
                if debug_limit:
                    input("按回车键关闭浏览器...")
            try:
                await browser.close()
            except Exception as e:
                log_time(f"关闭监控浏览器失败: {e}", task_name=task_name, level="warning")

    # 保存最终的任务统计数据（无论是否处理了商品）
    save_task_stats(task_name, processed_item_count, recommended_item_count)
    
    # 清理任务图片目录
    cleanup_task_images(task_config.get('task_name', 'default'))

    return processed_item_count, recommended_item_count, end_reason



