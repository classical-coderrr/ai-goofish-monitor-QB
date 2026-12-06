"""清洗链路离线验收，全部业务数据隔离，不调用 AI 或真实平台。"""

import asyncio
import ast
import copy
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from pydantic import ValidationError

from src import article_recognition as recognition
from src import dewu_comparison as comparison
from src import result_cleaning as cleaning
from src import result_cleaning_reports as reports
from src import result_cleaning_delivery as delivery
from src import result_cleaning_scheduler as schedule
from src.storage.local_adapter import LocalStorageAdapter
from src.web import result_cleaning as api


def product(item="1", *, manual=False, profit=10000, sales=10):
    return {"任务名称": "测试任务", "商品信息": {"商品标题": "测试球鞋", "商品描述": "商品说明", "商品ID": item,
        "商品链接": f"https://example.test/item?id={item}", "商品图片列表": ["https://example.test/image.jpg"],
        "当前售价": "200", "商品鞋码": "42", recognition.STATE_KEY: {"status": "found", "sku": "TEST-01"},
        comparison.STATE_KEY: {"status": "manual" if manual else "complete", "result": {
            "article_no": "TEST-01", "size": "42", "sku_id": 100, "net_price_cents": 20000 + profit,
            "sales": {"7": sales, "30": 50, "60": 100}, "queried_at": "2026-10-19T09:00:00+08:00"}}}}


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    storage = LocalStorageAdapter(str(tmp_path))
    for module in (cleaning, comparison, recognition, schedule):
        monkeypatch.setattr(module, "STORAGE_BACKEND", lambda: "local")
    for module in (cleaning, comparison, reports, schedule):
        monkeypatch.setattr(module, "get_storage", lambda: storage)
    monkeypatch.setattr("src.storage.get_storage", lambda: storage)
    monkeypatch.setenv("ENCRYPTION_MASTER_KEY", "isolated-test-key-do-not-use-in-production")
    path = tmp_path / "jsonl" / "测试任务_full_data.jsonl"

    def save(*rows):
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    cleaning.save_rule("local_admin", cleaning.CleaningRule(min_profit="100", min_sales=10))
    return storage, path, save


def reference(row):
    return {key: row[key] for key in ("source", "item_id", "fingerprint")}


@pytest.mark.parametrize("days,minimum,expected", [(7, 10, "pending"), (7, 11, "rejected"), (30, 50, "pending"), (30, 51, "rejected"), (60, 100, "pending"), (60, 101, "rejected")])
def test_period_single_inclusive(local, days, minimum, expected):
    _, _, save = local
    save(product())
    rule = cleaning.CleaningRule(min_profit="100", sales_days=days, min_sales=minimum)
    assert cleaning.collect("local_admin", rule)["items"][0]["category"] == expected


@pytest.mark.parametrize("bad", [[7, 30], 14, True, "7,30"])
def test_invalid_sales_period(bad):
    with pytest.raises(ValidationError):
        cleaning.CleaningRule(sales_days=bad)


@pytest.mark.parametrize("bad", [-1, True, "1", 1.5])
def test_invalid_sales_count(bad):
    with pytest.raises(ValidationError):
        cleaning.CleaningRule(min_sales=bad)


def test_full_collection_manual_exclusion_and_missing_data(local):
    _, _, save = local
    save(*[product(str(index)) for index in range(125)], product("manual", manual=True), product("missing", sales=None))
    report = cleaning.collect("local_admin")
    assert report["counts"] == {"pending": 125, "approved": 0, "rejected": 1, "unconfigured": 0, "excluded_manual": 1}
    assert "数据不足" in report["items"][-1]["reason"]


def test_blank_reason_single_batch_reload_export(local):
    _, path, save = local
    save(product("1"), product("2"), product("3"))
    rows = cleaning.collect("local_admin")["items"]
    result = cleaning.review_items("local_admin", "测试员", [reference(row) for row in rows[:2]], "rejected")
    assert result["saved"] == 2
    result = cleaning.review_items("local_admin", "测试员", [reference(rows[2])], "approved")
    assert result["saved"] == 1
    assert [json.loads(line)["商品信息"][cleaning.REVIEW_KEY]["reason"] for line in path.read_text(encoding="utf-8").splitlines()] == ["", "", ""]
    rows = cleaning.collect("local_admin")["items"]
    assert [row["reason"] for row in rows] == ["", "", ""]
    request_id = str(uuid.uuid4())
    batch = asyncio.run(reports.run_batch("local_admin", request_id))
    assert [file["rows"] for file in batch["files"]] == [1, 2]
    rejected, _ = reports.download_path("local_admin", request_id, "rejected")
    book = load_workbook(rejected)
    assert book.active.max_row == 3
    assert book.active["L2"].value is None
    assert book.active["L3"].value is None
    assert book.active.freeze_panes == "A2"
    assert book.active.auto_filter.ref == "A1:Q3"
    assert book.active["P2"].hyperlink.target.startswith("https://example.test/")
    book.close()
    assert asyncio.run(reports.run_batch("local_admin", request_id)) == batch


def test_review_reset_threshold_and_content_changes(local):
    _, path, save = local
    save(product())
    row = cleaning.collect("local_admin")["items"][0]
    cleaning.review_items("local_admin", "测试员", [reference(row)], "approved")
    assert cleaning.collect("local_admin")["items"][0]["category"] == "approved"
    updated = json.loads(path.read_text(encoding="utf-8"))
    updated["商品信息"]["当前售价"] = "201"
    save(updated)
    row = cleaning.collect("local_admin")["items"][0]
    assert row["category"] == "rejected" and row["review_status"] == "approved"
    updated["商品信息"]["当前售价"] = "200"
    updated["商品信息"]["商品描述"] = "新的描述"
    save(updated)
    row = cleaning.collect("local_admin")["items"][0]
    assert row["category"] == "pending" and row["review_stale"]
    cleaning.review_items("local_admin", "测试员", [reference(row)], "rejected", "疑似假货")
    cleaning.save_rule("local_admin", cleaning.CleaningRule(min_profit="0", sales_days=30, min_sales=0))
    row = cleaning.collect("local_admin")["items"][0]
    assert row["category"] == "rejected" and row["reason"] == "疑似假货"
    cleaning.review_items("local_admin", "测试员", [reference(row)], "pending")
    assert cleaning.collect("local_admin")["items"][0]["category"] == "pending"


def test_stale_review_and_manual_ref_rejected(local):
    _, _, save = local
    original = product()
    save(original)
    row = cleaning.collect("local_admin")["items"][0]
    original["商品信息"]["商品标题"] = "标题变化"
    save(original)
    result = cleaning.review_items("local_admin", "测试员", [reference(row)], "approved")
    assert result["saved"] == 0 and "变化" in result["items"][0]["error"]
    original["商品信息"][comparison.STATE_KEY]["status"] = "manual"
    save(original)
    assert cleaning.review_items("local_admin", "测试员", [reference(row)], "rejected")["saved"] == 0


def test_rule_unconfigured_and_corrupt_input_stop(local):
    _, path, save = local
    save(product())
    cleaning.save_rule("local_admin", cleaning.CleaningRule())
    assert not cleaning.collect("local_admin")["ready"]
    with pytest.raises(ValueError):
        asyncio.run(reports.run_batch("local_admin", str(uuid.uuid4())))
    cleaning.save_rule("local_admin", cleaning.CleaningRule(min_profit="0", min_sales=0))
    path.write_text('{"invalid":', encoding="utf-8")
    batch = asyncio.run(reports.run_batch("local_admin", str(uuid.uuid4())))
    assert batch["status"] == "failed" and batch["files"] == []


def test_api_can_browse_unconfigured_items_without_enabling_review(local, monkeypatch):
    _, _, save = local
    save(product("1"), product("2", manual=True))
    cleaning.save_rule("local_admin", cleaning.CleaningRule())
    client = api_client(monkeypatch)
    report = client.get("/api/result-cleaning/items?category=all").json()
    assert report["ready"] is False
    assert report["total_items"] == 1
    assert report["items"][0]["category"] == "unconfigured"
    assert report["items"][0]["title"] == "测试球鞋"
    assert report["counts"]["unconfigured"] == 1
    assert report["counts"]["excluded_manual"] == 1
    result = client.post("/api/result-cleaning/review", json={"items": [reference(report["items"][0])], "status": "approved"})
    assert result.status_code == 422
    result = client.post("/api/result-cleaning/batches", json={"request_id": str(uuid.uuid4())})
    assert result.status_code == 422


def test_formula_injection_and_empty_sheet(local):
    _, _, save = local
    row = product(profit=0)
    row["商品信息"].update({"商品标题": '=HYPERLINK("https://bad.test")', "商品链接": "javascript:alert(1)"})
    save(row)
    batch = asyncio.run(reports.run_batch("local_admin", str(uuid.uuid4())))
    path, _ = reports.download_path("local_admin", batch["id"], "rejected")
    book = load_workbook(path)
    assert book.active["B2"].data_type == "s"
    assert book.active["B2"].value.startswith("=HYPERLINK")
    assert book.active["P2"].hyperlink is None
    book.close()
    path, _ = reports.download_path("local_admin", batch["id"], "approved")
    book = load_workbook(path)
    assert book.active.max_row == 1
    book.close()


def test_locked_state_merge_and_encrypted_secret(local):
    storage, _, _ = local
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: storage.mutate_result_cleaning_state("local_admin", lambda state: state.update(counter=state.get("counter", 0) + 1)), range(12)))
    assert storage.get_result_cleaning_state("local_admin")["counter"] == 12
    settings = cleaning.DeliverySettings(mode="manual", feishu=cleaning.FeishuSettings(enabled=True, app_id="app", app_secret="secret-for-test", receive_id="chat"))
    reports.save_delivery("local_admin", settings)
    assert "secret-for-test" not in (storage.state_dir / "result_cleaning/settings.json").read_text(encoding="utf-8")
    assert "app_secret" not in reports.public_delivery("local_admin")["feishu"]
    settings.feishu.app_secret = ""
    reports.save_delivery("local_admin", settings)
    assert reports.get_delivery("local_admin").feishu.app_secret == "secret-for-test"
    with pytest.raises(PermissionError):
        storage.get_result_cleaning_state("other-user")
    with pytest.raises(FileNotFoundError):
        reports.get_batch("local_admin", str(uuid.uuid4()))


def api_client(monkeypatch, *, categories=None):
    from src.web import auth
    categories = {"results", "tasks", "notify"} if categories is None else categories
    monkeypatch.setattr(auth, "get_user_categories", lambda user: categories)
    monkeypatch.setattr(api, "is_multi_user_mode", lambda: False)
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[api.get_current_user_required] = lambda: {"id": "local_admin", "username": "测试员"}
    return TestClient(app)


def test_api_review_optional_reason_pagination_permissions(local, monkeypatch):
    _, _, save = local
    save(*[product(str(index)) for index in range(25)])
    client = api_client(monkeypatch)
    data = client.get("/api/result-cleaning/items").json()
    assert data["total_items"] == 25 and len(data["items"]) == 20
    response = client.post("/api/result-cleaning/review", json={"items": [reference(data["items"][0])], "status": "rejected"})
    assert response.status_code == 200 and response.json()["saved"] == 1
    assert client.get("/api/result-cleaning/items?category=rejected").json()["items"][0]["reason"] == ""
    payload = {"request_id": str(uuid.uuid4())}
    batch = client.post("/api/result-cleaning/batches", json=payload).json()
    assert batch["status"] == "generated"
    assert client.get(f'/api/result-cleaning/batches/{batch["id"]}/approved/download').status_code == 200
    assert client.get('/api/result-cleaning/batches/not-a-uuid/approved/download').status_code == 422
    assert client.post("/api/result-cleaning/batches", json={"request_id": str(uuid.uuid4()), "send": True}).status_code == 422
    viewer = api_client(monkeypatch, categories={"results"})
    assert viewer.get("/api/result-cleaning/settings").json()["can_review"] is False
    assert viewer.post("/api/result-cleaning/review", json={"items": [reference(data["items"][0])], "status": "rejected", "reason": ""}).status_code == 403
    assert viewer.post("/api/result-cleaning/delivery", json={"mode": "off"}).status_code == 403
    assert viewer.post("/api/result-cleaning/batches", json={"request_id": str(uuid.uuid4()), "send": True}).status_code == 403
    denied = api_client(monkeypatch, categories=set())
    assert denied.get("/api/result-cleaning/items").status_code == 403


def test_schedule_reload_preserves_other_jobs_and_skips_missed_once(local, monkeypatch):
    async def scenario():
        scheduler = AsyncIOScheduler()
        scheduler.add_job(lambda: None, "interval", hours=1, id="task_existing")
        settings = cleaning.DeliverySettings(mode="scheduled", schedule=cleaning.Schedule(kind="weekly", times=["09:00", "18:00"], weekdays=[0, 2]),
            feishu=cleaning.FeishuSettings(enabled=True, app_id="app", app_secret="secret", receive_id="chat"))
        reports.save_delivery("local_admin", settings)
        await schedule.reload_jobs(scheduler)
        assert len(scheduler.get_jobs()) == 3
        await schedule.reload_jobs(scheduler)
        assert len(scheduler.get_jobs()) == 3
        jobs = [job for job in scheduler.get_jobs() if job.id.startswith(schedule.PREFIX)]
        assert all(job.misfire_grace_time == 1 for job in jobs)
        settings.mode = "off"
        reports.save_delivery("local_admin", settings)
        await schedule.reload_jobs(scheduler)
        assert [job.id for job in scheduler.get_jobs()] == ["task_existing"]
        storage = local[0]
        settings.mode = "scheduled"
        settings.schedule = cleaning.Schedule(kind="once", once_at=datetime.now(cleaning.BEIJING) - timedelta(hours=1))
        storage.mutate_result_cleaning_state("local_admin", lambda state: state.update(delivery=settings.model_dump(mode="json")))
        await schedule.reload_jobs(scheduler)
        assert len(scheduler.get_jobs()) == 1
    asyncio.run(scenario())


def test_delivery_both_channels_unknown_no_duplicate(local, monkeypatch):
    _, _, save = local
    save(product(profit=0))
    settings = cleaning.DeliverySettings(mode="manual", wecom=cleaning.WecomSettings(enabled=True, webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test-secret"),
        feishu=cleaning.FeishuSettings(enabled=True, app_id="app", app_secret="test-secret", receive_id="chat"))
    reports.save_delivery("local_admin", settings)
    calls = []
    original_client = httpx.AsyncClient

    def handle(request):
        calls.append(request)
        path = request.url.path
        if "upload_media" in path:
            return httpx.Response(200, json={"errcode": 0, "media_id": "media"})
        if "/webhook/send" in path:
            raise httpx.ReadTimeout("unknown", request=request)
        if "tenant_access_token" in path:
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "token"})
        if path.endswith("/files"):
            return httpx.Response(200, json={"code": 0, "data": {"file_key": "file"}})
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "msg"}})
    monkeypatch.setattr(delivery.httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.MockTransport(handle), **kwargs))
    batch_id = str(uuid.uuid4())
    batch = asyncio.run(reports.run_batch("local_admin", batch_id, send=True))
    assert batch["status"] == "unknown"
    assert [row["status"] for row in batch["channels"]["wecom"].values()] == ["unknown", "unknown"]
    assert [row["status"] for row in batch["channels"]["feishu"].values()] == ["success", "success"]
    total = len(calls)
    assert asyncio.run(reports.run_batch("local_admin", batch_id, send=True))["status"] == "unknown"
    assert len(calls) == total
    assert sum('/webhook/send' in request.url.path for request in calls) == 2
    assert len({json.loads(request.content)["uuid"] for request in calls if request.url.path.endswith("/messages")}) == 2


def test_platform_limit_and_explicit_retry(local, monkeypatch):
    _, _, save = local
    save(product())
    batch = asyncio.run(reports.run_batch("local_admin", str(uuid.uuid4())))
    descriptor = batch["files"][0]
    path, _ = reports.download_path("local_admin", batch["id"], "approved")
    with path.open("ab") as stream:
        stream.truncate(20 * 1024 * 1024 + 1)
    settings = cleaning.DeliverySettings(wecom=cleaning.WecomSettings(enabled=True, webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test"))
    client = AsyncMock()
    with pytest.raises(delivery.DeliveryFailure, match="附件上限"):
        asyncio.run(delivery.send_file(client, "local_admin", batch["id"], descriptor, "wecom", settings))
    client.post.assert_not_called()
    attempts = []
    async def action():
        attempts.append(1)
        if len(attempts) < 3:
            raise delivery.DeliveryFailure("限流", retryable=True)
        return True
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())
    assert asyncio.run(delivery.retry(action)) is True
    assert len(attempts) == 3


def test_checkpoint_replacement_preserves_review(local):
    from src.utils import _replace_jsonl_record
    _, path, save = local
    row = product()
    row["商品信息"][cleaning.REVIEW_KEY] = {"status": "rejected", "reason": ""}
    save(row)
    _replace_jsonl_record(str(path), product(), "1")
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["商品信息"][cleaning.REVIEW_KEY] == {"status": "rejected", "reason": ""}


def test_cancel_waits_for_export_writer(local, monkeypatch):
    import threading
    _, _, save = local
    save(product())
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    generate = reports.generate

    def slow_generate(*args):
        started.set()
        release.wait(5)
        result = generate(*args)
        finished.set()
        return result

    monkeypatch.setattr(reports, "generate", slow_generate)
    batch_id = str(uuid.uuid4())

    async def scenario():
        task = asyncio.create_task(reports.run_batch("local_admin", batch_id))
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()
    try:
        asyncio.run(scenario())
    finally:
        release.set()
    assert reports.get_batch("local_admin", batch_id)["status"] == "unknown"


def test_stale_schedule_and_off_once_settings(local):
    reports.save_delivery("local_admin", cleaning.DeliverySettings(mode="off", schedule=cleaning.Schedule(kind="once")))
    assert reports.get_delivery("local_admin").mode == "off"
    with pytest.raises(ValidationError):
        cleaning.DeliverySettings(mode="scheduled", schedule=cleaning.Schedule(kind="once"))
    settings = cleaning.DeliverySettings(mode="scheduled", feishu=cleaning.FeishuSettings(enabled=True, app_id="app", app_secret="secret", receive_id="chat"))
    reports.save_delivery("local_admin", settings)
    with pytest.raises(ValueError, match="设置已变化"):
        asyncio.run(reports.run_batch("local_admin", str(uuid.uuid4()), send=True, scheduled=True, expected_delivery_revision=0))


def test_zero_threshold_task_scope_and_missing_profit(local):
    _, _, save = local
    zero = product("1", profit=0, sales=0)
    other = product("2")
    other["任务名称"] = "其他任务"
    missing = product("3")
    missing["商品信息"]["当前售价"] = "面议"
    save(zero, other, missing)
    report = cleaning.collect("local_admin", cleaning.CleaningRule(tasks=["测试任务"], min_profit="0", min_sales=0))
    assert report["counts"]["pending"] == 1 and report["counts"]["rejected"] == 1
    assert report["items"][0]["sales"] == 0
    assert "缺少有效利润" in report["items"][1]["reason"]


def test_report_schedule_reload_never_enqueues_legacy_monitor_tasks(local):
    storage, _, _ = local
    storage.save_task({"task_name": "旧定时监控", "keyword": "测试", "cron": "0 8 * * *"})
    source = Path(api.__file__).with_name("main.py")
    entry = next(node for node in ast.parse(source.read_text(encoding="utf-8")).body
                 if isinstance(node, ast.AsyncFunctionDef) and node.name == "_ensure_scheduler_started")

    async def scenario():
        scheduler = AsyncIOScheduler()
        scheduler.add_job(lambda: None, "interval", hours=1, id="unrelated_job")
        settings = cleaning.DeliverySettings(mode="scheduled", feishu=cleaning.FeishuSettings(enabled=True, app_id="app", app_secret="secret", receive_id="chat"))
        reports.save_delivery("local_admin", settings)
        namespace = {"PORTABLE_MODE": False, "scheduler": scheduler, "scheduler_start_lock": asyncio.Lock(),
                     "reload_result_cleaning_jobs": schedule.reload_jobs, "logger": Mock()}
        exec(compile(ast.Module(body=[entry], type_ignores=[]), str(source), "exec"), namespace)
        try:
            await namespace["_ensure_scheduler_started"]("test")
            ids = [job.id for job in scheduler.get_jobs()]
            assert "unrelated_job" in ids
            assert all(value == "unrelated_job" or value.startswith(schedule.PREFIX) for value in ids)
            assert any(value.startswith(schedule.PREFIX) for value in ids)
        finally:
            if scheduler.running:
                scheduler.shutdown()
    asyncio.run(scenario())
