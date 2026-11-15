"""编辑任务的列表缓存与连接生命周期回归，不调用模型。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from src.dify_mardi import catalog, integration

APP = "89a434a6-3fe4-411f-bed8-a80adee725e0"


def fake_console(monkeypatch):
    calls = []
    graph = {"nodes": [
        {"data": {"type": "start", "variables": [{"variable": "batch_id"}, {"variable": "item_id"}]}},
        {"data": {"type": "end", "outputs": [{"variable": "decision"}, {"variable": "reason"}]}}
    ]}

    class Console:
        base = "http://localhost"

        def __init__(self):
            calls.append("login")
            self.session = SimpleNamespace(close=lambda: calls.append("close"))

        def request(self, method, path):
            calls.append(path)
            if "?page=" in path:
                return {"data": [{"id": APP}]}
            if path.endswith("/publish"):
                return {"id": "version", "graph": graph}
            if path.endswith("/server"):
                return {"status": "active", "server_code": "private"}
            return {"name": "商品分析"}

    monkeypatch.setattr(catalog, "Console", Console)
    return calls


def test_catalog_reuses_login_and_caches_only_selection(monkeypatch):
    calls = fake_console(monkeypatch)
    clock = [100]
    monkeypatch.setattr(catalog.time, "monotonic", lambda: clock[0])
    source = catalog.Catalog()
    first = source.list()
    assert calls.count("login") == calls.count("close") == 1
    assert set(first[0]) == {"id", "name", "studio_url"}
    first[0]["name"] = "不能修改缓存"
    clock[0] += 44
    assert source.list()[0]["name"] == "商品分析"
    assert calls.count("login") == 1
    source.get(APP, refresh=True)
    assert calls.count("login") == 2, "开轮检查须绕过列表缓存"
    clock[0] += 2
    source.list()
    assert calls.count("login") == calls.count("close") == 3


def test_catalog_concurrent_opens_refresh_once(monkeypatch):
    calls = fake_console(monkeypatch)
    source = catalog.Catalog()
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(lambda _: source.list(), range(4)))
    assert all(result == results[0] for result in results)
    assert calls.count("login") == 1


def test_failed_catalog_refresh_is_not_cached(monkeypatch):
    calls = fake_console(monkeypatch)
    source = catalog.Catalog()
    attempts = []

    def fail(*args):
        attempts.append(1)
        raise RuntimeError("暂时失联")

    monkeypatch.setattr(source, "_read", fail)
    assert source.list() == source.list() == []
    assert len(attempts) == 2
    assert calls.count("login") == calls.count("close") == 2


def test_managed_client_reuse_authorization_and_shutdown(monkeypatch):
    from src import config
    clients, calls = [], []

    class Client:
        def __init__(self, **kwargs):
            assert kwargs == {"trust_env": False, "timeout": 120}
            clients.append(self)
            self.closed = False

        async def request(self, method, url, **kwargs):
            calls.append((method, url, kwargs))
            return SimpleNamespace(status_code=200, json=lambda: {"items": []})

        async def aclose(self):
            self.closed = True

    monkeypatch.setattr(integration.httpx, "AsyncClient", Client)
    monkeypatch.setattr(integration, "load_settings", lambda: {"owner_id": "owner", "token": "test-only"})
    monkeypatch.setattr(integration, "_bridge_client", None)
    monkeypatch.setattr(integration, "_bootstrap", None)
    monkeypatch.setattr(config, "PORTABLE_MODE", True)

    async def exercise():
        await integration.startup()
        await integration.startup()
        try:
            await asyncio.gather(*(integration.request("owner", "stream/workflows") for _ in range(4)))
            with pytest.raises(PermissionError):
                await integration.request("another-owner", "stream/workflows")
            await integration.request("owner", "stream/start", {"request_id": "test"})
        finally:
            await integration.shutdown()
        assert integration._bridge_client is None

    asyncio.run(exercise())
    assert len(clients) == 1 and clients[0].closed
    assert len(calls) == 5
    assert calls[-1][0] == "POST"
    assert calls[-1][2]["json"] == {"request_id": "test"}
    assert all(call[2]["headers"] == {"Authorization": "Bearer test-only"} for call in calls)
