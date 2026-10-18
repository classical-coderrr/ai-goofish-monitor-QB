"""隔离浏览器和账号文件，验证自动登录的异常恢复及关闭顺序。"""

import ast
import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock
from src.xianyu_login import has_session_cookies


class LoginFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.logger = Mock()
        self.page = SimpleNamespace(
            goto=AsyncMock(),
            wait_for_selector=AsyncMock(),
            click=AsyncMock(),
            wait_for_timeout=AsyncMock(side_effect=self._wait),
            is_closed=Mock(return_value=False),
        )
        self.context = SimpleNamespace(new_page=AsyncMock(return_value=self.page))
        self.browser = SimpleNamespace(
            new_context=AsyncMock(return_value=self.context),
            close=AsyncMock(side_effect=lambda: self.events.append("close")),
        )
        playwright = SimpleNamespace(
            chromium=SimpleNamespace(launch=AsyncMock(return_value=self.browser))
        )
        # 特殊方法由类型查找，使用独立的异步上下文管理器。
        class Manager:
            async def __aenter__(self):
                return playwright

            async def __aexit__(self, *args):
                return False

        self.namespace = {
            "_setup_logging_from_config": Mock(),
            "_get_runtime_flags": lambda: (False, False),
            "async_playwright": Manager,
            "portable_browser_executable": lambda: None,
            "_default_context_options": dict,
            "PlaywrightTimeoutError": TimeoutError,
            "logger": self.logger,
            "asyncio": asyncio,
            "has_session_cookies": has_session_cookies,
            "page_login_state": AsyncMock(return_value="authenticated"),
            "wait_for_page_login": AsyncMock(return_value=True),
            "_build_snapshot": AsyncMock(side_effect=self._snapshot),
            "_navigate_and_stabilize": AsyncMock(
                side_effect=lambda page: self.events.append("stabilize")
            ),
            "_build_account_payload": lambda snapshot, name: snapshot,
            "_save_account_file": Mock(side_effect=self._save),
            "LOGIN_COOKIE_NAMES": {"_m_h5_tk", "cookie2", "sgcookie"},
            "datetime": datetime,
            "os": SimpleNamespace(path=SimpleNamespace(exists=lambda path: False)),
        }
        # 不导入运行配置，也不读取真实账号、数据库或日志文件。
        source = Path(__file__).resolve().parents[1] / "login.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        functions = [node for node in tree.body if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and node.name in {"main", "_has_login_cookies"}]
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), "exec"),
             self.namespace)

    def _wait(self, milliseconds):
        self.events.append(("wait", milliseconds))

    def _snapshot(self, context, page):
        self.events.append("capture")
        return {"cookies": [{"name": "cookie2", "value": "fixture"}]}

    def _save(self, account):
        self.events.append("save")
        return "fixture-account.json"

    async def _assert_saved_then_held(self):
        await self.namespace["main"]()
        self.assertEqual(self.events, [
            "capture", ("wait", 4000), "stabilize", "capture", "save",
            ("wait", 60000), "close",
        ])
        self.namespace["_save_account_file"].assert_called_once()

    async def test_normal_login_preserves_capture_timing(self):
        await self._assert_saved_then_held()

    async def test_click_timeout_continues_to_capture_and_hold(self):
        self.page.click.side_effect = TimeoutError("登录按钮被验证窗口遮挡")
        await self._assert_saved_then_held()
        self.assertEqual(self.logger.warning.call_args.kwargs["extra"]["event"],
                         "login_button_timeout")

    async def test_missing_button_continues_to_capture_and_hold(self):
        self.page.wait_for_selector.side_effect = TimeoutError("登录入口已变化")
        await self._assert_saved_then_held()
        self.page.click.assert_not_awaited()

    async def test_fatal_page_error_does_not_save_or_hold(self):
        self.page.goto.side_effect = RuntimeError("浏览器连接已断开")
        await self.namespace["main"]()
        self.assertEqual(self.events, ["close"])
        self.namespace["_save_account_file"].assert_not_called()

    async def test_closed_page_during_hold_does_not_save_again(self):
        def wait(milliseconds):
            self._wait(milliseconds)
            if milliseconds == 60000:
                raise RuntimeError("用户关闭页面")

        self.page.wait_for_timeout.side_effect = wait
        await self._assert_saved_then_held()
        self.assertEqual(self.logger.warning.call_args.kwargs["extra"]["event"],
                         "login_browser_hold_interrupted")


    async def test_guest_token_never_saves_account(self):
        self.namespace["_build_snapshot"].return_value = {"cookies": [{"name": "_m_h5_tk", "value": "fixture"}]}
        self.namespace["_build_snapshot"].side_effect = None
        self.page.wait_for_timeout.side_effect = lambda _: self.page.is_closed.configure_mock(return_value=True)
        await self.namespace["main"]()
        self.namespace["_save_account_file"].assert_not_called()
        self.assertIn("close", self.events)

    async def test_login_prompt_with_cookies_does_not_save(self):
        self.namespace["page_login_state"].return_value = "login_required"
        self.page.wait_for_timeout.side_effect = lambda _: self.page.is_closed.configure_mock(return_value=True)
        await self.namespace["main"]()
        self.namespace["_build_snapshot"].assert_not_awaited()
        self.namespace["_save_account_file"].assert_not_called()

    async def test_login_lost_after_stabilization_does_not_save(self):
        self.namespace["wait_for_page_login"].return_value = False
        def wait(milliseconds):
            if milliseconds == 500:
                self.page.is_closed.return_value = True
        self.page.wait_for_timeout.side_effect = wait
        await self.namespace["main"]()
        self.namespace["_save_account_file"].assert_not_called()

    async def test_snapshot_error_does_not_save_unverified_fallback(self):
        self.namespace["_build_snapshot"].side_effect = RuntimeError("fixture")
        await self.namespace["main"]()
        self.namespace["_save_account_file"].assert_not_called()

    async def test_closed_window_does_not_save_account(self):
        self.page.is_closed.return_value = True
        await self.namespace["main"]()
        self.namespace["_save_account_file"].assert_not_called()

    async def test_timeout_does_not_save_account(self):
        loop = SimpleNamespace(time=Mock(side_effect=[0, 301]))
        self.namespace["asyncio"] = SimpleNamespace(get_running_loop=lambda: loop)
        await self.namespace["main"]()
        self.namespace["_save_account_file"].assert_not_called()

    async def test_guest_can_finish_login_in_same_window_then_save(self):
        self.namespace["page_login_state"].side_effect = ["login_required", "authenticated"]
        await self.namespace["main"]()
        self.namespace["_save_account_file"].assert_called_once()
        self.assertEqual(self.events[0], ("wait", 500))


class LoginAccountPersistenceTests(unittest.TestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[1] / "login.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                        and node.name == "_save_account_file")
        self.storage = Mock()
        self.storage.get_user_platform_accounts.return_value = []
        self.storage.save_user_platform_account.return_value = {"id": "account-id"}
        self.owner_id = "user-id"
        self.ensure_state_dir = Mock()
        namespace = {
            "STORAGE_BACKEND": lambda: "postgres",
            "os": SimpleNamespace(getenv=lambda key, default="": self.owner_id),
            "get_storage": lambda: self.storage,
            "json": json,
            "ensure_state_dir": self.ensure_state_dir,
        }
        exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), "exec"), namespace)
        self.save_account = namespace["_save_account_file"]

    def test_postgres_login_saves_scoped_storage_input_for_owner(self):
        destination = self.save_account({
            "display_name": "自动获取账号",
            "cookies": [{"name": "cookie2", "value": "fixture"}],
            "env": {"language": "zh-CN"},
            "headers": {},
            "page": {},
            "storage": {},
        })
        self.assertEqual(destination, "数据库账号 account-id")
        self.ensure_state_dir.assert_not_called()
        self.storage.get_user_platform_accounts.assert_called_once_with("user-id")
        owner_id, payload = self.storage.save_user_platform_account.call_args.args
        self.assertEqual(owner_id, "user-id")
        self.assertTrue(payload["is_active"])
        self.assertEqual(payload["display_name"], "自动获取账号")
        self.assertEqual(json.loads(payload["cookies"])["cookies"][0]["value"], "fixture")

    def test_postgres_login_preserves_existing_active_account(self):
        self.storage.get_user_platform_accounts.return_value = [{"id": "existing"}]
        self.save_account({"cookies": []})
        payload = self.storage.save_user_platform_account.call_args.args[1]
        self.assertFalse(payload["is_active"])

    def test_postgres_login_keeps_origin_storage_in_same_encrypted_snapshot(self):
        origins = [{"origin": "https://www.goofish.com", "localStorage": [{"name": "fixture", "value": "fixture"}]}]
        self.save_account({"cookies": [{"name": "cookie2", "value": "fixture"}], "origins": origins})
        saved = json.loads(self.storage.save_user_platform_account.call_args.args[1]["cookies"])
        self.assertEqual(saved["origins"], origins)

    def test_postgres_login_without_owner_does_not_write(self):
        self.owner_id = ""
        with self.assertRaisesRegex(RuntimeError, "缺少自动登录账号所属用户"):
            self.save_account({"cookies": []})
        self.ensure_state_dir.assert_not_called()
        self.storage.save_user_platform_account.assert_not_called()


if __name__ == "__main__":
    unittest.main()
