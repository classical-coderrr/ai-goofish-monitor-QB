"""监控项目连接与启动协调；未绑定任务不依赖 Dify。"""

import asyncio
import os
import uuid
import functools
import inspect
from contextlib import asynccontextmanager

import httpx

from .common import CREDENTIALS, PROJECT, load_settings, logger

_bootstrap = None
runtime_state = {"status": "idle", "error": ""}
_start_locks = {}
_bridge_client = None


@asynccontextmanager
async def _request_client():
    # Web 生命周期内复用连接；独立脚本仍在本次调用结束时释放客户端。
    if _bridge_client is not None:
        yield _bridge_client
    else:
        async with httpx.AsyncClient(trust_env=False, timeout=120) as client:
            yield client


def serialize_start(function):
    """手动和定时启动共用任务锁，预检查期间的重复请求不能启动两个采集进程。"""
    @functools.wraps(function)
    async def wrapped(*args, **kwargs):
        values = inspect.signature(function).bind_partial(*args, **kwargs).arguments
        key = (values.get("owner_id"), values.get("task_name"))
        async with _start_locks.setdefault(key, asyncio.Lock()):
            return await function(*args, **kwargs)
    return wrapped


async def request(owner, path, payload=None):
    settings = load_settings()
    if str(owner) != settings["owner_id"]:
        raise PermissionError("当前用户尚未配置自己的 Dify 连接")
    try:
        async with _request_client() as client:
            response = await client.request("POST" if payload is not None else "GET", "http://127.0.0.1:18081/v1/" + path,
                headers={"Authorization": "Bearer " + settings["token"]}, json=payload)
            data = response.json()
            if response.status_code != 200:
                raise RuntimeError(data.get("error", "Dify环境未就绪"))
            return data
    except (httpx.HTTPError, ValueError):
        logger.exception("Dify连接请求失败")
        raise RuntimeError("Dify环境未就绪，请检查连接状态后重试") from None


async def prepare(owner, task_name):
    if not owner:
        return None
    from src.storage import get_storage
    task = await asyncio.to_thread(get_storage().get_task_by_name, task_name, owner_id=owner)
    binding = (task or {}).get("workflow_binding") or {}
    if not binding.get("enabled"):
        return None
    result = await request(owner, "stream/start", {"task_id": str(task["id"]), "request_id": str(uuid.uuid4())})
    return result["session_id"]


def apply_environment(environment, run_id):
    if run_id:
        environment["GOOFISH_WORKFLOW_SESSION_ID"] = run_id
        environment["MARDI_SETTINGS_PATH"] = str(CREDENTIALS)


async def action(owner, run_id, operation, **values):
    if run_id:
        return await request(owner, "stream/sessions/" + run_id + "/action", {"operation": operation, **values})


async def close_safely(owner, run_id, reason, failed=False):
    try:
        return await action(owner, run_id, "close", reason=reason, failed=failed)
    except Exception:
        # 连接恢复后会按已记录的采集进程身份收尾，不能因此改判商品。
        logger.exception("采集会话收尾暂未送达，等待工作流服务恢复核对")


async def startup():
    global _bootstrap, _bridge_client
    from src.config import PORTABLE_MODE, STORAGE_BACKEND
    if _bridge_client is None:
        _bridge_client = httpx.AsyncClient(trust_env=False, timeout=120)
    if PORTABLE_MODE or os.name != "nt" or STORAGE_BACKEND() != "postgres" or not CREDENTIALS.is_file():
        return
    settings = load_settings()
    if not settings.get("streaming_enabled"):
        return
    if _bootstrap and not _bootstrap.done():
        return
    _bootstrap = asyncio.create_task(bootstrap())


async def bootstrap():
    runtime_state.update(status="starting", error="")
    try:
        loader = "& ([scriptblock]::Create([IO.File]::ReadAllText('" + str(PROJECT / "scripts/dify/start-mardi.ps1").replace("'", "''") + "',[Text.Encoding]::UTF8))) -LauncherRoot '" + str(PROJECT / "scripts/dify").replace("'", "''") + "' -NoBrowser"
        import subprocess
        process = await asyncio.create_subprocess_exec("powershell.exe", "-NoProfile", "-Command", loader,
            cwd=str(PROJECT), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), 240)
        except asyncio.TimeoutError:
            process.kill()
            await process.communicate()
            raise RuntimeError("Dify环境启动超时，请检查 Docker Desktop") from None
        if process.returncode:
            raise RuntimeError("Dify环境启动失败，请查看本机连接日志")
        runtime_state.update(status="ready", error="")
    except Exception as error:
        logger.exception("Dify联动环境启动失败")
        runtime_state.update(status="failed", error=str(error))


async def shutdown():
    global _bridge_client
    try:
        if _bootstrap and not _bootstrap.done():
            # 环境启动任务自行收尾，已有 Dify / 数据库服务可能由其他入口共用。
            await asyncio.gather(_bootstrap, return_exceptions=True)
    finally:
        client, _bridge_client = _bridge_client, None
        if client is not None:
            try:
                await client.aclose()
            except httpx.HTTPError:
                logger.exception("关闭 Dify 连接客户端失败")
