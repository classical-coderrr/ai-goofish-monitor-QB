"""采集进程的本机控制通道；会话只在受认证的内存通道中传递。"""

import asyncio
import contextlib
import json
import logging
import os
import secrets
from urllib.parse import urlparse


logger = logging.getLogger(__name__)
ENV_PORT = "GOOFISH_BROWSER_CONTROL_PORT"
ENV_TOKEN = "GOOFISH_BROWSER_CONTROL_TOKEN"
ENV_RUN = "GOOFISH_BROWSER_CONTROL_RUN"
MAX_MESSAGE = 16 * 1024 * 1024


def desktop_available():
    from src.config import RUNNING_IN_DOCKER
    return os.name == "nt" and not RUNNING_IN_DOCKER()


def goofish_url(value):
    parsed = urlparse(str(value or ""))
    host = parsed.hostname or ""
    if parsed.scheme == "https" and (host == "goofish.com" or host.endswith(".goofish.com")):
        return str(value)
    return "https://www.goofish.com/"


async def focus_browser_page(page):
    """恢复用户最小化的窗口；不导航或重新加载页面。"""
    session = await page.context.new_cdp_session(page)
    try:
        window = await session.send("Browser.getWindowForTarget")
        await session.send("Browser.setWindowBounds", {
            "windowId": window["windowId"], "bounds": {"windowState": "normal"},
        })
        await page.bring_to_front()
    finally:
        await session.detach()


async def _write(writer, payload):
    message = json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"
    if len(message) > MAX_MESSAGE:
        raise ValueError("控制消息过大")
    writer.write(message)
    await writer.drain()


async def _read(reader):
    line = await reader.readline()
    if not line:
        raise ConnectionError("控制通道已断开")
    payload = json.loads(line)
    if not isinstance(payload, dict):
        raise ValueError("控制消息无效")
    return payload


class BrowserRun:
    def __init__(self, owner_id, task_name):
        self.run_id = secrets.token_hex(16)
        self.token = secrets.token_urlsafe(32)
        self.owner_id = owner_id
        self.task_name = task_name
        self.process = None
        self.writer = None
        self.ready = asyncio.Event()
        self.pending = {}
        self.lock = asyncio.Lock()

    async def request(self):
        async with self.lock:
            if self.process is not None and self.process.returncode is not None:
                return {"status": "exited", "message": "任务已结束"}
            try:
                await asyncio.wait_for(self.ready.wait(), 2)
            except asyncio.TimeoutError:
                return {"status": "not_ready", "message": "任务浏览器尚未就绪，请稍后重试"}
            if self.process is None or self.process.returncode is not None:
                return {"status": "exited", "message": "任务已结束"}
            request_id = secrets.token_hex(8)
            future = asyncio.get_running_loop().create_future()
            self.pending[request_id] = future
            try:
                await _write(self.writer, {"id": request_id, "command": "snapshot"})
                return await asyncio.wait_for(future, 10)
            finally:
                self.pending.pop(request_id, None)


class BrowserControlHub:
    def __init__(self):
        self.server = None
        self.runs = {}
        self.lock = asyncio.Lock()
        self.connections = set()

    async def prepare(self, environment, owner_id, task_name):
        for key in (ENV_PORT, ENV_TOKEN, ENV_RUN):
            environment.pop(key, None)
        if not desktop_available():
            return None
        async with self.lock:
            if self.server is None:
                self.server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=MAX_MESSAGE)
            run = BrowserRun(owner_id, task_name)
            self.runs[run.run_id] = run
            environment.update({
                ENV_PORT: str(self.server.sockets[0].getsockname()[1]),
                ENV_TOKEN: run.token, ENV_RUN: run.run_id,
            })
            return run

    async def _accept(self, reader, writer):
        task = asyncio.current_task()
        self.connections.add(task)
        run = None
        try:
            hello = await asyncio.wait_for(_read(reader), 3)
            candidate = self.runs.get(hello.get("run_id"))
            token = hello.get("token")
            if candidate is None or not isinstance(token, str) or not token.isascii() or not secrets.compare_digest(candidate.token, token):
                return
            run = candidate
            if run.writer is not None:
                run.writer.close()
            run.writer = writer
            run.ready.set()
            while True:
                payload = await _read(reader)
                future = run.pending.get(payload.get("id"))
                if future is not None and not future.done():
                    future.set_result(payload.get("result", {"status": "failed", "message": "任务响应无效"}))
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            # 不输出异常正文，避免解析错误携带会话内容。
            logger.warning("浏览器控制连接失败：%s", type(exc).__name__)
        finally:
            if run is not None and run.writer is writer:
                run.writer = None
                run.ready.clear()
                for future in run.pending.values():
                    if not future.done():
                        future.set_exception(ConnectionError("任务控制连接已断开"))
            writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await writer.wait_closed()
            self.connections.discard(task)

    def release(self, run):
        if run is None:
            return
        self.runs.pop(run.run_id, None)
        run.ready.clear()
        if run.writer is not None:
            run.writer.close()
        if not self.runs and self.server is not None:
            self.server.close()
            self.server = None

    async def close(self):
        for run in list(self.runs.values()):
            self.release(run)
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        tasks = list(self.connections)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class MonitorBrowserClient:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.verification_page = None
        self.verification_pending = False
        self.task = None
        self.writer = None

    def start(self):
        if os.environ.get(ENV_PORT) and os.environ.get(ENV_TOKEN) and os.environ.get(ENV_RUN):
            self.task = asyncio.create_task(self._serve())
        return self

    async def _serve(self):
        try:
            reader, self.writer = await asyncio.open_connection(
                "127.0.0.1", int(os.environ[ENV_PORT]), limit=MAX_MESSAGE,
            )
            await _write(self.writer, {"run_id": os.environ[ENV_RUN], "token": os.environ[ENV_TOKEN]})
            while True:
                request = await _read(reader)
                try:
                    if request.get("command") != "snapshot":
                        raise ValueError("不支持的控制命令")
                    result = await asyncio.wait_for(self.snapshot(), 7)
                except Exception as exc:
                    logger.warning("读取监控浏览器状态失败：%s", type(exc).__name__)
                    result = {"status": "not_ready", "message": "任务页面暂时不可用，请稍后重试"}
                await _write(self.writer, {"id": request.get("id"), "result": result})
        except (ConnectionError, asyncio.IncompleteReadError):
            logger.info("监控浏览器控制通道已断开，采集继续运行")
        except Exception as exc:
            logger.warning("连接监控浏览器控制通道失败：%s", type(exc).__name__)
        finally:
            if self.writer is not None:
                self.writer.close()
                with contextlib.suppress(ConnectionError, OSError):
                    await self.writer.wait_closed()

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


hub = BrowserControlHub()


async def prepare_browser_control(environment, owner_id, task_name):
    """控制功能失败不阻止正常采集；页面会提示该任务尚未接入。"""
    try:
        return await hub.prepare(environment, owner_id, task_name)
    except Exception as exc:
        logger.warning("初始化任务浏览器控制失败：%s", type(exc).__name__)
        return None


def bind_browser_control(run, process):
    if run is not None:
        run.process = process
        process._browser_control_run = run
