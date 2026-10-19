"""价格筛选离线回归：复现旧列表误用，不访问闲鱼、真实配置或数据库。"""

import ast
import asyncio
import copy
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from src.price_filter import parse_price_amount, price_rejection_reason
from src.search_requests import capture_new_request_response, search_request_matches_price_range
from tests.test_upstream_search_requests import API, FakePage, request


ROOT = Path(__file__).resolve().parents[1]


def price_request(selected):
    return request(data={"keyword": "mardi卫衣", "pageNumber": 1,
                         "propValueStr": {"searchFilter": selected}})


class PriceRuleTests(unittest.TestCase):
    def test_four_observed_out_of_range_products_are_rejected(self):
        for price in ("¥60", "¥130", "¥49", "¥49"):
            with self.subTest(price=price):
                self.assertIn("低于最低价", price_rejection_reason(price, 230, 320))

    def test_inclusive_bounds_decimals_and_one_sided_ranges(self):
        for price in ("¥230", "￥320.00", "当前价 250 元"):
            self.assertIsNone(price_rejection_reason(price, "230.0", 320))
        self.assertIsNotNone(price_rejection_reason("229.99", 230, None))
        self.assertIsNotNone(price_rejection_reason("320.01", None, 320))
        self.assertIsNone(price_rejection_reason("0", 0, 320))
        self.assertEqual(parse_price_amount("￥1,250.50"), parse_price_amount("1250.5"))
        self.assertEqual(parse_price_amount("1.2万元"), 12000)
        self.assertIsNone(price_rejection_reason("面议", None, ""))

    def test_unknown_ranges_and_malformed_prices_are_never_guessed(self):
        for price in (None, "", "面议", "230–320", "¥49 原价659", "-49", "NaN", "inf",
                      True, "2,30", "230起", "230/件 运费10"):
            with self.subTest(price=price):
                self.assertIsNotNone(price_rejection_reason(price, 230, 320))
        for lower, upper in (("无效", 320), (230, "NaN"), (320, 230)):
            with self.assertRaises(ValueError):
                price_rejection_reason("250", lower, upper)

    def test_actual_request_must_contain_the_complete_selected_range(self):
        for selected in ("publishDays:14;quickFilter:filterNew;", "priceRange:230,undefined;",
                         "priceRange:,320;", "priceRange:49,320;", "priceRange:230,330;",
                         "priceRange:230,320;priceRange:49,320;", "priceRange:NaN,320;"):
            with self.subTest(selected=selected):
                self.assertFalse(search_request_matches_price_range(price_request(selected), 230, 320))
        self.assertTrue(search_request_matches_price_range(price_request("priceRange:230,320;"), "230.0", 320))
        self.assertTrue(search_request_matches_price_range(price_request("priceRange:230,undefined;"), 230, None))
        self.assertTrue(search_request_matches_price_range(price_request("priceRange:0,320;"), None, 320))
        self.assertFalse(search_request_matches_price_range(None, 230, 320))
        encoded = request(data={"propValueStr": '{"searchFilter":"priceRange:230,320;"}'})
        self.assertTrue(search_request_matches_price_range(encoded, 230, 320))


class PriceCaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_auto_submission_during_fill_is_captured_and_partial_requests_ignored(self):
        page = FakePage()
        old = price_request("publishDays:14;quickFilter:filterNew;")
        partial = price_request("priceRange:230,undefined;")
        selected = price_request("priceRange:230,320;")
        expected = SimpleNamespace(ok=True, request=selected)
        selected.response.return_value = expected

        async def fill_and_submit():
            page.emit(old)
            page.emit(partial)
            # 模拟填完最高价时已经自动发出请求，最后的确认不再发新请求。
            page.emit(selected)

        response = await capture_new_request_response(
            page, API, fill_and_submit, expected_keyword="mardi卫衣", expected_page_number=1,
            expected_price_range=(230, 320),
        )
        self.assertIs(response, expected)
        old.response.assert_not_awaited()
        partial.response.assert_not_awaited()

    async def test_missing_complete_price_request_times_out_instead_of_returning_old_list(self):
        page = FakePage()
        old = price_request("publishDays:14;quickFilter:filterNew;")

        async def submit():
            page.emit(old)

        with self.assertRaises(asyncio.TimeoutError):
            await capture_new_request_response(page, API, submit, timeout_ms=20,
                                               expected_price_range=(230, 320))
        old.response.assert_not_awaited()


class ScraperPriceGateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tree = ast.parse((ROOT / "src/scraper.py").read_text(encoding="utf-8"))

    async def test_actual_retry_loop_captures_auto_submit_before_final_confirmation(self):
        retry_loop = next(node for node in ast.walk(self.tree) if isinstance(node, ast.For)
                          and "max_price_retry" in ast.unparse(node.iter))
        page = FakePage()
        old = price_request("publishDays:14;quickFilter:filterNew;")
        partial = price_request("publishDays:14;priceRange:230,undefined;quickFilter:filterNew;")
        selected = price_request("publishDays:14;priceRange:230,320;quickFilter:filterNew;")
        expected = SimpleNamespace(ok=True, request=selected, json=AsyncMock(return_value={"ret": ["SUCCESS::调用成功"]}))
        selected.response.return_value = expected

        async def fill(_node, _value, label):
            page.emit(partial if label == "最低价" else selected)

        ns = {"max_price_retry": 3, "price_filter_applied": False, "final_response": SimpleNamespace(request=old),
              "page": page, "API_URL_PATTERN": API, "keyword": "mardi卫衣", "task_name": "mardi卫衣",
              "has_min_price": True, "has_max_price": True, "min_price": "230", "max_price": "320",
              "_open_price_filter_panel": AsyncMock(return_value=True),
              "_resolve_price_inputs": AsyncMock(return_value=(object(), object())),
              "_fill_price_input": AsyncMock(side_effect=fill), "_submit_price_filter": AsyncMock(),
              "_capture_new_request_response": capture_new_request_response,
              "_last_search_request": lambda: old, "random_sleep": AsyncMock(), "log_time": Mock(),
              "_mtop_response_succeeded": lambda payload: payload == {"ret": ["SUCCESS::调用成功"]},
              "PlaywrightTimeoutError": TimeoutError, "asyncio": asyncio}
        fn = ast.parse("async def run():\n    pass\n    return final_response, price_filter_applied\n").body[0]
        fn.body[0] = copy.deepcopy(retry_loop)
        exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])),
                     "<实际价格筛选重试循环>", "exec"), ns)
        response, applied = await ns["run"]()
        self.assertIs(response, expected)
        self.assertTrue(applied)
        ns["_submit_price_filter"].assert_awaited_once()
        self.assertEqual(ns["_fill_price_input"].await_count, 2)
        partial.response.assert_not_awaited()

    async def test_actual_item_gate_runs_before_image_ai_storage_and_notifications(self):
        item_loop = next(node for node in ast.walk(self.tree) if isinstance(node, ast.For)
                         and isinstance(node.target, ast.Tuple)
                         and ast.unparse(node.target) == "(i, item_data)")
        # 执行实际商品循环的价格守卫，再接下游模拟；两种推荐模式使用同一个入口。
        prefix = item_loop.body[:next(i for i, node in enumerate(item_loop.body)
                                     if isinstance(node, ast.If) and "debug_limit" in ast.unparse(node.test))]
        for recommendation_enabled in (True, False):
            with self.subTest(recommendation_enabled=recommendation_enabled):
                ns = {"price_rejection_reason": price_rejection_reason, "min_price": 230, "max_price": 320,
                      "task_name": "mardi卫衣", "log_time": Mock(), "set_item_context": Mock(),
                      "extract_result_product_item_id": lambda record: record["商品信息"]["商品ID"],
                      "items": [{"商品ID": "49元", "当前售价": "¥49"},
                                {"商品ID": "正常", "当前售价": "¥250"}],
                      "images": AsyncMock(), "ai": AsyncMock(), "save": AsyncMock(), "notify": AsyncMock(),
                      "recommendation_enabled": recommendation_enabled}
                fn = ast.parse("async def run():\n    for i, item_data in enumerate(items, 1):\n        await images(item_data)\n        if recommendation_enabled:\n            await ai(item_data)\n        await save(item_data)\n        await notify(item_data)\n").body[0]
                fn.body[0].body[:0] = copy.deepcopy(prefix)
                exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])),
                             "<实际商品价格守卫>", "exec"), ns)
                await ns["run"]()
                for name in ("images", "save", "notify"):
                    ns[name].assert_awaited_once_with(ns["items"][1])
                self.assertEqual(ns["ai"].await_count, int(recommendation_enabled))

    async def test_actual_exhausted_retry_branch_stops_before_processing_old_response(self):
        guard = next(node for node in ast.walk(self.tree) if isinstance(node, ast.If)
                     and ast.unparse(node.test) == "not price_filter_applied")
        fn = ast.parse("async def run():\n    pass\n    await process_old_response()\n").body[0]
        fn.body[0] = copy.deepcopy(guard)
        ns = {"price_filter_applied": False, "task_name": "mardi卫衣", "log_time": Mock(),
              "process_old_response": AsyncMock()}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])),
                     "<实际价格重试失败分支>", "exec"), ns)
        with self.assertRaisesRegex(RuntimeError, "PRICE_FILTER_NOT_APPLIED"):
            await ns["run"]()
        ns["process_old_response"].assert_not_awaited()

    async def test_actual_page_guard_rejects_filters_lost_by_later_actions(self):
        guard = next(node for node in ast.walk(self.tree) if isinstance(node, ast.If)
                     and ast.unparse(node.test) == "has_min_price or has_max_price"
                     and "response_payload" in ast.unparse(node))
        fn = ast.parse("async def run():\n    pass\n    await parse_results()\n").body[0]
        fn.body[0] = copy.deepcopy(guard)
        ns = {"has_min_price": True, "has_max_price": True, "min_price": 230, "max_price": 320,
              "page_num": 2, "task_name": "mardi卫衣", "log_time": Mock(), "parse_results": AsyncMock(),
              "_search_request_matches_price_range": search_request_matches_price_range,
              "_mtop_response_succeeded": lambda payload: payload == {"ret": ["SUCCESS::调用成功"]}}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])),
                     "<实际逐页价格守卫>", "exec"), ns)
        for selected, payload in (("publishDays:14;", {"ret": ["SUCCESS::调用成功"]}),
                                  ("priceRange:230,320;", {"ret": ["FAIL_SYS_USER_VALIDATE"]})):
            ns.update(current_response=SimpleNamespace(request=price_request(selected)), response_payload=payload)
            with self.assertRaisesRegex(RuntimeError, "PRICE_FILTER_NOT_APPLIED"):
                await ns["run"]()
        ns["parse_results"].assert_not_awaited()
        ns.update(current_response=SimpleNamespace(request=price_request("priceRange:230,320;")),
                  response_payload={"ret": ["SUCCESS::调用成功"]})
        await ns["run"]()
        ns["parse_results"].assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
