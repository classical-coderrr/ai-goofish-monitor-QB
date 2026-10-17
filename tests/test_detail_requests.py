"""离线复现页面加载期间响应失效，并验证失败时的协程回收。"""

import asyncio
import base64
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from src.detail_requests import load_detail_response


API = "fixture.invalid/detail-api"
URL = "https://fixture.invalid/item"


class CDPSession:
    def __init__(self, page):
        self.page = page
        self.listener = None
        self.commands = []
        self.detach = AsyncMock()

    def on(self, event, handler):
        self.listener = handler

    def remove_listener(self, event, handler):
        assert self.listener is handler
        self.listener = None

    async def send(self, method, params):
        self.commands.append((method, params))
        if method == "Fetch.getResponseBody":
            page = self.page
            page.body_started.set()
            if page.body_error:
                raise page.body_error
            if page.slow_body:
                await asyncio.Future()
            if page.navigated:
                raise RuntimeError("Network.getResponseBody: No resource with given identifier found")
            page.read_before_navigation = True
            content = "<html>error</html>" if page.invalid_json else json.dumps(page.payload, ensure_ascii=False)
            return {"body": base64.b64encode(content.encode("utf-8")).decode("ascii"), "base64Encoded": True}
        if method == "Fetch.continueRequest":
            self.page.deliver_response()
            self.page.continued.set()


class DetailPage:
    def __init__(self, *, ok=True, navigation_error=False, no_response=False, body_error=None, slow_body=False,
                 invalid_json=False):
        self.navigation_error = navigation_error
        self.no_response = no_response
        self.slow_body = slow_body
        self.body_error = body_error
        self.invalid_json = invalid_json
        self.navigated = False
        self.read_before_navigation = False
        self.listener = None
        self.waiter = None
        self.payload = {"ret": ["SUCCESS::调用成功"], "data": {"itemDO": {"title": "测试商品"}}}
        self.response = SimpleNamespace(url=f"https://{API}/1.0", ok=ok, status=200 if ok else 503,
                                        json=AsyncMock(side_effect=self.read_json))
        self.goto = AsyncMock(side_effect=self.navigate)
        self.started = asyncio.Event()
        self.body_started = asyncio.Event()
        self.timeouts = []
        self.session = CDPSession(self)
        self.context = SimpleNamespace(new_cdp_session=AsyncMock(return_value=self.session))
        self.continued = asyncio.Event()

    @asynccontextmanager
    async def expect_response(self, predicate, timeout):
        self.timeouts.append(timeout)
        self.listener = predicate
        self.waiter = asyncio.get_running_loop().create_future()
        try:
            yield SimpleNamespace(value=self.waiter)
        finally:
            self.listener = None
            if not self.waiter.done():
                self.waiter.cancel()

    async def navigate(self, *_args, **_kwargs):
        self.started.set()
        if self.navigation_error:
            raise RuntimeError("页面加载失败")
        if self.no_response:
            await asyncio.Future()
        if self.session.listener:
            asyncio.create_task(self.session.listener({"requestId": "fixture", "responseStatusCode": self.response.status}))
            await self.continued.wait()
        else:
            self.deliver_response()
        # 页面拿到正文后立即跳转；未提前缓存的正文会失效。
        self.navigated = True

    def deliver_response(self):
        unrelated = SimpleNamespace(url="https://fixture.invalid/analytics")
        if self.listener and self.listener(unrelated) and not self.waiter.done():
            self.waiter.set_result(unrelated)
        if self.listener and self.listener(self.response) and not self.waiter.done():
            self.waiter.set_result(self.response)

    async def read_json(self):
        self.body_started.set()
        if self.navigated:
            raise RuntimeError("Network.getResponseBody: No resource with given identifier found")
        if self.body_error:
            raise self.body_error
        if self.slow_body:
            await asyncio.Future()
        self.read_before_navigation = True
        return self.payload


class DetailResponseTests(unittest.IsolatedAsyncioTestCase):
    def assert_finished(self, page):
        self.assertIsNone(page.listener)
        self.assertIsNone(page.session.listener)
        page.session.detach.assert_awaited_once()
        self.assertTrue(page.waiter.done())
        self.assertEqual([task for task in asyncio.all_tasks()
                          if task is not asyncio.current_task() and not task.done()], [])

    async def test_reads_before_navigation_invalidates_response(self):
        # 原先先等 goto、再读正文的顺序会在同一个夹具上失败。
        original = DetailPage()
        async with original.expect_response(lambda response: API in response.url, timeout=25000) as info:
            await original.goto(URL, wait_until="domcontentloaded", timeout=25000)
        with self.assertRaisesRegex(RuntimeError, "No resource"):
            await (await info.value).json()

        page = DetailPage()
        response, payload = await load_detail_response(page, URL, API)
        self.assertIs(response, page.response)
        self.assertEqual(payload, page.payload)
        self.assertTrue(page.read_before_navigation)
        self.assertTrue(page.navigated)
        page.response.json.assert_not_awaited()
        self.assertEqual([name for name, _ in page.session.commands], [
            "Fetch.enable", "Fetch.getResponseBody", "Fetch.continueRequest",
        ])
        page.goto.assert_awaited_once_with(URL, wait_until="domcontentloaded", timeout=25000)
        self.assertEqual(page.timeouts, [25000])
        self.assert_finished(page)

    async def test_risk_control_payload_is_preserved_for_caller(self):
        page = DetailPage()
        page.payload = {"ret": ["FAIL_SYS_USER_VALIDATE::请验证"]}
        _, payload = await load_detail_response(page, URL, API)
        self.assertEqual(payload, page.payload)
        self.assert_finished(page)

    async def test_http_failure_does_not_parse_error_page_as_json(self):
        page = DetailPage(ok=False)
        response, payload = await load_detail_response(page, URL, API)
        self.assertEqual(response.status, 503)
        self.assertIsNone(payload)
        response.json.assert_not_awaited()
        self.assert_finished(page)

    async def test_invalid_json_propagates_and_cleans_up(self):
        error = json.JSONDecodeError("响应不是 JSON", "<html>", 0)
        page = DetailPage(body_error=error)
        with self.assertRaises(json.JSONDecodeError) as caught:
            await load_detail_response(page, URL, API)
        self.assertIs(caught.exception, error)
        self.assert_finished(page)

    async def test_invalid_json_body_is_not_treated_as_a_product(self):
        page = DetailPage(invalid_json=True)
        with self.assertRaises(json.JSONDecodeError):
            await load_detail_response(page, URL, API)
        self.assert_finished(page)

    async def test_protocol_read_failure_propagates_without_reissuing_request(self):
        page = DetailPage(body_error=RuntimeError("读取响应失败"))
        with self.assertRaisesRegex(RuntimeError, "读取响应失败"):
            await load_detail_response(page, URL, API)
        self.assertEqual(page.goto.await_count, 1)
        self.assert_finished(page)

    async def test_navigation_failure_cancels_response_wait(self):
        page = DetailPage(navigation_error=True)
        with self.assertRaisesRegex(RuntimeError, "页面加载失败"):
            await load_detail_response(page, URL, API)
        page.response.json.assert_not_awaited()
        self.assert_finished(page)

    async def test_missing_response_and_stalled_body_have_bounded_waits(self):
        for options in ({"no_response": True}, {"slow_body": True}):
            with self.subTest(options=options):
                page = DetailPage(**options)
                with self.assertRaises(asyncio.TimeoutError):
                    await load_detail_response(page, URL, API, timeout_ms=30)
                self.assert_finished(page)

    async def test_external_cancellation_cleans_up_waits_and_navigation(self):
        for options in ({"no_response": True}, {"slow_body": True}):
            with self.subTest(options=options):
                page = DetailPage(**options)
                task = asyncio.create_task(load_detail_response(page, URL, API))
                await asyncio.wait_for(
                    (page.body_started if page.slow_body else page.started).wait(), timeout=1,
                )
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assert_finished(page)


if __name__ == "__main__":
    unittest.main()
