"""重处理入口只作用于当前登录用户，并要求明确选择范围。"""

import unittest
from unittest import mock

from fastapi import HTTPException

from src.web import result_manager
from src.web.models import ReprocessResultsRequest


class ReprocessResultsApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_selected_items_use_current_owner(self):
        storage = mock.Mock()
        storage.request_result_reprocess.return_value = 2
        with mock.patch.object(result_manager, "_get_owner_id", return_value="owner-a"), \
                mock.patch.object(result_manager, "get_storage", return_value=storage):
            result = await result_manager.request_result_reprocess(
                ReprocessResultsRequest(item_ids=["123456789", "987654321"]), mock.Mock()
            )
        self.assertEqual(result["count"], 2)
        storage.request_result_reprocess.assert_called_once_with(
            "owner-a", ["123456789", "987654321"]
        )

    async def test_reset_all_requires_explicit_flag(self):
        storage = mock.Mock()
        storage.request_result_reprocess.return_value = 4
        with mock.patch.object(result_manager, "_get_owner_id", return_value="owner-a"), \
                mock.patch.object(result_manager, "get_storage", return_value=storage):
            with self.assertRaises(HTTPException) as empty:
                await result_manager.request_result_reprocess(ReprocessResultsRequest(), mock.Mock())
            result = await result_manager.request_result_reprocess(
                ReprocessResultsRequest(reset_all=True), mock.Mock()
            )
        self.assertEqual(empty.exception.status_code, 400)
        self.assertEqual(result["count"], 4)
        storage.request_result_reprocess.assert_called_once_with("owner-a", None)

    async def test_missing_owner_cannot_reset_history(self):
        with mock.patch.object(result_manager, "_get_owner_id", return_value=None):
            with self.assertRaises(HTTPException) as denied:
                await result_manager.request_result_reprocess(
                    ReprocessResultsRequest(reset_all=True), mock.Mock()
                )
        self.assertEqual(denied.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
