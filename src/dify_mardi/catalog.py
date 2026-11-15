"""从本机 Dify 读取已发布的单商品工作流，不把 MCP 地址写入业务状态。"""

import copy
import time
import threading

from .common import digest, identity
from .deploy import Console


def check_model(model):
    """检查本机 CLI 与登录状态，不发起模型分析。"""
    import subprocess
    from src.codex_provider import CodexProvider
    provider = CodexProvider(model_name=model["model"], service_tier=model["service_tier"])
    provider.check_available()
    try:
        result = subprocess.run([*provider.launch_command, "login", "status"], capture_output=True, timeout=15)
        if result.returncode:
            raise RuntimeError("Codex CLI 尚未登录，请先在本机完成登录")
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError("无法检查本机 Codex 登录状态") from None


def contract(graph):
    start = next((n["data"] for n in graph["nodes"] if n["data"]["type"] == "start"), {})
    fields = start.get("variables", [])
    names = {f["variable"] for f in fields}
    if not {"batch_id", "item_id"} <= names:
        raise ValueError("工作流须提供 batch_id 与 item_id 两个单商品输入")
    defaults = {f["variable"]: f["default"] for f in fields if "default" in f and f["variable"] not in {"batch_id", "item_id"}}
    if any(f.get("required") and f["variable"] not in {"batch_id", "item_id"} and f["variable"] not in defaults for f in fields):
        raise ValueError("工作流还有未配置默认值的必填输入")
    outputs = {v["variable"] for n in graph["nodes"] if n["data"]["type"] == "end" for v in n["data"].get("outputs", [])}
    if not ({"decision", "reason"} <= outputs or "result" in outputs):
        raise ValueError("工作流须输出 decision、reason 或兼容的 result JSON")
    structure = copy.deepcopy(graph)
    for node in structure["nodes"]:
        for key in ("position", "positionAbsolute", "selected", "width", "height"):
            node.pop(key, None)
        if node["data"]["type"] == "start":
            for field in node["data"].get("variables", []):
                field.pop("default", None)
    return defaults, digest(structure)


class Catalog:
    def __init__(self):
        self.cache = {}
        self._list_cache = None
        self._lock = threading.RLock()

    def get(self, app_id, refresh=False):
        identity(app_id)
        with self._lock:
            cached = self.cache.get(app_id)
            if cached and not refresh and time.monotonic() - cached[0] < 5:
                return cached[1]
            console = Console()
            try:
                return self._read(console, app_id)
            finally:
                console.session.close()

    def _read(self, console, app_id):
        prefix = "/apps/" + app_id
        app = console.request("GET", prefix)
        published = console.request("GET", prefix + "/workflows/publish")
        defaults, structure = contract(published["graph"])
        server = console.request("GET", prefix + "/server")
        if server.get("status") != "active":
            raise ValueError("请先在 Dify 发布并启用工作流 MCP 服务")
        value = {"id": app_id, "name": app["name"], "defaults": defaults, "structure": structure,
                 "bridge_analysis": any("/phases" in n["data"].get("url", "") for n in published["graph"]["nodes"]),
                 "version": published["id"], "studio_url": console.base + prefix.replace("/apps/", "/app/") + "/workflow",
                 "mcp_url": console.base + "/mcp/server/" + server["server_code"] + "/mcp"}
        self.cache[app_id] = (time.monotonic(), value)
        return value

    def list(self):
        # 仅缓存选择列表；开轮和执行时的 get(..., refresh=True) 始终重新校验画布。
        # 同时打开多个编辑框时只刷新一次，刷新内共用一个管理会话。
        with self._lock:
            if self._list_cache and time.monotonic() - self._list_cache[0] < 45:
                return copy.deepcopy(self._list_cache[1])
            console = Console()
            try:
                apps = console.request("GET", "/apps?page=1&limit=100&mode=workflow")["data"]
                available = []
                had_error = False
                for app in apps:
                    try:
                        identity(app["id"])
                        entry = self._read(console, app["id"])
                        available.append({k: entry[k] for k in ("id", "name", "studio_url")})
                    except (ValueError, KeyError):
                        continue
                    except RuntimeError:
                        had_error = True
                # 暂时失联不缓存成“没有工作流”，下一次打开会重新检查。
                if not had_error:
                    self._list_cache = (time.monotonic(), available)
                return copy.deepcopy(available)
            finally:
                console.session.close()
