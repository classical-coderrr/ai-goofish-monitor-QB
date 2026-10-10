import unittest
from datetime import datetime, timedelta
from pathlib import Path
import re

from src.publish_time_filter import PUBLISH_AGE_LIMITS_DAYS, filter_items_by_publish_age
from src.web.models import Task, TaskUpdate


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

    def test_create_edit_and_inline_frontend_controls_expose_all_supported_ranges(self):
        root = Path(__file__).resolve().parents[1]
        expected = set(PUBLISH_AGE_LIMITS_DAYS)
        html = (root / "templates/index.html").read_text(encoding="utf-8")
        render_js = (root / "static/js/modules/render.js").read_text(encoding="utf-8")
        interactions_js = (root / "static/js/modules/app_interactions.js").read_text(encoding="utf-8")
        editor_js = (root / "static/js/modules/tasks_editor.js").read_text(encoding="utf-8")

        for select_id in ("new-publish-option", "edit-new-publish-option"):
            match = re.search(
                rf'<select id="{re.escape(select_id)}"[^>]*>(.*?)</select>',
                html,
                re.DOTALL,
            )
            self.assertIsNotNone(match, select_id)
            default_option = re.search(r'<option value="不限"[^>]*>([^<]+)</option>', match.group(1))
            self.assertIsNotNone(default_option, select_id)
            self.assertEqual(default_option.group(1), "不限（默认）")
            latest_option = re.search(r'<option value="">([^<]+)</option>', match.group(1))
            self.assertIsNotNone(latest_option, select_id)
            self.assertEqual(latest_option.group(1), "最新")
            if select_id == "new-publish-option":
                self.assertIn("selected", re.search(r'<option value="不限"([^>]*)>', match.group(1)).group(1))
            values = set(re.findall(r'<option value="([^"]+)"', match.group(1)))
            self.assertEqual(values, expected | {"不限"}, select_id)

        inline_controls = re.findall(
            r'<select class="filter-publish-option">(.*?)</select>',
            render_js,
            re.DOTALL,
        )
        self.assertEqual(len(inline_controls), 2)
        for control in inline_controls:
            default_option = re.search(r'<option value="不限"[^>]*>([^<]+)</option>', control)
            self.assertIsNotNone(default_option)
            self.assertEqual(default_option.group(1), "不限（默认）")
            latest_option = re.search(r'<option value=""[^>]*>([^<]+)</option>', control)
            self.assertIsNotNone(latest_option)
            self.assertEqual(latest_option.group(1), "最新")
            values = set(re.findall(r'<option value="([^"]+)"', control))
            self.assertEqual(values, expected | {"不限"})

        self.assertIn("new_publish_option: formData.get('new_publish_option') || null", interactions_js)
        self.assertIn(
            "new_publish_option: document.getElementById('edit-new-publish-option').value || null",
            interactions_js,
        )
        self.assertIn("new_publish_option: publishOption", editor_js)
        self.assertIn("taskData.new_publish_option = publishOption", editor_js)

    def test_task_create_and_update_models_accept_each_supported_range(self):
        required_task_fields = {
            "task_name": "fixture",
            "enabled": True,
            "keyword": "fixture",
            "description": "fixture",
            "max_pages": 1,
            "personal_only": False,
            "ai_prompt_base_file": "base.md",
            "ai_prompt_criteria_file": "criteria.md",
        }
        for option in PUBLISH_AGE_LIMITS_DAYS:
            with self.subTest(option=option):
                created = Task(**required_task_fields, new_publish_option=option)
                updated = TaskUpdate(new_publish_option=option)
                self.assertEqual(created.new_publish_option, option)
                self.assertEqual(updated.new_publish_option, option)

        created_without_age_filter = Task(**required_task_fields, new_publish_option="")
        updated_without_age_filter = TaskUpdate(new_publish_option="")
        self.assertIsNone(created_without_age_filter.new_publish_option)
        self.assertIsNone(updated_without_age_filter.new_publish_option)
        created_with_default = Task(**required_task_fields, new_publish_option="不限")
        updated_with_default = TaskUpdate(new_publish_option="不限")
        self.assertEqual(created_with_default.new_publish_option, "不限")
        self.assertEqual(updated_with_default.new_publish_option, "不限")


if __name__ == "__main__":
    unittest.main()
