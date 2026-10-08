import unittest
from datetime import datetime, timedelta

from src.publish_time_filter import filter_items_by_publish_age


class PublishTimeFilterTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 8, 11, 34)

    @staticmethod
    def item(item_id, publish_time):
        return {"商品ID": item_id, "发布时间": publish_time}

    def test_seven_day_filter_excludes_old_unknown_and_future_items(self):
        items = [
            self.item("recent", "2026-10-05 11:34"),
            self.item("boundary", "2026-10-01 11:34"),
            self.item("old", "2026-09-17 21:21"),
            self.item("unknown", "未知时间"),
            self.item("future", "2026-10-08 11:35"),
        ]

        accepted, excluded_count = filter_items_by_publish_age(
            items, "7天内", now=self.now
        )

        self.assertEqual([item["商品ID"] for item in accepted], ["recent", "boundary"])
        self.assertEqual(excluded_count, 3)

    def test_each_supported_range_accepts_its_boundary_and_rejects_older_time(self):
        for option, days in (("1天内", 1), ("3天内", 3), ("7天内", 7), ("14天内", 14)):
            with self.subTest(option=option):
                boundary = self.now - timedelta(days=days)
                items = [
                    self.item("boundary", boundary.strftime("%Y-%m-%d %H:%M")),
                    self.item("too_old", (boundary - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M")),
                ]

                accepted, excluded_count = filter_items_by_publish_age(
                    items, option, now=self.now
                )

                self.assertEqual([item["商品ID"] for item in accepted], ["boundary"])
                self.assertEqual(excluded_count, 1)

    def test_no_time_range_keeps_items_without_requiring_a_publish_time(self):
        items = [self.item("unknown", "未知时间")]

        accepted, excluded_count = filter_items_by_publish_age(items, None, now=self.now)

        self.assertEqual(accepted, items)
        self.assertEqual(excluded_count, 0)

    def test_unknown_selected_range_fails_closed(self):
        with self.assertRaises(ValueError):
            filter_items_by_publish_age([self.item("old", "2026-09-17 21:21")], "30天内", now=self.now)


if __name__ == "__main__":
    unittest.main()
