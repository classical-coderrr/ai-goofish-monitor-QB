import asyncio
import os
import json
from datetime import datetime

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError
from src.config import STORAGE_BACKEND
from src.logging_config import setup_logging, get_logger
from src.portable.app_paths import get_portable_runtime_paths, portable_browser_executable
from src.storage import get_storage
from src.xianyu_login import has_session_cookies, page_login_state, wait_for_page_login

_portable_runtime_paths = get_portable_runtime_paths()
STATE_DIR = str(_portable_runtime_paths.data_path("state")) if _portable_runtime_paths is not None else "state"
COOKIE_ALLOWED_DOMAINS = ("goofish.com",)
LOGIN_COOKIE_NAMES = {"_m_h5_tk", "cookie2", "sgcookie"}

logger = get_logger(__name__, service="system")

def _setup_logging_from_config():
    from src.config import (
        LOG_LEVEL,
        LOG_CONSOLE_LEVEL,
        LOG_DIR,
        LOG_MAX_BYTES,
        LOG_BACKUP_COUNT,
        LOG_RETENTION_DAYS,
        LOG_JSON_FORMAT,
        LOG_ENABLE_LEGACY
    )
    setup_logging(
        log_dir=LOG_DIR(),
        log_level=LOG_LEVEL(),
        console_level=LOG_CONSOLE_LEVEL(),
        max_bytes=LOG_MAX_BYTES(),
        backup_count=LOG_BACKUP_COUNT(),
        retention_days=LOG_RETENTION_DAYS(),
        enable_json=LOG_JSON_FORMAT(),
        enable_legacy=LOG_ENABLE_LEGACY()
    )

def _get_runtime_flags():
    from src.config import (
        LOGIN_IS_EDGE as CONFIG_LOGIN_IS_EDGE,
        RUNNING_IN_DOCKER as CONFIG_RUNNING_IN_DOCKER
    )
    return CONFIG_LOGIN_IS_EDGE(), CONFIG_RUNNING_IN_DOCKER()

def _default_context_options() -> dict:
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
    """过滤并标准化登录态Cookie，避免写入无关数据。"""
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

def _has_login_cookies(cookies: list) -> bool:
    """仅检查会话凭据；保存前还必须确认页面已登录。"""
    return has_session_cookies(cookies)

def _build_account_payload(snapshot_data: dict, display_name: str) -> dict:
    """组装账号信息文件内容。"""
    return {
        "display_name": display_name,
        "created_at": datetime.now().isoformat(),
        "last_used_at": None,
        "risk_control_count": 0,
        "risk_control_history": [],
        "cookies": snapshot_data.get("cookies", []),
        "origins": snapshot_data.get("origins", []),
        "env": snapshot_data.get("env"),
        "headers": snapshot_data.get("headers"),
        "page": snapshot_data.get("page"),
        "storage": snapshot_data.get("storage")
    }

def _save_account_file(account_data: dict) -> str:
    """按存储模式保存登录账号，并返回不含凭据的保存位置。"""
    if STORAGE_BACKEND() == "postgres":
        owner_id = os.getenv("GOOFISH_LOGIN_OWNER_ID", "").strip()
        if not owner_id:
            raise RuntimeError("缺少自动登录账号所属用户，已拒绝保存")
        storage = get_storage()
        existing_accounts = storage.get_user_platform_accounts(owner_id)
        state_data = {
            key: account_data.get(key)
            for key in ("cookies", "origins", "env", "headers", "page", "storage")
        }
        created = storage.save_user_platform_account(owner_id, {
            "platform": "goofish",
            "display_name": account_data.get("display_name"),
            "cookies": json.dumps(state_data, ensure_ascii=False),
            "risk_control_count": 0,
            "risk_control_history": [],
            "is_active": not existing_accounts,
        })
        return f"数据库账号 {created['id']}"

    ensure_state_dir()
    account_name = generate_unique_account_name()
    account_file_path = os.path.join(STATE_DIR, f"{account_name}.json")
    with open(account_file_path, 'w', encoding='utf-8') as f:
        json.dump(account_data, f, indent=2, ensure_ascii=False)
    return account_file_path

async def _build_snapshot(context, page) -> dict:
    """构建登录状态快照。"""
    full_state = await context.storage_state()
    standard_cookies = _filter_cookies_for_state(full_state.get("cookies", []))
    browser_env = await _capture_browser_env(page)
    headers = _build_snapshot_headers(browser_env)
    return {
        "capturedAt": datetime.now().isoformat(),
        "pageUrl": page.url,
        "page": {
            "pageUrl": page.url,
            "referrer": page.url,
            "visibilityState": "visible"
        },
        "env": browser_env,
        "storage": (browser_env or {}).get("storage", {}),
        "meta": {
            "droppedStorageKeys": {
                "local": [],
                "session": []
            }
        },
        "headers": headers,
        "cookies": standard_cookies,
        "origins": full_state.get("origins", []),
    }

async def _navigate_and_stabilize(page, target_url: str = "https://www.goofish.com/personal") -> None:
    """登录成功后跳转个人页并等待页面稳定，以提升 Cookie 完整性。"""
    try:
        logger.info(
            "登录成功后准备跳转个人页...",
            extra={"event": "login_profile_navigate_start", "target_url": target_url}
        )
        await page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
        try:
            await page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            await page.wait_for_timeout(2000)
        logger.info(
            "个人页加载完成，等待页面稳定...",
            extra={"event": "login_profile_loaded"}
        )
    except Exception as e:
        logger.warning(
            "跳转个人页失败，改为刷新当前页等待稳定",
            extra={"event": "login_profile_navigate_failed", "error": str(e)},
            exc_info=True
        )
        try:
            await page.reload(timeout=15000, wait_until="domcontentloaded")
            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
        except Exception as reload_error:
            logger.warning(
                "刷新等待稳定失败，继续尝试保存",
                extra={"event": "login_profile_reload_failed", "error": str(reload_error)},
                exc_info=True
            )
    await page.wait_for_timeout(3000)
    logger.info(
        "登录后页面已稳定，准备保存Cookie",
        extra={"event": "login_profile_stabilized"}
    )

async def _capture_browser_env(page):
    """抓取浏览器环境快照，失败时返回空对象。"""
    try:
        return await page.evaluate('''() => {
            // 从浏览器中获取真实的环境信息
            const intl = (() => {
                try {
                    return Intl.DateTimeFormat().resolvedOptions();
                } catch (e) {
                    return {};
                }
            })();

            const uaData = (() => {
                try {
                    return navigator.userAgentData ? navigator.userAgentData.toJSON() : null;
                } catch (e) {
                    return null;
                }
            })();

            // 过滤存储数据，只保留简单的数据类型，避免保存复杂的 JavaScript 代码
            const filterStorageData = (storage) => {
                const filtered = {};
                for (let i = 0; i < storage.length; i += 1) {
                    const key = storage.key(i);
                    if (key !== null) {
                        try {
                            const value = storage.getItem(key);
                            // 过滤掉包含大量 JavaScript 代码的项
                            if (value && typeof value === 'string') {
                                // 检查值的大小，过滤掉过大的内容
                                if (value.length > 1000) {
                                    continue;
                                }
                                // 检查是否包含 JavaScript 代码特征
                                const hasJsCode = value.includes('function') || value.includes('{') && value.includes('}') && value.includes(';') || value.includes('return');
                                if (hasJsCode) {
                                    continue;
                                }
                            }
                            filtered[key] = value;
                        } catch (e) {
                            continue;
                        }
                    }
                }
                return filtered;
            };

            return {
                navigator: {
                    userAgent: navigator.userAgent,
                    platform: navigator.platform,
                    vendor: navigator.vendor,
                    language: navigator.language,
                    languages: navigator.languages,
                    hardwareConcurrency: navigator.hardwareConcurrency,
                    deviceMemory: navigator.deviceMemory,
                    webdriver: navigator.webdriver,
                    doNotTrack: navigator.doNotTrack,
                    maxTouchPoints: navigator.maxTouchPoints,
                    userAgentData: uaData,
                },
                screen: {
                    width: screen.width,
                    height: screen.height,
                    availWidth: screen.availWidth,
                    availHeight: screen.availHeight,
                    colorDepth: screen.colorDepth,
                    pixelDepth: screen.pixelDepth,
                    devicePixelRatio: window.devicePixelRatio,
                },
                intl,
                storage: {
                    local: (() => {
                        try {
                            return filterStorageData(localStorage);
                        } catch (e) {
                            return {};
                        }
                    })(),
                    session: (() => {
                        try {
                            return filterStorageData(sessionStorage);
                        } catch (e) {
                            return {};
                        }
                    })(),
                },
            };
        }''')
    except Exception:
        return {}

def _build_snapshot_headers(browser_env: dict) -> dict:
    """基于环境快照构造请求头，便于后续复用。"""
    navigator = (browser_env or {}).get("navigator") or {}
    headers = {
        "User-Agent": navigator.get("userAgent", ""),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
        "Accept-Language": navigator.get("language", ""),
        "Accept-Encoding": "gzip, deflate, br",
        "Referer": "https://www.goofish.com/",
        "Sec-Ch-Ua": '"Not_A Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"',
        "Sec-Ch-Ua-Mobile": "?1",
        "Sec-Ch-Ua-Platform": '"Android"',
        # 注意：不要写入 Sec-Fetch-*（浏览器自管头，覆盖会导致子资源 ERR_INVALID_ARGUMENT）
        "Upgrade-Insecure-Requests": "1",
        "Cache-Control": "max-age=0"
    }
    return {key: value for key, value in headers.items() if value}


def ensure_state_dir():
    """确保state目录存在"""
    os.makedirs(STATE_DIR, exist_ok=True)

def generate_unique_account_name():
    """生成唯一的账号名称"""
    ensure_state_dir()
    base_name = "auto_account"
    counter = 1
    while True:
        account_name = f"{base_name}_{counter}"
        if not os.path.exists(os.path.join(STATE_DIR, f"{account_name}.json")):
            return account_name
        counter += 1

async def main():
    _setup_logging_from_config()
    login_is_edge, running_in_docker = _get_runtime_flags()

    async with async_playwright() as p:
        logger.info("正在启动自动登录程序...", extra={"event": "login_start"})
        logger.info(
            "登录配置已加载",
            extra={
                "event": "login_config_loaded",
                "login_is_edge": login_is_edge,
                "running_in_docker": running_in_docker
            }
        )

        # 配置浏览器启动选项
        launch_options = {
            "headless": False,
            "args": ["--disable-web-security", "--allow-running-insecure-content"]
        }

        portable_browser = portable_browser_executable()
        if portable_browser is not None:
            browser = await p.chromium.launch(executable_path=str(portable_browser), **launch_options)
        elif login_is_edge:
            browser = await p.chromium.launch(channel="msedge", **launch_options)
        else:
            if running_in_docker:
                browser = await p.chromium.launch(**launch_options)
            else:
                browser = await p.chromium.launch(channel="chrome", **launch_options)

        # 使用桌面版浏览器上下文（与旧版 login.py 相同）
        context = await browser.new_context(**_default_context_options())
        page = await context.new_page()
        login_successful = False

        try:
            logger.info("正在打开咸鱼首页...", extra={"event": "login_open_home"})
            await page.goto("https://www.goofish.com/")
            logger.info("等待页面加载完成...", extra={"event": "login_wait_page"})

            # 等待登录按钮出现并点击
            try:
                await page.wait_for_selector("div.nick--RyNYtDXM", timeout=60000)
                await page.click("div.nick--RyNYtDXM")
                logger.info("已点击登录按钮", extra={"event": "login_click_button"})
            except PlaywrightTimeoutError as e:
                # 验证弹窗可能遮挡按钮，或验证完成后按钮已变化；继续检测登录态。
                logger.warning(
                    "登录按钮等待或点击超时，继续等待登录及验证完成，请勿关闭浏览器",
                    extra={"event": "login_button_timeout", "error": str(e)},
                    exc_info=True
                )

            # 等待登录完成 - 这里我们监听页面变化，当登录iframe消失时认为登录完成
            logger.info("=" * 50, extra={"event": "login_prompt"})
            logger.info(
                "自动登录程序已启动，请在打开的浏览器窗口中登录您的咸鱼账号。\n"
                "推荐使用APP扫码登录。\n"
                "登录成功并保存凭证后，浏览器将停留1分钟再自动关闭，无需手动关闭。",
                extra={"event": "login_prompt"}
            )
            logger.info("=" * 50, extra={"event": "login_prompt"})

            try:
                # 仅观察已有页面，未登录时不会仅凭 Cookie 或窗口消失保存账号。
                deadline = asyncio.get_running_loop().time() + 300
                logger.info("正在等待页面确认登录，请在浏览器内完成扫码或验证。", extra={"event": "login_waiting"})
                while asyncio.get_running_loop().time() < deadline and not page.is_closed():
                    if await page_login_state(page) == "authenticated":
                        snapshot_data = await _build_snapshot(context, page)
                        if _has_login_cookies(snapshot_data.get("cookies", [])):
                            # 保留原有成功后的稳定等待，再次确认状态才允许保存。
                            await page.wait_for_timeout(4000)
                            await _navigate_and_stabilize(page)
                            snapshot_data = await _build_snapshot(context, page)
                            if (await wait_for_page_login(page)
                                    and _has_login_cookies(snapshot_data.get("cookies", []))):
                                display_name = f"自动获取账号_{datetime.now().strftime('%m%d_%H%M')}"
                                account_data = _build_account_payload(snapshot_data, display_name)
                                account_file_path = _save_account_file(account_data)
                                logger.info(
                                    f"闲鱼页面已确认登录，账号凭证已保存到: {account_file_path}",
                                    extra={"event": "login_state_saved", "account_file_path": account_file_path},
                                )
                                login_successful = True
                                break
                    await page.wait_for_timeout(500)
                if not login_successful:
                    logger.warning(
                        "未确认闲鱼登录成功，不保存账号。请重新打开登录窗口完成扫码或验证。",
                        extra={"event": "login_unconfirmed_not_saved"},
                    )
            except Exception as e:
                logger.warning(
                    "登录过程失败，未验证的状态不会保存为账号",
                    extra={"event": "login_flow_error", "error_type": type(e).__name__},
                )
        except Exception as e:
            logger.error(
                "页面加载或登录流程出错",
                extra={"event": "login_page_error", "error": str(e)},
                exc_info=True
            )
        finally:
            # 凭证仍按原时机抓取和保存，仅延迟成功登录后的浏览器关闭。
            if login_successful:
                try:
                    logger.info(
                        "账号凭证已保存，浏览器将停留60秒后自动关闭...",
                        extra={"event": "login_browser_hold", "delay_seconds": 60}
                    )
                    await page.wait_for_timeout(60000)
                except Exception as e:
                    logger.warning(
                        "登录后页面停留结束或浏览器已关闭",
                        extra={"event": "login_browser_hold_interrupted", "error": str(e)},
                        exc_info=True
                    )
            # 关闭浏览器
            await browser.close()

            # 确保不生成xianyu_state.json文件
            if os.path.exists("xianyu_state.json"):
                try:
                    os.remove("xianyu_state.json")
                    logger.info(
                        "已删除临时文件 xianyu_state.json",
                        extra={"event": "login_temp_state_removed"}
                    )
                except Exception as e:
                    logger.warning(
                        "删除临时文件失败",
                        extra={"event": "login_temp_state_remove_failed", "error": str(e)},
                        exc_info=True
                    )

if __name__ == "__main__":
    asyncio.run(main())
