"""使用合成会话与页面验证采集登录门槛，不接触真实账号。"""

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
import unittest
from unittest.mock import AsyncMock, Mock, patch

from src.xianyu_login import (
    XianyuLoginRequired, has_session_cookies, page_login_state, require_page_login, wait_for_page_login,
)


class CookiesTests(unittest.TestCase):
    def test_missing_tracking_token_and_empty_value_are_not_sessions(self):
        for cookies in ([], None, [{"name": "tracking", "value": "fixture"}],
                        [{"name": "_m_h5_tk", "value": "fixture"}],
                        [{"name": "cookie2", "value": ""}],
                        [{"name": "cookie2", "value": "fixture", "domain": "evilgoofish.com"}]):
            with self.subTest(cookies=cookies):
                self.assertFalse(has_session_cookies(cookies, 100))

    def test_expiration_and_session_cookie_semantics(self):
        for expires, valid in ((-1, True), (0, False), (100, False), (101, True), (None, False),
                               (float("nan"), False), (float("inf"), False), (True, False)):
            self.assertEqual(has_session_cookies([{"name": "cookie2", "value": "fixture", "expires": expires}], 100), valid)
        self.assertTrue(has_session_cookies([{"name": "sgcookie", "value": "fixture", "domain": ".goofish.com"}], 100))

    def test_expired_tracking_does_not_affect_valid_session(self):
        self.assertTrue(has_session_cookies([
            {"name": "tracking", "expires": 10}, {"name": "cookie2", "value": "fixture", "expires": 200},
        ], 100))

    def test_expired_key_token_remains_rejected_for_existing_repair_workflow(self):
        self.assertFalse(has_session_cookies([
            {"name": "_m_h5_tk", "value": "fixture", "expires": 10},
            {"name": "cookie2", "value": "fixture", "expires": 200},
        ], 100))


class Locator:
    def __init__(self, visible):
        self.visible = visible

    async def count(self):
        return len(self.visible)

    def nth(self, index):
        return SimpleNamespace(is_visible=AsyncMock(return_value=self.visible[index]))


class Page:
    url = "https://www.goofish.com/search?q=fixture"

    def __init__(self, account=False, prompt=False, iframe=False):
        self.account, self.prompt, self.iframe = account, prompt, iframe

    def locator(self, selector):
        if "iframe" in selector:
            return Locator([self.iframe])
        if "href*='/personal'" in selector:
            return Locator([self.account])
        return Locator([self.prompt])

    def is_closed(self):
        return False


class PageTests(unittest.IsolatedAsyncioTestCase):
    async def test_visible_account_entry_is_required(self):
        self.assertEqual(await page_login_state(Page(account=True)), "authenticated")
        self.assertEqual(await page_login_state(Page()), "unknown")

    async def test_login_prompt_and_frame_block_even_when_account_link_exists(self):
        self.assertEqual(await page_login_state(Page(prompt=True)), "login_required")
        self.assertEqual(await page_login_state(Page(account=True, prompt=True)), "login_required")
        self.assertEqual(await page_login_state(Page(account=True, iframe=True)), "login_required")

    async def test_hidden_login_frame_does_not_block_logged_in_account(self):
        self.assertEqual(await page_login_state(Page(account=True, iframe=False)), "authenticated")

    async def test_passport_login_and_wrong_hosts_cannot_pass(self):
        for url, expected in (("https://passport.goofish.com/mini_login.htm", "login_required"),
                              ("https://www.goofish.com/login?next=/search", "login_required"),
                              ("https://evilgoofish.com/search", "unknown"),
                              ("http://www.goofish.com/search", "unknown")):
            page = Page(account=True)
            page.url = url
            self.assertEqual(await page_login_state(page), expected)

    async def test_page_error_is_unknown_and_does_not_leak_error_message(self):
        page = Page()
        page.locator = Mock(side_effect=RuntimeError("PRIVATE_COOKIE"))
        with self.assertLogs("src.xianyu_login", level="WARNING") as capture:
            self.assertEqual(await page_login_state(page), "unknown")
        self.assertNotIn("PRIVATE_COOKIE", "\n".join(capture.output))

    async def test_unknown_and_guest_fail_closed(self):
        self.assertFalse(await wait_for_page_login(Page(), timeout_seconds=0))
        self.assertFalse(await wait_for_page_login(Page(prompt=True), timeout_seconds=0))

    async def test_header_hydration_can_complete_without_request_or_reload(self):
        page = Page()
        with patch("src.xianyu_login.page_login_state", AsyncMock(side_effect=["unknown", "authenticated"])), \
                patch("src.xianyu_login.asyncio.sleep", AsyncMock()):
            self.assertTrue(await wait_for_page_login(page))

    async def test_require_login_raises_explicit_reason(self):
        with patch("src.xianyu_login.wait_for_page_login", AsyncMock(return_value=False)):
            with self.assertRaisesRegex(XianyuLoginRequired, "XIANYU_LOGIN_REQUIRED"):
                await require_page_login(Page(), "合成任务")


class HandoffTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def load_function(name, namespace):
        tree = ast.parse(Path("src/scraper.py").read_text(encoding="utf-8"))
        function = next(n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
        exec(compile(ast.Module(body=[function], type_ignores=[]), "src/scraper.py", "exec"), namespace)
        return namespace[name]

    async def test_desktop_handoff_uses_current_state_before_closing_old_context(self):
        events = []
        state = {"cookies": [{"name": "cookie2", "value": "new"}],
                 "origins": [{"origin": "https://www.goofish.com", "localStorage": []}]}
        async def read():
            events.append("read")
            return state
        context = SimpleNamespace(storage_state=AsyncMock(side_effect=read),
                                  close=AsyncMock(side_effect=lambda: events.append("close")))
        page = SimpleNamespace(close=AsyncMock())
        new_context = SimpleNamespace(new_page=AsyncMock(return_value=object()))
        browser = SimpleNamespace(new_context=AsyncMock(return_value=new_context))
        namespace = {"Optional": Optional, "log_time": Mock(), "XianyuLoginRequired": XianyuLoginRequired,
                     "_clean_kwargs": dict, "_default_desktop_context_options": dict}
        fn = self.load_function("_switch_to_desktop_context_once", namespace)
        await fn(browser, context, page, {"cookies": [{"value": "old"}]}, None, "合成任务")
        self.assertEqual(events, ["read", "close"])
        self.assertEqual(browser.new_context.call_args.kwargs["storage_state"], state)

    async def test_failed_handoff_does_not_silently_restore_old_snapshot(self):
        context = SimpleNamespace(storage_state=AsyncMock(side_effect=RuntimeError("fixture")), close=AsyncMock())
        browser = SimpleNamespace(new_context=AsyncMock())
        namespace = {"Optional": Optional, "log_time": Mock(), "XianyuLoginRequired": XianyuLoginRequired}
        fn = self.load_function("_switch_to_desktop_context_once", namespace)
        with self.assertRaises(XianyuLoginRequired):
            await fn(browser, context, SimpleNamespace(), {"cookies": [{"value": "old"}]}, None, "合成任务")
        browser.new_context.assert_not_awaited()
        context.close.assert_not_awaited()

    async def test_login_guard_is_before_filtering_and_consuming_results(self):
        tree = ast.parse(Path("src/scraper.py").read_text(encoding="utf-8"))
        fetch = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "fetch_xianyu")
        calls = sorted([n for n in ast.walk(fetch) if isinstance(n, ast.Call)], key=lambda n: n.lineno)
        guards = [n.lineno for n in calls if isinstance(n.func, ast.Name) and n.func.id == "require_page_login"]
        filtering = next(n.lineno for n in calls if isinstance(n.func, ast.Name) and n.func.id == "log_time"
                         and n.args and isinstance(n.args[0], ast.Constant) and n.args[0].value == "步骤 2 - 应用筛选条件...")
        parsing = next(n.lineno for n in calls if isinstance(n.func, ast.Name) and n.func.id == "_parse_search_results_json")
        self.assertTrue(any(g < filtering for g in guards))
        self.assertTrue(any(filtering < g < parsing for g in guards))

    async def test_snapshot_filter_keeps_session_expiry_and_origin_storage(self):
        tree = ast.parse(Path("login.py").read_text(encoding="utf-8"))
        names = {"_is_allowed_cookie_domain", "_normalize_same_site_value", "_filter_cookies_for_state", "_build_snapshot"}
        nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
        from datetime import datetime
        namespace = {"COOKIE_ALLOWED_DOMAINS": ("goofish.com",), "datetime": datetime,
                     "_capture_browser_env": AsyncMock(return_value={}), "_build_snapshot_headers": lambda _: {}}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "login.py", "exec"), namespace)
        origins = [{"origin": "https://www.goofish.com", "localStorage": []}]
        context = SimpleNamespace(storage_state=AsyncMock(return_value={
            "cookies": [{"name": "cookie2", "value": "fixture", "domain": ".goofish.com"}], "origins": origins,
        }))
        result = await namespace["_build_snapshot"](context, Page())
        self.assertEqual(result["cookies"][0]["expires"], -1)
        self.assertEqual(result["origins"], origins)

    async def test_account_import_and_export_preserve_origin_storage(self):
        tree = ast.parse(Path("src/web/account_manager.py").read_text(encoding="utf-8"))
        names = {"_normalize_state_payload", "_extract_state_payload_from_state_content", "_extract_state_payload_from_storage_account"}
        nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
        from typing import Any, Dict, Tuple
        namespace = {"Any": Any, "Dict": Dict, "Tuple": Tuple, "Optional": Optional, "json": json,
                     "_parse_cookies": lambda value: value if isinstance(value, list) else [],
                     "_normalize_storage_payload": lambda value: value,
                     "_normalize_page_payload": lambda value, **kw: value,
                     "_normalize_headers_payload": lambda value, *args: value}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "src/web/account_manager.py", "exec"), namespace)
        origins = [{"origin": "https://www.goofish.com", "localStorage": []}]
        payload, serialized = namespace["_extract_state_payload_from_state_content"](json.dumps({"cookies": [], "origins": origins}))
        self.assertEqual(payload["origins"], origins)
        self.assertEqual(namespace["_extract_state_payload_from_storage_account"]({"cookies": serialized})["origins"], origins)


if __name__ == "__main__":
    unittest.main()
