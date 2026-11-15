"""由 Web 服务持有普通查看窗口，采集结束不关闭这些窗口。"""

import asyncio
import logging

from src.monitor_browser_control import focus_browser_page, goofish_url, hub


logger = logging.getLogger(__name__)


class MonitorBrowserWindows:
    def __init__(self):
        self.playwright = None
        self.windows = {}
        self.lock = asyncio.Lock()

    async def open_process(self, owner_id, task_name, process):
        result = {"task_name": task_name}
        run = getattr(process, "_browser_control_run", None)
        if run is None:
            return {**result, "status": "not_ready", "message": "任务尚未接入浏览器控制，请重新启动该任务"}
        if run.owner_id != owner_id:
            return {**result, "status": "failed", "message": "无法访问该任务浏览器"}
        try:
            snapshot = await run.request()
            if snapshot.get("status") != "snapshot":
                status = snapshot.get("status")
                if status not in {"focused", "not_ready", "exited", "failed"}:
                    status = "failed"
                return {**result, "status": status, "message": snapshot.get("message", "任务页面暂时不可用")}
            async with self.lock:
                key = (owner_id, run.run_id, snapshot["account_key"])
                browser = self.windows.get(key)
                if browser is not None and browser.is_connected():
                    pages = [page for context in browser.contexts for page in context.pages if not page.is_closed()]
                    if pages:
                        await focus_browser_page(pages[-1])
                        return {**result, "status": "focused", "message": "已显示原有查看窗口"}
                    await browser.close()
                if self.playwright is None:
                    from playwright.async_api import async_playwright
                    self.playwright = await async_playwright().start()
                launch = {key: value for key, value in snapshot["launch_options"].items()
                          if key in {"channel", "executable_path", "args"}}
                browser = await self.playwright.chromium.launch(headless=False, **launch)
                try:
                    context = await browser.new_context(
                        storage_state=snapshot["storage_state"], **snapshot["context_options"],
                    )
                    if snapshot.get("init_script"):
                        await context.add_init_script(snapshot["init_script"])
                    page = await context.new_page()
                    self.windows[key] = browser
                    browser.on("disconnected", lambda _: self._forget(key, browser))
                    context.on("page", lambda new_page: self._watch_page(key, browser, new_page))
                    self._watch_page(key, browser, page)
                    try:
                        await page.goto(goofish_url(snapshot["url"]), wait_until="domcontentloaded", timeout=15000)
                    except Exception as exc:
                        logger.warning("查看窗口导航失败：%s", type(exc).__name__)
                        return {**result, "status": "opened", "message": "窗口已打开，页面加载失败，可在窗口中手动操作"}
                    return {**result, "status": "opened", "message": "已打开独立查看窗口，后台继续采集"}
                except BaseException:
                    await browser.close()
                    raise
        except Exception as exc:
            logger.warning("打开监控查看窗口失败：%s", type(exc).__name__)
            return {**result, "status": "failed", "message": "打开浏览器失败，请检查浏览器安装或稍后重试"}

    def _forget(self, key, browser):
        if self.windows.get(key) is browser:
            self.windows.pop(key, None)

    def _watch_page(self, key, browser, page):
        async def closed(_):
            if browser.is_connected() and not any(context.pages for context in browser.contexts):
                try:
                    await browser.close()
                except Exception as exc:
                    logger.warning("释放已关闭的查看窗口失败：%s", type(exc).__name__)
                self._forget(key, browser)
        page.on("close", closed)

    async def close(self):
        async with self.lock:
            for browser in list(self.windows.values()):
                try:
                    await browser.close()
                except Exception as exc:
                    logger.warning("关闭查看窗口失败：%s", type(exc).__name__)
            self.windows.clear()
            if self.playwright is not None:
                try:
                    await self.playwright.stop()
                except Exception as exc:
                    logger.warning("释放查看浏览器运行时失败：%s", type(exc).__name__)
                self.playwright = None
        await hub.close()


browser_windows = MonitorBrowserWindows()
