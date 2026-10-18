"""被动记录搜索筛选的请求与响应；不发请求、不参与业务判断。"""

import asyncio
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import logging
import re
import time
import uuid

from src.search_requests import is_search_request, search_request_data, search_request_publish_days


_logger = logging.getLogger(__name__)
_QUICK_FILTERS = {
    "filterPersonal", "filterAppraise", "gameAccountInsurance", "filterFreePostage",
    "filterHighLevelYxpSeller", "filterNew", "inspectedPhone", "filterOneKeyResell",
}
_TIME_FIELDS = ("publishTime", "createTime", "gmtCreate", "modifyTime", "gmtModified", "refreshTime")
_BUSINESS_CODES = {
    "SUCCESS", "FAIL_SYS_USER_VALIDATE", "FAIL_SYS_SESSION_EXPIRED", "FAIL_SYS_TOKEN_EXPIRED",
    "FAIL_SYS_TOKEN_EMPTY", "FAIL_SYS_ILLEGAL_ACCESS", "FAIL_SYS_TRAFFIC_LIMIT",
}


def _digits(value, maximum=18):
    text = str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
    return text if re.fullmatch(r"[0-9]{1," + str(maximum) + r"}", text) else None


def _object(value):
    if isinstance(value, str) and len(value) <= 100_000:
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    return value if isinstance(value, dict) else {}


def request_summary(request, keyword):
    """字段白名单；不记录原始表单、URL、头、未知字段或任意自由文本。"""
    data = search_request_data(request)
    if data is None:
        return {"载荷可解析": False}
    result = {"载荷可解析": True, "关键词一致": data.get("keyword") == keyword}
    for field in ("pageNumber", "rowsPerPage", "publishDays", "publish_days"):
        if field in data:
            result[field] = _digits(data[field], 6) or "无效或已隐藏"
    if "fromFilter" in data:
        result["fromFilter"] = data["fromFilter"] if isinstance(data["fromFilter"], bool) else "类型异常"
    for field, allowed in (
        ("sortField", {"", "price", "create", "reduce", "pos", "modify", "credit"}),
        ("sortValue", {"", "asc", "desc", "credit_desc"}),
    ):
        if field in data:
            value = data[field]
            result[field] = value if isinstance(value, str) and value in allowed else "未知值已隐藏"
    filters = _object(data.get("propValueStr"))
    result["propValueStr类型"] = type(data.get("propValueStr")).__name__
    result["searchFilter存在"] = "searchFilter" in filters
    tokens = filters.get("searchFilter")
    selected = []
    if isinstance(tokens, str) and len(tokens) <= 100_000:
        for token in tokens.split(";")[:100]:
            key, separator, value = token.partition(":")
            if not separator or key not in {"publishDays", "priceRange", "quickFilter"}:
                continue
            safe = "无效或已隐藏"
            if key == "publishDays":
                safe = _digits(value, 6) or safe
            elif key == "priceRange" and re.fullmatch(r"[0-9.]{0,16},(?:[0-9.]{0,16}|undefined)", value):
                safe = value
            elif key == "quickFilter":
                safe = [entry if entry in _QUICK_FILTERS else "未知值已隐藏" for entry in value.split(",")[:20]]
            selected.append({key: safe})
    result["已选条件"] = selected
    result["现有识别器天数"] = _digits(search_request_publish_days(request), 6)
    extra = _object(data.get("extraFilterValue"))
    # 只展示直接时间字段；不遍历候选选项，也不转储地区和定位数据。
    result["额外时间字段"] = {key: _digits(extra[key], 6) or "无效或已隐藏"
                            for key in ("publishDays", "publish_days") if key in extra}
    return result


def response_summary(payload, headers):
    """只提取状态、数量、商品 ID 和明确的数字时间，不转储响应正文。"""
    payload = _object(payload)
    data = _object(payload.get("data"))
    rows = data.get("resultList")
    rows = rows if isinstance(rows, list) else []
    ret = payload.get("ret")
    ret = [ret] if isinstance(ret, str) else ret if isinstance(ret, list) else []
    result = {"业务码": [code.split("::", 1)[0] if code.split("::", 1)[0] in _BUSINESS_CODES else "其他业务码"
                       for code in ret[:10] if isinstance(code, str)],
              "接口商品数": len(rows)}
    info = _object(data.get("resultInfo"))
    controls = _object(info.get("searchResControlFields"))
    result["numFound"] = _digits(controls.get("numFound"))
    result["trackParams存在"] = bool(info.get("trackParams"))
    samples, ids, timestamps = [], [], []
    for row in rows[:200]:
        main = _object(_object(_object(_object(row).get("data")).get("item")).get("main"))
        content = _object(main.get("exContent"))
        args = _object(_object(main.get("clickParam")).get("args"))
        item_id = _digits(content.get("itemId"))
        if item_id:
            ids.append(item_id)
        sample = {"商品ID": item_id, "时间字段": {}}
        for source, obj in (("clickParam.args", args), ("exContent", content)):
            for field in _TIME_FIELDS:
                if field in obj:
                    sample["时间字段"][source + "." + field] = _digits(obj[field]) or "非数字或已隐藏"
        raw_time = _digits(args.get("publishTime"))
        if raw_time and len(raw_time) == 13:
            timestamps.append(int(raw_time))
        samples.append(sample)
    result["商品顺序指纹"] = hashlib.sha256(",".join(ids).encode("utf-8")).hexdigest()[:16]
    result["商品时间"] = samples
    if timestamps:
        result["最早时间"] = datetime.fromtimestamp(min(timestamps) / 1000, timezone.utc).isoformat()
        result["最晚时间"] = datetime.fromtimestamp(max(timestamps) / 1000, timezone.utc).isoformat()
    # 不记录任意响应头，仅将合法 Date/Age 转成时间和数字。
    try:
        server_time = parsedate_to_datetime(headers.get("date", ""))
        if server_time.tzinfo:
            result["服务端时间"] = server_time.isoformat()
            result["本机与服务端时差秒"] = round((datetime.now(timezone.utc) - server_time).total_seconds())
    except (TypeError, ValueError, OverflowError):
        result["服务端时间"] = "缺失或无效"
    if "age" in headers:
        result["缓存Age秒"] = _digits(headers["age"], 9) or "无效或已隐藏"
    return result


class SearchDiagnostics:
    """同一次采集跨上下文连续编号，后台任务只读取已发生的搜索响应。"""

    def __init__(self, url_pattern, keyword, task_name):
        self.url_pattern = url_pattern
        self.keyword = keyword
        self.task_name = task_name
        self.trace_id = uuid.uuid4().hex[:12]
        self.phase = "初始导航"
        self._sequence = 0
        self._requests = {}
        self._request_ids = {}
        self._contexts = []
        self._pending = set()

    def _log(self, event, sequence, details):
        _logger.debug("闲鱼筛选追踪 #%s：%s", sequence,
                      json.dumps({"追踪批次": self.trace_id, **details}, ensure_ascii=False),
                      extra={"diagnostic": "detail", "event": event, "stage": "闲鱼筛选追踪",
                             "task_name": self.task_name, "request_id": str(sequence)})

    def attach(self, context):
        if context in self._contexts:
            return
        context.on("request", self._on_request)
        context.on("response", self._on_response)
        context.on("requestfailed", self._on_failed)
        self._contexts.append(context)

    def _on_request(self, request):
        if not is_search_request(request, self.url_pattern):
            return
        try:
            self._sequence += 1
            details = request_summary(request, self.keyword)
            details["步骤"] = self.phase
            self._requests[request] = (self._sequence, time.monotonic(), details)
            self._request_ids[request] = self._sequence
            self._log("search_filter_request", self._sequence, details)
        except Exception as exc:
            self._log("search_trace_failed", self._sequence, {"错误类型": type(exc).__name__})

    def _on_response(self, response):
        observed = self._requests.pop(response.request, None)
        if observed is not None:
            task = asyncio.create_task(self._read_response(response, observed))
            self._pending.add(task)
            task.add_done_callback(self._pending.discard)

    def _on_failed(self, request):
        observed = self._requests.pop(request, None)
        if observed:
            self._log("search_filter_network_failed", observed[0], {"步骤": observed[2]["步骤"], "网络失败": True})

    async def _read_response(self, response, observed):
        sequence, started, request = observed
        try:
            payload = await asyncio.wait_for(response.json(), timeout=5)
            details = response_summary(payload, response.headers)
            details.update({"HTTP": response.status, "耗时毫秒": round((time.monotonic() - started) * 1000),
                            "请求": request})
            self._log("search_filter_response", sequence, details)
        except Exception as exc:
            self._log("search_trace_failed", sequence, {"步骤": request["步骤"], "错误类型": type(exc).__name__})

    def selected(self, response, page_number):
        """标明业务最终使用的是哪一个响应，区分监听到和实际采用。"""
        self._log("search_filter_selected", self._request_ids.get(getattr(response, "request", None), 0),
                  {"实际处理页码": page_number})

    async def close(self):
        for context in self._contexts:
            for event, callback in (("request", self._on_request), ("response", self._on_response),
                                    ("requestfailed", self._on_failed)):
                try:
                    context.remove_listener(event, callback)
                except Exception as exc:
                    self._log("search_trace_failed", 0, {"错误类型": type(exc).__name__})
        self._contexts.clear()
        pending = tuple(self._pending)
        if pending:
            _, unfinished = await asyncio.wait(pending, timeout=1)
            if unfinished:
                self._log("search_trace_incomplete", 0, {"结束时未读完的响应数": len(unfinished)})
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        if self._requests:
            self._log("search_trace_incomplete", 0, {"尚无响应的请求数": len(self._requests)})
        self._requests.clear()
        self._request_ids.clear()
