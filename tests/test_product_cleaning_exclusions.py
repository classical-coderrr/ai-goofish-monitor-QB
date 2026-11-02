"""商品清理排除词同步：只使用隔离任务、文件及离线模型。"""

import asyncio
import ast
import concurrent.futures
import copy
import uuid
from pathlib import Path
from typing import Optional

import pytest

from src import duplicate_review_jobs as jobs
from src import duplicate_review_tasks as tasks
from src import product_cleaning as flow
from src import product_cleaning_exclusions as sync
from src import product_cleaning_keywords as keywords
from src.storage.upstream_local import mutate_local_task_config
from tests.test_duplicate_review import local, product, OWNER
from tests.test_product_cleaning import model, configure, start, with_finance


def edit(storage, change):
    def update(values):
        change(values)
        return None, True
    mutate_local_task_config(storage._get_config_path(), update)


def prepare(local):
    storage, _, save = local
    save(*(with_finance(product(i, "工厂直销运动鞋"), profit=0) for i in (1, 2)))
    task = configure()[0]
    return storage, task, start()


def clean(run, task, *, enabled=True, request_id=None, word="工厂直销"):
    async def execute():
        operation = await keywords.start(OWNER, run["id"], task["key"], word, run["revision"],
            request_id or str(uuid.uuid4()), "隔离审核员", sync_exclude_keywords=enabled)
        await asyncio.gather(*list(jobs._tasks))
        return keywords.get_operation(OWNER, run["id"], operation["id"])
    return asyncio.run(execute())


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("switch", [True, False])
def test_confirm_appends_only_when_selected_preserving_switch_and_running(local, model, enabled, switch):
    storage, task, run = prepare(local)
    edit(storage, lambda values: values[0].update(exclude_keywords_enabled=switch, is_running=True, process_pid=12345))
    before = storage.get_tasks(OWNER)
    request_id = str(uuid.uuid4())
    operation = clean(run, task, enabled=enabled, request_id=request_id)
    assert operation["status"] == "complete", operation
    assert operation["library_saved"] and operation["deletion"]["deleted_records"] == 2
    after = storage.get_tasks(OWNER)
    expected = copy.deepcopy(before)
    if enabled:
        expected[0]["exclude_keywords"].append("工厂直销")
        assert operation["exclude_keyword_sync"]["status"] == "succeeded"
        assert operation["exclude_keyword_sync"]["enabled"] is switch
        assert "下次启动" in operation["exclude_keyword_sync"]["message"] if switch else "仍未启用" in operation["exclude_keyword_sync"]["message"]
    else:
        assert operation["exclude_keyword_sync"]["status"] == "not_requested"
    assert after == expected and not model
    assert clean(run, task, enabled=enabled, request_id=request_id)["id"] == operation["id"]
    assert storage.get_tasks(OWNER) == expected
    with pytest.raises(flow.cleaning.CleaningConflict):
        clean(run, task, enabled=not enabled, request_id=request_id)


def test_stable_identity_rename_reorder_and_no_name_fallback(local, model):
    storage, task, _ = prepare(local)
    edit(storage, lambda values: (values[0].update(task_name="更名鞋子任务", id=99), values.reverse()))
    result = tasks.append_preserving_switch(storage, OWNER, task["key"], "工厂直销")
    assert result["status"] == "succeeded" and result["task_name"] == "更名鞋子任务"
    edit(storage, lambda values: values.__setitem__(1, {"task_name": "更名鞋子任务", "stable_task_id": str(uuid.uuid4()), "exclude_keywords": ["替代任务"]}))
    before = storage._get_config_path().read_bytes()
    assert tasks.append_preserving_switch(storage, OWNER, task["key"], "工厂直销")["status"] == "conflict"
    assert storage._get_config_path().read_bytes() == before


def test_concurrent_append_preserves_unknown_fields_and_normalized_dedup(local, model):
    storage, task, _ = prepare(local)
    edit(storage, lambda values: values[0].update(exclude_keywords=["旧词", "Ｎｉｋｅ"], is_running=True))
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda word: tasks.append_preserving_switch(storage, OWNER, task["key"], word), ["nike", "原厂", "工厂直销", "原厂"]))
    value = storage.get_tasks(OWNER)[0]
    assert value["exclude_keywords"][0:2] == ["旧词", "Ｎｉｋｅ"]
    assert set(value["exclude_keywords"][2:]) == {"原厂", "工厂直销"}
    assert value["未知扩展"] == {"keep": 1} and value["is_running"]
    assert not value["exclude_keywords_enabled"]


def test_failed_sync_does_not_repeat_deletion_and_retry_is_idempotent(local, model, monkeypatch):
    storage, task, run = prepare(local)
    original = tasks.append_preserving_switch
    calls = []
    def fail(*args):
        calls.append(1)
        raise OSError("隔离同步写入失败")
    monkeypatch.setattr(tasks, "append_preserving_switch", fail)
    operation = clean(run, task)
    assert operation["status"] == "complete" and operation["exclude_keyword_sync"]["status"] == "unknown"
    assert operation["library_saved"] and operation["deletion"]["deleted_records"] == 2
    deletion_before = copy.deepcopy(operation["deletion"])
    monkeypatch.setattr(tasks, "append_preserving_switch", original)
    request_id = str(uuid.uuid4())
    receipt = sync.synchronize(OWNER, run["id"], operation["id"], retry_id=request_id)
    assert receipt["status"] == "succeeded" and receipt["added"]
    assert sync.synchronize(OWNER, run["id"], operation["id"], retry_id=request_id) == receipt
    assert keywords.get_operation(OWNER, run["id"], operation["id"])["deletion"] == deletion_before
    assert storage.get_tasks(OWNER)[0]["exclude_keywords"] == ["旧词", "工厂直销"]
    assert len(calls) == 1


def test_permission_checked_before_creation_and_again_before_sync(local, model, monkeypatch):
    storage, task, run = prepare(local)
    monkeypatch.setattr(sync, "allowed", lambda owner: False)
    with pytest.raises(PermissionError):
        clean(run, task)
    assert not keywords.operations(OWNER, flow.get_record(OWNER, run["id"]))
    checks = iter([True, False])
    monkeypatch.setattr(sync, "allowed", lambda owner: next(checks))
    operation = clean(run, task)
    assert operation["status"] == "complete" and operation["exclude_keyword_sync"]["status"] == "failed"
    assert "权限" in operation["exclude_keyword_sync"]["message"]
    assert storage.get_tasks(OWNER)[0]["exclude_keywords"] == ["旧词"]


def test_interrupt_receipt_is_read_only_and_only_explicit_retry_syncs(local, model):
    storage, task, run = prepare(local)
    operation = clean(run, task, enabled=False)
    jobs.patch(OWNER, operation["id"], sync_exclude_keywords=True, exclude_keyword_sync={"status": "applying", "message": "模拟中断"})
    before = storage._get_config_path().read_bytes()
    result = keywords.get_operation(OWNER, run["id"], operation["id"])
    assert result["exclude_keyword_sync"]["status"] == "unknown"
    assert storage._get_config_path().read_bytes() == before
    assert sync.synchronize(OWNER, run["id"], operation["id"], retry_id=str(uuid.uuid4()))["status"] == "succeeded"


def test_cancel_before_confirm_never_imports(local, model, monkeypatch):
    storage, task, run = prepare(local)
    monkeypatch.setattr(flow, "launch", lambda *_: None)
    async def create():
        return await keywords.start(OWNER, run["id"], task["key"], "工厂直销", run["revision"], str(uuid.uuid4()), "隔离审核员", True)
    operation = asyncio.run(create())
    keywords.cancel(OWNER, run["id"], operation["id"])
    with pytest.raises(flow.cleaning.CleaningConflict):
        sync.synchronize(OWNER, run["id"], operation["id"], retry_id=str(uuid.uuid4()))
    assert storage.get_tasks(OWNER)[0]["exclude_keywords"] == ["旧词"]


def test_route_permissions_and_old_payload_default():
    from src.web.product_cleaning import KeywordCleanupInput
    payload = KeywordCleanupInput(request_id=str(uuid.uuid4()), expected_revision=0, task_key=str(uuid.uuid4()), word="原厂")
    assert payload.sync_exclude_keywords is False


def test_edited_long_word_is_synced_with_original_literal_rule(local, model):
    storage, _, save = local
    word = "原厂专属定制长词"
    save(*(with_finance(product(i, word + "运动鞋"), profit=0) for i in (1, 2)))
    task = configure()[0]
    operation = clean(start(), task, word=word)
    assert operation["status"] == "complete" and operation["exclude_keyword_sync"]["status"] == "succeeded"
    assert word in storage.get_tasks(OWNER)[0]["exclude_keywords"]


def test_http_sync_permissions_and_retry_do_not_redelete(local, model, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.web import product_cleaning as api
    from src.web import result_cleaning as permissions
    from src.web.user_manager import get_current_user_required
    storage, task, run = prepare(local)
    operation = clean(run, task, enabled=False)
    jobs.patch(OWNER, operation["id"], sync_exclude_keywords=True, exclude_keyword_sync={"status": "failed", "message": "隔离失败"})
    current = {"username": "隔离审核人", "categories": {"results", "ai"}}
    monkeypatch.setattr(permissions, "can_access_page", lambda user, page: page in user["categories"])
    monkeypatch.setattr(permissions, "has_category", lambda user, category: category in user["categories"])
    monkeypatch.setattr(api, "has_category", lambda user, category: category in user["categories"])
    monkeypatch.setattr(permissions, "is_multi_user_mode", lambda: False)
    app = FastAPI(); app.include_router(api.router)
    app.dependency_overrides[get_current_user_required] = lambda: current
    base = f'/api/result-cleaning/workflows/runs/{run["id"]}/keyword-cleanups'
    with TestClient(app) as client:
        assert client.get('/api/result-cleaning/workflows/settings').json()["can_manage_tasks"] is False
        assert client.post(base, json={"request_id": str(uuid.uuid4()), "task_key": task["key"], "word": "工厂直销",
            "expected_revision": run["revision"], "sync_exclude_keywords": True}).status_code == 403
        endpoint = base + f'/{operation["id"]}/sync-exclusions'
        request = {"request_id": str(uuid.uuid4())}
        assert client.post(endpoint, json=request).status_code == 403
        current["categories"].add("tasks")
        result = client.post(endpoint, json=request)
        assert result.status_code == 200 and result.json()["status"] == "succeeded", result.text
        assert client.post(endpoint, json=request).json() == result.json()
        assert client.get('/api/result-cleaning/workflows/settings').json()["can_manage_tasks"] is True
    assert storage.get_tasks(OWNER)[0]["exclude_keywords"] == ["旧词", "工厂直销"]
    assert keywords.get_operation(OWNER, run["id"], operation["id"])["deletion"] == operation["deletion"]


def test_synced_word_still_obeys_financial_protection(local, model):
    storage, path, save = local
    save(with_finance(product(1, "工厂直销运动鞋"), profit=0),
         with_finance(product(2, "工厂直销运动鞋"), profit=10000), product(3, "工厂直销运动鞋"))
    task = configure()[0]
    operation = clean(start(), task)
    assert operation["status"] == "complete" and operation["deletion"]["deleted_records"] == 1
    assert operation["summary"]["financial_counts"] == {"total": 3, "eligible": 1, "protected": 1, "pending": 1}
    assert operation["exclude_keyword_sync"]["status"] == "succeeded"
    assert '"商品ID": "2"' in path.read_text(encoding="utf-8")
    assert storage.get_tasks(OWNER)[0]["exclude_keywords_enabled"] is False


def test_sync_success_does_not_allow_delete_when_archive_fails(local, model, monkeypatch):
    from src import product_cleaning_reports as reports
    storage, task, run = prepare(local)
    path = local[1]; before = path.read_bytes()
    def fail(*_args, **_kwargs):
        raise OSError("隔离清理报表失败")
    monkeypatch.setattr(reports, "export_run", fail)
    operation = clean(run, task)
    assert operation["status"] == "failed" and operation["library_saved"]
    assert operation["exclude_keyword_sync"]["status"] == "succeeded"
    assert path.read_bytes() == before
    assert storage.get_tasks(OWNER)[0]["exclude_keywords"] == ["旧词", "工厂直销"]


def test_runtime_status_callback_never_writes_stale_task_filters():
    # 真实函数隔离运行，避免导入采集器时替换测试进程的标准输出。
    path = Path(__file__).resolve().parents[1] / "src/web/task_manager.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    callback = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "_update_storage_task_running_status")
    class Storage:
        latest = {"task_name": "鞋子", "exclude_keywords": ["旧词"], "is_running": True}
        def get_task_by_name(self, *_args, **_kwargs):
            stale = copy.deepcopy(self.latest)
            self.latest["exclude_keywords"].append("并发追加词")
            return stale
        def save_task(self, payload, **_kwargs):
            assert set(payload) == {"task_name", "is_running", "process_pid"}
            self.latest.update(payload)
    storage = Storage()
    namespace = {"Optional": Optional, "get_storage": lambda: storage}
    exec(compile(ast.Module(body=[callback], type_ignores=[]), str(path), "exec"), namespace)
    asyncio.run(namespace[callback.name]("owner", "鞋子", False))
    assert storage.latest["exclude_keywords"] == ["旧词", "并发追加词"]
    assert storage.latest["is_running"] is False and storage.latest["process_pid"] is None
