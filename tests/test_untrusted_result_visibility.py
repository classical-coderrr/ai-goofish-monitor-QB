"""不可信反馈只影响结果查看，不删除结果或训练样本。"""

import unittest
from unittest import mock

from src.web import result_manager


def _record(item_id, *, link=True):
    info = {"商品标题": f"商品 {item_id}", "item_id": item_id}
    if link:
        info["商品链接"] = f"https://www.goofish.com/item?id={item_id}"
    return {"商品信息": info, "公开信息浏览时间": f"2026-10-11 00:00:0{item_id}"}


def _sample(item_id, label, timestamp, source="user"):
    return {"item_id": item_id, "label": label, "source": source, "created_at": timestamp}


class UntrustedResultVisibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_results_exclude_untrusted_before_count_and_pagination(self):
        records = [_record(str(i)) for i in range(1, 5)]
        default_samples = [
            _sample("2", 1, "2026-10-11T00:00:02+00:00"),
            _sample("3", 0, "2026-10-11T00:00:03+00:00", source="preset"),
            _sample("4", 0, "2026-10-10T00:00:01"),
            _sample("4", 1, "2026-10-11T00:00:04+00:00"),
        ]
        storage = mock.Mock()
        storage.get_tasks.return_value = [{"task_name": "测试任务"}]
        storage.get_results.return_value = records
        storage.list_bayes_profiles.return_value = [{"version": "自定义模型"}]
        storage.get_bayes_samples.side_effect = lambda profile_version, **kwargs: (
            default_samples if profile_version == "bayes_v1" else
            [_sample("1", 0, "2026-10-11T00:00:01+00:00")] if profile_version == "自定义模型" else []
        )

        with mock.patch.object(result_manager, "_get_owner_id", return_value="owner-a"), \
                mock.patch.object(result_manager, "get_storage", return_value=storage):
            first = await result_manager.get_result_file_content(
                "all", request=mock.Mock(), page=1, limit=2, sort_order="asc"
            )
            second = await result_manager.get_result_file_content(
                "all", request=mock.Mock(), page=2, limit=2, sort_order="asc"
            )

        self.assertEqual(first["total_items"], 3)
        self.assertEqual([row["商品信息"]["item_id"] for row in first["items"]], ["2", "3"])
        self.assertEqual(first["items"][0]["feedback_status"], "trusted")
        self.assertEqual([row["商品信息"]["item_id"] for row in second["items"]], ["4"])
        self.assertEqual(len(records), 4)
        storage.get_results.assert_called_with("测试任务", owner_id="owner-a", limit=50000, offset=0)
        self.assertTrue(all(call.kwargs["owner_id"] == "owner-a" for call in storage.get_bayes_samples.call_args_list))

    async def test_local_result_with_item_id_fallback_is_hidden(self):
        records = [_record("1", link=False), _record("2", link=False)]
        storage = mock.Mock()
        storage.list_bayes_profiles.return_value = []
        storage.get_bayes_samples.side_effect = lambda profile_version, **kwargs: (
            [_sample("1", 0, "2026-10-11T00:00:01")] if profile_version == "bayes_v1" else []
        )
        with mock.patch.object(result_manager, "_get_owner_id", return_value=None), \
                mock.patch.object(result_manager, "get_storage", return_value=storage), \
                mock.patch.object(result_manager.os.path, "exists", return_value=True), \
                mock.patch.object(result_manager, "_load_records", new=mock.AsyncMock(return_value=records)), \
                mock.patch.object(result_manager.aiofiles, "open", side_effect=FileNotFoundError):
            response = await result_manager.get_result_file_content(
                "测试任务_full_data.jsonl", request=mock.Mock()
            )

        self.assertEqual(response["total_items"], 1)
        self.assertEqual(response["items"][0]["商品信息"]["item_id"], "2")
        self.assertEqual(len(records), 2)


if __name__ == "__main__":
    unittest.main()
