"""在 Chromium 向页面交付详情响应前缓存正文，避免跳转使响应失效。"""

import asyncio
import base64
import json
import logging


logger = logging.getLogger(__name__)


async def load_detail_response(page, url, api_url_pattern, *, timeout_ms=25000):
    """原样放行同一次详情请求，不重发请求、不修改请求头或页面缓存设置。

    项目使用的 Chrome、Edge 及便携 Chromium 均支持 CDP 响应阶段拦截。
    正文缓存完毕后立即交付页面；异常交由调用方现有日志和风控流程处理。
    """
    session = await page.context.new_cdp_session(page)
    payload_ready = asyncio.get_running_loop().create_future()
    handlers = set()
    claimed = False

    async def capture_response(event):
        nonlocal claimed
        task = asyncio.current_task()
        handlers.add(task)
        request_id = event["requestId"]
        try:
            if claimed:
                return
            claimed = True
            status = event.get("responseStatusCode", 0)
            if 200 <= status < 300:
                body = await session.send("Fetch.getResponseBody", {"requestId": request_id})
                content = base64.b64decode(body["body"]) if body.get("base64Encoded") else body["body"]
                payload = json.loads(content)
            else:
                payload = None
            if not payload_ready.done():
                payload_ready.set_result(payload)
        except Exception as error:
            if not payload_ready.done():
                payload_ready.set_exception(error)
        finally:
            try:
                await session.send("Fetch.continueRequest", {"requestId": request_id})
            except Exception as error:
                logger.warning("详情响应放行失败：%s", type(error).__name__)
            handlers.discard(task)

    session.on("Fetch.requestPaused", capture_response)
    try:
        await session.send("Fetch.enable", {"patterns": [{
            "urlPattern": f"*{api_url_pattern}*", "requestStage": "Response",
        }]})
        async with page.expect_response(
            lambda response: api_url_pattern in response.url, timeout=timeout_ms,
        ) as response_info:
            async def read_response():
                response = await response_info.value
                return response, await payload_ready

            tasks = [
                asyncio.create_task(read_response()),
                asyncio.create_task(page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)),
            ]
            try:
                captured, _ = await asyncio.wait_for(
                    asyncio.gather(*tasks), timeout=timeout_ms / 1000,
                )
                return captured
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        session.remove_listener("Fetch.requestPaused", capture_response)
        for task in handlers:
            task.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)
        if not payload_ready.done():
            payload_ready.cancel()
        await asyncio.gather(payload_ready, return_exceptions=True)
        try:
            await session.detach()
        except Exception as error:
            logger.warning("详情响应采集会话关闭失败：%s", type(error).__name__)
