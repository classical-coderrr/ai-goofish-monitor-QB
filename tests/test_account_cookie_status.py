"""账号状态回归：普通 Cookie 过期不得误报或触发账号清理。"""

import ast
import json
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
import unittest
from unittest.mock import Mock


class FakeHTTPException(Exception):
    def __init__(self, status_code, detail):
        self.status_code = status_code
        self.detail = detail


class AccountCookieStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[1] / "src/web/account_manager.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        names = {
            "_detect_cookie_status", "_is_account_expired", "_remove_stale_session_token",
            "_parse_cookies", "_find_storage_account", "list_accounts",
            "test_account_cookie", "repair_account_cookie", "cleanup_expired_accounts",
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
            "json": json, "HTTPException": FakeHTTPException,
            "ensure_state_dir": lambda: None,
            "_get_current_user_id": lambda _: None,
            "is_multi_user_mode": lambda: False,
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

    async def test_token_only_and_empty_session_values_are_unknown(self):
        detect = self.ns["_detect_cookie_status"]
        self.assertEqual(detect([{"name": "_m_h5_tk", "value": "fixture", "expires": time.time() + 3600}]), "unknown")
        self.assertEqual(detect([{"name": "cookie2", "value": "", "expires": time.time() + 3600}]), "unknown")

    async def test_mixed_or_unrecognized_login_cookies_are_not_called_expired(self):
        now = time.time()
        detect = self.ns["_detect_cookie_status"]
        self.assertEqual(detect([
            {"name": "cookie2", "expires": now + 3600},
            {"name": "sgcookie", "expires": now - 3600},
        ], now), "unknown")
        self.assertEqual(detect([{"name": "tracking", "expires": now - 3600}], now), "unknown")
        self.assertEqual(detect([{"name": "cookie2", "expires": now - 3600}], now), "expired")

    async def test_repair_removes_only_stale_token_and_unblocks_task_check(self):
        now = time.time()
        cookies = [
            {"name": "_m_h5_tk", "value": "old", "expires": now - 3600},
            {"name": "cookie2", "value": "session", "expires": -1},
            {"name": "sgcookie", "value": "session", "expires": now + 3600},
            {"name": "tracking", "value": "other", "expires": now - 3600},
        ]
        repaired = self.ns["_remove_stale_session_token"](cookies, now)
        self.assertEqual([cookie["name"] for cookie in repaired], ["cookie2", "sgcookie", "tracking"])
        self.assertEqual([cookie["name"] for cookie in cookies], ["_m_h5_tk", "cookie2", "sgcookie", "tracking"])

        source = Path(__file__).resolve().parents[1] / "src/scraper.py"
        node = next(
            node for node in ast.parse(source.read_text(encoding="utf-8")).body
            if isinstance(node, ast.FunctionDef) and node.name == "_is_cookie_valid_for_task"
        )
        namespace = {}
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec"), namespace)
        self.assertFalse(namespace["_is_cookie_valid_for_task"](cookies, now))
        self.assertTrue(namespace["_is_cookie_valid_for_task"](repaired, now))

    async def test_repair_preserves_local_account_metadata(self):
        now = time.time()
        account = {
            "display_name": "原账号",
            "risk_control_count": 2,
            "cookies": [
                {"name": "_m_h5_tk", "value": "old", "expires": now - 3600},
                {"name": "cookie2", "value": "session", "expires": -1},
                {"name": "sgcookie", "value": "session", "expires": now + 3600},
            ],
        }
        writes = []

        async def read_account(_):
            return dict(account)

        async def write_account(name, data):
            writes.append((name, data))

        self.ns["read_account_file"] = read_account
        self.ns["write_account_file"] = write_account
        result = await self.ns["repair_account_cookie"]("test", None)
        self.assertTrue(result["repaired"])
        self.assertEqual(result["status"], "valid")
        self.assertEqual(writes[0][0], "test")
        self.assertEqual(writes[0][1]["display_name"], "原账号")
        self.assertEqual(writes[0][1]["risk_control_count"], 2)
        self.assertEqual(len(writes[0][1]["cookies"]), 2)

    async def test_repair_does_not_change_uncertain_or_other_users_account(self):
        now = time.time()
        snapshot = {
            "cookies": [
                {"name": "_m_h5_tk", "value": "old", "expires": now - 3600},
                {"name": "cookie2", "value": "session", "expires": -1},
                {"name": "sgcookie", "value": "expired", "expires": now - 3600},
            ],
            "storage": {"local": {"key": "value"}},
        }
        other = {"id": "other", "cookies": json.dumps(snapshot)}
        storage = SimpleNamespace(
            get_user_platform_accounts=Mock(return_value=[other]),
            save_user_platform_account=Mock(),
        )
        self.ns["is_multi_user_mode"] = lambda: True
        self.ns["_get_current_user_id"] = lambda _: "owner"
        self.ns["get_storage"] = lambda: storage
        with self.assertRaises(FakeHTTPException) as missing:
            await self.ns["repair_account_cookie"]("not-owned", None)
        self.assertEqual(missing.exception.status_code, 404)
        result = await self.ns["repair_account_cookie"]("other", None)
        self.assertFalse(result["repaired"])
        storage.save_user_platform_account.assert_not_called()

    async def test_repair_updates_only_owned_storage_snapshot(self):
        now = time.time()
        snapshot = {
            "cookies": [
                {"name": "_m_h5_tk", "value": "old", "expires": now - 3600},
                {"name": "cookie2", "value": "session", "expires": -1},
                {"name": "sgcookie", "value": "session", "expires": now + 3600},
            ],
            "storage": {"local": {"key": "value"}},
        }
        owned = {"id": "owned", "display_name": "原账号", "cookies": json.dumps(snapshot)}
        storage = SimpleNamespace(
            get_user_platform_accounts=Mock(return_value=[owned]),
            save_user_platform_account=Mock(),
        )
        self.ns["is_multi_user_mode"] = lambda: True
        self.ns["_get_current_user_id"] = lambda _: "owner"
        self.ns["get_storage"] = lambda: storage
        result = await self.ns["repair_account_cookie"]("owned", None)
        self.assertTrue(result["repaired"])
        owner_id, updated = storage.save_user_platform_account.call_args.args
        self.assertEqual(owner_id, "owner")
        self.assertEqual(updated["id"], "owned")
        self.assertEqual(updated["display_name"], "原账号")
        saved_snapshot = json.loads(updated["cookies"])
        self.assertEqual(saved_snapshot["storage"], snapshot["storage"])
        self.assertEqual([cookie["name"] for cookie in saved_snapshot["cookies"]], ["cookie2", "sgcookie"])


if __name__ == "__main__":
    unittest.main()
