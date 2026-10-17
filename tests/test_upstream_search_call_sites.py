"""隔离执行 scraper 的实际搜索动作块，不启动浏览器或导入真实业务配置。

此测试验证 8 处接线、关键词/页码/筛选绑定和点击/等待预算，不冒充完整 scraper。
"""

import ast
import copy
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from src.search_requests import expect_new_search_response
from tests.test_upstream_search_requests import API, EventPage, request


ROOT = Path(__file__).resolve().parents[1]


def search_action_nodes():
    tree = ast.parse((ROOT / "src/scraper.py").read_text(encoding="utf-8"))
    return sorted([
        node for node in ast.walk(tree) if isinstance(node, ast.AsyncWith)
        and any(isinstance(item.context_expr, ast.Call)
                and isinstance(item.context_expr.func, ast.Name)
                and item.context_expr.func.id == "_expect_new_search_response" for item in node.items)
    ], key=lambda node: node.lineno)


class ScraperSearchActionTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_search_actions_bind_new_request_with_original_budgets(self):
        nodes = search_action_nodes()
        self.assertEqual(len(nodes), 8)
        expectations = [
            (30000, [], "goto", ("https://fixture.invalid/search",), {"wait_until": "domcontentloaded", "timeout": 60000}),
            (20000, [(2, 4)], "exact_text", ("1天内",), {}),
            (20000, [(4, 7)], "click", ("text=最新",), {}),
            (20000, [(4, 6)], "click", ("text=个人闲置",), {}),
            (20000, [(2, 4)], "click", (), {}),
            (20000, [(2, 4)], "click", (), {}),
            (20000, [(2, 3)], "click", (), {}),
            (12000, [(0.8, 1.2)], "click", (), {"timeout": 3000}),
        ]
        for node, (timeout, sleeps, method, args, kwargs) in zip(nodes, expectations):
            with self.subTest(line=node.lineno):
                call = node.items[0].context_expr
                bound_fields = {item.arg for item in call.keywords}
                self.assertTrue({"expected_keyword", "expected_page_number"} <= bound_fields)
                if method != "goto":
                    self.assertIn("filters_changed_from", bound_fields)
                if method == "exact_text":
                    self.assertIn("expected_publish_days", bound_fields)

                page = EventPage()
                baseline = request(data={"keyword": "fixture", "pageNumber": 1, "propValueStr": {}})
                old = request(data={"keyword": "fixture", "pageNumber": 1, "propValueStr": {}})
                submitted = request(data={"keyword": "fixture", "pageNumber": 1,
                                          "propValueStr": {"searchFilter": "publishDays:1;"}})
                parallel = request(data={"keyword": "fixture", "pageNumber": 1,
                                         "propValueStr": {"searchFilter": "other"}})
                expected = SimpleNamespace(request=submitted)
                async def action(*_args, **_kwargs):
                    page.emit("response", SimpleNamespace(request=old))
                    page.emit("request", request(method="OPTIONS"))
                    page.emit("request", submitted)
                    page.emit("request", parallel)
                    page.emit("response", SimpleNamespace(request=parallel))
                    page.emit("response", expected)
                async def click_exact_text(_page, label):
                    self.assertEqual(label, "1天内")
                    await action()
                click = AsyncMock(side_effect=action)
                goto = AsyncMock(side_effect=action)
                exact_text = AsyncMock(side_effect=click_exact_text)
                page.click, page.goto = click, goto
                trigger = SimpleNamespace(click=click)
                trigger.first = trigger
                sleep = AsyncMock()
                namespace = {
                    "page": page, "API_URL_PATTERN": API,
                    "_expect_new_search_response": expect_new_search_response,
                    "random_sleep": sleep, "search_url": "https://fixture.invalid/search",
                    "new_publish_option": "1天内", "free_shipping_trigger": trigger,
                    "trigger": trigger, "search_btn": trigger, "chosen": {"node": trigger},
                    "timeout_ms": 12000, "keyword": "fixture",
                    "_last_search_request": lambda: baseline,
                    "expected_publish_days": 1,
                    "_click_unique_visible_text": exact_text,
                }
                wrapper = ast.parse("async def run():\n    pass\n").body[0]
                wrapper.body = [copy.deepcopy(node), ast.Return(value=ast.Await(value=ast.Attribute(
                    value=ast.Name(id="response_info", ctx=ast.Load()), attr="value", ctx=ast.Load(),
                )))]
                module = ast.fix_missing_locations(ast.Module(body=[wrapper], type_ignores=[]))
                exec(compile(module, "<isolated scraper action>", "exec"), namespace)
                self.assertIs(await namespace["run"](), expected)
                if method == "exact_text":
                    exact_text.assert_awaited_once_with(page, *args)
                    click.assert_not_awaited()
                    goto.assert_not_awaited()
                else:
                    (goto if method == "goto" else click).assert_awaited_once_with(*args, **kwargs)
                    (click if method == "goto" else goto).assert_not_awaited()
                    exact_text.assert_not_awaited()
                self.assertEqual([call.args for call in sleep.await_args_list], sleeps)
                self.assertEqual(page.timeouts, [timeout])
                self.assertEqual(page.listeners, {"request": [], "response": []})

    def test_final_age_reapplication_binds_the_selected_days(self):
        tree = ast.parse((ROOT / "src/scraper.py").read_text(encoding="utf-8"))
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name)
                 and node.func.id == "_capture_new_request_response"]
        age_bound_calls = [node for node in calls if any(
            keyword.arg == "expected_publish_days" for keyword in node.keywords
        )]
        self.assertEqual(len(age_bound_calls), 1)
        self.assertIn("filters_changed_from", {keyword.arg for keyword in age_bound_calls[0].keywords})

    def test_no_endpoint_only_search_response_wait_remains(self):
        tree = ast.parse((ROOT / "src/scraper.py").read_text(encoding="utf-8"))
        response_waits = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                          and isinstance(node.func, ast.Attribute) and node.func.attr == "expect_response"]
        self.assertEqual(response_waits, [])
        detail_calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name) and node.func.id == "load_detail_response"]
        self.assertEqual(len(detail_calls), 2)  # 图片预筛采集与未启用预筛的详情路径。
        for detail_call in detail_calls:
            self.assertEqual(detail_call.args[2].id, "DETAIL_API_URL_PATTERN")
        self.assertNotIn("is_search_response", ast.unparse(tree))


if __name__ == "__main__":
    unittest.main()
