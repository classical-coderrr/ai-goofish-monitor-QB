"""人工验证窗口的生命周期测试；不连接真实闲鱼。"""

import ast
import asyncio
import json
import os
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Optional, Union
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlparse


SOURCE = Path(__file__).resolve().parents[1] / "src" / "scraper.py"
NAMES = {
    "MonitorWindowError",
    "_set_monitor_window_state",
    "_new_monitor_page",
    "_wait_for_manual_risk_verification",
    "_goofish_origins",
    "_replace_goofish_origins",
    "_save_manual_verification_cookies",
    "_switch_to_desktop_context_once",
}


def load_window_helpers():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    selected = [node for node in tree.body if isinstance(
        node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    ) and node.name in NAMES]
    namespace = {
        "Optional": Optional,
        "asyncio": asyncio,
        "datetime": datetime,
        "json": json,
        "urlparse": urlparse,
        "log_time": Mock(),
    }
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace


class ManualRiskWindowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.helpers = load_window_helpers()

    async def test_window_control_uses_only_the_target_page_window(self):
        state = {"value": "normal"}
        position = {"left": -17261, "top": -17261}
        calls = []

        async def send(method, params=None):
            calls.append((method, params))
            if method == "Browser.getWindowForTarget":
                return {"windowId": 42}
            if method == "Browser.setWindowBounds":
                state["value"] = params["bounds"].get("windowState", state["value"])
                position.update({key: params["bounds"][key] for key in ("left", "top") if key in params["bounds"]})
                return {}
            if method == "Browser.getWindowBounds":
                return {"bounds": {"windowState": state["value"], **position}}
            raise AssertionError(method)

        session = SimpleNamespace(send=send, detach=AsyncMock())
        page = SimpleNamespace(
            context=SimpleNamespace(new_cdp_session=AsyncMock(return_value=session)),
            bring_to_front=AsyncMock(),
        )
        change = self.helpers["_set_monitor_window_state"]
        await change(page, "minimized", "任务")
        await change(page, "normal", "任务")
        self.assertEqual([call[0] for call in calls], [
            "Browser.getWindowForTarget", "Browser.setWindowBounds", "Browser.getWindowBounds",
            "Browser.getWindowForTarget", "Browser.setWindowBounds", "Browser.setWindowBounds",
            "Browser.getWindowBounds",
        ])
        self.assertEqual([call[1]["windowId"] for call in calls if call[0] == "Browser.setWindowBounds"], [42, 42, 42])
        self.assertEqual(position, {"left": 40, "top": 40})
        self.assertEqual(page.bring_to_front.await_count, 1)
        self.assertEqual(session.detach.await_count, 2)

    async def test_failed_hide_closes_new_page(self):
        page = SimpleNamespace(close=AsyncMock())
        context = SimpleNamespace(new_page=AsyncMock(return_value=page))
        self.helpers["_set_monitor_window_state"] = AsyncMock(side_effect=RuntimeError("CDP 不可用"))
        with self.assertRaises(self.helpers["MonitorWindowError"]):
            await self.helpers["_new_monitor_page"](context, True, "任务")
        page.close.assert_awaited_once()

    async def test_failed_restore_stops_verification(self):
        context = SimpleNamespace(storage_state=AsyncMock(return_value={"cookies": []}))
        page = SimpleNamespace(is_closed=Mock(return_value=False))
        self.helpers["_set_monitor_window_state"] = AsyncMock(side_effect=RuntimeError("CDP 不可用"))
        with self.assertRaises(self.helpers["MonitorWindowError"]):
            await self.helpers["_wait_for_manual_risk_verification"](
                None, context, page, {}, {}, "", "任务", False, True,
            )

    async def test_visible_verification_waits_for_manual_close_without_new_browser(self):
        previous = {"cookies": [{"name": "cookie2", "value": "old"}]}
        verified = {"cookies": [{"name": "cookie2", "value": "new"}], "origins": []}
        context = SimpleNamespace(storage_state=AsyncMock(side_effect=[previous, RuntimeError("暂时无法读取"), verified, verified]))
        page = SimpleNamespace(is_closed=Mock(side_effect=[False, False, False, True]))
        launch = AsyncMock()
        self.helpers["_set_monitor_window_state"] = AsyncMock()
        self.helpers["asyncio"] = SimpleNamespace(sleep=AsyncMock())
        result = await self.helpers["_wait_for_manual_risk_verification"](
            SimpleNamespace(chromium=SimpleNamespace(launch=launch)),
            context, page, {}, {}, "", "任务", False, True,
        )
        self.assertEqual(result, verified)
        self.assertEqual(context.storage_state.await_count, 4)
        self.helpers["_set_monitor_window_state"].assert_awaited_once_with(page, "normal", "任务")
        launch.assert_not_awaited()

    async def test_desktop_retry_hides_new_window_before_return(self):
        original = SimpleNamespace(storage_state=AsyncMock(return_value={"cookies": []}), close=AsyncMock())
        old_page = SimpleNamespace(close=AsyncMock())
        new_page = object()
        replacement = SimpleNamespace(new_page=AsyncMock(return_value=new_page), close=AsyncMock())
        browser = SimpleNamespace(new_context=AsyncMock(return_value=replacement))
        self.helpers.update({
            "_clean_kwargs": lambda value: value,
            "_default_desktop_context_options": lambda: {"viewport": {"width": 1280, "height": 800}},
            "_set_monitor_window_state": AsyncMock(),
        })
        result = await self.helpers["_switch_to_desktop_context_once"](
            browser, original, old_page, {}, None, "任务", hide_window=True,
        )
        self.assertEqual(result, (replacement, new_page))
        self.helpers["_set_monitor_window_state"].assert_awaited_once_with(new_page, "minimized", "任务")
        original.close.assert_awaited_once()
        old_page.close.assert_awaited_once()

    def test_save_only_same_account_and_goofish_storage(self):
        existing_other = {"origin": "https://login.taobao.com", "localStorage": [{"name": "existing", "value": "keep"}]}
        before = {"cookies": [{"name": "cookie2", "value": "old"}], "origins": [existing_other]}
        after = {
            "cookies": [{"name": "cookie2", "value": "new"}],
            "origins": [
                {"origin": "https://www.goofish.com", "localStorage": [{"name": "status", "value": "ok"}]},
                {"origin": "https://example.com", "localStorage": [{"name": "secret", "value": "drop"}]},
            ],
        }
        storage = SimpleNamespace(
            get_user_platform_accounts=Mock(return_value=[{"id": "other"}, {"id": "target"}]),
            update_platform_account_cookies=Mock(return_value=True),
        )
        self.helpers.update({
            "_filter_cookies_for_state": lambda cookies: cookies,
            "_is_cookie_valid_for_task": lambda cookies, now: bool(cookies),
            "_cookie_fingerprint": lambda cookies: json.dumps(cookies, sort_keys=True),
            "_parse_storage_account_snapshot": lambda account: {
                "cookies": before["cookies"], "origins": before["origins"], "env": {"existing": True},
            },
        })
        self.helpers["_save_manual_verification_cookies"](
            after, before, "owner", "target", storage, None, "任务",
        )
        account_id, owner_id, payload = storage.update_platform_account_cookies.call_args.args
        saved = json.loads(payload)
        self.assertEqual((account_id, owner_id), ("target", "owner"))
        self.assertEqual(saved["cookies"], after["cookies"])
        self.assertEqual(saved["origins"], [existing_other, after["origins"][0]])
        self.assertEqual(saved["env"], {"existing": True})

    async def test_window_failure_is_not_swallowed_by_image_prefilter(self):
        from src.image_prefilter import prefilter_page

        async def failed_collect(item):
            raise self.helpers["MonitorWindowError"]("窗口无法隐藏")

        with self.assertRaises(self.helpers["MonitorWindowError"]):
            await prefilter_page(
                [{"商品链接": "local-item"}], collect=failed_collect,
                recognize=AsyncMock(), is_duplicate=AsyncMock(return_value=False),
                reject=AsyncMock(), progress=Mock(),
                fatal_exceptions=(self.helpers["MonitorWindowError"],),
            )

    async def test_scheduled_trigger_skips_task_waiting_for_verification(self):
        source = Path(__file__).resolve().parents[1] / "src" / "web" / "scheduler.py"
        node = next(node for node in ast.parse(source.read_text(encoding="utf-8")).body
                    if isinstance(node, ast.AsyncFunctionDef) and node.name == "run_single_task")
        logger = Mock()
        namespace = {
            "Union": Union, "Optional": Optional, "asyncio": asyncio,
            "_portable_runtime_paths": None, "_make_process_key": lambda task_id, name, owner: "running",
            "logger": logger,
            "serialize_start": lambda callback: callback,
        }
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec"), namespace)
        update_status = AsyncMock()
        await namespace["run_single_task"](
            1, "任务", {"running": SimpleNamespace(returncode=None)}, update_status,
        )
        update_status.assert_not_awaited()
        self.assertEqual(logger.info.call_args.kwargs["extra"]["event"], "scheduled_task_skipped_running")

    @unittest.skipUnless(os.name == "nt", "仅 Windows 有界面浏览器验收")
    async def test_local_chromium_keeps_original_page_until_close(self):
        from playwright.async_api import async_playwright

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                channel="chrome", headless=False, args=["--window-position=-32000,-32000"],
            )
            try:
                context = await browser.new_context()
                page = await context.new_page()
                change = self.helpers["_set_monitor_window_state"]
                initial_session = await context.new_cdp_session(page)
                try:
                    window_id = (await initial_session.send("Browser.getWindowForTarget"))["windowId"]
                    bounds = await initial_session.send("Browser.getWindowBounds", {"windowId": window_id})
                    self.assertLess(bounds["bounds"]["left"], -10000)
                    self.assertLess(bounds["bounds"]["top"], -10000)
                finally:
                    await initial_session.detach()
                await change(page, "minimized", "本地验收")
                raw_detail_page = await context.new_page()
                raw_session = await context.new_cdp_session(raw_detail_page)
                try:
                    raw_window_id = (await raw_session.send("Browser.getWindowForTarget"))["windowId"]
                    raw_bounds = await raw_session.send("Browser.getWindowBounds", {"windowId": raw_window_id})
                    self.assertLess(raw_bounds["bounds"]["left"], -10000)
                    self.assertLess(raw_bounds["bounds"]["top"], -10000)
                finally:
                    await raw_session.detach()
                    await raw_detail_page.close()
                detail_page = await self.helpers["_new_monitor_page"](context, True, "本地验收")
                browser_session = await browser.new_browser_cdp_session()
                try:
                    targets = (await browser_session.send("Target.getTargets"))["targetInfos"]
                    window_ids = set()
                    for target in targets:
                        if target.get("type") != "page":
                            continue
                        window = await browser_session.send("Browser.getWindowForTarget", {"targetId": target["targetId"]})
                        window_ids.add(window["windowId"])
                    self.assertTrue(window_ids)
                    for window_id in window_ids:
                        bounds = await browser_session.send("Browser.getWindowBounds", {"windowId": window_id})
                        self.assertEqual(bounds["bounds"]["windowState"], "minimized")
                finally:
                    await browser_session.detach()
                session = await context.new_cdp_session(detail_page)
                try:
                    window_id = (await session.send("Browser.getWindowForTarget"))["windowId"]
                    bounds = await session.send("Browser.getWindowBounds", {"windowId": window_id})
                    self.assertEqual(bounds["bounds"]["windowState"], "minimized")
                finally:
                    await session.detach()
                await detail_page.goto("data:text/html,<h1>local-verification-page</h1>")
                session = await context.new_cdp_session(detail_page)
                try:
                    window_id = (await session.send("Browser.getWindowForTarget"))["windowId"]
                    bounds = await session.send("Browser.getWindowBounds", {"windowId": window_id})
                    self.assertEqual(bounds["bounds"]["windowState"], "minimized")
                finally:
                    await session.detach()
                navigations = []
                detail_page.on("framenavigated", lambda frame: navigations.append(frame.url) if frame == detail_page.main_frame else None)
                self.assertEqual(await detail_page.locator("h1").inner_text(), "local-verification-page")
                waiter = asyncio.create_task(self.helpers["_wait_for_manual_risk_verification"](
                    playwright, context, detail_page, {}, {}, "", "本地验收", False, True,
                ))
                await asyncio.sleep(1.2)
                self.assertFalse(waiter.done())
                session = await context.new_cdp_session(detail_page)
                try:
                    window_id = (await session.send("Browser.getWindowForTarget"))["windowId"]
                    bounds = await session.send("Browser.getWindowBounds", {"windowId": window_id})
                    self.assertEqual(bounds["bounds"]["windowState"], "normal")
                    self.assertGreaterEqual(bounds["bounds"]["left"], 0)
                    self.assertGreaterEqual(bounds["bounds"]["top"], 0)
                finally:
                    await session.detach()
                self.assertEqual(navigations, [])
                self.assertEqual(len(browser.contexts), 1)
                await detail_page.close()
                self.assertIsInstance(await asyncio.wait_for(waiter, timeout=5), dict)
            finally:
                await browser.close()


if __name__ == "__main__":
    unittest.main()
