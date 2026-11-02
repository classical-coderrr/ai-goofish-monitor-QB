"""重复文案分组及审核离线验收；不访问真实商品、渠道或业务数据库。"""

import asyncio
import ast
import copy
import json
import random
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from pydantic import ValidationError

from src import article_recognition as recognition
from src import dewu_comparison as comparison
from src import duplicate_review as review
from src import duplicate_review_jobs as jobs
from src import duplicate_review_tasks as tasks
from src import duplicate_review_exports as exports
from src import result_cleaning as cleaning
from src.storage.local_adapter import LocalStorageAdapter
from src.web import duplicate_review as api

ROOT = Path(__file__).resolve().parents[1]
OWNER = "local_admin"


def document(item, title, description="", status="pending"):
    return {"item_id": str(item), "title": title, "description": description, "tasks": ["任务一"],
            "fingerprint": review.digest([title, description]), "review_status": status, "review_reason": "",
            "reviewed_at": "", "reviewed_by": ""}


def product(item="1", title="测试商品共同文案", description="", task="任务一", manual=False):
    return {"任务名称": task, "公开信息浏览时间": "2026-10-20T09:00:00+08:00",
            "商品信息": {"商品ID": str(item), "商品标题": title, "商品描述": description,
                         "商品链接": f"https://example.test/item?id={item}", "卖家昵称": "卖家甲",
                         "商品图片列表": ["https://example.test/a.jpg"],
                         comparison.STATE_KEY: {"status": "manual" if manual else "complete"}}}


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    storage = LocalStorageAdapter(str(tmp_path))
    for module in (cleaning, comparison, recognition):
        monkeypatch.setattr(module, "STORAGE_BACKEND", lambda: "local")
    for module in (jobs, tasks, cleaning, comparison):
        monkeypatch.setattr(module, "get_storage", lambda: storage)
    monkeypatch.setattr("src.storage.get_storage", lambda: storage)
    monkeypatch.setenv("ENCRYPTION_MASTER_KEY", "duplicate-review-isolated-test-key")
    path = tmp_path / "jsonl" / "任务一_full_data.jsonl"
    def save(*rows):
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    (tmp_path / "config.json").write_text(json.dumps([
        {"task_name": "任务一", "keyword": "鞋", "exclude_keywords": ["旧词"], "exclude_keywords_enabled": False,
         "enabled": False, "max_pages": 3, "未知扩展": {"keep": 1}},
        {"task_name": "运行任务", "keyword": "包", "is_running": True}], ensure_ascii=False), encoding="utf-8")
    return storage, path, save


def completed(owner=OWNER, options=None):
    async def run():
        record = await jobs.start_job(owner, str(uuid.uuid4()), options or review.AnalysisOptions())
        for _ in range(500):
            value = jobs.get_job(owner, record["id"])
            if value["status"] not in {"queued", "running", "cancelling"}:
                return value
            await asyncio.sleep(.01)
        pytest.fail("分析未在限定时间内完成")
    value = asyncio.run(run())
    assert value["status"] == "complete", value
    return value


def test_defaults_validation_normalization_and_short_empty():
    assert review.AnalysisOptions().threshold == 80
    for bad in (49, 101, 80.5, "80", True):
        with pytest.raises(ValidationError):
            review.AnalysisOptions(threshold=bad)
    assert review.normalize("ＡＢＣ １２３，测 试！") == "abc123测试"
    rows = [document(1, "ＡＢＣ １２３，测试！"), document(2, "abc123测试"), document(3, "鞋"), document(4, "鞋"), document(5, "鞋子"), document(6, " ！")]
    result = review.group_documents(rows, review.AnalysisOptions(threshold=100))
    assert sorted(group["size"] for group in result["groups"]) == [2, 2]
    assert result["empty_documents"] == 1
    assert review.similarity(rows[2], rows[4]) == (0, 1)


def test_inclusive_boundary_and_no_transitive_chain():
    text = "abcdefghijklmnopqrstuvwxyz0123456789"
    rows = [document(index, text[index * 2:index * 2 + 20]) for index in range(4)]
    assert review.similarity(rows[0], rows[1]) == (16, 20)
    result = review.group_documents(rows, review.AnalysisOptions())
    assert [group["size"] for group in result["groups"]] == [3]
    assert not review.group_documents(rows, review.AnalysisOptions(threshold=81))["groups"]
    for group in result["groups"]:
        representative = next(row for row in rows if row["item_id"] == group["representative_id"])
        for row in rows:
            if row["item_id"] in group["members"]:
                numerator, denominator = review.similarity(representative, row)
                assert numerator * 100 >= 80 * denominator


def test_description_mode_and_min_size():
    rows = [document(1, "相同标题", "原厂正品可验货"), document(2, "相同标题", "原厂正品可验货"),
            document(3, "相同标题"), document(4, "相同标题"), document(5, "相同标题", "私人定制不可鉴定")]
    groups = review.group_documents(rows, review.AnalysisOptions())["groups"]
    assert {frozenset(group["members"]) for group in groups} == {frozenset({"1", "2"}), frozenset({"3", "4"})}
    assert {group["mode"] for group in groups} == {"title", "combined"}
    assert not review.group_documents(rows, review.AnalysisOptions(min_group_size=3))["groups"]


@pytest.mark.parametrize("threshold", [50, 60, 80, 90, 100])
def test_prefix_index_agrees_with_exhaustive_neighbors(threshold):
    rng = random.Random(731)
    base = "abcdefghijklmnopqrstuvwxyz0123456789"
    rows = [document(i, base[offset:offset + 20]) for i, offset in enumerate([rng.randrange(0, 12) for _ in range(50)])]
    result = review.group_documents(rows, review.AnalysisOptions(threshold=threshold))
    available = {row["item_id"] for row in rows}
    # 每一轮代表的直接邻居数必须等于剩余图中的最高值，不允许索引漏掉达标邻居。
    expected_sizes = []
    while available:
        neighborhoods = {}
        for row in rows:
            if row["item_id"] not in available:
                continue
            neighbors = set()
            for other in rows:
                if other["item_id"] in available:
                    a, b = review.similarity(row, other)
                    if a * 100 >= threshold * b:
                        neighbors.add(other["item_id"])
            neighborhoods[row["item_id"]] = neighbors
        center = min(neighborhoods, key=lambda item: (-len(neighborhoods[item]), review.normalize(next(row["title"] for row in rows if row["item_id"] == item)), item))
        if len(neighborhoods[center]) < 2:
            break
        expected_sizes.append(len(neighborhoods[center]))
        available -= neighborhoods[center]
    assert sorted([group["size"] for group in result["groups"]], reverse=True) == sorted(expected_sizes, reverse=True)


def test_catalog_full_manual_dedupe_and_sources(local):
    _, path, save = local
    save(*[product(i, manual=True) for i in range(125)])
    second = path.with_name("任务二_full_data.jsonl")
    second.write_text(json.dumps(product("1", task="任务二"), ensure_ascii=False) + "\n", encoding="utf-8")
    rows = review.catalog(OWNER)
    assert len(rows) == 125
    row = next(row for row in rows if row["item_id"] == "1")
    assert row["tasks"] == ["任务一", "任务二"] and len(row["refs"]) == 2
    assert len(review.catalog(OWNER, ["任务二"])) == 1
    assert cleaning.collect(OWNER)["counts"]["excluded_manual"] == 125


def test_review_blank_reason_persistence_recompute_change_and_concurrency(local):
    _, path, save = local
    save(product(1, manual=True), product(2))
    rows = review.catalog(OWNER)
    versions = {row["item_id"]: review.review_revision(row) for row in rows}
    assert review.review_items(OWNER, "审核人", rows, "fake", "", versions)["saved"] == 2
    assert all(row["review_reason"] == "" and row["review_status"] == "fake" for row in review.catalog(OWNER))
    assert review.review_items(OWNER, "另一人", rows, "pending", "", versions)["saved"] == 0
    regroup = review.group_documents(review.catalog(OWNER), review.AnalysisOptions(threshold=100))
    assert len(regroup["groups"]) == 1 and all(row["review_status"] == "fake" for row in regroup["documents"])
    updated = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    updated[0]["商品信息"]["当前售价"] = "3"
    save(*updated)
    assert review.catalog(OWNER)[0]["review_status"] == "fake"
    updated[0]["商品信息"]["商品描述"] = "变化后的描述"
    save(*updated)
    current = review.catalog(OWNER)
    assert current[0]["review_status"] == "pending" and current[0]["review_stale"]
    assert review.review_items(OWNER, "审核人", rows, "fake", "")["saved"] == 1
    assert cleaning.REVIEW_KEY not in updated[0]["商品信息"]


def test_atomic_review_detects_change_after_lookup(local, monkeypatch):
    _, _, save = local
    save(product())
    row = review.catalog(OWNER)[0]
    original = comparison.mutate
    def concurrent(ref, update):
        original(ref, lambda info: info.update({review.REVIEW_KEY: {"status": "deferred", "reviewed_at": "new"}}) or True)
        return original(ref, update)
    monkeypatch.setattr(comparison, "mutate", concurrent)
    response = review.review_items(OWNER, "审核人", [row], "fake", "")
    assert response["saved"] == 0 and "并发" in response["items"][0]["sources"][0]["error"]


def test_keyword_phrases_are_real_and_match_existing_rules():
    rows = [document(1, "工厂直销私人定制 ＡＢＣ batch", status="fake"), document(2, "工厂直销私人定制 ABC batch", status="fake"),
            document(3, "工厂直销私人定制", status="pending"), document(4, "工厂 直销 私人 定制", status="deferred")]
    groups = [{"id": "g", "members": ["1", "2"]}]
    value = review.keyword_candidates(rows, groups)
    word = next(row for row in value["candidates"] if row["word"] == "工厂直销私人定制")
    assert (word["fake_count"], word["fake_group_count"], word["unmarked_count"]) == (2, 1, 1)
    for candidate in value["candidates"]:
        assert any(candidate["word"] in row["title"] or candidate["word"] in row["description"] for row in rows[:2])
        assert sum(bool(review.matches(row, [candidate["word"]])) for row in rows[:2]) == candidate["fake_count"]
    assert not review.matches(rows[3], ["工厂直销"])
    assert review.matches(rows[1], ["ＡＢＣ batch"])


def test_common_text_does_not_join_separated_blocks_and_literal_word_counts():
    rows = [document(1, "共同标题完整内容"), document(2, "共同标题中间插入完整内容")]
    fragments = review.common_fragments(rows, "title")
    assert fragments and all(fragment in row["title"] for fragment in fragments for row in rows)
    assert "共同标题完整内容" not in fragments
    rows = [document(1, "red batch", status="fake"), document(2, "red batch", status="fake"),
            document(3, "infrared batch", status="fake"), document(4, "infrared batch")]
    # 最长候选 red batch 在 infrared batch 内部也按现有字面规则命中。
    candidate = next(row for row in review.keyword_candidates(rows, [])["candidates"] if row["word"] == "red batch")
    assert candidate["fake_count"] == 3 and candidate["unmarked_count"] == 1


def test_running_process_registry_is_respected_before_status_persistence(local, monkeypatch):
    import sys
    from types import SimpleNamespace
    storage, _, save = local
    save(product())
    jobs.save_word(OWNER, "审核人", "私人定制", "confirmed")
    monkeypatch.setitem(sys.modules, "src.web.main", SimpleNamespace(fetcher_processes={0: SimpleNamespace(returncode=None)}))
    choices = tasks.task_choices(OWNER)
    assert choices[0]["running"]
    preview = tasks.preview(OWNER, ["私人定制"], [choices[0]["key"]])
    assert preview["tasks"][0]["running"]
    assert tasks.apply(OWNER, preview["id"])["results"][0]["status"] == "skipped"
    assert not storage.get_tasks(OWNER)[0]["exclude_keywords_enabled"]


def test_jobs_snapshot_pagination_and_exports(local):
    _, path, save = local
    save(*[product(index, title="=中文公式防护<标记>\x01") for index in range(125)])
    job = completed()
    assert job["summary"]["group_count"] == 1 and job["summary"]["grouped_documents"] == 125
    page = jobs.group_page(OWNER, job["id"], "all", 1, 10)
    group = page["items"][0]
    assert len(jobs.group_members(OWNER, job["id"], group["id"], 2, 20)["items"]) == 20
    result = jobs.load_result(OWNER, job["id"])
    review.review_items(OWNER, "审核人", result["documents"], "fake", "")
    output = exports.export(OWNER, job["id"], "groups")
    file, _ = exports.download(OWNER, output["id"])
    book = load_workbook(file)
    assert book.active.max_row == 126 and book.active.freeze_panes == "A2"
    assert book.active["F2"].value == "=中文公式防护<标记>" and book.active["F2"].data_type == "s"
    assert book.active["J2"].hyperlink.target.startswith("https://example.test/")
    assert book.active["M2"].value is None
    book.close()
    save(product("new"))
    assert jobs.group_page(OWNER, job["id"], "all", 1, 10)["data_changed"]
    assert jobs.load_result(OWNER, job["id"])["total_documents"] == 125
    jobs.save_word(OWNER, "审核人", "私人定制", "confirmed")
    output = exports.export(OWNER, job["id"], "library")
    book = load_workbook(exports.download(OWNER, output["id"])[0])
    assert book.active["A2"].value == "私人定制"
    book.close()
    with pytest.raises(PermissionError):
        exports.download("另一用户", output["id"])


def test_empty_workbook_and_no_silent_truncation(local):
    _, _, save = local
    save(product("1", title="不成组"))
    job = completed()
    value = exports.export(OWNER, job["id"], "groups")
    book = load_workbook(exports.download(OWNER, value["id"])[0])
    assert book.active.max_row == 1
    book.close()
    with pytest.raises(ValueError, match="32767"):
        exports.workbook(jobs.directory(OWNER) / "too-long.xlsx", ["标题"], [["字" * 32768]], "审核")
    library = exports.export(OWNER, None, "library")
    book = load_workbook(exports.download(OWNER, library["id"])[0])
    assert book.active.max_row == 1
    book.close()


def test_cancel_failure_idempotency_restart_and_no_partial_results(local, monkeypatch):
    _, path, save = local
    save(product(1), product(2))
    started = threading.Event()
    original = review.group_documents
    def slow(documents, options, progress):
        started.set()
        for _ in range(500):
            progress("比较相似文案", 1, 2)
            threading.Event().wait(.01)
        return original(documents, options, progress)
    monkeypatch.setattr(review, "group_documents", slow)
    async def run():
        request_id = str(uuid.uuid4())
        first = await jobs.start_job(OWNER, request_id, review.AnalysisOptions())
        second = await jobs.start_job(OWNER, request_id, review.AnalysisOptions())
        assert first["id"] == second["id"]
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(.01)
        with pytest.raises(cleaning.CleaningConflict):
            await jobs.start_job(OWNER, str(uuid.uuid4()), review.AnalysisOptions())
        jobs.cancel(OWNER, request_id)
        await jobs.shutdown()
        assert jobs.get_job(OWNER, request_id)["status"] == "cancelled"
        with pytest.raises(cleaning.CleaningConflict):
            jobs.load_result(OWNER, request_id)
        return request_id
    request_id = asyncio.run(run())
    jobs.patch(OWNER, request_id, status="running", runtime_id="old", created_at=(datetime.now(cleaning.BEIJING) - timedelta(minutes=1)).isoformat())
    assert jobs.get_job(OWNER, request_id)["status"] == "interrupted"
    monkeypatch.setattr(review, "group_documents", original)
    path.write_text("{坏数据", encoding="utf-8")
    async def failure():
        value = await jobs.start_job(OWNER, str(uuid.uuid4()), review.AnalysisOptions())
        await asyncio.gather(*list(jobs._tasks))
        assert jobs.get_job(OWNER, value["id"])["status"] == "failed"
        with pytest.raises(cleaning.CleaningConflict):
            jobs.load_result(OWNER, value["id"])
    asyncio.run(failure())


def test_task_preview_apply_preserves_config_skips_running_and_is_idempotent(local):
    storage, _, save = local
    save(product(1, "私人定制包"), product(2, "私人 定制包"))
    jobs.save_word(OWNER, "审核人", "私人定制", "confirmed")
    keys = [row["key"] for row in tasks.task_choices(OWNER)]
    value = tasks.preview(OWNER, ["私人定制"], keys)
    assert value["tasks"][0]["hit_count"] == 1 and value["tasks"][0]["unmarked_count"] == 1
    assert not storage.get_tasks(OWNER)[0]["exclude_keywords_enabled"]
    outcome = tasks.apply(OWNER, value["id"])
    assert [row["status"] for row in outcome["results"]] == ["applied", "skipped"]
    after = storage.get_tasks(OWNER)[0]
    assert after["exclude_keywords"] == ["旧词", "私人定制"] and after["exclude_keywords_enabled"]
    assert after["未知扩展"] == {"keep": 1} and after["max_pages"] == 3 and not after["enabled"]
    assert tasks.apply(OWNER, value["id"]) == outcome
    other = tasks.preview(OWNER, ["私人定制"], [keys[0]])
    current = storage.get_tasks(OWNER)[0]
    current["max_pages"] = 7
    storage.save_task(current, OWNER)
    assert tasks.apply(OWNER, other["id"])["results"][0]["status"] == "conflict"
    third = tasks.preview(OWNER, ["私人定制"], [keys[0]])
    jobs.save_word(OWNER, "审核人", "私人定制", "ignored")
    with pytest.raises(ValueError):
        tasks.apply(OWNER, third["id"])


def test_keyword_job_candidates_edit_provenance_and_stale_data(local, monkeypatch):
    _, path, save = local
    save(*[product(i, "工厂直销私人定制 ABC Batch") for i in range(1, 4)])
    parent = completed()
    review.review_items(OWNER, "审核人", review.catalog(OWNER)[:2], "fake", "")
    async def mine():
        value = await jobs.start_job(OWNER, str(uuid.uuid4()), review.AnalysisOptions(), kind="keywords", parent=parent["id"])
        await asyncio.gather(*list(jobs._tasks))
        assert jobs.get_job(OWNER, value["id"])["status"] == "complete"
        return value
    job = asyncio.run(mine())
    client = api_client(monkeypatch)
    base = "/api/result-cleaning/duplicates"
    terms = client.get(f"{base}/keywords/jobs/{job['id']}/terms").json()
    assert not terms["data_changed"] and terms["total_items"] >= 2
    phrase = next(row for row in terms["items"] if row["word"] == "工厂直销私人定制")
    assert (phrase["fake_count"], phrase["unmarked_count"]) == (2, 1)
    response = client.post(base + "/keywords/library", json={"word": "私人定制", "original_word": phrase["word"], "source_job": job["id"]})
    assert response.status_code == 200 and response.json()["source"] == "candidate"
    assert any(row["word"] == phrase["word"] and row["status"] == "ignored" for row in jobs.library(OWNER))
    assert client.post(base + "/keywords/library", json={"word": "凭空生成的词", "source_job": job["id"]}).status_code == 422
    review.review_items(OWNER, "审核人", review.catalog(OWNER)[:1], "pending", "")
    assert client.get(f"{base}/keywords/jobs/{job['id']}/terms").json()["data_changed"]
    assert client.post(base + "/keywords/library", json={"word": phrase["word"], "source_job": job["id"]}).status_code == 409
    again = asyncio.run(jobs.start_job(OWNER, job["id"], review.AnalysisOptions(), kind="keywords", parent=parent["id"]))
    assert again["status"] == "complete"
    updated = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    updated[0]["商品信息"]["商品标题"] += "变化"
    save(*updated)
    async def stale():
        value = await jobs.start_job(OWNER, str(uuid.uuid4()), review.AnalysisOptions(), kind="keywords", parent=parent["id"])
        await asyncio.gather(*list(jobs._tasks))
        record = jobs.get_job(OWNER, value["id"])
        assert record["status"] == "failed" and "重新分组" in record["message"]
    asyncio.run(stale())


def test_pg_encrypted_library_jobs_and_user_isolation(tmp_path, monkeypatch):
    from src.storage.models import UserNotificationConfig
    from src.storage.postgres_adapter import PostgresAdapter
    owner_a, owner_b = str(uuid.uuid4()), str(uuid.uuid4())
    records = {}
    class Query:
        def filter(self, *values):
            self.values = {value.left.name: value.right.value for value in values}
            return self
        def with_for_update(self):
            return self
        def first(self):
            return records.get(self.values["user_id"])
    class Session:
        def query(self, model):
            assert model is UserNotificationConfig
            return Query()
        def add(self, record):
            records[str(record.user_id)] = record
        def flush(self):
            pass
    @contextmanager
    def scope():
        yield Session()
    storage = PostgresAdapter.__new__(PostgresAdapter)
    storage.base_path = tmp_path
    monkeypatch.setattr(storage, "get_session", scope)
    monkeypatch.setattr(storage, "_lock_user_api_config_writes", lambda session, owner: None)
    monkeypatch.setattr(jobs, "get_storage", lambda: storage)
    monkeypatch.setenv("ENCRYPTION_MASTER_KEY", "isolated-duplicate-pg-test-key")
    jobs.save_word(owner_a, "甲", "甲方私人词条", "confirmed")
    jobs.save_word(owner_b, "乙", "乙方私人词条", "confirmed")
    assert [row["word"] for row in jobs.library(owner_a)] == ["甲方私人词条"]
    assert [row["word"] for row in jobs.library(owner_b)] == ["乙方私人词条"]
    assert "私人词条" not in records[owner_a].config_encrypted
    job_id = str(uuid.uuid4())
    jobs.mutate(owner_a, lambda state: state.setdefault("jobs", {}).__setitem__(job_id, {"id": job_id, "status": "complete"}))
    assert jobs.get_job(owner_a, job_id)["status"] == "complete"
    with pytest.raises(FileNotFoundError):
        jobs.get_job(owner_b, job_id)
    assert jobs.directory(owner_a, job_id) != jobs.directory(owner_b, job_id)


def test_pg_task_append_owner_lock_and_merge(monkeypatch):
    from src.storage.models import Task
    from src.storage.postgres_adapter import PostgresAdapter
    owner = str(uuid.uuid4())
    row = Task(id=uuid.uuid4(), owner_id=uuid.UUID(owner), task_name="任务", keyword="鞋", filters={"exclude_keywords": ["旧词"], "private": {"x": 1}})
    conditions = []
    query = Mock()
    query.filter.side_effect = lambda *args: conditions.extend(args) or query
    query.with_for_update.return_value = query
    query.first.return_value = row
    session = Mock()
    session.query.return_value = query
    storage = PostgresAdapter.__new__(PostgresAdapter)
    @contextmanager
    def scope():
        yield session
    monkeypatch.setattr(storage, "get_session", scope)
    before = storage._merge_task_filters(storage._to_dict(row))
    result = tasks.append_locked(storage, owner, str(row.id), tasks.task_signature(before), ["新词"])
    assert result["status"] == "applied"
    assert row.filters == {"exclude_keywords": ["旧词", "新词"], "exclude_keywords_enabled": True, "private": {"x": 1}}
    query.with_for_update.assert_called_once()
    assert any(value.left.name == "owner_id" and value.right.value == owner for value in conditions)


def test_capture_description_both_detail_paths_and_checkpoint_preserve(local):
    from src.parsers import attach_product_description
    from src.utils import _replace_jsonl_record
    item = {"商品标题": "旧标题"}
    attach_product_description(item, {"desc": "完整描述"})
    assert item == {"商品标题": "旧标题", "商品描述": "完整描述"}
    attach_product_description(item, {"desc": None})
    assert item["商品描述"] == "完整描述"
    source = (ROOT / "src/scraper.py").read_text(encoding="utf-8")
    calls = [node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "attach_product_description"]
    assert {node.args[0].id for node in calls} == {"item", "item_data"}
    _, path, save = local
    original = product()
    original["商品信息"][review.REVIEW_KEY] = {"status": "fake", "reason": ""}
    original["商品信息"][cleaning.REVIEW_KEY] = {"status": "approved"}
    save(original)
    _replace_jsonl_record(str(path), product(title="新标题"), "1")
    updated = json.loads(path.read_text(encoding="utf-8"))
    assert updated["商品信息"][review.REVIEW_KEY] == original["商品信息"][review.REVIEW_KEY]
    assert updated["商品信息"][cleaning.REVIEW_KEY] == original["商品信息"][cleaning.REVIEW_KEY]


def api_client(monkeypatch, categories=None):
    from src.web import auth, result_cleaning as cleaning_api
    monkeypatch.setattr(auth, "get_user_categories", lambda user: {"results", "tasks"} if categories is None else categories)
    monkeypatch.setattr(cleaning_api, "is_multi_user_mode", lambda: False)
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[api.get_current_user_required] = lambda: {"id": OWNER, "username": "审核人"}
    return TestClient(app)


def test_api_subset_exceptions_blank_reason_tampering_and_permissions(local, monkeypatch):
    _, _, save = local
    save(product(1), product(2), product(3))
    job = completed()
    client = api_client(monkeypatch)
    base = "/api/result-cleaning/duplicates"
    group = client.get(f"{base}/jobs/{job['id']}/groups").json()["items"][0]
    payload = {"job_id": job["id"], "selections": [{"group_id": group["id"], "all_members": True, "exclude_ids": ["3"], "review_versions": group["review_versions"]}], "status": "fake"}
    response = client.post(base + "/review", json=payload)
    assert response.status_code == 200 and response.json()["saved"] == 2
    assert [(row["review_status"], row["review_reason"]) for row in review.catalog(OWNER)] == [("fake", ""), ("fake", ""), ("pending", "")]
    payload["selections"][0]["exclude_ids"] = ["other-owner-item"]
    assert client.post(base + "/review", json=payload).status_code == 422
    payload["selections"][0]["exclude_ids"] = ["3"]
    assert client.post(base + "/review", json=payload).json()["saved"] == 0
    readonly = api_client(monkeypatch, {"results"})
    assert readonly.get(base + "/settings").status_code == 200
    assert readonly.post(base + "/review", json=payload).status_code == 403
    monkeypatch.setattr(jobs, "start_job", AsyncMock(return_value={"status": "queued"}))
    assert readonly.post(base + "/jobs", json={"request_id": str(uuid.uuid4())}).status_code == 200
    assert readonly.post(base + "/keywords/library", json={"word": "新词"}).status_code == 403
    assert readonly.post(base + "/keywords/task-preview", json={"words": ["新词"], "task_keys": ["name:任务一"]}).status_code == 403
    forbidden = api_client(monkeypatch, set())
    assert forbidden.get(base + f"/jobs/{job['id']}/groups").status_code == 403
    assert forbidden.post(base + "/jobs", json={"request_id": str(uuid.uuid4())}).status_code == 403
