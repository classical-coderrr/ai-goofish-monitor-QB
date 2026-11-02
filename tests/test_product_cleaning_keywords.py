"""关键词行内清理：隔离商品、归档、后台任务及并发验收。"""

import asyncio
import copy
import json
import uuid
import time

import pytest

from src import data_tables
from src import duplicate_review_jobs as jobs
from src import product_cleaning as flow
from src import product_cleaning_keywords as keywords
from src import product_cleaning_reports as reports
from src import product_cleaning_rules as rules
from src import product_organize_deletion as deletion
from src import result_cleaning as cleaning
from tests.test_duplicate_review import local, product, OWNER
from tests.test_product_cleaning import model, configure, start, proceed, goods, saved_ids, with_finance


def clean(run, task, word, request_id=None):
    async def execute():
        operation = await keywords.start(OWNER, run["id"], task["key"], word, run["revision"],
                                         request_id or str(uuid.uuid4()), "隔离审核员")
        await asyncio.gather(*list(jobs._tasks))
        return keywords.get_operation(OWNER, run["id"], operation["id"])
    return asyncio.run(execute())


@pytest.mark.parametrize("word,valid", [("原厂", True), ("原厂货", True), ("原厂直销", True), ("原厂直销货", False), ("原", False), ("ＡＢＣ", False),
    ("Fo", False), ("Nike Air", False), ("123", False), ("纯原2代", False), ("原厂A货", False), ("共同原厂专业定制鞋子直接发货", False)])
def test_chinese_ranked_phrase_boundary(word, valid):
    assert rules.ranked_phrase(word) is valid


def test_inline_archives_all_hits_and_continues_without_redeleting(local, model, monkeypatch):
    _, path, save = local
    save(*goods(), product(1, "工厂直销其他任务", task="未选任务"))
    task = configure()[0]
    run = start()
    original_snapshot = (jobs.directory(OWNER, run["id"]) / "snapshot.json").read_bytes()
    original_delete = deletion._local_delete
    def checked(targets, **kwargs):
        state = jobs.state(OWNER)
        child = next(row for row in state["jobs"].values() if row.get("parent_id") == run["id"] and row["status"] == "running")
        archive = flow.read_payload(OWNER, child["id"], "deletion-archive.json")
        assert {row["item_id"] for row in archive["raw_records"]} == {"1", "2", "3"}
        assert data_tables.download(OWNER, archive["export"]["table_id"])[0].is_file()
        assert flow.libraries(OWNER, task["key"])["items"][0]["word"] == "工厂直销"
        return original_delete(targets, **kwargs)
    monkeypatch.setattr(deletion, "_local_delete", checked)
    operation = clean(run, task, "工厂直销")
    assert operation["status"] == "complete", operation
    assert operation["deletion"]["deleted_records"] == 3 and operation["working_published"]
    assert not model
    assert (jobs.directory(OWNER, run["id"]) / "snapshot.json").read_bytes() == original_snapshot
    assert {doc["item_id"] for doc in flow.working_snapshot(OWNER, run["id"])["tasks"][0]["documents"]} == {"4", "5", "6"}
    assert any(json.loads(line)["任务名称"] == "未选任务" for line in path.read_text(encoding="utf-8").splitlines())
    monkeypatch.setattr(deletion, "_local_delete", original_delete)
    current = flow.get_run(OWNER, run["id"])
    assert current["status"] == "awaiting_keywords" and current["deletion"]["deleted_records"] == 3
    second = clean(current, task, "书包")
    assert second["deletion"]["deleted_records"] == 1
    current = flow.get_run(OWNER, run["id"])
    completed = proceed(current)
    assert completed["status"] == "complete", completed
    assert completed["deletion"]["deleted_records"] == 4
    assert flow.result_page(OWNER, run["id"], "deleted")["total_items"] == 4
    assert len(flow.history(OWNER)["items"]) == 1
    assert len(flow.libraries(OWNER, task["key"])["items"]) == 2


def test_cross_page_all_hits_and_duplicate_request(local, model):
    _, path, save = local
    save(*(with_finance(product(i, "共同中文短语运动鞋"), profit=0) for i in range(125)))
    task = configure()[0]; run = start(); request_id = str(uuid.uuid4())
    operation = clean(run, task, "共同中文短语", request_id)
    assert operation["deletion"]["deleted_records"] == 125
    assert not path.read_text(encoding="utf-8") and not model
    assert clean(run, task, "共同中文短语", request_id)["id"] == operation["id"]
    assert len(keywords.operations(OWNER, flow.get_record(OWNER, run["id"]))) == 1


def test_original_duplicate_members_remain_eligible_after_partial_keyword_hit(local, model):
    _, _, save = local
    title = "运动篮球跑步休闲户外轻便透气缓震防滑耐磨弹力舒适男女同款四季百搭经典低帮平底"
    save(with_finance(product(1, title, "正常实拍说明现货直接发货特殊词"), profit=0),
         with_finance(product(2, title, "正常实拍说明现货直接发货"), profit=0))
    task = configure()[0]; run = start()
    assert run["summary"]["groups"] == 1
    operation = clean(run, task, "特殊词")
    assert operation["deletion"]["deleted_records"] == 1
    completed = proceed(flow.get_run(OWNER, run["id"]))
    assert completed["deletion"]["by_reason"] == {"keyword": 1, "duplicate": 1}
    assert completed["deletion"]["deleted_records"] == 2 and not model


@pytest.mark.parametrize("failure", ["report", "archive", "registration"])
def test_failed_archive_never_deletes_and_reports_saved_library(local, model, monkeypatch, failure):
    _, path, save = local
    save(*goods()); task = configure()[0]; run = start(); before = path.read_bytes()
    def fail(*args, **kwargs):
        raise ValueError("隔离归档失败")
    if failure == "report":
        monkeypatch.setattr(reports, "export_run", fail)
    elif failure == "registration":
        original = data_tables.register
        def register(owner, record, **kwargs):
            if record.get("category") == "cleaning_run":
                fail()
            return original(owner, record, **kwargs)
        monkeypatch.setattr(data_tables, "register", register)
    else:
        original = flow.write_payload
        def write(owner, identity, name, value):
            if name == "deletion-archive.json":
                fail()
            return original(owner, identity, name, value)
        monkeypatch.setattr(flow, "write_payload", write)
    operation = clean(run, task, "工厂直销")
    assert operation["status"] == "failed", operation
    assert "词表已保存，清理未完成" in operation["message"]
    assert path.read_bytes() == before and not model


def test_changes_new_goods_and_unselected_tasks_not_deleted(local, model, monkeypatch):
    _, path, save = local
    rows = goods(); save(*rows); task = configure()[0]; run = start()
    original = flow.archive_and_export
    def change(*args):
        original(*args)
        rows[0]["商品信息"]["商品描述"] = "归档后原始记录变化"
        save(*rows, product("new", "工厂直销新增商品"), product(2, "工厂直销", task="未选任务"))
    monkeypatch.setattr(flow, "archive_and_export", change)
    operation = clean(run, task, "工厂直销")
    assert operation["deletion"]["deleted_records"] == 2
    assert operation["deletion"]["errors"][0]["item_id"] == "1"
    assert {"1", "new"} <= saved_ids(path)
    snapshot = flow.working_snapshot(OWNER, run["id"])
    assert {doc["item_id"] for doc in snapshot["tasks"][0]["documents"]} == {"1", "4", "5", "6"}
    monkeypatch.setattr(flow, "archive_and_export", original)
    completed = proceed(flow.get_run(OWNER, run["id"]))
    assert completed["status"] == "complete" and completed["deletion"]["deleted_records"] == 3
    assert flow.result_page(OWNER, run["id"], "pending")["total_items"] == 2
    assert flow.result_page(OWNER, run["id"], "all")["total_items"] == 6


def test_unknown_result_blocks_continue_and_requires_acknowledgement(local, model, monkeypatch):
    _, path, save = local
    save(*goods()); task = configure()[0]; run = start(); before = path.read_bytes()
    monkeypatch.setattr(deletion, "_local_delete", lambda targets, **kwargs:
        (set(), {deletion._target_key(target): "读写原始记录失败，请核查" for target in targets}, 0))
    operation = clean(run, task, "工厂直销")
    assert operation["needs_acknowledgement"] and operation["status"] == "failed"
    with pytest.raises(cleaning.CleaningConflict, match="未知"):
        proceed(flow.get_run(OWNER, run["id"]))
    assert path.read_bytes() == before
    flow.acknowledge_deletion(OWNER, operation["id"], "隔离核查员")
    assert not keywords.get_operation(OWNER, run["id"], operation["id"])["needs_acknowledgement"]


def test_cancel_before_delete_and_exclusive_claim(local, model, monkeypatch):
    _, path, save = local
    save(*goods()); task = configure()[0]; run = start(); before = path.read_bytes()
    original = flow.archive_and_export
    def cancel_after_archive(owner, identity, *args):
        original(owner, identity, *args)
        keywords.cancel(owner, run["id"], identity)
    monkeypatch.setattr(flow, "archive_and_export", cancel_after_archive)
    operation = clean(run, task, "工厂直销")
    assert operation["status"] == "cancelled" and path.read_bytes() == before
    monkeypatch.setattr(flow, "launch", lambda *args: None)
    current = flow.get_run(OWNER, run["id"])
    async def claim():
        first = await keywords.start(OWNER, run["id"], task["key"], "工厂直销", current["revision"], str(uuid.uuid4()), "测试")
        with pytest.raises(cleaning.CleaningConflict):
            await keywords.start(OWNER, run["id"], task["key"], "工厂直销", current["revision"], str(uuid.uuid4()), "测试")
        with pytest.raises(cleaning.CleaningConflict):
            await flow.continue_run(OWNER, run["id"], current["revision"], str(uuid.uuid4()))
        return first
    claimed = asyncio.run(claim())
    with pytest.raises(cleaning.CleaningConflict):
        flow.cancel(OWNER, run["id"])
    jobs.patch(OWNER, claimed["id"], runtime_id="old-runtime", created_at="2026-01-01T00:00:00+08:00", status="running",
               delete_chunk={"status": "executing"})
    recovered = keywords.get_operation(OWNER, run["id"], claimed["id"])
    assert recovered["status"] == "interrupted" and recovered["needs_acknowledgement"]
    assert path.read_bytes() == before


def test_legacy_snapshot_filtered_before_pagination_without_rewrite(local, model):
    _, _, save = local
    save(*goods()); configure(); run = start()
    snapshot = flow.read_payload(OWNER, run["id"], "snapshot.json")
    task = snapshot["tasks"][0]
    template = copy.deepcopy(task["terms"][0])
    task["terms"][:0] = [{**template, "id": "english", "word": "Nike", "hit_count": 999},
                         {**template, "id": "single", "word": "鞋", "hit_count": 888},
                         {**template, "id": "five", "word": "原厂直销货", "hit_count": 777},
                         {**template, "id": "long", "word": "共同中文关键词直接发货", "hit_count": 666}]
    flow.write_payload(OWNER, run["id"], "snapshot.json", snapshot)
    path = jobs.directory(OWNER, run["id"]) / "snapshot.json"; before = path.read_bytes()
    first = flow.term_page(OWNER, run["id"], status="all", limit=1)
    assert first["total_items"] == len(task["terms"]) - 4
    assert rules.ranked_phrase(first["items"][0]["word"])
    assert flow.get_run(OWNER, run["id"])["summary"]["keywords"] == first["total_items"]
    assert path.read_bytes() == before


def test_cancel_after_one_source_keeps_exact_receipts(local, model, monkeypatch):
    _, path, save = local
    save(with_finance(product(1, "共同中文短语运动鞋"), profit=0))
    second = path.parent / "第二份_full_data.jsonl"
    second.write_text(json.dumps(with_finance(product(2, "共同中文短语运动鞋"), profit=0), ensure_ascii=False) + "\n", encoding="utf-8")
    task = configure()[0]; run = start()
    original = deletion._local_delete
    def stop_after_source(targets, **kwargs):
        result = original(targets, **kwargs)
        operation = next(row for row in keywords.operations(OWNER, flow.get_record(OWNER, run["id"])) if row["status"] == "running")
        jobs._stops[(OWNER, operation["id"])].set()
        return result
    monkeypatch.setattr(deletion, "_local_delete", stop_after_source)
    operation = clean(run, task, "共同中文短语")
    assert operation["status"] == "cancelled" and operation["deletion"]["deleted_records"] == 1
    assert len(saved_ids(path)) + len(saved_ids(second)) == 1
    remaining = flow.working_snapshot(OWNER, run["id"])["tasks"][0]["documents"]
    assert len(remaining) == 1
    assert flow.get_run(OWNER, run["id"])["status"] == "awaiting_keywords"
    assert flow.result_page(OWNER, run["id"], "deleted")["total_items"] == 1


def test_rebuild_failure_can_retry_status_without_repeating_deletion(local, model, monkeypatch):
    _, _, save = local
    save(*goods()); task = configure()[0]; run = start()
    original = rules.analyze_task
    def fail_refresh(*args, **kwargs):
        raise ValueError("隔离排行榜重算失败")
    monkeypatch.setattr(rules, "analyze_task", fail_refresh)
    async def execute():
        operation = await keywords.start(OWNER, run["id"], task["key"], "工厂直销", run["revision"], str(uuid.uuid4()), "测试")
        await asyncio.gather(*list(jobs._tasks))
        return operation
    operation = asyncio.run(execute())
    current = flow.get_run(OWNER, run["id"])
    assert current["keyword_cleanup_blocked"] and current["deletion"]["deleted_records"] == 3
    monkeypatch.setattr(rules, "analyze_task", original)
    monkeypatch.setattr(deletion, "_local_delete", lambda *args, **kwargs: pytest.fail("恢复排行榜不能重新执行删除"))
    result = keywords.get_operation(OWNER, run["id"], operation["id"])
    assert result["working_published"] and not result["refresh_failed"]
    assert not flow.get_run(OWNER, run["id"])["keyword_cleanup_blocked"]


def test_api_starts_and_queries_cleanup_without_bypassing_review(local, model, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.web import product_cleaning as api
    from src.web import result_cleaning as permissions
    from src.web.user_manager import get_current_user_required
    _, _, save = local
    save(*goods()); task = configure()[0]; run = start()
    monkeypatch.setattr(permissions, "can_access_page", lambda *args: True)
    monkeypatch.setattr(permissions, "has_category", lambda *args: True)
    monkeypatch.setattr(permissions, "is_multi_user_mode", lambda: False)
    app = FastAPI(); app.include_router(api.router)
    app.dependency_overrides[get_current_user_required] = lambda: {"username": "隔离审核员"}
    base = f'/api/result-cleaning/workflows/runs/{run["id"]}/keyword-cleanups'
    request_id = str(uuid.uuid4())
    body = {"request_id": request_id, "word": "工厂直销", "task_key": task["key"], "expected_revision": run["revision"]}
    with TestClient(app) as client:
        response = client.post(base, json=body)
        assert response.status_code == 200, response.text
        for _ in range(200):
            operation = client.get(base + "/" + request_id).json()
            if operation.get("working_published"):
                break
            time.sleep(.05)
        assert operation["status"] == "complete" and operation["deletion"]["deleted_records"] == 3, operation
        assert client.post(base, json=body).json()["id"] == request_id
        assert client.get(f'/api/result-cleaning/workflows/runs/{run["id"]}').json()["status"] == "awaiting_keywords"
        assert not model
