import asyncio
import os
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from src.web.mendao_query import MendaoQueryError, QueryInput, collect_report, query_mendao
from src.web.mendao_credential import _credential_paths


class MendaoQueryTests(unittest.TestCase):
    def test_configured_credential_path_takes_precedence(self):
        configured = Path.cwd() / "session.dpapi"
        with patch.dict(os.environ, {"MENDAO_CREDENTIAL_PATH": str(configured)}):
            self.assertEqual(_credential_paths(), [configured])

    def test_collect_report_returns_all_variants_and_prices(self):
        calls = []

        async def request(route, params):
            calls.append((route, params))
            if route == "search":
                return {"data": {"list": [{"artNo": "JR6344", "spuId": 42, "title": "测试商品"}]}}
            if route == "product":
                return {"data": {"spuId": 42, "articleNumber": "JR6344", "title": "测试商品",
                                 "productSkuInfoList": [
                                     {"skuId": 101, "propertyDTOList": [{"name": "尺码", "value": "41"}, {"name": "颜色", "value": "黑色"}]},
                                     {"skuId": 102, "propertyDTOList": [{"name": "尺码", "value": "42"}, {"name": "颜色", "value": "白色"}]},
                                 ]}}
            if route == "prices":
                sku = params["skuId"]
                return {"data": [{"skuId": sku, "tradeType": 0, "price": 34700},
                                 {"skuId": sku, "tradeType": 2, "price": 34800},
                                 {"skuId": sku, "tradeType": 3, "price": 28163}]}
            if route == "trend":
                return {"data": {"sales": [{"day": "10-13", "count": params["day"]},
                                           {"day": "10-14", "count": params["day"] + 1}]}}
            raise AssertionError(route)

        report = asyncio.run(collect_report("jr6344", request))
        self.assertEqual(report["status"], "complete")
        self.assertEqual([row["size"] for row in report["variants"]], ["41", "42"])
        self.assertEqual(report["variants"][1]["color"], "白色")
        self.assertEqual(report["variants"][0]["sales"], {7: 3, 30: 5, 60: 7})
        self.assertEqual(report["variants"][0]["prices"], {"dewuSpotPrice": 347, "dewuLightningPrice": 348, "netPrice40": 281.63})
        self.assertEqual(len(calls), 10)
        self.assertIsNone(QueryInput(articleNo="JR6344").size)
        self.assertIsNone(QueryInput(articleNo="JR6344").days)

        calls.clear()
        blank_report = asyncio.run(collect_report("JR6344", request, size="  ", days=[]))
        self.assertEqual([row["sales"] for row in blank_report["variants"]], [row["sales"] for row in report["variants"]])
        self.assertEqual(len(calls), 10)

    def test_size_and_period_filters_limit_sku_requests(self):
        calls = []

        async def request(route, params):
            calls.append((route, params))
            if route == "search":
                return {"data": {"list": [{"artNo": "JR6344", "spuId": 42}]}}
            if route == "product":
                return {"data": {"spuId": 42, "articleNumber": "JR6344",
                                 "productSkuInfoList": [
                                     {"skuId": 101, "propertyDTOList": [{"name": "尺码", "value": "41"}]},
                                     {"skuId": 102, "propertyDTOList": [{"name": "尺码", "value": "42"}, {"name": "颜色", "value": "黑色"}]},
                                     {"skuId": 103, "propertyDTOList": [{"name": "尺码", "value": "42"}, {"name": "颜色", "value": "白色"}]},
                                 ]}}
            if route == "prices":
                return {"data": [{"skuId": params["skuId"], "tradeType": 0, "price": 34700}]}
            if route == "trend":
                return {"data": {"sales": [{"day": "10-14", "count": params["day"]}]}}
            raise AssertionError(route)

        report = asyncio.run(collect_report("JR6344", request, size=" 42 ", days=[60, 7, 7]))
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["totalVariantCount"], 2)
        self.assertEqual([row["skuId"] for row in report["variants"]], [102, 103])
        self.assertEqual([row["color"] for row in report["variants"]], ["黑色", "白色"])
        self.assertTrue(all(row["sales"] == {7: 1, 60: 3} for row in report["variants"]))
        self.assertTrue(all(row["prices"]["dewuSpotPrice"] == 347 for row in report["variants"]))
        sku_calls = [(route, params) for route, params in calls if route in ("prices", "trend")]
        self.assertEqual(len(sku_calls), 6)
        self.assertEqual({params["skuId"] for _, params in sku_calls}, {102, 103})
        self.assertEqual({params["day"] for route, params in sku_calls if route == "trend"}, {1, 3})

    def test_unknown_size_stops_before_sku_requests(self):
        calls = []

        async def request(route, params):
            calls.append(route)
            if route == "search":
                return {"data": {"list": [{"artNo": "JR6344", "spuId": 42}]}}
            if route == "product":
                return {"data": {"spuId": 42, "articleNumber": "JR6344",
                                 "productSkuInfoList": [{"skuId": 101, "propertyDTOList": [{"name": "尺码", "value": "43⅓"}]}]}}
            raise AssertionError("不应查询规格接口")

        with self.assertRaises(MendaoQueryError) as error:
            asyncio.run(collect_report("JR6344", request, size="43"))
        self.assertEqual(error.exception.code, "SIZE_NOT_FOUND")
        self.assertEqual(calls, ["search", "product"])

    def test_invalid_period_stops_before_request(self):
        async def request(route, params):
            raise AssertionError("不应发出请求")

        with self.assertRaises(MendaoQueryError) as error:
            asyncio.run(collect_report("JR6344", request, days=[14]))
        self.assertEqual(error.exception.code, "INVALID_PERIOD")


    def test_collect_report_rejects_invalid_article_before_request(self):
        async def request(route, params):
            raise AssertionError("不应发出请求")

        with self.assertRaises(MendaoQueryError) as error:
            asyncio.run(collect_report("../非法货号", request))
        self.assertEqual(error.exception.code, "INVALID_ARTICLE")

    def test_query_endpoint_blocks_users_without_settings_permission(self):
        with patch("src.web.mendao_query.can_access_page", return_value=False), patch(
            "src.web.mendao_query.query_live", new_callable=AsyncMock
        ) as live_query:
            with self.assertRaises(HTTPException) as error:
                asyncio.run(query_mendao(QueryInput(articleNo="JR6344"), user={"role": "viewer"}))
        self.assertEqual(error.exception.status_code, 403)
        live_query.assert_not_called()

    def test_query_endpoint_maps_filter_errors(self):
        with patch("src.web.mendao_query.can_access_page", return_value=True), patch(
            "src.web.mendao_query.query_live", new_callable=AsyncMock
        ) as live_query:
            live_query.side_effect = MendaoQueryError("SIZE_NOT_FOUND", "没有找到尺码。")
            with self.assertRaises(HTTPException) as size_error:
                asyncio.run(query_mendao(QueryInput(articleNo="JR6344", size="43"), user={"role": "admin"}))
            self.assertEqual(size_error.exception.status_code, 404)

            live_query.side_effect = MendaoQueryError("INVALID_PERIOD", "销量天数无效。")
            with self.assertRaises(HTTPException) as period_error:
                asyncio.run(query_mendao(QueryInput(articleNo="JR6344", days=[14]), user={"role": "admin"}))
            self.assertEqual(period_error.exception.status_code, 422)


if __name__ == "__main__":
    unittest.main()
