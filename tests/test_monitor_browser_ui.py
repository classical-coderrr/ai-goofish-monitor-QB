"""任务按钮及真正无头采集、独立窗口的本地浏览器验收。"""

import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path

from playwright.async_api import async_playwright
from src import monitor_browser_control as control
from src.web.monitor_browsers import MonitorBrowserWindows


ROOT = Path(__file__).resolve().parents[1]


def browser_environment(test):
    folder = ROOT / ".tmp/development/task-browser-20261115/browser-runtime"
    folder.mkdir(parents=True, exist_ok=True)
    environment = patch.dict(os.environ, {key: str(folder) for key in ("TEMP", "TMP", "TMPDIR")})
    environment.start()
    test.addCleanup(environment.stop)


class TaskBrowserUiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        browser_environment(self)
        self.playwright = await async_playwright().start()
        self.addAsyncCleanup(self.playwright.stop)
        self.browser = await self.playwright.chromium.launch(channel="chrome", headless=True)
        self.addAsyncCleanup(self.browser.close)
        self.page = await self.browser.new_page(viewport={"width": 1280, "height": 900})
        await self.page.route("**/*", lambda route: route.fulfill(
            content_type="text/html", body='<meta charset="utf-8"><main></main>'))
        await self.page.goto("https://ui.test/")
        await self.page.add_style_tag(path=str(ROOT / "static/css/style.css"))
        for name in ("templates.js", "api.js", "app_interactions.js"):
            await self.page.add_script_tag(path=str(ROOT / "static/js/modules" / name))
        await self.page.evaluate("""() => {
            document.querySelector('main').innerHTML = templates.tasks();
            document.getElementById('tasks-section').classList.add('active');
            window.messages = [];
            window.Notification = Object.fromEntries(['success','warning','error'].map(
                kind => [kind, text => messages.push({kind,text})]));
            window.calls = []; window.pending = [];
            window.fetch = (url, options) => {
                calls.push({url, method:options.method});
                return new Promise(resolve => pending.push(resolve));
            };
            window.replyBrowser = (data, status=200) => pending.shift()({
                ok:status===200, status, json:async()=>data});
            window.refreshLoginStatusWidget = () => {};
            initAppInteractions(document.querySelector('main'));
            initializeMonitorBrowserButton();
        }""")

    async def enable(self):
        await self.page.evaluate("replyBrowser({supported:true,running_count:2})")
        await self.page.wait_for_function("!document.getElementById('open-monitor-browsers-btn').disabled")

    async def test_position_responsive_loading_and_duplicate_click(self):
        await self.enable()
        for width in (1280, 900, 480, 320):
            await self.page.set_viewport_size({"width": width, "height": 900})
            visible = await self.page.evaluate("""() => {
                const open = document.getElementById('open-monitor-browsers-btn').getBoundingClientRect();
                const add = document.getElementById('add-task-btn').getBoundingClientRect();
                return open.left >= 0 && open.right <= innerWidth && add.right <= innerWidth
                    && open.right <= add.left && Math.abs(open.top-add.top)<2;
            }""")
            self.assertTrue(visible, f"{width}px 下按钮必须紧邻且可见")
        button = self.page.locator("#open-monitor-browsers-btn")
        await button.click()
        self.assertEqual(await button.inner_text(), "打开中…")
        self.assertTrue(await button.is_disabled())
        await self.page.evaluate("openMonitorBrowsers(document.getElementById('open-monitor-browsers-btn'))")
        self.assertEqual(len(await self.page.evaluate("calls")), 2)
        self.assertEqual((await self.page.evaluate("calls[1]"))["method"], "POST")
        await self.page.evaluate("replyBrowser({message:'已打开 2 个任务浏览器',results:[{status:'opened'},{status:'focused'}]})")
        await self.page.wait_for_function("!document.getElementById('open-monitor-browsers-btn').disabled")
        self.assertEqual((await self.page.evaluate("messages.at(-1)"))["kind"], "success")

    async def test_partial_failure_empty_and_request_failure(self):
        await self.enable()
        button = self.page.locator("#open-monitor-browsers-btn")
        for response, status, kind, text in (
            ({"message": "已打开 1 个", "results": [{"task_name": "任务乙", "status": "failed", "message": "尚未就绪"}]}, 200, "warning", "任务乙"),
            ({"message": "当前没有正在运行的监控任务", "results": []}, 200, "success", "没有"),
            ({"detail": "控制通道暂时不可用"}, 500, "error", "控制通道"),
        ):
            await button.click()
            await self.page.evaluate("([data,status])=>replyBrowser(data,status)", [response, status])
            await self.page.wait_for_function("!document.getElementById('open-monitor-browsers-btn').disabled")
            message = await self.page.evaluate("messages.at(-1)")
            self.assertEqual(message["kind"], kind)
            self.assertIn(text, message["text"])

    async def test_docker_disabled_and_late_reply_does_not_change_new_view(self):
        await self.page.evaluate("replyBrowser({supported:false,reason:'Docker 不支持此功能'})")
        self.assertTrue(await self.page.locator("#open-monitor-browsers-btn").is_disabled())
        self.assertIn("Docker", await self.page.locator("#open-monitor-browsers-btn").get_attribute("title"))
        await self.page.evaluate("""() => {
            initializeMonitorBrowserButton();
            document.querySelector('main').innerHTML = templates.tasks();
            initializeMonitorBrowserButton();
            replyBrowser({supported:true});
        }""")
        self.assertTrue(await self.page.locator("#open-monitor-browsers-btn").is_disabled())
        await self.page.evaluate("replyBrowser({supported:false,reason:'Docker'})")
        self.assertTrue(await self.page.locator("#open-monitor-browsers-btn").is_disabled())

    def test_updated_assets_use_same_version(self):
        from html.parser import HTMLParser
        from urllib.parse import urlsplit, parse_qs
        urls = []

        class Assets(HTMLParser):
            def handle_starttag(self, tag, attrs):
                attributes = dict(attrs)
                if tag in ("script", "link"):
                    urls.append(attributes.get("src", attributes.get("href", "")))
        Assets().feed((ROOT / "templates/index.html").read_text(encoding="utf-8"))
        expected = {"/static/css/style.css", *(f"/static/js/modules/{name}.js" for name in
                    ("api", "templates", "app_interactions", "navigation"))}
        versions = {urlsplit(url).path: parse_qs(urlsplit(url).query).get("v") for url in urls
                    if urlsplit(url).path in expected}
        self.assertEqual(set(versions), expected)
        self.assertTrue(all(value == ["20261116-monitor-browser-1"] for value in versions.values()))


@unittest.skipUnless(os.name == "nt", "Windows 本地窗口验收")
class OfflineBrowserLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        browser_environment(self)

    async def test_headless_collectors_and_persistent_independent_windows(self):
        html = '<meta charset="utf-8"><h1>本地离线验收</h1><script>window.ticks=0;setInterval(()=>ticks++,20)</script>'
        hub = control.BrowserControlHub()
        manager = MonitorBrowserWindows()
        clients, processes, contexts, sources = [], [], [], []
        async with async_playwright() as playwright:
            collector = await playwright.chromium.launch(channel="chrome", headless=True)
            launches = []

            async def visible_launch(**kwargs):
                launches.append(kwargs)
                browser = await playwright.chromium.launch(**kwargs)
                original = browser.new_context

                async def offline_context(**options):
                    context = await original(**options)
                    await context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
                    return context
                browser.new_context = offline_context
                return browser

            async def stop_adapter():
                pass
            manager.playwright = SimpleNamespace(chromium=SimpleNamespace(launch=visible_launch), stop=stop_adapter)
            try:
                with patch.object(control, "desktop_available", return_value=True):
                    for index in range(2):
                        account = f"合成账号{index}"
                        context = await collector.new_context(viewport={"width": 980, "height": 720})
                        await context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
                        await context.add_cookies([{"name": "synthetic", "value": str(index), "domain": ".goofish.com", "path": "/"}])
                        page = await context.new_page()
                        await page.goto("https://www.goofish.com/search?q=offline")
                        await page.evaluate("value => localStorage.setItem('proof',value)", account)
                        contexts.append(context)
                        sources.append(page)

                        async def state(context=context, page=page, account=account):
                            return {"status": "snapshot", "account_key": account,
                                    "storage_state": await context.storage_state(),
                                    "context_options": {"viewport": {"width": 980, "height": 720}},
                                    "launch_options": {"channel": "chrome"}, "init_script": "", "url": page.url}
                        environment = {}
                        run = await hub.prepare(environment, "合成用户", f"任务{index}")
                        process = SimpleNamespace(returncode=None)
                        control.bind_browser_control(run, process)
                        with patch.dict(os.environ, environment):
                            client = control.MonitorBrowserClient(state).start()
                            clients.append(client)
                            await asyncio.wait_for(run.ready.wait(), 2)
                        processes.append(process)
                before = await sources[0].evaluate("ticks")
                results = await asyncio.gather(*(manager.open_process("合成用户", f"任务{i}", process)
                                                 for i, process in enumerate(processes)))
                self.assertEqual([result["status"] for result in results], ["opened", "opened"])
                self.assertTrue(all(launch["headless"] is False for launch in launches))
                self.assertGreater(await sources[0].evaluate("ticks"), before)
                browsers = list(manager.windows.values())
                first_page = browsers[0].contexts[0].pages[0]
                self.assertEqual(await first_page.evaluate("localStorage.getItem('proof')"), "合成账号0")
                self.assertIn("synthetic=0", await first_page.evaluate("document.cookie"))
                navigations = []
                first_page.on("framenavigated", lambda frame: navigations.append(frame.url))
                await first_page.evaluate("document.querySelector('h1').textContent='人工修改保留'")
                self.assertEqual((await manager.open_process("合成用户", "任务0", processes[0]))["status"], "focused")
                self.assertEqual(await first_page.locator("h1").inner_text(), "人工修改保留")
                self.assertEqual(navigations, [])
                await first_page.close()
                for _ in range(30):
                    if not browsers[0].is_connected():
                        break
                    await asyncio.sleep(.05)
                self.assertEqual((await manager.open_process("合成用户", "任务0", processes[0]))["status"], "opened")
                self.assertEqual(len(launches), 3)
                await collector.close()
                for process in processes:
                    process.returncode = 0
                    hub.release(process._browser_control_run)
                self.assertTrue(all(browser.is_connected() for browser in manager.windows.values()))
                remaining = list(manager.windows.values())
                await manager.close()
                self.assertTrue(all(not browser.is_connected() for browser in remaining))
            finally:
                for client in clients:
                    await client.close()
                await hub.close()
                await manager.close()
                await collector.close()


if __name__ == "__main__":
    unittest.main()
