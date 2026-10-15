"""账号状态回归：普通 Cookie 过期不得误报或触发账号清理。"""

import ast
import json
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
import unittest
from unittest.mock import Mock


class AccountCookieStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[1] / "src/web/account_manager.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        names = {
            "_detect_cookie_status", "_is_account_expired", "list_accounts",
            "test_account_cookie", "cleanup_expired_accounts",
        }
        selected = [
            node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names
            or isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "LOGIN_COOKIE_NAMES"
                for target in node.targets
            )
        ]
        for node in selected:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                node.decorator_list = []
        self.ns = {
            "List": List, "Dict": Dict, "Any": Any, "Optional": Optional,
            "Request": object, "AccountInfo": SimpleNamespace,
            "os": SimpleNamespace(listdir=lambda _: ["test.json"]),
            "STATE_DIR": "unused", "logger": Mock(),
            "ensure_state_dir": lambda: None,
            "_get_current_user_id": lambda _: None,
        }
        exec(compile(ast.Module(body=selected, type_ignores=[]), str(source), "exec"), self.ns)

        async def active_account():
            return None

        self.ns["get_active_account_name"] = active_account

    @staticmethod
    def cookies():
        now = time.time()
        return [
            {"name": "cookie2", "value": "fixture", "expires": now + 3600},
            {"name": "tracking", "value": "fixture", "expires": now - 3600},
        ]

    async def test_list_and_manual_test_ignore_expired_tracking_cookie(self):
        async def read_account(_):
            return {"cookies": self.cookies(), "cookie_status": "expired"}

        self.ns["read_account_file"] = read_account
        accounts = await self.ns["list_accounts"](None)
        self.assertEqual(accounts[0].cookie_status, "valid")
        result = await self.ns["test_account_cookie"]("test", None)
        self.assertEqual((result["valid"], result["status"]), (True, "valid"))

    async def test_cleanup_keeps_account_with_valid_login_cookie(self):
        class Storage:
            def __init__(self, cookies):
                self.account = {"id": "test", "display_name": "测试账号", "cookies": json.dumps(cookies)}
                self.deleted = []

            def get_user_platform_accounts(self, _):
                return [self.account]

            def delete_user_platform_account(self, account_id, user_id):
                self.deleted.append((account_id, user_id))

        storage = Storage(self.cookies())
        self.ns["_get_current_user_id"] = lambda _: "user"
        self.ns["get_storage"] = lambda: storage
        self.ns["_parse_cookies"] = json.loads
        result = await self.ns["cleanup_expired_accounts"](None)
        self.assertEqual(result["count"], 0)
        self.assertEqual(storage.deleted, [])

    async def test_mixed_or_unrecognized_login_cookies_are_not_called_expired(self):
        now = time.time()
        detect = self.ns["_detect_cookie_status"]
        self.assertEqual(detect([
            {"name": "cookie2", "expires": now + 3600},
            {"name": "sgcookie", "expires": now - 3600},
        ], now), "unknown")
        self.assertEqual(detect([{"name": "tracking", "expires": now - 3600}], now), "unknown")
        self.assertEqual(detect([{"name": "cookie2", "expires": now - 3600}], now), "expired")


if __name__ == "__main__":
    unittest.main()
