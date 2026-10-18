import asyncio
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import article_recognition as recognition
from src.web import article_recognition as recognition_api
from src.utils import save_to_jsonl


def _record(item_id, *, state=None):
    info = {
        "商品ID": item_id,
        "商品标题": "测试鞋款",
        "商品链接": f"https://www.goofish.com/item?id={item_id}",
        "商品图片列表": ["https://img.alicdn.com/test.jpg"],
    }
    if state is not None:
        info[recognition.STATE_KEY] = state
    return {"商品信息": info, "任务名称": "测试任务"}


def test_list_row_exposes_saved_shoe_size():
    record = _record("1001", state=recognition.new_recognition_state())
    record["商品信息"]["商品鞋码"] = "42.5"
    row = recognition_api._row_item(record, "source", "测试任务")
    assert row["shoe_size"] == "42.5"


@pytest.mark.parametrize("sku,upc,evidence", [
    ("AB-123", "", "标签 AB-123"),
    ("", "123456789012", "条码 123456789012"),
])
def test_requires_one_image_supported_number(sku, upc, evidence):
    raw = json.dumps({"status": "found", "sku": sku, "upc": upc,
                      "evidence_image_index": 1, "evidence": evidence})
    result = recognition.parse_model_response(raw, 1)
    assert result["status"] == "found"
    assert result["sku"] == sku
    assert result["upc"] == upc


def test_unsubstantiated_number_is_not_found():
    raw = json.dumps({"status": "found", "sku": "AB-123", "upc": "",
                      "evidence_image_index": 1, "evidence": "看不到标签"})
    assert recognition.parse_model_response(raw, 1)["status"] == "not_found"
    assert recognition.parse_model_response('{"status":"not_found","sku":"","upc":""}', 1)["status"] == "not_found"
    invalid_upc = json.dumps({"status": "found", "sku": "", "upc": "123456789013",
                              "evidence_image_index": 1, "evidence": "条码 123456789013"})
    assert recognition.parse_model_response(invalid_upc, 1)["status"] == "not_found"


def test_title_rule_and_visual_evidence_require_specific_support():
    assert recognition._title_sku("Mardi 卫衣 货号 SW-2048 全新") == "SW-2048"
    assert recognition._title_sku("货号:DF6888-013Size:36") == "DF6888-013"
    assert recognition._title_sku("Mardi 卫衣 2024 全新") == ""
    title = json.dumps({"status": "found", "sku": "SW-2048", "evidence_type": "title_text",
                        "evidence": "标题货号 SW-2048"})
    assert recognition.parse_model_response(title, 1, title_sku="SW-2048")["status"] == "found"
    assert recognition.parse_model_response(title, 1, title_sku="OTHER-123")["status"] == "not_found"
    visual = {"status": "found", "sku": "SW-2048", "evidence_type": "visual_match",
              "evidence_image_index": 1, "evidence": "主图可见胸前绿色花朵图案与袖口白色刺绣",
              "visual_features": ["绿色花朵图案", "袖口白色刺绣"], "confidence": 0.94}
    assert recognition.parse_model_response(json.dumps(visual), 1)["status"] == "found"
    visual["confidence"] = 0.6
    assert recognition.parse_model_response(json.dumps(visual), 1)["status"] == "found"


def test_all_listing_images_keep_main_first_and_deduplicate():
    urls = [f"https://img.alicdn.com/{index}.jpg" for index in range(11)]
    ordered = recognition._image_urls({"main_image": urls[4], "images": urls + [urls[4]]})
    assert ordered[0] == urls[4]
    assert len(ordered) == 11
    assert set(ordered) == set(urls)


def test_missing_images_can_be_recovered_from_same_listing_only(monkeypatch):
    calls = []

    class FakeResponse:
        status_code = 200
        headers = {"Content-Type": "text/html; charset=utf-8"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_content(self, **kwargs):
            yield b'<script>{"imageInfos":[{"url":"https://img.alicdn.com/main.jpg"},'
            yield b'{"url":"https://untrusted.example/other.jpg"}]}</script>'

    def fake_get(url, **kwargs):
        calls.append(url)
        assert kwargs["allow_redirects"] is False
        return FakeResponse()

    monkeypatch.setattr(recognition.requests, "get", fake_get)
    link = "https://www.goofish.com/item?id=123456"
    assert recognition._refresh_listing_images(link) == ["https://img.alicdn.com/main.jpg"]
    assert recognition._refresh_listing_images("https://untrusted.example/item?id=123456") == []
    assert calls == [link]


def test_sku_and_upc_can_use_different_images():
    response = {
        "status": "found", "sku": "SW-2048", "upc": "123456789012",
        "sku_evidence_type": "image_text", "sku_image_index": 1,
        "sku_evidence": "领标 SW-2048", "upc_image_index": 2,
        "upc_evidence": "条码 123456789012",
    }
    result = recognition.parse_model_response(json.dumps(response), 2)
    assert result["sku"] == "SW-2048"
    assert result["upc"] == "123456789012"
    assert result["sku_image_index"] == 1
    assert result["upc_image_index"] == 2


def test_upc_only_succeeds_with_unknown_sku_variant():
    raw = json.dumps({"status": "found", "sku": "", "sku_variant": "unknown",
                      "upc": "123456789012", "upc_image_index": 1,
                      "upc_evidence": "条码 123456789012"})
    result = recognition.parse_model_response(raw, 1)
    assert result["status"] == "found"
    assert result["upc"] == "123456789012"


def test_web_match_returns_adult_number_without_seller_variant_proof():
    response = {
        "status": "found", "sku": "FV6070-002", "upc": "",
        "sku_variant": "adult_standard",
        "sku_evidence_type": "web_match", "sku_image_index": 1,
        "sku_evidence": "银灰鞋面与金色标志匹配官方 Tree Top，货号 FV6070-002",
        "sku_source_url": "https://www.nike.sa/en/ja-2-basketball-shoes/NKFV6070-002.html",
        "sku_source_title": "Nike Ja 2 Tree Top",
    }
    found = recognition.parse_model_response(json.dumps(response), 1)
    assert found["status"] == "found"
    assert found["sku"] == "FV6070-002"
    assert found["source_url"].startswith("https://www.nike.sa/")
    response["sku_source_url"] = "https://127.0.0.1/private"
    assert recognition.parse_model_response(json.dumps(response), 1)["status"] == "not_found"
    response["sku_source_url"] = "https://www.youtube.com/watch?v=example"
    assert recognition.parse_model_response(json.dumps(response), 1)["status"] == "found"
    response["sku_source_url"] = ""
    assert recognition.parse_model_response(json.dumps(response), 1)["status"] == "not_found"


def test_web_match_handles_multiple_variant_codes_in_model_answer():
    response = {
        "status": "candidate", "sku": "FV6070-002（成人版候选）/ FZ1516-001（EP版候选）", "upc": "",
        "sku_variant": "adult_standard",
        "sku_evidence_type": "web_match", "sku_image_index": None,
        "sku_evidence": "银灰鞋面和金色标志匹配 Tree Top；官方列出 FV6070-002，EP 版是 FZ1516-001",
        "sku_source_url": "https://www.nike.com.br/ja-2-tree-top-081413.html",
        "sku_source_title": "Nike Ja 2 Tree Top",
        "search_note": "缺少鞋盒标签，成人版与 EP 版待核对",
    }
    result = recognition.parse_model_response(json.dumps(response), 6)
    assert result["status"] == "found"
    assert result["sku"] == "FV6070-002"


def test_adult_ep_is_accepted_but_kids_number_is_not():
    response = {"status": "found", "sku": "FZ1516-001", "upc": "",
                "sku_variant": "adult_ep", "sku_evidence_type": "web_match",
                "sku_evidence": "Ja 2 Tree Top 成人 EP 版货号 FZ1516-001",
                "sku_source_url": "https://www.nike.com/in/t/ja-2-tree-top-ep-basketball-shoes-rqW10b"}
    assert recognition.parse_model_response(json.dumps(response), 1)["sku"] == "FZ1516-001"
    response.update(sku="IB7251-002", sku_variant="kids",
                    sku_evidence="Ja 2 Tree Top 大童货号 IB7251-002")
    assert recognition.parse_model_response(json.dumps(response), 1)["status"] == "not_found"


def test_first_adult_standard_code_skips_kids_and_ep_in_model_text():
    assert recognition._first_sku("IB7251-002（大童）/ FZ1516-001（成人 EP）/ FV6070-002（普通成人版）") == "FV6070-002"
    assert recognition._first_sku("IB7251-002（大童）/ FZ1516-001（成人 EP）") == "FZ1516-001"
    assert recognition._first_sku("IB7251-002（大童）") == ""
    raw = json.dumps({
        "status": "found", "sku": "IB7251-002（大童）/ FZ1516-001（成人 EP）/ FV6070-002（普通成人版）",
        "sku_variant": "adult_ep", "sku_evidence_type": "web_match",
        "sku_evidence": "同款配色，成人普通版货号 FV6070-002",
        "sku_source_url": "https://www.nike.ae/en/ja-2-basketball-shoes/NKFV6070-002.html",
    })
    result = recognition.parse_model_response(raw, 1)
    assert result["status"] == "found"
    assert result["sku"] == "FV6070-002"
    assert result["sku_variant"] == "adult_standard"


@pytest.mark.parametrize("title,rule", [
    ("Ja 2 圣诞配色 39码", "kids"),
    ("Ja 2 圣诞配色 39.5码", "kids"),
    ("Ja 2 圣诞配色 40码", "adult_with_kids_candidate"),
    ("Ja 2 圣诞配色 EU 40.5", "adult"),
    ("Ja 2 圣诞配色 EUR39", "kids"),
    ("Ja 2 圣诞配色 尺码36-42", "adult_with_kids_candidate"),
    ("Ja 2 圣诞配色 货号 FV6070-002 价格40元", "unspecified"),
])
def test_title_size_rule_uses_explicit_shoe_size_only(title, rule):
    assert recognition._title_size_rule(title) == rule


@pytest.mark.parametrize("sku,variant,label", [
    ("IB7251-002", "kids", "大童"),
    ("FV6070-002", "adult_standard", "成人"),
    ("FZ1516-001", "adult_ep", "成人 EP"),
])
def test_under_40_accepts_kids_and_adult_fallback(sku, variant, label):
    response = {"status": "found", "sku": sku, "sku_variant": variant,
                "sku_evidence_type": "web_match", "sku_evidence": f"Ja 2 Tree Top {label}货号 {sku}",
                "sku_source_url": "https://www.nike.com/ja-2-gs"}
    result = recognition.parse_model_response(json.dumps(response), 1, size_rule="kids")
    assert result["status"] == "found"
    assert result["sku"] == sku
    assert result["sku_variant"] == variant
    response.update(sku_evidence="没有可核对的编号")
    assert recognition.parse_model_response(json.dumps(response), 1, size_rule="kids")["status"] == "not_found"


@pytest.mark.parametrize("codes,expected,variant", [
    ("FV6070-002（成人版）/ IB7251-002（大童版）", "IB7251-002", "kids"),
    ("FZ1516-001（EP版）/ FV6070-002（成人版）", "FV6070-002", "adult_standard"),
    ("FZ1516-001（EP版）", "FZ1516-001", "adult_ep"),
])
def test_under_40_selects_kids_before_adult_fallback(codes, expected, variant):
    response = {"status": "found", "sku": codes, "sku_evidence_type": "web_match",
                "sku_evidence": f"Ja 2 Tree Top 同款同配色货号：{codes}",
                "sku_source_url": "https://www.nike.com/ja-2"}
    result = recognition.parse_model_response(json.dumps(response), 1, size_rule="kids")
    assert result["sku"] == expected
    assert result["sku_variant"] == variant


def test_40_prefers_adult_and_retains_supported_kids_candidate():
    response = {"status": "found", "sku": "FV6070-002", "sku_variant": "adult_standard",
                "sku_evidence_type": "web_match", "sku_evidence": "Ja 2 Tree Top 成人货号 FV6070-002",
                "sku_source_url": "https://www.nike.com/ja-2-adult",
                "candidate_sku": "IB7251-002", "candidate_variant": "kids",
                "candidate_evidence": "Ja 2 Tree Top 大童货号 IB7251-002",
                "candidate_source_url": "https://www.nike.com/ja-2-gs"}
    result = recognition.parse_model_response(json.dumps(response), 1,
                                              size_rule="adult_with_kids_candidate")
    assert result["status"] == "found"
    assert result["sku"] == "FV6070-002"
    assert result["candidate_sku"] == "IB7251-002"
    response.update(sku="IB7251-002", sku_variant="kids",
                    sku_evidence="Ja 2 Tree Top 大童货号 IB7251-002",
                    sku_source_url="https://www.nike.com/ja-2-gs",
                    candidate_sku="", candidate_evidence="", candidate_source_url="")
    only_kids = recognition.parse_model_response(json.dumps(response), 1,
                                                  size_rule="adult_with_kids_candidate")
    assert only_kids["status"] == "candidate"
    assert only_kids["candidate_sku"] == "IB7251-002"


def test_40_candidate_needs_verifiable_evidence():
    raw = json.dumps({"status": "candidate", "sku": "", "candidate_sku": "IB7251-002",
                      "candidate_variant": "kids", "candidate_evidence": "可能是 Ja 2",
                      "candidate_source_url": "https://www.nike.com/ja-2-gs"})
    assert recognition.parse_model_response(raw, 1, size_rule="adult_with_kids_candidate")["status"] == "not_found"


def test_40_kids_candidate_survives_storage_and_list_response():
    claimed = recognition._claim_state(recognition.new_recognition_state(), recognition._now())
    completed = recognition._apply_completion(claimed, {"run_token": claimed["run_token"]}, {
        "status": "candidate", "sku": "", "upc": "", "candidate_sku": "IB7251-002",
        "candidate_evidence": "童版货号 IB7251-002", "candidate_source_url": "https://www.nike.com/ja-2-gs",
    })
    item = recognition_api._row_item(_record("123456", state=completed), "source", "测试任务")
    assert item["status"] == "candidate"
    assert item["candidate_sku"] == "IB7251-002"
    assert item["candidate_source_url"] == "https://www.nike.com/ja-2-gs"


def test_claim_expires_after_three_attempts():
    state = recognition.new_recognition_state()
    now = recognition._now()
    for attempt in range(1, 4):
        claimed = recognition._claim_state(state, now)
        assert claimed["status"] == "running"
        assert claimed["attempts"] == attempt
        state = recognition._apply_completion(claimed, {"run_token": claimed["run_token"]},
                                              {"status": "timeout", "error_code": "timeout"})
        assert state["status"] == ("queued" if attempt < 3 else "timeout")
        state["next_run_at"] = recognition._iso(now - timedelta(seconds=1))
    assert recognition._claim_state(state, now) is None


def test_running_lease_recovers_after_restart():
    state = recognition.new_recognition_state()
    now = recognition._now()
    first = recognition._claim_state(state, now)
    assert recognition._claim_state(first, now) is None
    first["lease_until"] = recognition._iso(now - timedelta(seconds=1))
    recovered = recognition._claim_state(first, now)
    assert recovered["status"] == "running"
    assert recovered["attempts"] == 2
    assert recovered["run_token"] != first["run_token"]


def test_local_queue_skips_history_and_does_not_restore_deleted_item(tmp_path, monkeypatch):
    path = tmp_path / "task_full_data.jsonl"
    path.write_text(
        json.dumps(_record("1"), ensure_ascii=False) + "\n"
        + json.dumps(_record("2", state=recognition.new_recognition_state()), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(recognition, "_local_files", lambda: [path])
    job = recognition._claim_local()
    assert job["item_id"] == "2"
    assert recognition._claim_local() is None
    recognition._complete_local(job, {"status": "found", "sku": "AB-123", "upc": "",
                                      "sku_variant": "adult_standard",
                                      "source_url": "https://shop.example.test/item/AB-123"})
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert recognition.STATE_KEY not in records[0]["商品信息"]
    assert records[1]["商品信息"][recognition.STATE_KEY]["sku"] == "AB-123"
    assert records[1]["商品信息"][recognition.STATE_KEY]["source_url"] == "https://shop.example.test/item/AB-123"
    path.write_text(json.dumps(records[0], ensure_ascii=False) + "\n", encoding="utf-8")
    recognition._complete_local(job, {"status": "found", "sku": "AB-123", "upc": ""})
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


def test_postgres_completion_uses_existing_jsonb_metadata(monkeypatch):
    import uuid

    owner_id = str(uuid.uuid4())
    result_id = uuid.uuid4()
    state = recognition._claim_state(recognition.new_recognition_state(), recognition._now())
    row = SimpleNamespace(owner_id=uuid.UUID(owner_id), product_info={recognition.STATE_KEY: state})

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def query(self, model):
            return self

        def filter(self, *args):
            return self

        def with_for_update(self):
            return self

        def first(self):
            return row

    monkeypatch.setattr(recognition, "get_storage", lambda: SimpleNamespace(get_session=FakeSession))
    job = {"source": str(result_id), "owner_id": owner_id, "run_token": state["run_token"]}
    recognition._complete_postgres(job, {"status": "found", "sku": "FV6070-002", "upc": "",
                                         "sku_variant": "adult_standard",
                                         "source_url": "https://www.nike.ae/en/ja-2-basketball-shoes/NKFV6070-002.html"})
    saved = row.product_info[recognition.STATE_KEY]
    assert saved["status"] == "found"
    assert saved["sku"] == "FV6070-002"
    assert saved["sku_variant"] == "adult_standard"
    assert saved["source_url"].startswith("https://www.nike.ae/")


def test_result_save_is_idempotent_and_final_update_keeps_queue(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GOOFISH_OWNER_ID", raising=False)
    first = _record("42")
    assert asyncio.run(save_to_jsonl(first, "shoes", return_meta=True))["created"] is True
    assert asyncio.run(save_to_jsonl(first, "shoes", return_meta=True))["duplicate"] is True
    completed = _record("42", state=recognition.new_recognition_state())
    updated = asyncio.run(save_to_jsonl(completed, "shoes", return_meta=True, update_existing=True))
    assert updated["updated"] is True
    saved = [json.loads(line) for line in (tmp_path / "jsonl" / "shoes_full_data.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(saved) == 1
    assert saved[0]["商品信息"][recognition.STATE_KEY]["status"] == "queued"


def test_model_config_list_and_create_never_return_key(monkeypatch):
    class FakeStorage:
        def get_default_api_config(self, owner_id):
            assert owner_id == "owner-1"
            return {"extra_config": {}}

        def get_user_api_configs(self, owner_id):
            assert owner_id == "owner-1"
            return [{"id": "chosen", "name": "备用模型", "provider": "openai_compatible",
                     "model": "vision-model", "api_base_url": "https://api.example.test/v1", "api_key": "secret-value"}]

        def save_user_api_config(self, owner_id, config):
            assert owner_id == "owner-1"
            assert config["api_key"] == "new-secret"
            return {"id": "new", **config}

    monkeypatch.setattr(recognition_api, "STORAGE_BACKEND", lambda: "postgres")
    monkeypatch.setattr(recognition_api, "_user", lambda user: "owner-1")
    monkeypatch.setattr(recognition_api, "_writer", lambda user: "owner-1")
    monkeypatch.setattr(recognition_api, "get_storage", lambda: FakeStorage())
    listed = recognition_api.get_settings(user={})
    assert listed["configs"][0]["available"] is True
    assert "secret-value" not in json.dumps(listed)
    created = recognition_api.create_model_config(
        recognition_api.ModelConfigInput(name="新模型", provider="openai_compatible", model="vision-model",
                                         api_base_url="https://api.example.test/v1", api_key="new-secret"),
        user={},
    )
    assert "new-secret" not in json.dumps(created)


def test_no_image_returns_distinct_error_without_model_call(monkeypatch):
    monkeypatch.setattr(recognition, "resolve_model_config", lambda owner_id: {
        "provider": "openai_compatible", "model": "vision-model",
        "base_url": "https://api.example.test/v1", "api_key": "test-key",
    })
    result = asyncio.run(recognition.recognize({
        "owner_id": "owner-1", "item_id": "42", "images": [],
        "title": "测试鞋", "description": "", "link": "",
    }))
    assert result == {"status": "image_error", "error_code": "no_images"}


def test_local_list_and_retry_api(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result_dir = tmp_path / "jsonl"
    result_dir.mkdir()
    state = recognition.new_recognition_state()
    state["status"] = "not_found"
    path = result_dir / "task_full_data.jsonl"
    path.write_text(json.dumps(_record("77", state=state), ensure_ascii=False) + "\n", encoding="utf-8")
    monkeypatch.setattr(recognition_api, "STORAGE_BACKEND", lambda: "local")
    monkeypatch.setattr(recognition_api, "_user", lambda user: "local_admin")
    monkeypatch.setattr(recognition_api, "_writer", lambda user: "local_admin")
    app = FastAPI()
    app.include_router(recognition_api.router)
    app.dependency_overrides[recognition_api.get_current_user_required] = lambda: {"role": "super_admin"}
    with TestClient(app) as client:
        listed = client.get("/api/article-recognition").json()
        assert listed["total_items"] == 1
        assert listed["items"][0]["status"] == "not_found"
        response = client.post("/api/article-recognition/retry", json={"source": path.name, "item_id": "77"})
        assert response.status_code == 200
        assert response.json()["status"] == "queued"
        assert client.post("/api/article-recognition/retry", json={"source": path.name, "item_id": "77"}).status_code == 409


def test_candidate_result_is_visible_and_can_be_retried(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result_dir = tmp_path / "jsonl"
    result_dir.mkdir()
    state = recognition.new_recognition_state()
    state.update(status="candidate", candidate_sku="FV6070-002",
                 source_url="https://www.nike.sa/en/ja-2-basketball-shoes/NKFV6070-002.html",
                 source_title="Nike Ja 2 Tree Top", search_note="成人版与 EP 版待核对")
    path = result_dir / "task_full_data.jsonl"
    path.write_text(json.dumps(_record("78", state=state), ensure_ascii=False) + "\n", encoding="utf-8")
    monkeypatch.setattr(recognition_api, "STORAGE_BACKEND", lambda: "local")
    monkeypatch.setattr(recognition_api, "_user", lambda user: "local_admin")
    monkeypatch.setattr(recognition_api, "_writer", lambda user: "local_admin")
    app = FastAPI()
    app.include_router(recognition_api.router)
    app.dependency_overrides[recognition_api.get_current_user_required] = lambda: {"role": "super_admin"}
    with TestClient(app) as client:
        item = client.get("/api/article-recognition?status=candidate").json()["items"][0]
        assert item["candidate_sku"] == "FV6070-002"
        assert item["source_url"].startswith("https://www.nike.sa/")
        assert client.post("/api/article-recognition/retry", json={"source": path.name, "item_id": "78"}).status_code == 200


@pytest.mark.parametrize("title", ["测试鞋", "测试鞋 39码"])
def test_agent_sends_real_image_input_to_selected_model(tmp_path, monkeypatch, title):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(recognition, "resolve_model_config", lambda owner_id: {
        "provider": "openai_compatible", "model": "vision-model",
        "base_url": "https://api.example.test/v1", "api_key": "test-key",
        "proxy_enabled": False,
    })
    monkeypatch.setattr(recognition, "create_sdk_http_client", lambda **kwargs: object())

    class FakeResolver:
        def __init__(self, **kwargs):
            pass

        async def resolve(self, urls, directory):
            assert urls == ["https://img.alicdn.com/example.jpg"]
            image = Path(directory) / "image.jpg"
            image.write_bytes(b"\xff\xd8\xffimage-data")
            return SimpleNamespace(local_paths=[str(image)], failed_count=0)

    class FakeOpenAI:
        def __init__(self, **kwargs):
            assert kwargs["base_url"] == "https://api.example.test/v1"
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs):
            assert kwargs["model"] == "vision-model"
            content = kwargs["messages"][0]["content"]
            prompt = content[0]["text"]
            assert "识别货号优先结合标题里的商品信息" in prompt
            assert "优先参考闲鱼商品主图识别货号" in prompt
            assert "若主图无法确定货号，必须继续按顺序参考其余商品图片" in prompt
            assert f"商品标题：{title}" in prompt
            if "39码" in title:
                assert "优先寻找对应童版或大童版货号" in prompt
                assert "找不到可核对的童版货号时，再返回同款同配色的成人版货号" in prompt
            else:
                assert "标题没有可靠的欧码" in prompt
            assert "当前模型接口没有搜索工具" in content[0]["text"]
            assert content[1]["type"] == "image_url"
            assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
            raw = json.dumps({"status": "found", "sku": "AB-123", "upc": "",
                              "evidence_image_index": 1, "evidence": "标签 AB-123"})
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=raw))])

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(recognition, "ImageResolver", FakeResolver)
    monkeypatch.setattr(recognition, "AsyncOpenAI", FakeOpenAI)
    monkeypatch.setattr("src.portable.app_paths.get_portable_runtime_paths", lambda: None)
    result = asyncio.run(recognition.recognize({
        "owner_id": "owner-1", "item_id": "42", "images": ["https://img.alicdn.com/example.jpg"],
        "title": title, "description": "", "link": "",
    }))
    assert result["status"] == "found"
    assert result["sku"] == "AB-123"


@pytest.mark.parametrize("title,variants,expected_sku,expected_index", [
    ("测试鞋", ("adult_ep", "adult_standard"), "CD-456", 10),
    ("测试鞋 39码", ("adult_standard", "kids"), "CD-456", 10),
    ("测试鞋 39码", ("kids", "adult_standard"), "AB-123", 1),
    ("测试鞋 39码", ("adult_ep", "adult_standard"), "CD-456", 10),
    ("测试鞋 39码", ("adult_standard", "adult_ep"), "AB-123", 1),
    ("测试鞋", (None, "adult_standard"), "CD-456", 10),
    ("测试鞋", (None, None), "", None),
])
def test_agent_checks_images_beyond_first_nine(tmp_path, monkeypatch, title, variants, expected_sku, expected_index):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(recognition, "resolve_model_config", lambda owner_id: {
        "provider": "openai_compatible", "model": "vision-model",
        "base_url": "https://api.example.test/v1", "api_key": "test-key",
    })
    monkeypatch.setattr(recognition, "create_sdk_http_client", lambda **kwargs: object())
    batches = []

    class FakeResolver:
        def __init__(self, **kwargs):
            assert kwargs["max_images"] == 9

        async def resolve(self, urls, directory):
            batches.append(list(urls))
            paths = []
            for index, _ in enumerate(urls, 1):
                path = Path(directory) / f"image-{index}.jpg"
                path.write_bytes(b"\xff\xd8\xffimage-data")
                paths.append(str(path))
            return SimpleNamespace(local_paths=paths, failed_count=0)

    class FakeOpenAI:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs):
            prompt = kwargs["messages"][0]["content"][0]["text"]
            assert "即使已经找到货号或鞋码，也必须扫描完本批所有图片" in prompt
            assert "EUR 42.5、eur 39、EU 40" in prompt
            assert f"本批为第{len(batches)}批，共2批" in prompt
            if len(batches) == 1:
                assert "本批第1张是商品主图" in prompt
                assert "主图无法确定货号时，必须继续逐张参考本批其余图片" in prompt
                raw = json.dumps({"status": "found", "sku": "AB-123", "upc": "",
                                  "sku_variant": variants[0], "evidence_type": "image_text",
                                  "evidence_image_index": 1, "evidence": "吊牌 AB-123"})
            else:
                assert "本批只有商品详情补充图片，不含主图" in prompt
                assert "不能因本批没有主图就返回无结果" in prompt
                raw = json.dumps({"status": "found", "sku": "CD-456", "upc": "",
                                  "sku_variant": variants[1],
                                  "evidence_type": "image_text", "evidence_image_index": 1,
                                  "evidence": "吊牌 CD-456"})
            if variants[len(batches) - 1] is None:
                raw = json.dumps({"status": "not_found", "sku": "", "upc": ""})
            if len(batches) == 2:
                payload = json.loads(raw)
                payload.update(shoe_size="39", shoe_size_evidence="eur 39", shoe_size_image_index=2)
                raw = json.dumps(payload)
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=raw))])

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(recognition, "ImageResolver", FakeResolver)
    monkeypatch.setattr(recognition, "AsyncOpenAI", FakeOpenAI)
    monkeypatch.setattr("src.portable.app_paths.get_portable_runtime_paths", lambda: None)
    urls = [f"https://img.alicdn.com/{index}.jpg" for index in range(11)]
    result = asyncio.run(recognition.recognize({
        "owner_id": "owner-1", "item_id": "42", "images": urls,
        "title": title, "description": "", "link": "",
    }))
    assert [len(batch) for batch in batches] == [9, 2]
    assert result["status"] == ("found" if expected_sku else "not_found")
    assert result["sku"] == expected_sku
    assert result.get("evidence_image_index") == expected_index
    assert result["shoe_size"] == "39"
    assert result["shoe_size_evidence"] == "eur 39"
    assert result["shoe_size_image_index"] == 11


@pytest.mark.parametrize("evidence_index,main_available", [(1, True), (2, True), (2, False)])
def test_default_codex_model_receives_main_image_and_visual_question(tmp_path, monkeypatch, evidence_index, main_available):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(recognition, "resolve_model_config", lambda owner_id: {
        "provider": "codex", "model": "gpt-6-luna", "base_url": "", "api_key": "",
    })

    class FakeResolver:
        def __init__(self, **kwargs):
            pass

        async def resolve(self, urls, directory):
            assert urls == ["https://img.alicdn.com/main.jpg", "https://img.alicdn.com/detail.jpg"]
            paths = []
            for index in (1, 2):
                if index == 1 and not main_available:
                    continue
                path = Path(directory) / f"image-{index}.jpg"
                path.write_bytes(b"\xff\xd8\xffimage-data")
                paths.append(str(path))
            return SimpleNamespace(local_paths=paths, failed_count=0 if main_available else 1)

    class FakeCodex:
        def __init__(self, model_name):
            assert model_name == "gpt-6-luna"

        def check_available(self):
            pass

        async def analyze(self, prompt, prepared, **kwargs):
            if main_available:
                assert "本批第1张是商品主图" in prompt
                assert "主图无法确定货号时，必须继续逐张参考本批其余图片" in prompt
            else:
                assert "本批只有商品详情补充图片，不含主图" in prompt
                assert "不要把第1张当作主图" in prompt
                assert "不能因本批没有主图就返回无结果" in prompt
            assert "识别货号优先结合标题里的商品信息" in prompt
            assert "先结合标题商品信息做最有区分度的检索" in prompt
            assert "主图" in prompt and "UPC" in prompt
            assert "网页搜索" in prompt
            assert "标题没有可靠的欧码" in prompt and "不强制按成人版" in prompt
            assert "其他相关网页" in prompt
            assert "完成本批所有图片的鞋码检查后再输出" in prompt
            assert "即使已经找到货号或鞋码，也必须扫描完本批所有图片" in prompt
            assert kwargs["allow_web_search"] is True
            assert kwargs["timeout_seconds"] == recognition.WEB_SEARCH_TIMEOUT
            assert len(prepared.local_paths) == (2 if main_available else 1)
            return json.dumps({
                "status": "found", "sku": "SW-2048", "upc": "",
                "sku_evidence_type": "visual_match", "sku_image_index": evidence_index if main_available else 1,
                "sku_evidence": "参考图片可见胸前绿色花朵图案和袖口白色刺绣，与标题商品信息一致",
                "visual_features": ["绿色花朵", "白色刺绣"], "confidence": 0.94,
            })

    monkeypatch.setattr(recognition, "ImageResolver", FakeResolver)
    monkeypatch.setattr(recognition, "CodexProvider", FakeCodex)
    monkeypatch.setattr("src.portable.app_paths.get_portable_runtime_paths", lambda: None)
    result = asyncio.run(recognition.recognize({
        "owner_id": "owner-1", "item_id": "42",
        "main_image": "https://img.alicdn.com/main.jpg",
        "images": ["https://img.alicdn.com/detail.jpg", "https://img.alicdn.com/main.jpg"],
        "title": "测试卫衣", "description": "", "link": "",
    }))
    assert result["status"] == "found"
    assert result["sku"] == "SW-2048"
    assert result["sku_image_index"] == evidence_index


def test_web_search_timeout_keeps_two_retry_limit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(recognition, "resolve_model_config", lambda owner_id: {
        "provider": "codex", "model": "gpt-6-luna",
    })

    class FakeResolver:
        def __init__(self, **kwargs):
            pass

        async def resolve(self, urls, directory):
            image = Path(directory) / "image-1.jpg"
            image.write_bytes(b"\xff\xd8\xffimage-data")
            return SimpleNamespace(local_paths=[str(image)], failed_count=0)

    class FakeCodex:
        def __init__(self, model_name):
            pass

        def check_available(self):
            pass

        async def analyze(self, prompt, prepared, **kwargs):
            assert kwargs["timeout_seconds"] == 90
            raise recognition.CodexProviderError("搜索超时") from asyncio.TimeoutError()

    monkeypatch.setattr(recognition, "ImageResolver", FakeResolver)
    monkeypatch.setattr(recognition, "CodexProvider", FakeCodex)
    monkeypatch.setattr("src.portable.app_paths.get_portable_runtime_paths", lambda: None)
    outcome = asyncio.run(recognition.recognize({
        "owner_id": "owner-1", "item_id": "42", "images": ["https://img.alicdn.com/test.jpg"],
        "title": "测试鞋", "description": "", "link": "",
    }))
    assert outcome["status"] == "timeout"
    state = recognition._claim_state(recognition.new_recognition_state(), recognition._now())
    assert recognition._apply_completion(state, {"run_token": state["run_token"]}, outcome)["status"] == "queued"
