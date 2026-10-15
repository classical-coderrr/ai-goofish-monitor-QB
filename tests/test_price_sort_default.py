import unittest

from src.web.models import Task, TaskGenerateRequest, TaskGenerateRequestWithReference, TaskUpdate
from src.web.task_manager import _normalize_price_sort_order_value, _normalize_task_dict, _normalize_update_data


class PriceSortDefaultTests(unittest.TestCase):
    def test_default_option_survives_create_edit_and_task_normalization(self):
        required = {
            "task_name": "测试任务",
            "keyword": "卫衣",
            "description": "测试描述",
        }
        task = Task(
            **required,
            enabled=True,
            max_pages=1,
            personal_only=True,
            ai_prompt_base_file="base.txt",
            ai_prompt_criteria_file="criteria.txt",
            price_sort_order="default",
        )
        self.assertEqual(task.price_sort_order, "default")
        self.assertEqual(TaskUpdate(price_sort_order="default").model_dump(exclude_unset=True),
                         {"price_sort_order": "default"})
        for model in (TaskGenerateRequest, TaskGenerateRequestWithReference):
            with self.subTest(model=model.__name__):
                self.assertEqual(model(**required, price_sort_order="default").price_sort_order, "default")
        self.assertEqual(_normalize_task_dict(task.model_dump(), 0)["price_sort_order"], "default")
        self.assertEqual(_normalize_update_data({"price_sort_order": "default"})["price_sort_order"], "default")

    def test_existing_and_missing_values_keep_prior_behavior(self):
        for value in ("asc", "desc", "default"):
            with self.subTest(value=value):
                self.assertEqual(_normalize_price_sort_order_value(value), value)
        self.assertEqual(_normalize_price_sort_order_value(None), "desc")
        self.assertEqual(_normalize_price_sort_order_value("unknown"), "desc")
        self.assertEqual(TaskUpdate().model_dump(exclude_unset=True), {})


if __name__ == "__main__":
    unittest.main()
