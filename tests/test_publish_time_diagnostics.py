"""只验证诊断记录，不修改现有时间解析及筛选语义。"""

import unittest
from datetime import datetime, timedelta

from src.publish_time_filter import filter_items_by_publish_age


class PublishTimeDiagnosticsTests(unittest.TestCase):
    def test_each_exclusion_reason_and_boundary_are_recorded(self):
        now = datetime(2026, 10, 18, 13, 21)
        items = [
            {"商品ID": "recent", "发布时间": "2026-10-18 12:21"},
            {"商品ID": "old", "发布时间": "2026-10-16 12:21"},
            {"商品ID": "unknown", "发布时间": "未知时间"},
            {"商品ID": "missing"},
            {"商品ID": "invalid", "发布时间": "2026-10-18 12:21:00"},
            {"商品ID": "future", "发布时间": "2026-10-18 14:21"},
        ]
        with self.assertLogs("src.publish_time_filter", level="DEBUG") as capture:
            accepted, excluded = filter_items_by_publish_age(items, "1天内", now=now)
        self.assertEqual(accepted, items[:1])
        self.assertEqual(excluded, 5)
        records = capture.records
        self.assertTrue(all(row.diagnostic == "detail" for row in records))
        text = "\n".join(row.getMessage() for row in records)
        for part in ("2026-10-17 13:21:00", "规则=包含边界的最近24小时", "时区=",
                     "总数=6，通过=1，超期=1，时间缺失或未知=2，时间格式无效=1，未来时间=1"):
            self.assertIn(part, text)
        reasons = {row.item_id: row.getMessage() for row in records if hasattr(row, "item_id")}
        for item_id, reason in (("recent", "通过"), ("old", "超期"), ("unknown", "时间缺失或未知"),
                                ("missing", "时间缺失或未知"), ("invalid", "时间格式无效"), ("future", "未来时间")):
            self.assertIn("原因=" + reason, reasons[item_id])

    def test_no_filter_preserves_existing_behavior(self):
        items = [{"商品ID": "unknown", "发布时间": "未知时间"}]
        self.assertEqual(filter_items_by_publish_age(items, None), (items, 0))

    def test_malformed_item_keeps_existing_exclusion_behavior(self):
        with self.assertLogs("src.publish_time_filter", level="DEBUG"):
            self.assertEqual(filter_items_by_publish_age([None], "1天内"), ([], 1))


class ParserTimeDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def response(value=None, present=True):
        args = {"publishTime": value} if present else {}
        return {"data": {"resultList": [{"data": {"item": {"main": {
            "exContent": {"itemId": "1028124094673", "title": "合成商品", "price": []},
            "clickParam": {"args": args},
        }}}}]}}

    async def test_raw_millisecond_value_and_parse_result_are_recorded(self):
        from src.parsers import _parse_search_results_json
        published = datetime(2026, 10, 18, 12, 21)
        raw = str(int(published.timestamp() * 1000))
        with self.assertLogs("src.parsers", level="DEBUG") as capture:
            items = await _parse_search_results_json(self.response(raw), "第 1 页")
        self.assertEqual(items[0]["发布时间"], "2026-10-18 12:21")
        text = "\n".join(row.getMessage() for row in capture.records)
        for part in ("字段存在=True", "类型=str", raw, "13位数字", "解析值=2026-10-18 12:21", "时区="):
            self.assertIn(part, text)
        self.assertTrue(all(row.item_id == "1028124094673" for row in capture.records))
        self.assertNotIn("publishTime", items[0])

    async def test_missing_field_is_distinguished_from_expired_time(self):
        from src.parsers import _parse_search_results_json
        with self.assertLogs("src.parsers", level="DEBUG") as capture:
            items = await _parse_search_results_json(self.response(present=False), "第 1 页")
        self.assertEqual(items[0]["发布时间"], "未知时间")
        self.assertIn("字段存在=False", capture.records[0].getMessage())
        self.assertIn("原始值=''", capture.records[0].getMessage())

    async def test_second_timestamp_is_flagged_without_changing_current_parser(self):
        from src.parsers import _parse_search_results_json
        raw = str(int(datetime(2026, 10, 18, 12, 21).timestamp()))
        with self.assertLogs("src.parsers", level="DEBUG") as capture:
            items = await _parse_search_results_json(self.response(raw), "第 1 页")
        self.assertIn("疑似秒", capture.records[0].getMessage())
        expected = datetime.fromtimestamp(int(raw) / 1000).strftime("%Y-%m-%d %H:%M")
        self.assertEqual(items[0]["发布时间"], expected)

    async def test_numeric_type_is_recorded_before_existing_parse_failure(self):
        from src.parsers import _parse_search_results_json
        with self.assertLogs("src.parsers", level="DEBUG") as capture:
            items = await _parse_search_results_json(self.response(1792297260000), "第 1 页")
        self.assertEqual(items, [])
        text = "\n".join(row.getMessage() for row in capture.records)
        self.assertIn("类型=int", text)
        self.assertIn("错误类型=AttributeError", text)


if __name__ == "__main__":
    unittest.main()
