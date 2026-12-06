"""删除训练反馈后，历史结果仍可查看，分页和用户隔离保持有效。"""

import unittest
from unittest import mock

from src.web import result_manager


def _record(item_id, *, link=True):
    info = {"商品标题": f"商品 {item_id}", "item_id": item_id}
    if link:
        info["商品链接"] = f"https://www.goofish.com/item?id={item_id}"
    return {"商品信息": info, "公开信息浏览时间": f"2026-10-11 00:00:0{item_id}"}


class ResultVisibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_results_paginate_without_training_feedback(self):
        records = [_record(str(i)) for i in range(1, 5)]
        storage = mock.Mock(spec=["get_tasks", "get_results"])
        storage.get_tasks.return_value = [{"task_name": "测试任务"}]
        storage.get_results.return_value = records
        with mock.patch.object(result_manager, "_get_owner_id", return_value="owner-a"), \
                mock.patch.object(result_manager, "get_storage", return_value=storage):
            first = await result_manager.get_result_file_content(
                "all", request=mock.Mock(), page=1, limit=2, sort_order="asc"
            )
            second = await result_manager.get_result_file_content(
                "all", request=mock.Mock(), page=2, limit=2, sort_order="asc"
            )
        self.assertEqual(first["total_items"], 4)
        self.assertEqual([row["商品信息"]["item_id"] for row in first["items"]], ["1", "2"])
        self.assertEqual([row["商品信息"]["item_id"] for row in second["items"]], ["3", "4"])
        self.assertTrue(all("feedback_status" not in row for row in first["items"]))
        self.assertEqual(len(records), 4)
        storage.get_results.assert_called_with("测试任务", owner_id="owner-a", limit=50000, offset=0)

    async def test_local_results_with_item_id_fallback_remain_visible(self):
        records = [_record("1", link=False), _record("2", link=False)]
        with mock.patch.object(result_manager, "_get_owner_id", return_value=None), \
                mock.patch.object(result_manager, "get_storage", side_effect=AssertionError("本地结果不应读取训练存储")), \
                mock.patch.object(result_manager.os.path, "exists", return_value=True), \
                mock.patch.object(result_manager, "_load_records", new=mock.AsyncMock(return_value=records)), \
                mock.patch.object(result_manager.aiofiles, "open", side_effect=FileNotFoundError):
            response = await result_manager.get_result_file_content(
                "测试任务_full_data.jsonl", request=mock.Mock()
            )
        self.assertEqual(response["total_items"], 2)
        self.assertEqual({row["商品信息"]["item_id"] for row in response["items"]}, {"1", "2"})
        self.assertEqual(len(records), 2)


if __name__ == "__main__":
    unittest.main()
