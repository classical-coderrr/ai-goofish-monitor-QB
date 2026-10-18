"""闲鱼登录确认：读取现有页面，不发起额外接口请求。"""

import asyncio
import logging
import math
import time
from urllib.parse import urlsplit


_logger = logging.getLogger(__name__)


class XianyuLoginRequired(RuntimeError):
    """登录缺失或无法确认，禁止将游客搜索结果交给采集。"""


def has_session_cookies(cookies, now=None):
    """仅作为快照预检，Cookie 存在不能代替页面登录确认。"""
    now = time.time() if now is None else now
    found = False
    for cookie in cookies if isinstance(cookies, list) else []:
        if not isinstance(cookie, dict):
            continue
        name = cookie.get("name")
        if name not in {"cookie2", "sgcookie", "_m_h5_tk"}:
            continue
        domain = str(cookie.get("domain") or "").lstrip(".").lower()
        if domain and domain != "goofish.com" and not domain.endswith(".goofish.com"):
            continue
        if not isinstance(cookie.get("value"), str) or not cookie["value"].strip():
            continue
        expires = cookie.get("expires", -1)
        if not isinstance(expires, (int, float)) or isinstance(expires, bool) or not math.isfinite(expires):
            return False
        if expires != -1 and expires <= now:
            return False
        if name in {"cookie2", "sgcookie"}:
            found = True
    return found


async def _visible(page, selector):
    locator = page.locator(selector)
    for index in range(await locator.count()):
        if await locator.nth(index).is_visible():
            return True
    return False


async def page_login_state(page):
    """返回 authenticated/login_required/unknown；错误时不猜测已登录。"""
    try:
        url = urlsplit(page.url)
        host = (url.hostname or "").lower()
        if url.scheme != "https" or (host != "goofish.com" and not host.endswith(".goofish.com")):
            return "unknown"
        if host == "passport.goofish.com" or url.path.rstrip("/") == "/login":
            return "login_required"
        if await _visible(page, "#alibaba-login-box, iframe[src*='mini_login'], iframe[src*='passport.goofish.com']"):
            return "login_required"
        if await _visible(page, "header [data-spm='nav'] [class*='nick--']:text-is('登录')"):
            return "login_required"
        # 当前闲鱼 header 的账号入口仅在 userData.isLogin 为真时带 personal 链接。
        if await _visible(page, "header [data-spm='nav'] a[href*='/personal'] [class*='nick--']"):
            return "authenticated"
        return "unknown"
    except Exception as exc:
        _logger.warning("读取闲鱼页面登录状态失败（%s）", type(exc).__name__,
                        extra={"event": "xianyu_login_check_failed"})
        return "unknown"


async def wait_for_page_login(page, timeout_seconds=8):
    """等待页面登录组件稳定；未知或未登录均不能通过。"""
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while True:
        state = await page_login_state(page)
        if state == "authenticated":
            return True
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0 or page.is_closed():
            return False
        await asyncio.sleep(min(0.25, remaining))


async def require_page_login(page, task_name):
    if not await wait_for_page_login(page):
        raise XianyuLoginRequired(
            "XIANYU_LOGIN_REQUIRED:闲鱼未登录或登录状态无法确认，请在账号管理重新登录，"
            "并确认任务绑定了更新后的账号；本次停止筛选和采集。"
        )
    _logger.info("已确认闲鱼页面登录成功，开始执行任务筛选。",
                 extra={"event": "xianyu_login_confirmed", "task_name": task_name, "stage": "登录确认"})
