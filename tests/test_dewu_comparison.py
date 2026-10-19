"""差价链路离线验收，不访问真实得物或业务数据库。"""

import asyncio
import copy
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import dewu_comparison as dc
from src import article_recognition as ar
from src.web import dewu_comparison as api
from src.web import result_manager
from src.web.models import ResultDeleteFilters
from src.web.mendao_query import MendaoQueryError


def record(item="1", *, price="¥200.00", size="42", sku="ABC-123"):
    return {"任务名称": "测试", "搜索关键字": "球鞋", "AI标准": "criteria/test.txt", "商品信息": {
        "商品ID": item, "商品标题": "测试球鞋", "当前售价": price, "商品鞋码": size,
        "商品链接": f"https://www.goofish.com/item?id={item}",
        ar.STATE_KEY: {"status": "found", "sku": sku, "shoe_size_checked": True},
    }}


@pytest.fixture
def local(tmp_path, monkeypatch):
    from src.web import auth
    monkeypatch.setattr(auth, "get_user_categories", lambda user: {"results", "tasks"} if user.get("role") == "operator" else {"results"} if user.get("role") == "viewer" else set())
    monkeypatch.chdir(tmp_path)
    (tmp_path / "jsonl").mkdir()
    monkeypatch.setattr(dc, "STORAGE_BACKEND", lambda: "jsonl")
    monkeypatch.setattr(api, "STORAGE_BACKEND", lambda: "jsonl")
    monkeypatch.setattr(ar, "STORAGE_BACKEND", lambda: "jsonl")
    monkeypatch.setattr(dc, "_cursor", None)
    monkeypatch.setattr(dc, "_blocked", "")
    monkeypatch.setattr(dc, "_paused", False)
    monkeypatch.setenv(dc.AUTO_CALCULATE_KEY, "true")
    path = tmp_path / "jsonl" / "测试_full_data.jsonl"

    def save(*rows):
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")

    return path, save


def report(*, variants=1, sales=None, errors=None):
    return {"queriedAt": "2026-10-17T10:00:00+00:00", "errors": errors or [], "variants": [
        {"skuId": 100 + index, "size": "42", "color": f"配色{index}",
         "prices": {"netPrice40": 281.63}, "sales": sales or {7: 0, 30: 1, 60: None}, "errors": errors or []}
        for index in range(variants)
    ]}


def successful(info, **extra):
    info[dc.STATE_KEY] = {"status": "complete", "result": {
        "article_no": "ABC-123", "size": "42", "sku_id": 100,
        "net_price_cents": 28163, "sales": {"7": 0, "30": 1, "60": None},
        "queried_at": "2026-10-17T10:00:00+00:00", **extra}}


def test_amounts_and_inclusive_threshold():
    assert dc.money_cents("￥1,281.63元") == 128163
    assert dc.money_cents(0) == 0
    for invalid in (None, True, "面议", "100-200", "100起", -1, "NaN", "1.234", "1e10"):
        assert dc.money_cents(invalid) is None
    item = record()
    successful(item["商品信息"])
    assert dc.comparison(item["商品信息"])["profit_cents"] == 8163
    assert dc.matches_profit(item, 8163)
    assert dc.matches_profit(item, 8162)
    assert not dc.matches_profit(item, 8164)
    assert dc.comparison(item["商品信息"])["sales"]["7"] == 0
    item["商品信息"]["当前售价"] = "201"
    assert dc.comparison(item["商品信息"])["profit_cents"] == 8063
    item["商品信息"][dc.STATE_KEY]["manual"] = {"article_no": "OTHER-99", "size": "42"}
    assert dc.comparison(item["商品信息"]) == {}


def test_explicit_sizes_no_conversion_or_range_guessing():
    assert dc.explicit_size({"商品标题": "鞋码42.5"}) == "42.5"
    assert dc.explicit_size({"商品标题": "42码"}) == "42"
    assert dc.explicit_size({"商品标题": "EU 43⅓"}) == "43⅓"
    assert dc.explicit_size({"商品标题": "EU 40-42"}) == ""
    assert dc.explicit_size({"商品标题": "42码 43码"}) == ""
    assert dc.explicit_size({"商品鞋码": "US 9.5"}) == ""
    assert dc.explicit_size({"商品标题": "2024 AJ 4"}) == ""
    item = record(size="US 9.5")["商品信息"]
    item[ar.STATE_KEY]["shoe_size"] = "43"
    assert dc.inputs(item)["size"] == ""


def test_local_claim_completion_keeps_concurrent_recognition(local):
    path, save = local
    save(record())
    ref = next(dc.iter_rows())
    job = dc.prepare(ref)
    assert job["values"]["size"] == "42"
    assert dc.prepare(next(dc.iter_rows())) is None
    dc.mutate(ref, lambda info: (info[ar.STATE_KEY].update(evidence="并发新增识别证据") or True))
    with patch.object(dc, "query_live", new=AsyncMock(return_value=report())) as query:
        outcome = asyncio.run(dc.run_query(job))
    assert dc.finish(job, outcome)
    query.assert_awaited_once_with("ABC-123", size="42", days=[7, 30, 60])
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["商品信息"][ar.STATE_KEY]["evidence"] == "并发新增识别证据"
    assert dc.comparison(stored["商品信息"])["profit_cents"] == 8163
    assert not dc.finish(job, {"status": "manual", "error": "过期任务"})


def test_manual_correction_invalidates_old_job(local):
    _, save = local
    save(record())
    ref = next(dc.iter_rows())
    old = dc.prepare(ref)
    assert dc.enqueue(ref, {"article_no": "NEW-123", "size": "43", "sku_id": None})
    assert not dc.finish(old, {"status": "complete", "result": {}})
    new = dc.prepare(next(dc.iter_rows()))
    assert new["values"]["article_no"] == "NEW-123"
    assert new["values"]["size"] == "43"


def test_lease_recovery_and_failed_refresh_keep_previous_result(local):
    _, save = local
    item = record()
    successful(item["商品信息"])
    save(item)
    ref = next(dc.iter_rows())
    assert dc.prepare(ref) is None
    dc.enqueue(ref)
    job = dc.prepare(next(dc.iter_rows()))
    dc.mutate(ref, lambda info: (info[dc.STATE_KEY].update(lease_until="2000-01-01") or True))
    replacement = dc.prepare(next(dc.iter_rows()))
    assert replacement["run_token"] != job["run_token"]
    assert not dc.finish(job, {"status": "manual"})
    assert dc.finish(replacement, {"status": "manual", "error": "网络失败"})
    info = next(dc.iter_rows())["record"]["商品信息"]
    assert dc.comparison(info)["profit_cents"] == 8163
    assert info[dc.STATE_KEY]["error"] == "网络失败"


def test_history_seeds_recognition_and_uncertain_size_enters_manual(local):
    _, save = local
    item = record(size="")
    item["商品信息"].pop(ar.STATE_KEY)
    save(item)
    assert dc.prepare(next(dc.iter_rows())) is None
    info = next(dc.iter_rows())["record"]["商品信息"]
    assert info[ar.STATE_KEY]["status"] == "queued"
    dc.mutate(next(dc.iter_rows()), lambda info: (info[ar.STATE_KEY].update(status="found", sku="ABC-123", shoe_size_checked=True) or True))
    assert dc.prepare(next(dc.iter_rows())) is None
    assert next(dc.iter_rows())["record"]["商品信息"][dc.STATE_KEY]["status"] == "manual"


def test_batch_scan_covers_unsorted_historical_item_ids(local):
    _, save = local
    save(*(record(str(index)) for index in range(239, -1, -1)))
    batches = [dc._scan_batch(), dc._scan_batch(), dc._scan_batch(), dc._scan_batch()]
    assert [len(batch) for batch in batches] == [100, 100, 40, 0]
    assert len({row["item_id"] for batch in batches for row in batch}) == 240


def test_ambiguity_requires_selection_and_selected_sku_is_revalidated():
    values = {"article_no": "ABC-123", "size": "42", "sku_id": None, "price_cents": 20000}
    with patch.object(dc, "query_live", new=AsyncMock(return_value=report(variants=2))):
        outcome = asyncio.run(dc.run_query({"values": values}))
        assert outcome["status"] == "manual"
        assert len(outcome["candidates"]) == 2
        outcome = asyncio.run(dc.run_query({"values": {**values, "sku_id": 101}}))
        assert outcome["status"] == "complete"
        assert outcome["result"]["sku_id"] == 101
        outcome = asyncio.run(dc.run_query({"values": {**values, "sku_id": 999}}))
        assert outcome["status"] == "manual"


def test_partial_sales_and_missing_prices():
    job = {"values": {"article_no": "ABC-123", "size": "42", "sku_id": None}}
    data = report(errors=[{"field": "sales60", "code": "NETWORK_ERROR", "message": "销量失败"}])
    with patch.object(dc, "query_live", new=AsyncMock(return_value=data)):
        outcome = asyncio.run(dc.run_query(job))
    assert outcome["status"] == "partial"
    assert outcome["result"]["net_price_cents"] == 28163
    data["variants"][0]["prices"]["netPrice40"] = None
    with patch.object(dc, "query_live", new=AsyncMock(return_value=data)):
        assert asyncio.run(dc.run_query(job))["status"] == "manual"
    data = report(variants=2, errors=[{"field": "prices", "code": "AUTH_EXPIRED", "message": "凭证过期"}])
    with patch.object(dc, "query_live", new=AsyncMock(return_value=data)):
        with pytest.raises(MendaoQueryError):
            asyncio.run(dc.run_query(job))


def test_worker_caps_network_retries_and_pauses_for_auth(local):
    _, save = local
    save(record())
    original_finish = dc.finish
    failures = []

    async def run(error):
        stop = asyncio.Event()

        def finish(job, outcome):
            failures.append(copy.deepcopy(outcome))
            if outcome["status"] == "queued":
                outcome["next_run_at"] = ""
            result = original_finish(job, outcome)
            if outcome["status"] == "manual" or error.code in dc.FATAL_CODES:
                stop.set()
            return result

        with patch.object(dc, "query_live", new=AsyncMock(side_effect=error)), patch.object(dc, "finish", side_effect=finish):
            await asyncio.wait_for(dc.worker(stop), timeout=40)

    asyncio.run(run(MendaoQueryError("NETWORK_ERROR", "测试网络失败")))
    assert [entry["status"] for entry in failures] == ["queued", "queued", "manual"]
    dc.enqueue(next(dc.iter_rows()))
    failures.clear()
    asyncio.run(run(MendaoQueryError("AUTH_EXPIRED", "测试凭证失效")))
    assert dc.runtime_status()["blocked_reason"] == "测试凭证失效"
    dc.resume()
    assert not dc.runtime_status()["blocked_reason"]


def client_for(user):
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[api.get_current_user_required] = lambda: user
    return TestClient(app)


def test_api_permissions_and_manual_workflow(local):
    _, save = local
    item = record()
    item["商品信息"][dc.STATE_KEY] = {"status": "manual", "error": "多规格"}
    save(item)
    with client_for({"role": "viewer", "id": "viewer"}) as client:
        assert client.get("/api/dewu-comparison").json()["total_items"] == 1
        assert client.post("/api/dewu-comparison/refresh-item", json={"source": "测试_full_data.jsonl", "item_id": "1"}).status_code == 403
    with client_for({"role": "operator", "id": "operator"}) as client:
        payload = {"source": "测试_full_data.jsonl", "item_id": "1", "article_no": "ABC-123", "size": "42", "sku_id": 100}
        assert client.post("/api/dewu-comparison/correct", json={**payload, "size": "US 9"}).status_code == 422
        assert client.post("/api/dewu-comparison/correct", json={**payload, "source": "../outside.jsonl"}).status_code == 404
        assert client.post("/api/dewu-comparison/correct", json=payload).json()["status"] == "queued"
        assert client.get("/api/dewu-comparison").json()["total_items"] == 0


def test_range_refresh_includes_more_than_current_page_and_respects_filters(local):
    _, save = local
    items = [record(str(index)) for index in range(125)]
    for item in items:
        successful(item["商品信息"])
    save(*items, record("999", price="300"))
    with patch.object(result_manager, "_build_feedback_status_map", return_value={}), client_for({"role": "operator", "id": "local_admin"}) as client:
        result = client.post("/api/dewu-comparison/refresh", json={"filename": "测试_full_data.jsonl", "keyword": "球鞋", "min_profit": "81.63"})
    assert result.status_code == 200, result.text
    assert result.json()["queued_count"] == 125
    assert next(row for row in dc.iter_rows() if row["item_id"] == "999")["record"]["商品信息"].get(dc.STATE_KEY) is None


def test_result_filter_is_applied_before_pagination(local):
    _, save = local
    items = [record(str(index), price=price) for index, price in enumerate(("100", "200", "250", "300"))]
    for item in items:
        successful(item["商品信息"])
    save(*items)
    with patch.object(result_manager, "_get_owner_id", return_value=None), patch.object(result_manager, "_build_feedback_status_map", return_value={}):
        response = asyncio.run(result_manager.get_result_file_content("测试_full_data.jsonl", Mock(), limit=1, min_profit="81.63"))
        assert response["total_items"] == 2
        assert len(response["items"]) == 1
        assert response["items"][0]["dewu_comparison"]["source"] == "测试_full_data.jsonl"
        for bad in ("", "-1", "NaN", "Infinity", "1.001"):
            with pytest.raises(Exception) as exc:
                asyncio.run(result_manager.get_result_file_content("测试_full_data.jsonl", Mock(), min_profit=bad))
            assert exc.value.status_code == 422


def test_delete_filters_include_profit_without_widening_scope():
    passing = record(price="200")
    failing = record(price="250")
    successful(passing["商品信息"])
    successful(failing["商品信息"])
    filters = ResultDeleteFilters(min_profit="81.63")
    assert result_manager._has_active_delete_filter(filters)
    assert result_manager._matches_filters(passing, filters)
    assert not result_manager._matches_filters(failing, filters)
    assert result_manager._has_active_delete_filter(ResultDeleteFilters(min_profit="0"))


def test_postgres_find_row_rejects_other_owner(monkeypatch):
    monkeypatch.setattr(dc, "STORAGE_BACKEND", lambda: "postgres")
    query = Mock()
    query.filter.return_value = query
    query.first.return_value = None
    session = Mock()
    session.query.return_value = query

    @contextmanager
    def get_session():
        yield session

    monkeypatch.setattr(dc, "get_storage", lambda: SimpleNamespace(get_session=get_session))
    assert dc.find_row("00000000-0000-0000-0000-000000000001", "1", "00000000-0000-0000-0000-000000000002") is None
    assert "owner_id" in str(query.filter.call_args.args[1])


def test_postgres_listing_uses_actual_task_model_and_filter_metadata(monkeypatch):
    import uuid
    from src.storage.models import MonitoringResult, Task
    monkeypatch.setattr(dc, "STORAGE_BACKEND", lambda: "postgres")
    owner = uuid.uuid4()
    task = Task(task_name="测试", keyword="球鞋", filters={"ai_prompt_criteria_file": "criteria/test.txt"})
    stored = MonitoringResult(id=uuid.uuid4(), owner_id=owner, item_id="1", product_info=record()["商品信息"], ai_analysis={"is_recommended": True})
    query = Mock()
    query.outerjoin.return_value = query
    query.filter.return_value = query
    query.order_by.return_value = query
    query.yield_per.return_value = [(stored, task)]
    session = Mock()
    session.query.return_value = query

    @contextmanager
    def get_session():
        yield session

    monkeypatch.setattr(dc, "get_storage", lambda: SimpleNamespace(get_session=get_session))
    rows = list(dc.iter_rows(str(owner)))
    assert rows[0]["record"]["AI标准"] == "criteria/test.txt"
    assert rows[0]["record"]["搜索关键字"] == "球鞋"
    assert rows[0]["owner_id"] == str(owner)


def test_admission_pause_and_shutdown_lifecycle(local):
    _, save = local
    save(record())

    async def run():
        dc.set_admission_paused(True)
        stop = asyncio.Event()
        task = asyncio.create_task(dc.worker(stop))
        await asyncio.sleep(0)
        assert not dc.call_active()
        stop.set()
        await task
        await dc.startup()
        assert dc._task is not None
        await dc.shutdown()
        assert dc._task is None
        assert dc.runtime_status()["paused"]
    with patch.object(dc, "query_live", new=AsyncMock(return_value=report())):
        asyncio.run(run())


def test_postgres_lock_merge_and_owner_filter(monkeypatch):
    monkeypatch.setattr(dc, "STORAGE_BACKEND", lambda: "postgres")
    data = record()["商品信息"]
    stored = SimpleNamespace(product_info=data, item_id="1")
    query = Mock()
    query.filter.return_value = query
    query.with_for_update.return_value = query
    query.first.return_value = stored
    session = Mock()
    session.query.return_value = query

    @contextmanager
    def get_session():
        yield session

    monkeypatch.setattr(dc, "get_storage", lambda: SimpleNamespace(get_session=get_session, get_default_api_config=lambda owner: {}))
    ref = dc._ref({"商品信息": copy.deepcopy(data)}, "00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002")
    job = dc.prepare(ref)
    stored.product_info[ar.STATE_KEY]["evidence"] = "并发识别证据"
    assert dc.finish(job, {"status": "complete", "result": {}})
    assert stored.product_info[ar.STATE_KEY]["evidence"] == "并发识别证据"
    filters = query.filter.call_args.args
    assert "owner_id" in str(filters[1])
    query.with_for_update.assert_called()


def test_auto_calculate_off_preserves_results_and_stops_history_recognition(local, monkeypatch):
    path, save = local
    existing = record("1")
    successful(existing["商品信息"])
    history = record("2", size="")
    history["商品信息"].pop(ar.STATE_KEY)
    save(existing, history, record("3"))
    previous = path.read_bytes()
    monkeypatch.setenv(dc.AUTO_CALCULATE_KEY, "false")
    for ref in dc.iter_rows():
        assert dc.prepare(ref) is None
    assert path.read_bytes() == previous
    assert dc.comparison(existing["商品信息"])["profit_cents"] == 8163
    monkeypatch.setenv(dc.AUTO_CALCULATE_KEY, "true")
    assert dc.prepare(next(row for row in dc.iter_rows() if row["item_id"] == "3")) is not None


def test_manual_updates_and_retries_still_run_when_automatic_is_off(local, monkeypatch):
    _, save = local
    save(record())
    monkeypatch.setenv(dc.AUTO_CALCULATE_KEY, "false")
    ref = next(dc.iter_rows())
    assert dc.enqueue(ref)
    job = dc.prepare(next(dc.iter_rows()))
    assert job is not None
    assert dc.finish(job, {"status": "queued", "error": "暂时失败", "next_run_at": ""})
    retry = dc.prepare(next(dc.iter_rows()))
    assert retry is not None
    with patch.object(dc, "query_live", new=AsyncMock(return_value=report())):
        result = asyncio.run(dc.run_query(retry))
    assert dc.finish(retry, result)
    info = next(dc.iter_rows())["record"]["商品信息"]
    assert info[dc.STATE_KEY]["status"] == "complete"
    assert "requested_manually" not in info[dc.STATE_KEY]


def test_disabling_after_claim_allows_inflight_result_but_stops_next_item(local, monkeypatch):
    _, save = local
    save(record("1"), record("2"))
    rows = list(dc.iter_rows())
    job = dc.prepare(rows[0])
    monkeypatch.setenv(dc.AUTO_CALCULATE_KEY, "false")
    with patch.object(dc, "query_live", new=AsyncMock(return_value=report())):
        outcome = asyncio.run(dc.run_query(job))
    assert dc.finish(job, outcome)
    assert dc.prepare(rows[1]) is None


def test_local_setting_is_saved_and_loaded_on_fresh_environment(local, monkeypatch):
    from src import config
    path, _ = local
    monkeypatch.setattr(config, "PORTABLE_MODE", False)
    assert dc.get_auto_calculate()
    dc.set_auto_calculate("local_admin", False)
    assert not dc.get_auto_calculate()
    env_text = (path.parent.parent / ".env").read_text(encoding="utf-8")
    assert f"{dc.AUTO_CALCULATE_KEY}=false" in env_text
    from dotenv import dotenv_values
    saved = dotenv_values(path.parent.parent / ".env")
    monkeypatch.setenv(dc.AUTO_CALCULATE_KEY, saved[dc.AUTO_CALCULATE_KEY])
    assert not dc.get_auto_calculate()
    dc.resume()
    assert not dc.get_auto_calculate()


def test_postgres_setting_is_owned_and_only_patches_its_config_field(monkeypatch):
    monkeypatch.setattr(dc, "STORAGE_BACKEND", lambda: "postgres")
    configs = {
        "owner-a": {"id": "config-a", "config_revision": 3, "extra_config": {"ARTICLE_RECOGNITION_CONFIG_ID": "vision-a"}},
        "owner-b": {"id": "config-b", "config_revision": 4, "extra_config": {}},
    }
    storage = Mock()
    storage.get_default_api_config.side_effect = lambda owner: copy.deepcopy(configs[owner])
    storage.get_default_api_config_with_revision.side_effect = lambda owner: copy.deepcopy(configs[owner])

    def update(owner, revision, config_id, patch):
        assert revision == configs[owner]["config_revision"]
        configs[owner]["extra_config"].update(patch["extra_config"])
    storage.update_default_api_config_fields.side_effect = update
    monkeypatch.setattr(dc, "get_storage", lambda: storage)
    assert dc.get_auto_calculate("owner-a")
    dc.set_auto_calculate("owner-a", False)
    assert not dc.get_auto_calculate("owner-a")
    assert dc.get_auto_calculate("owner-b")
    assert configs["owner-a"]["extra_config"]["ARTICLE_RECOGNITION_CONFIG_ID"] == "vision-a"
    storage.update_default_api_config_fields.assert_called_once_with(
        "owner-a", 3, "config-a", {"extra_config": {dc.AUTO_CALCULATE_KEY: False}})


def test_auto_calculate_api_permissions_and_validation(local, monkeypatch):
    from src import config
    monkeypatch.setattr(config, "PORTABLE_MODE", False)
    with client_for({"role": "viewer", "id": "viewer"}) as client:
        status = client.get("/api/dewu-comparison/status").json()
        assert status["auto_calculate"] is True
        assert status["can_manage"] is False
        assert client.post("/api/dewu-comparison/settings", json={"auto_calculate": False}).status_code == 403
    with client_for({"role": "operator", "id": "operator"}) as client:
        for invalid in ("false", 0, 1, None):
            assert client.post("/api/dewu-comparison/settings", json={"auto_calculate": invalid}).status_code == 422
        assert client.post("/api/dewu-comparison/settings", json={"auto_calculate": False}).json()["auto_calculate"] is False
        assert client.get("/api/dewu-comparison/status").json()["auto_calculate"] is False
        assert client.get("/api/dewu-comparison").json()["runtime"]["auto_calculate"] is False
        assert client.post("/api/dewu-comparison/settings", json={"auto_calculate": True}).json()["auto_calculate"] is True


def test_auto_calculate_api_handles_config_read_and_write_failures(local):
    with client_for({"role": "operator", "id": "operator"}) as client:
        with patch.object(dc, "get_auto_calculate", side_effect=OSError("offline read failure")):
            assert client.get("/api/dewu-comparison/status").status_code == 500
        with patch.object(dc, "set_auto_calculate", side_effect=OSError("offline write failure")):
            assert client.post("/api/dewu-comparison/settings", json={"auto_calculate": False}).status_code == 500


def test_auto_calculate_api_uses_authenticated_owner_and_reports_conflicts(local, monkeypatch):
    with client_for({"role": "operator", "id": "owner-a"}) as client:
        with patch.object(dc, "set_auto_calculate") as setter:
            assert client.post("/api/dewu-comparison/settings", json={"auto_calculate": False, "owner_id": "owner-b"}).status_code == 200
            setter.assert_called_once_with("owner-a", False)
        from src.storage.postgres_adapter import ApiConfigRevisionConflict
        monkeypatch.setattr(api, "STORAGE_BACKEND", lambda: "postgres")
        with patch.object(dc, "set_auto_calculate", side_effect=ApiConfigRevisionConflict(9)):
            assert client.post("/api/dewu-comparison/settings", json={"auto_calculate": False}).status_code == 409


def test_model_size_requires_visible_eu_evidence():
    payload = {"status": "found", "sku": "ABC-123", "sku_evidence": "ABC-123", "sku_evidence_type": "image_text",
               "shoe_size": "42.5", "shoe_size_evidence": "EUR 42.5", "shoe_size_image_index": 1}
    result = ar.parse_model_response(json.dumps(payload), 1)
    assert result["shoe_size"] == "42.5"
    for evidence, index in (("US 9", 1), ("EUR 42.5", 2), ("EUR 142.5", 1)):
        result = ar.parse_model_response(json.dumps({**payload, "shoe_size_evidence": evidence, "shoe_size_image_index": index}), 1)
        assert result["shoe_size"] == ""


@pytest.mark.parametrize("day", [7, 30, 60])
def test_sales_threshold_boundaries_and_blank_defaults(day):
    item = record()
    successful(item["商品信息"], sales={str(day): 10})
    assert dc.matches_comparison_filters(item, 8163, {day: None})
    assert dc.matches_comparison_filters(item, 8163, {day: 9})
    assert dc.matches_comparison_filters(item, 8163, {day: 10})
    assert not dc.matches_comparison_filters(item, 8163, {day: 11})
    assert not dc.matches_comparison_filters(item, 8164, {day: 10})
    item["商品信息"][dc.STATE_KEY]["result"]["sales"][str(day)] = None
    assert dc.matches_comparison_filters(item, 8163, {day: None})
    assert not dc.matches_comparison_filters(item, 8163, {day: 0})
    item["商品信息"][dc.STATE_KEY]["result"]["sales"][str(day)] = 0
    assert dc.matches_comparison_filters(item, 8163, {day: 0})
    assert not dc.matches_comparison_filters(item, 8163, {day: 1})


def test_all_selected_sales_thresholds_must_pass():
    item = record()
    successful(item["商品信息"], sales={"7": 10, "30": 49, "60": None})
    assert not dc.matches_comparison_filters(item, 8163, {7: 10, 30: 50, 60: None})
    item["商品信息"][dc.STATE_KEY]["result"]["sales"]["30"] = 50
    assert dc.matches_comparison_filters(item, 8163, {7: 10, 30: 50, 60: None})
    assert not dc.matches_comparison_filters(item, 8163, {7: 10, 30: 50, 60: 0})


@pytest.mark.parametrize("bad", [-1, 1.5, True, "10", "abc", "", {}, []])
def test_sales_body_validation_rejects_non_integer_values(bad):
    from pydantic import ValidationError
    for model in (api.RefreshInput, ResultDeleteFilters):
        with pytest.raises(ValidationError):
            model(min_sales_7=bad)
        assert model(min_sales_7=0).min_sales_7 == 0
        assert model().min_sales_7 is None


def test_sales_get_api_filters_before_pagination_and_validates(local):
    _, save = local
    items = [record(str(index)) for index in range(6)]
    for item, count in zip(items, (0, None, 10, 11, 9, 12)):
        successful(item["商品信息"], sales={"7": count, "30": 50, "60": None})
    save(*items)
    app = FastAPI()
    app.include_router(result_manager.router)
    with patch.object(result_manager, "_get_owner_id", return_value=None), patch.object(result_manager, "_build_feedback_status_map", return_value={}), TestClient(app) as client:
        url = "/api/results/测试_full_data.jsonl"
        first = client.get(url, params={"min_profit": "81.63", "min_sales_7": "10", "min_sales_30": "50", "page": 1, "limit": 1}).json()
        second = client.get(url, params={"min_profit": "81.63", "min_sales_7": "10", "min_sales_30": "50", "page": 2, "limit": 1}).json()
        assert first["total_items"] == second["total_items"] == 3
        assert first["items"][0]["商品信息"]["商品ID"] != second["items"][0]["商品信息"]["商品ID"]
        assert client.get(url, params={"min_profit": "81.63"}).json()["total_items"] == 6
        assert client.get(url, params={"min_sales_7": "0"}).json()["total_items"] == 5
        for day in (7, 30, 60):
            for invalid in ("-1", "1.2", "1.0", "NaN", "true", "", "1e2"):
                assert client.get(url, params={f"min_sales_{day}": invalid}).status_code == 422


def test_range_refresh_and_delete_use_same_sales_scope(local):
    path, save = local
    items = [record(str(index)) for index in range(126)]
    for item in items:
        successful(item["商品信息"], sales={"7": 10, "30": 50, "60": None})
    items[-1]["商品信息"][dc.STATE_KEY]["result"]["sales"]["30"] = 49
    save(*items)
    filters = {"min_profit": "81.63", "min_sales_7": 10, "min_sales_30": 50}
    with patch.object(result_manager, "_build_feedback_status_map", return_value={}), client_for({"role": "operator", "id": "local_admin"}) as client:
        response = client.post("/api/dewu-comparison/refresh", json={"filename": path.name, **filters})
    assert response.status_code == 200, response.text
    assert response.json()["queued_count"] == 125
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert records[-1]["商品信息"][dc.STATE_KEY]["status"] == "complete"
    delete_payload = result_manager.DeleteResultsBatchRequest(filename=path.name, filters=filters)
    with patch.object(result_manager, "_get_owner_id", return_value=None):
        deleted = asyncio.run(result_manager.delete_results_batch(delete_payload, Mock()))
    assert deleted["deleted_count"] == 125
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1
    assert result_manager._has_active_delete_filter(ResultDeleteFilters(min_sales_7=0))


def test_sales_scope_is_consistent_for_postgres_result_records(monkeypatch):
    items = [record("1"), record("2")]
    successful(items[0]["商品信息"], sales={"7": 10})
    successful(items[1]["商品信息"], sales={"7": 9})
    storage = Mock()
    storage.get_tasks.return_value = [{"task_name": "测试"}]
    storage.get_results.return_value = items
    storage.delete_results.return_value = 1
    monkeypatch.setattr(result_manager, "_get_owner_id", lambda request: "owner-a")
    monkeypatch.setattr(result_manager, "get_storage", lambda: storage)
    monkeypatch.setattr(result_manager, "_build_feedback_status_map", lambda **kwargs: {})
    result = asyncio.run(result_manager.get_result_file_content("all", Mock(), min_sales_7="10"))
    assert result["total_items"] == 1
    assert result["items"][0]["商品信息"]["商品ID"] == "1"
    payload = result_manager.DeleteResultsBatchRequest(filename="all", filters={"min_sales_7": 10})
    asyncio.run(result_manager.delete_results_batch(payload, Mock()))
    storage.delete_results.assert_called_once_with("测试", owner_id="owner-a", item_ids=["1"])


def test_history_size_supplement_preserves_confirmed_article(local):
    _, save = local
    item = record(size="")
    previous = {"status": "found", "sku": "ABC-123", "upc": "123456789012", "evidence": "历史货号证据"}
    item["商品信息"][ar.STATE_KEY] = previous
    save(item)
    dc.prepare(next(dc.iter_rows()))
    info = next(dc.iter_rows())["record"]["商品信息"]
    meta = info[ar.STATE_KEY]
    assert meta["_preserved_article"] == previous
    meta.update(status="running", run_token="token", attempts=3)
    outcome = ar.parse_model_response(json.dumps({"status": "not_found", "shoe_size": "42", "shoe_size_evidence": "EUR 42", "shoe_size_image_index": 1}), 1)
    updated = ar._apply_completion(meta, {"run_token": "token"}, outcome)
    assert updated["sku"] == "ABC-123"
    assert updated["upc"] == "123456789012"
    assert updated["evidence"] == "历史货号证据"
    assert updated["shoe_size"] == "42"
    assert updated["status"] == "found"


def test_recognize_keeps_size_when_model_cannot_repeat_article(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "resolve_model_config", lambda _: {"provider": "codex", "model": "offline-model"})
    resolver = SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(local_paths=[str(tmp_path / "image-1.jpg")], failed_count=0)))
    provider = SimpleNamespace(check_available=Mock(), analyze=AsyncMock(return_value=json.dumps({
        "status": "not_found", "shoe_size": "42", "shoe_size_evidence": "EUR 42", "shoe_size_image_index": 1})))
    monkeypatch.setattr(ar, "ImageResolver", lambda **kwargs: resolver)
    monkeypatch.setattr(ar, "CodexProvider", lambda **kwargs: provider)
    outcome = asyncio.run(ar.recognize({"owner_id": "offline", "item_id": "1", "title": "测试球鞋", "images": ["https://example.test/image.jpg"]}))
    assert outcome["shoe_size"] == "42"
    assert outcome["shoe_size_image_index"] == 1
