"""完整词语与版本更新的隔离验收；不调用真实模型或业务数据库。"""

import asyncio
import copy
import json
import sys
import uuid
import time
from datetime import datetime, timedelta

import pytest

from src import data_tables
from src import duplicate_review as review
from src import duplicate_review_jobs as jobs
from src import product_cleaning as flow
from src import product_cleaning_keyword_refresh as refresh
from src import product_cleaning_keywords as keywords
from src import product_cleaning_rules as rules
from src import product_cleaning_terms as vocabulary
from src import result_cleaning as cleaning
from tests.test_duplicate_review import local, product, OWNER
from tests.test_product_cleaning import model, configure, start, mark, with_finance


@pytest.mark.parametrize("text,expected", [("签收后7天退换货", {"签收", "退换货"}),
    ("签收后15天退换货", {"签收", "退换货"}), ("工厂直销货", {"工厂直销"}), ("原厂直销货", {"原厂直销"}),
    ("纯原公司级真标复刻莆田", {"纯原", "公司级", "真标", "复刻", "莆田"}),
    ("Nike 123 ＡＢＣ 原 纯原2代", {"纯原"})])
def test_complete_candidates(text, expected):
    words = set(vocabulary.phrase_map({"title": text, "description": ""}))
    assert words == expected
    assert all(rules.ranked_phrase(word) for word in words)
    assert not words & {"天退换货", "厂直销货", "签收后", "原厂直", "厂直销"}


def test_words_do_not_cross_fields_punctuation_or_digits():
    words = vocabulary.phrase_map({"title": "工厂，直销7退换", "description": "货"})
    assert not {"工厂直销", "退换货", "销退换"} & words.keys()


def test_word_frequency_is_literal_and_distinct_products():
    documents = [{"item_id": "a", "title": "签收后7天退换货退换货", "description": "", "link": ""},
                 {"item_id": "a", "title": "其他版本退换货", "description": "", "link": ""},
                 {"item_id": "b", "title": "签收后15天退换货", "description": "", "link": ""}]
    terms = {row["word"]: row for row in rules.extract_terms(documents, lambda *_: None)}
    assert terms["退换货"]["hit_ids"] == ["a", "b"] and terms["退换货"]["hit_count"] == 2
    assert "天退换货" not in terms


def legacy_run(local):
    _, _, save = local
    save(*(with_finance(product(i, "签收后7天退换货，工厂直销货"), profit=0) for i in (1, 2)))
    task = configure()[0]; run = start()
    snapshot = flow.working_snapshot(OWNER, run["id"])
    snapshot.pop("keyword_version")
    for entry in snapshot["tasks"]:
        entry.pop("keyword_version")
        entry["terms"].append({**entry["terms"][0], "id": review.digest("天退换货"), "word": "天退换货"})
    flow.write_payload(OWNER, run["id"], "snapshot.json", snapshot)
    jobs.patch(OWNER, run["id"], keyword_version=None)
    return task, flow.get_run(OWNER, run["id"])


def update(run, request_id=None):
    async def execute():
        await refresh.start(OWNER, run["id"], run["revision"], request_id or str(uuid.uuid4()))
        await asyncio.gather(*list(jobs._tasks))
        return flow.get_run(OWNER, run["id"])
    return asyncio.run(execute())


def test_new_runs_save_versions_without_altering_legacy_phrase_generator(local, model):
    _, _, save = local
    save(*(product(i, "签收后7天退换货") for i in (1, 2)))
    configure(); run = start()
    assert run["keyword_version"] == vocabulary.VERSION and not run["keyword_refresh_needed"]
    assert flow.working_snapshot(OWNER, run["id"])["keyword_version"] == vocabulary.VERSION
    assert "天退换货" in review.phrase_map({"title": "签收后7天退换货", "description": ""})
    assert not model


def test_refresh_preserves_evidence_library_and_archives_and_excludes_new_goods(local, model, monkeypatch):
    _, path, save = local
    task, run = legacy_run(local)
    run = mark(run, task["key"], "天退换货")
    before = flow.working_snapshot(OWNER, run["id"])
    original = (jobs.directory(OWNER, run["id"]) / "snapshot.json").read_bytes()
    library = copy.deepcopy(flow.state(OWNER)["libraries"])
    table = flow.libraries(OWNER, task["key"])["table_id"]
    excel_path, _ = data_tables.download(OWNER, table); excel = excel_path.read_bytes()
    save(*(with_finance(product(i, "签收后7天退换货，工厂直销货"), profit=0) for i in (1, 2)), product(3, "本轮新增原厂货"))
    raw = path.read_bytes()
    def forbidden(*_args, **_kwargs):
        raise AssertionError("重新提词不得重新分组或删除")
    monkeypatch.setattr(rules, "analyze_task", forbidden)
    monkeypatch.setattr(flow, "execute_deletion", forbidden)
    request_id = str(uuid.uuid4())
    result = update(run, request_id)
    assert result["status"] == "awaiting_keywords" and result["keyword_refresh"]["status"] == "complete", result
    assert not result["keyword_refresh_needed"] and result["revision"] == run["revision"] + 1
    assert path.read_bytes() == raw and excel_path.read_bytes() == excel
    after = flow.working_snapshot(OWNER, run["id"])
    for key in ("groups", "documents", "raw"):
        assert after["tasks"][0][key] == before["tasks"][0][key]
    assert (jobs.directory(OWNER, run["id"]) / "snapshot.json").read_bytes() == original
    assert flow.state(OWNER)["libraries"] == library
    words = {row["word"] for row in flow.term_page(OWNER, run["id"], status="all")["items"]}
    assert "退换货" in words and "天退换货" not in words and "原厂" not in words
    assert "天退换货" in {row["word"] for row in flow.all_terms(flow.get_record(OWNER, run["id"]), after)}
    assert "天退换货" in {row["word"] for row in flow.effective_words(flow.get_record(OWNER, run["id"]), task["key"]).values()}
    assert flow.history(OWNER)["total_items"] == 1 and not model
    assert update(run, request_id)["revision"] == result["revision"]


def test_refresh_only_reads_remaining_working_snapshot(local, model):
    _, run = legacy_run(local)
    snapshot = flow.working_snapshot(OWNER, run["id"])
    original = (jobs.directory(OWNER, run["id"]) / 'snapshot.json').read_bytes()
    task = snapshot['tasks'][0]
    remaining = task['documents'][0]['item_id']
    task['documents'] = task['documents'][:1]
    task['raw'] = [ref for ref in task['raw'] if ref['item_id'] == remaining]
    task['total_documents'] = 1
    flow.write_payload(OWNER, run['id'], 'working-before-refresh.json', snapshot)
    jobs.patch(OWNER, run['id'], working_snapshot='working-before-refresh.json')
    result = update(run)
    after = flow.working_snapshot(OWNER, run['id'])
    assert result['status'] == 'awaiting_keywords' and result['summary']['keywords'] == 0
    assert [row['item_id'] for row in after['tasks'][0]['documents']] == [remaining]
    assert after['tasks'][0]['groups'] == task['groups']
    assert (jobs.directory(OWNER, run['id']) / 'snapshot.json').read_bytes() == original
    assert not model


def test_missing_dependency_then_restart_refresh_retry_allows_continue_once(local, model, monkeypatch):
    _, run = legacy_run(local)
    with monkeypatch.context() as missing:
        missing.setattr(vocabulary, '_instance', None)
        missing.setitem(sys.modules, 'jieba', None)
        failed = update(run)
    assert failed['status'] == 'awaiting_keywords'
    assert failed['keyword_refresh']['status'] == 'failed'
    assert '词典不可用' in failed['keyword_refresh']['message']
    monkeypatch.setattr(jobs, 'RUNTIME_ID', uuid.uuid4().hex)
    recovered = update(flow.get_run(OWNER, run['id']))
    assert recovered['status'] == 'awaiting_keywords' and not recovered['keyword_refresh_needed']
    launched = []
    monkeypatch.setattr(flow, 'launch', lambda *args: launched.append(args))
    request_id = str(uuid.uuid4())
    async def continue_twice():
        first = await flow.continue_run(OWNER, run['id'], recovered['revision'], request_id)
        second = await flow.continue_run(OWNER, run['id'], recovered['revision'], request_id)
        assert first['status'] == second['status'] == 'queued'
        assert first['revision'] == second['revision'] == recovered['revision'] + 1
    asyncio.run(continue_twice())
    assert launched == [(OWNER, run['id'], 'process')] and not model


def test_queued_update_blocks_writes_and_duplicate_requests_reuse_operation(local, model, monkeypatch):
    task, run = legacy_run(local)
    monkeypatch.setattr(refresh, "launch", lambda *_: None)
    async def check():
        first = await refresh.start(OWNER, run["id"], run["revision"], str(uuid.uuid4()))
        second = await refresh.start(OWNER, run["id"], run["revision"], str(uuid.uuid4()))
        assert first["keyword_refresh"]["id"] == second["keyword_refresh"]["id"]
        with pytest.raises(cleaning.CleaningConflict):
            await flow.continue_run(OWNER, run["id"], run["revision"], str(uuid.uuid4()))
        with pytest.raises(cleaning.CleaningConflict):
            await keywords.start(OWNER, run["id"], task["key"], "退换货", run["revision"], str(uuid.uuid4()), "隔离审核人")
        with pytest.raises(cleaning.CleaningConflict):
            mark(run, task["key"], "退换货")
        cancelled = refresh.cancel(OWNER, run["id"], first["keyword_refresh"]["id"])
        assert cancelled["keyword_refresh"]["status"] == "cancelling"
        refresh._execute(OWNER, first["keyword_refresh"]["id"], __import__('threading').Event())
    asyncio.run(check())
    result = flow.get_run(OWNER, run["id"])
    assert result["status"] == "awaiting_keywords" and result["keyword_refresh"]["status"] == "cancelled"
    assert result.get("working_snapshot") is None and not model


@pytest.mark.parametrize("failure", ["extract", "write", "cancel", "concurrent"])
def test_refresh_failure_cancel_or_conflict_never_publishes_partial(local, model, monkeypatch, failure):
    _, run = legacy_run(local)
    old = flow.working_snapshot(OWNER, run["id"])
    original_write = flow.write_payload
    if failure == "extract":
        def fail(*_):
            raise ValueError("隔离分词失败")
        monkeypatch.setattr(vocabulary, "phrase_map", fail)
    else:
        def write(owner, run_id, name, value):
            if name.startswith("working-keywords-"):
                if failure == "write":
                    raise OSError("隔离快照保存失败")
                current = flow.get_record(owner, run_id)
                if failure == "cancel":
                    jobs.cancel(owner, current["keyword_refresh_id"])
                else:
                    jobs.patch(owner, run_id, revision=current["revision"] + 1)
            original_write(owner, run_id, name, value)
        monkeypatch.setattr(flow, "write_payload", write)
    result = update(run)
    assert result["keyword_refresh"]["status"] in {"failed", "cancelled"}
    assert result["keyword_refresh_needed"] and result.get("working_snapshot") is None
    assert flow.working_snapshot(OWNER, run["id"]) == old and not model


def test_zero_candidates_stays_at_manual_gate(local, model, monkeypatch):
    _, run = legacy_run(local)
    monkeypatch.setattr(vocabulary, "phrase_map", lambda *_: {})
    result = update(run)
    assert result["status"] == "awaiting_keywords" and result["keyword_refresh"]["status"] == "complete"
    assert result["summary"]["keywords"] == result["summary"]["pending_keywords"] == 0
    assert not model and not result.get("export")


def test_restart_marks_update_interrupted_without_replay(local, model, monkeypatch):
    _, run = legacy_run(local)
    monkeypatch.setattr(refresh, "launch", lambda *_: None)
    async def claim():
        return await refresh.start(OWNER, run["id"], run["revision"], str(uuid.uuid4()))
    current = asyncio.run(claim()); identity = current["keyword_refresh"]["id"]
    jobs.patch(OWNER, identity, runtime_id="old-runtime", created_at=(datetime.now(cleaning.BEIJING) - timedelta(minutes=1)).isoformat())
    restored = flow.get_run(OWNER, run["id"])
    assert restored["keyword_refresh"]["status"] == "interrupted"
    assert restored["keyword_refresh_needed"] and restored.get("working_snapshot") is None
    assert not model


def test_cancel_parent_also_stops_update_and_history_is_read_only(local, model, monkeypatch):
    _, run = legacy_run(local)
    monkeypatch.setattr(refresh, "launch", lambda *_: None)
    asyncio.run(refresh.start(OWNER, run["id"], run["revision"], str(uuid.uuid4())))
    result = flow.cancel(OWNER, run["id"])
    assert result["status"] == "cancelled" and result["keyword_refresh"]["status"] == "cancelling"
    refresh._execute(OWNER, result["keyword_refresh"]["id"], __import__('threading').Event())
    jobs.patch(OWNER, run["id"], status="complete", cancel_requested=False)
    assert not flow.get_run(OWNER, run["id"])["keyword_refresh_needed"]
    with pytest.raises(cleaning.CleaningConflict):
        update(flow.get_run(OWNER, run["id"]))


def test_refresh_http_permissions_revision_and_owner_isolation(local, model, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.web import product_cleaning as api
    from src.web import result_cleaning as permissions
    from src.web.user_manager import get_current_user_required
    _, run = legacy_run(local)
    user = {"username": "隔离审核人", "categories": {"results"}}
    monkeypatch.setattr(permissions, "can_access_page", lambda value, page: page in value["categories"])
    monkeypatch.setattr(permissions, "has_category", lambda value, category: category in value["categories"])
    monkeypatch.setattr(permissions, "is_multi_user_mode", lambda: False)
    app = FastAPI(); app.include_router(api.router)
    app.dependency_overrides[get_current_user_required] = lambda: user
    base = f'/api/result-cleaning/workflows/runs/{run["id"]}'
    request = {"request_id": str(uuid.uuid4()), "expected_revision": run["revision"]}
    with TestClient(app) as client:
        assert client.get(base).json()["keyword_refresh_needed"]
        assert client.post(base + '/refresh-keywords', json=request).status_code == 403
        assert client.post(base + f'/refresh-keywords/{uuid.uuid4()}/cancel', json={}).status_code == 403
        user["categories"].add("ai")
        result = client.post(base + '/refresh-keywords', json=request)
        assert result.status_code == 200, result.text
        for _ in range(200):
            result = client.get(base).json()
            if result.get("keyword_refresh", {}).get("status") not in refresh.ACTIVE:
                break
            time.sleep(.02)
        assert result["keyword_refresh"]["status"] == "complete", result
        assert client.post(base + '/refresh-keywords', json=request).json()["revision"] == result["revision"]
        assert client.post(base + '/refresh-keywords', json={**request, "request_id": str(uuid.uuid4())}).status_code == 409
        assert client.get('/api/result-cleaning/workflows/runs/' + str(uuid.uuid4())).status_code == 404
    with pytest.raises((FileNotFoundError, PermissionError)):
        flow.get_run("other-user", run["id"])


def test_revoked_permission_aborts_refresh_without_publication(local, model, monkeypatch):
    _, run = legacy_run(local)
    monkeypatch.setattr(refresh, "launch", lambda *_: None)
    current = asyncio.run(refresh.start(OWNER, run["id"], run["revision"], str(uuid.uuid4())))
    monkeypatch.setattr(flow.legacy, "allowed", lambda *_: False)
    refresh._execute(OWNER, current["keyword_refresh"]["id"], __import__('threading').Event())
    result = flow.get_run(OWNER, run["id"])
    assert result["keyword_refresh"]["status"] == "failed" and "权限" in result["keyword_refresh"]["message"]
    assert result.get("working_snapshot") is None
