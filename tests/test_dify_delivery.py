"""整轮 Excel 的登录用户范围、自动查看接口与下载兼容验证。"""

import uuid
from types import SimpleNamespace

import pytest
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.web import dify_workflows as module


@pytest.fixture
def api(monkeypatch):
    user = {"user_id": str(uuid.uuid4())}
    run_id = str(uuid.uuid4())
    row = {"id": run_id, "task_id": str(uuid.uuid4()), "task_name": "卫衣任务", "status": "completed",
           "counts": {"pass": 2, "exclude": 1, "review": 3},
           "download_url": "http://127.0.0.1:18081/download/" + str(uuid.uuid4()) + "?signature=private"}
    calls = []

    async def request(owner, path, payload=None):
        calls.append((owner, path))
        return {"items": [row]} if path == "stream/reports" else row

    monkeypatch.setattr(module, "CREDENTIALS", SimpleNamespace(is_file=lambda: True))
    monkeypatch.setattr(module, "load_settings", lambda: {"owner_id": user["user_id"], "streaming_enabled": True})
    monkeypatch.setattr(module, "has_category", lambda user, category: category in {"tasks", "results"})
    monkeypatch.setattr(module.integration, "request", request)
    class DownloadClient:
        def __init__(self, **kwargs):
            pass

        def build_request(self, method, url):
            return httpx.Request(method, url)

        async def send(self, request, stream=False):
            return httpx.Response(200, content=b"PK-excel-content", headers={"content-disposition": 'attachment; filename="round.xlsx"'})

        async def aclose(self):
            pass

    monkeypatch.setattr(module.httpx, "AsyncClient", DownloadClient)
    app = FastAPI()
    app.include_router(module.router)
    app.dependency_overrides[module.get_current_user_required] = lambda: user
    with TestClient(app) as client:
        yield client, user, row, calls


def test_automatic_report_view_hides_private_signature(api):
    client, user, row, calls = api
    response = client.get("/api/dify-workflows/reports")
    assert response.status_code == 200
    data = response.json()
    assert data["owner_id"] == user["user_id"]
    assert data["items"][0]["counts"] == {"pass": 2, "exclude": 1, "review": 3}
    assert "private" not in response.text
    assert data["items"][0]["download_url"].endswith(row["id"] + "/excel")
    assert calls == [(user["user_id"], "stream/reports")]


def test_other_user_never_receives_connected_owner_reports(api, monkeypatch):
    client, _, _, calls = api
    monkeypatch.setattr(module, "load_settings", lambda: {"owner_id": "different-owner", "streaming_enabled": True})
    assert client.get("/api/dify-workflows/reports").json()["items"] == []
    assert not calls


def test_report_permissions(api, monkeypatch):
    client, _, row, calls = api
    monkeypatch.setattr(module, "has_category", lambda *_: False)
    assert client.get("/api/dify-workflows/reports").status_code == 403
    assert client.get("/api/dify-workflows/sessions/" + row["id"] + "/excel").status_code == 403
    assert not calls


def test_download_refreshes_link_and_returns_same_origin_attachment(api):
    client, user, row, calls = api
    response = client.get("/api/dify-workflows/sessions/" + row["id"] + "/excel", follow_redirects=False)
    assert response.status_code == 200
    assert response.content == b"PK-excel-content"
    assert response.headers["content-disposition"] == 'attachment; filename="round.xlsx"'
    assert response.headers["cache-control"] == "no-store"
    assert calls == [(user["user_id"], "stream/sessions/" + row["id"])]


def test_download_rejects_pending_and_external_redirect(api):
    client, _, row, _ = api
    url = "/api/dify-workflows/sessions/" + row["id"] + "/excel"
    row["status"] = "draining"
    assert client.get(url, follow_redirects=False).status_code == 409
    row.update(status="completed", download_url="http://example.com/download/private")
    assert client.get(url, follow_redirects=False).status_code == 404


def test_invalid_id_does_not_contact_bridge(api):
    client, _, _, calls = api
    assert client.get("/api/dify-workflows/sessions/invalid/excel").status_code == 404
    assert not calls


def test_download_rejects_different_connection_owner(api, monkeypatch):
    client, _, row, _ = api

    async def denied(*args, **kwargs):
        raise PermissionError("当前用户尚未配置自己的 Dify 连接")

    monkeypatch.setattr(module.integration, "request", denied)
    assert client.get("/api/dify-workflows/sessions/" + row["id"] + "/excel").status_code == 403
