"""验证搜索追踪只观察、不改变请求，并且不输出凭据和原始载荷。"""

import asyncio
import json
import logging
import unittest
from urllib.parse import urlencode

from src.search_diagnostics import SearchDiagnostics, request_summary, response_summary


API = "h5api.m.goofish.com/h5/mtop.taobao.idlemtopsearch.pc.search"


class Request:
    method = "POST"
    url = "https://" + API + "/1.0/?sign=TEST_SIGNATURE"

    def __init__(self, **data):
        self.post_data = urlencode({"data": json.dumps({"keyword": "耐克", "pageNumber": 1, **data})})


def payload(item_id="1028124094673", published="1792297260000"):
    return {"ret": ["SUCCESS::调用成功"], "data": {"resultList": [{"data": {"item": {"main": {
        "exContent": {"itemId": item_id, "title": "TEST_PRIVATE_TITLE"},
        "clickParam": {"args": {"publishTime": published, "token": "TEST_TOKEN"}},
    }}}}], "resultInfo": {"searchResControlFields": {"numFound": "30"}}}}


class SummaryTests(unittest.TestCase):
    def test_selected_conditions_are_separate_and_duplicates_visible(self):
        result = request_summary(Request(fromFilter=True, propValueStr={
            "searchFilter": "publishDays:1;priceRange:330,350;quickFilter:filterNew;publishDays:7;",
        }), "耐克")
        self.assertEqual(result["已选条件"], [{"publishDays": "1"}, {"priceRange": "330,350"},
                                           {"quickFilter": ["filterNew"]}, {"publishDays": "7"}])
        self.assertIs(result["fromFilter"], True)

    def test_legacy_recognizer_and_selected_fields_are_distinguished(self):
        result = request_summary(Request(propValueStr={
            "options": [{"publishDays": "1", "selected": False}], "searchFilter": "not_publishDays:7;",
        }), "耐克")
        self.assertEqual(result["现有识别器天数"], "1")
        self.assertEqual(result["已选条件"], [])

    def test_form_and_headers_cannot_leak_through_summary(self):
        result = request_summary(Request(
            cookie="TEST_COOKIE", token="TEST_TOKEN", sign="TEST_SIGNATURE", keyword="TEST_PRIVATE_SEARCH",
            fromFilter="TEST_FROM_FILTER", sortField="TEST_SORT", sortValue={"cookie": "TEST_COOKIE"},
            extraFilterValue={"token": "TEST_TOKEN", "publishDays": "7"},
            propValueStr={"searchFilter": "token:TEST_TOKEN;publishDays:TEST_DAYS;priceRange:TEST_PRICE;quickFilter:TEST_QUICK;"},
        ), "耐克")
        text = json.dumps(result)
        self.assertNotIn("TEST_", text)
        self.assertFalse(result["关键词一致"])
        self.assertEqual(result["额外时间字段"], {"publishDays": "7"})

    def test_malformed_payload_is_safe(self):
        request = Request()
        request.post_data = "data=not-json&cookie=TEST_COOKIE"
        self.assertEqual(request_summary(request, "耐克"), {"载荷可解析": False})

    def test_timestamp_range_server_clock_and_safe_headers(self):
        result = response_summary(payload(), {
            "date": "Sun, 18 Oct 2026 04:21:00 GMT", "age": "12", "set-cookie": "TEST_COOKIE",
        })
        self.assertEqual(result["最晚时间"], "2026-10-18T04:21:00+00:00")
        self.assertEqual(result["服务端时间"], "2026-10-18T04:21:00+00:00")
        self.assertEqual(result["缓存Age秒"], "12")
        self.assertEqual(result["业务码"], ["SUCCESS"])
        self.assertNotIn("TEST_", json.dumps(result))

    def test_sensitive_timestamp_and_id_types_are_hidden(self):
        result = response_summary(payload(item_id="TEST_ID", published={"token": "TEST_TOKEN"}),
                                  {"date": "TEST_DATE", "age": "TEST_AGE"})
        self.assertNotIn("TEST_", json.dumps(result))
        self.assertNotIn("最晚时间", result)

    def test_unknown_business_code_cannot_smuggle_sensitive_text(self):
        value = payload()
        value["ret"] = ["TEST_TOKEN::TEST_COOKIE", "FAIL_TEST_SIGNATURE::private", "FAIL_SYS_USER_VALIDATE::TEST_TOKEN"]
        result = response_summary(value, {})
        self.assertEqual(result["业务码"], ["其他业务码", "其他业务码", "FAIL_SYS_USER_VALIDATE"])
        self.assertNotIn("TEST_", json.dumps(result))


class Context:
    def __init__(self):
        self.listeners = {}

    def on(self, event, callback):
        self.listeners.setdefault(event, []).append(callback)

    def remove_listener(self, event, callback):
        self.listeners[event].remove(callback)

    def emit(self, event, value):
        for callback in self.listeners.get(event, [])[:]:
            callback(value)


class Response:
    status = 200
    headers = {"date": "Sun, 18 Oct 2026 04:21:00 GMT", "set-cookie": "TEST_COOKIE"}

    def __init__(self, request, value, release=None):
        self.request, self.value, self.release = request, value, release

    async def json(self):
        if self.release:
            await self.release.wait()
        return self.value


class TraceTests(unittest.IsolatedAsyncioTestCase):
    async def test_collectors_have_distinct_trace_batches(self):
        first, second = SearchDiagnostics(API, "耐克", "耐克"), SearchDiagnostics(API, "耐克", "耐克")
        self.assertNotEqual(first.trace_id, second.trace_id)
        with self.assertLogs("src.search_diagnostics", logging.DEBUG) as capture:
            first.selected(None, 1)
        self.assertIn(first.trace_id, capture.records[0].getMessage())
        await first.close()
        await second.close()

    async def test_interleaved_responses_keep_request_phase_and_number(self):
        context = Context()
        trace = SearchDiagnostics(API, "耐克", "耐克")
        first, second = Request(), Request(propValueStr={"searchFilter": "publishDays:1;"})
        original_body = second.post_data
        with self.assertLogs("src.search_diagnostics", logging.DEBUG) as capture:
            trace.attach(context)
            trace.attach(context)
            context.emit("request", first)
            trace.phase = "新发布选项"
            context.emit("request", second)
            trace.phase = "价格区间"
            response = Response(second, payload())
            context.emit("response", response)
            context.emit("response", Response(first, payload("807229470150")))
            trace.selected(response, 1)
            await trace.close()
        responses = [r for r in capture.records if r.event == "search_filter_response"]
        self.assertEqual([r.request_id for r in responses], ["2", "1"])
        self.assertIn("新发布选项", responses[0].getMessage())
        selected = next(r for r in capture.records if r.event == "search_filter_selected")
        self.assertEqual(selected.request_id, "2")
        self.assertEqual(second.post_data, original_body)
        self.assertTrue(all(r.diagnostic == "detail" and r.task_name == "耐克" for r in capture.records))
        self.assertNotIn("TEST_", "\n".join(r.getMessage() for r in capture.records))
        self.assertFalse(any(context.listeners.values()))

    async def test_replacement_context_and_failed_request_are_recorded(self):
        trace = SearchDiagnostics(API, "耐克", "耐克")
        old, new = Context(), Context()
        with self.assertLogs("src.search_diagnostics", logging.DEBUG) as capture:
            trace.attach(old)
            trace.attach(new)
            req = Request()
            new.emit("request", req)
            new.emit("requestfailed", req)
            await trace.close()
        self.assertIn("search_filter_network_failed", [r.event for r in capture.records])
        self.assertFalse(any(old.listeners.values()) or any(new.listeners.values()))

    async def test_non_search_requests_are_ignored(self):
        trace = SearchDiagnostics(API, "耐克", "耐克")
        req = Request()
        req.url = "https://example.com/other?sign=TEST_SIGNATURE"
        context = Context()
        trace.attach(context)
        context.emit("request", req)
        context.emit("response", Response(req, payload()))
        await trace.close()
        self.assertEqual(trace._sequence, 0)

    async def test_body_error_does_not_escape_or_log_sensitive_message(self):
        class FailedResponse(Response):
            async def json(self):
                raise ValueError("TEST_COOKIE in response")

        trace = SearchDiagnostics(API, "耐克", "耐克")
        context = Context()
        trace.attach(context)
        req = Request()
        with self.assertLogs("src.search_diagnostics", logging.DEBUG) as capture:
            context.emit("request", req)
            context.emit("response", FailedResponse(req, None))
            await trace.close()
        text = "\n".join(r.getMessage() for r in capture.records)
        self.assertIn("ValueError", text)
        self.assertNotIn("TEST_COOKIE", text)

    async def test_close_cancels_stalled_diagnostics_without_blocking_task_exit(self):
        context = Context()
        trace = SearchDiagnostics(API, "耐克", "耐克")
        trace.attach(context)
        req = Request()
        with self.assertLogs("src.search_diagnostics", logging.DEBUG) as capture:
            context.emit("request", req)
            context.emit("response", Response(req, payload(), asyncio.Event()))
            await asyncio.wait_for(trace.close(), 2)
        self.assertFalse(trace._pending)
        self.assertIn("search_trace_incomplete", [r.event for r in capture.records])


if __name__ == "__main__":
    unittest.main()
