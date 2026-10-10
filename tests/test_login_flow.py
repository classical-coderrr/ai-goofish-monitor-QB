"""隔离浏览器和账号文件，验证自动登录的异常恢复及关闭顺序。"""

import ast
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock


class LoginFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.logger = Mock()
        self.page = SimpleNamespace(
            goto=AsyncMock(),
            wait_for_selector=AsyncMock(),
            click=AsyncMock(),
            wait_for_timeout=AsyncMock(side_effect=self._wait),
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


if __name__ == "__main__":
    unittest.main()
