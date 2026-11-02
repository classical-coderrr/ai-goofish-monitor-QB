"""本轮待处理商品手动删除：固定范围、归档、安全边界与回执。"""

import asyncio
import json
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import data_tables
from src import duplicate_review_jobs as jobs
from src import product_cleaning as flow
from src import product_cleaning_pending as pending
from src import product_cleaning_reports as reports
from src import product_organize_deletion as deletion
from src import result_cleaning as cleaning
from src.web import product_cleaning as api
from src.web import result_cleaning as permissions
from src.web.user_manager import get_current_user_required
from tests.test_duplicate_review import local, product, OWNER
from tests.test_product_cleaning import model, configure, start, proceed, goods, saved_ids, with_finance


def ready(local):
    _, _, save = local
    save(*goods())
    task = configure()[0]
    run = start()
    return task, proceed(run) if run["status"] == "awaiting_keywords" else run


def selection(run, ids=None, all_matching=False, excluded_ids=None, task_key=""):
    return {"task_key": task_key, "selected_ids": ids or [], "all_matching": all_matching,
            "excluded_ids": excluded_ids or [], "expected_revision": run["revision"]}


def remove(run, chosen, request_id=None, preview=None):
    preview = preview or pending.preview(OWNER, run["id"], **chosen)
    async def execute():
        operation = await pending.start(OWNER, run["id"], **chosen, preview_token=preview["preview_token"],
                                        request_id=request_id or str(uuid.uuid4()), actor="人工审核员")
        await asyncio.gather(*list(jobs._tasks))
        return pending.get_operation(OWNER, run["id"], operation["id"])
    return asyncio.run(execute())


def test_single_pending_delete_archives_originals_updates_counts_and_keeps_history(local, model, monkeypatch):
    _, path, _ = local
    task, run = ready(local)
    old_report = data_tables.download(OWNER, run["export"]["table_id"])[0].read_bytes()
    rows = flow.result_page(OWNER, run["id"], "pending")["items"]
    assert [row["item_id"] for row in rows] == ["6"]
    chosen = selection(run, [rows[0]["selection_id"]])
    checked = pending.preview(OWNER, run["id"], **chosen)
    assert checked["products"] == checked["records"] == 1
    original = deletion._local_delete
    def verify(targets, **kwargs):
        operation = next(row for row in jobs.state(OWNER)["jobs"].values() if row.get("operation_type") == "pending_delete")
        archive = flow.read_payload(OWNER, operation["id"], "deletion-archive.json")
        assert [ref["item_id"] for ref in archive["raw_records"]] == ["6"]
        assert data_tables.download(OWNER, archive["export"]["table_id"])[0].is_file()
        assert archive["outcomes"][0]["reason"] == "manual_pending"
        return original(targets, **kwargs)
    monkeypatch.setattr(deletion, "_local_delete", verify)
    operation = remove(run, chosen, preview=checked)
    assert operation["status"] == "complete", operation
    assert operation["deletion"]["deleted_records"] == 1
    assert saved_ids(path) == {"4"}
    current = flow.get_run(OWNER, run["id"])
    assert current["summary"]["pending"] == 0 and current["summary"]["retained"] == 1
    assert current["deletion"]["deleted_records"] == 5
    assert current["result_cleanup"]["id"] == operation["id"]
    assert flow.result_page(OWNER, run["id"], "pending")["total_items"] == 0
    assert flow.result_page(OWNER, run["id"], "deleted")["total_items"] == 5
    assert data_tables.download(OWNER, run["export"]["table_id"])[0].read_bytes() == old_report
    assert len(flow.history(OWNER)["items"]) == 1


def test_cross_page_selection_exceptions_manual_sources_and_task_scope(local, model):
    _, path, save = local
    rows = [product(i, "未知", "", manual=bool(i % 2)) for i in range(125)]
    save(*rows, product(0, "未知", task="未选任务"))
    task = configure()[0]
    run = start()
    if run["status"] == "awaiting_keywords":
        run = proceed(run)
    listed = flow.result_page(OWNER, run["id"], "pending", task["key"], page=2, limit=100)
    assert listed["total_items"] == 125 and len(listed["items"]) == 25
    chosen = selection(run, all_matching=True, excluded_ids=[listed["items"][0]["selection_id"]], task_key=task["key"])
    request = str(uuid.uuid4()); checked = pending.preview(OWNER, run["id"], **chosen)
    later_page = pending.preview(OWNER, run["id"], **chosen, page=5, limit=30)
    assert later_page["preview_token"] == checked["preview_token"] and len(later_page["items"]) == 4
    calls_before = len(model)
    operation = remove(run, chosen, request, checked)
    assert operation["deletion"]["deleted_records"] == 124
    assert remove(run, chosen, request, checked)["id"] == operation["id"]
    remaining = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(remaining) == 2 and any(row["任务名称"] == "未选任务" for row in remaining)
    assert flow.result_page(OWNER, run["id"], "pending")["total_items"] == 1
    assert len(model) == calls_before  # 人工删除本身不调用模型。


@pytest.mark.parametrize("failure", ["export", "archive", "registration"])
def test_archive_failure_never_deletes_pending(local, model, monkeypatch, failure):
    _, path, _ = local
    _, run = ready(local)
    before = path.read_bytes()
    def fail(*args, **kwargs):
        raise ValueError("隔离归档失败")
    if failure == "export":
        monkeypatch.setattr(reports, "export_run", fail)
    elif failure == "archive":
        original = flow.write_payload
        def write(owner, identity, name, value):
            if name == "deletion-archive.json":
                fail()
            return original(owner, identity, name, value)
        monkeypatch.setattr(flow, "write_payload", write)
    else:
        monkeypatch.setattr(data_tables, "register", fail)
    operation = remove(run, selection(run, all_matching=True))
    assert operation["status"] == "failed" and path.read_bytes() == before
    assert flow.result_page(OWNER, run["id"], "pending")["total_items"] == 1


def test_changed_record_new_sources_and_new_goods_not_deleted(local, model, monkeypatch):
    _, path, save = local
    _, run = ready(local)
    original = flow.archive_and_export
    def change(*args):
        original(*args)
        current = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        current[-1]["商品信息"]["商品描述"] = "归档后更新"
        save(*current, product("new", "未知新商品"), product(6, "未知", task="其他任务"))
    monkeypatch.setattr(flow, "archive_and_export", change)
    operation = remove(run, selection(run, all_matching=True))
    assert operation["deletion"]["deleted_records"] == 0
    assert len(operation["deletion"]["errors"]) == 1
    assert {"4", "6", "new"} == saved_ids(path)
    assert flow.result_page(OWNER, run["id"], "pending")["total_items"] == 1
    monkeypatch.setattr(flow, "archive_and_export", original)
    current = flow.get_run(OWNER, run["id"])
    retried = remove(current, selection(current, all_matching=True))
    assert retried["deletion"]["deleted_records"] == 1
    assert not flow.result_page(OWNER, run["id"], "pending")["items"]
    assert "new" in saved_ids(path)


def test_reject_retained_deleted_stale_revision_token_and_foreign_owner(local, model):
    _, run = ready(local)
    retained = flow.result_page(OWNER, run["id"], "retained")["items"][0]
    with pytest.raises(cleaning.CleaningConflict):
        pending.preview(OWNER, run["id"], **selection(run, [retained["selection_id"]]))
    with pytest.raises(cleaning.CleaningConflict):
        pending.preview(OWNER, run["id"], **{**selection(run, all_matching=True), "expected_revision": 999})
    with pytest.raises(ValueError):
        pending.preview(OWNER, run["id"], **selection(run))
    with pytest.raises((FileNotFoundError, PermissionError)):
        pending.preview("other-user", run["id"], **selection(run, all_matching=True))
    with pytest.raises(cleaning.CleaningConflict, match="预览"):
        asyncio.run(pending.start(OWNER, run["id"], **selection(run, all_matching=True), preview_token="wrong",
                                  request_id=str(uuid.uuid4()), actor="测试"))


def test_cancel_before_delete_and_duplicate_claims(local, model, monkeypatch):
    _, path, _ = local
    _, run = ready(local)
    chosen = selection(run, all_matching=True)
    checked = pending.preview(OWNER, run["id"], **chosen)
    before = path.read_bytes()
    async def execute():
        request = str(uuid.uuid4())
        args = dict(**chosen, preview_token=checked["preview_token"], request_id=request, actor="审核员")
        first, same = await asyncio.gather(pending.start(OWNER, run["id"], **args), pending.start(OWNER, run["id"], **args))
        assert first["id"] == same["id"]
        # 占用及幂等校验不依赖模型进程。
        with pytest.raises(cleaning.CleaningConflict):
            await pending.start(OWNER, run["id"], **{**args, "request_id": str(uuid.uuid4())})
        pending.cancel(OWNER, run["id"], first["id"])
        await asyncio.gather(*list(jobs._tasks))
        return pending.get_operation(OWNER, run["id"], first["id"])
    original = flow.archive_and_export
    def cancel_at_archive(owner, identity, *args):
        original(owner, identity, *args)
        jobs.cancel(owner, identity)
    monkeypatch.setattr(flow, "archive_and_export", cancel_at_archive)
    operation = asyncio.run(execute())
    assert operation["status"] == "cancelled" and path.read_bytes() == before


def test_pending_deletion_api_permissions_and_status(local, model, monkeypatch):
    _, run = ready(local)
    app = FastAPI(); app.include_router(api.router)
    user = {"username": OWNER, "categories": {"results", "tasks"}}
    app.dependency_overrides[get_current_user_required] = lambda: user
    monkeypatch.setattr(permissions, "can_access_page", lambda user, page: page in user["categories"])
    monkeypatch.setattr(permissions, "has_category", lambda user, category: category in user["categories"])
    monkeypatch.setattr(permissions, "is_multi_user_mode", lambda: False)
    with TestClient(app) as client:
        base = f'/api/result-cleaning/workflows/runs/{run["id"]}/pending-deletions'
        chosen = selection(run, all_matching=True)
        response = client.post(base + "/preview", json=chosen)
        assert response.status_code == 200, response.text
        checked = response.json()
        user["categories"] = {"results"}
        assert client.post(base + "/preview", json=chosen).status_code == 403
        assert client.post(base, json={**chosen, "preview_token": checked["preview_token"], "request_id": str(uuid.uuid4())}).status_code == 403
        user["categories"] = {"results", "tasks"}
        request = str(uuid.uuid4())
        response = client.post(base, json={**chosen, "preview_token": checked["preview_token"], "request_id": request})
        assert response.status_code == 200, response.text
        # TestClient 的事件循环承载后台任务，查询得到可归属、可查询的操作。
        assert client.get(base + "/" + request).status_code == 200
        assert client.get(base + "/" + str(uuid.uuid4())).status_code == 404


def test_multiple_sources_product_count_and_partial_deletion_remain_pending(local, model, monkeypatch):
    _, path, save = local
    save(product(1, "未知待处理", manual=True))
    second = path.parent / "第二来源_full_data.jsonl"
    second.write_text(json.dumps(product(1, "未知待处理"), ensure_ascii=False) + "\n", encoding="utf-8")
    configure(); run = start()
    assert run["status"] == "complete"
    chosen = selection(run, all_matching=True)
    checked = pending.preview(OWNER, run["id"], **chosen)
    assert checked["products"] == 1 and checked["records"] == 2
    original = flow.archive_and_export
    def change(*args):
        original(*args)
        row = product(1, "未知待处理", "文案发生变化")
        second.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    monkeypatch.setattr(flow, "archive_and_export", change)
    operation = remove(run, chosen, preview=checked)
    assert operation["deletion"]["deleted_records"] == 1 and len(operation["deletion"]["errors"]) == 1
    assert not path.read_text(encoding="utf-8")
    assert flow.result_page(OWNER, run["id"], "pending")["total_items"] == 1
    assert flow.result_page(OWNER, run["id"], "deleted")["total_items"] == 0
    current = flow.get_run(OWNER, run["id"])
    refreshed = pending.preview(OWNER, run["id"], **selection(current, all_matching=True))
    assert refreshed["products"] == refreshed["records"] == 1  # 已有明确成功回执的来源不会重复进入清单。


def test_unknown_delete_blocks_new_operations_and_restart_keeps_receipts(local, model, monkeypatch):
    _, path, _ = local
    _, run = ready(local)
    before = path.read_bytes()
    def unknown(targets, **kwargs):
        return set(), {deletion._target_key(target): "原始删除结果未确认" for target in targets}, 0
    monkeypatch.setattr(deletion, "_local_delete", unknown)
    operation = remove(run, selection(run, all_matching=True))
    assert operation["status"] == "failed" and operation["needs_acknowledgement"]
    assert path.read_bytes() == before
    current = flow.get_run(OWNER, run["id"])
    with pytest.raises(cleaning.CleaningConflict, match="未知"):
        pending.preview(OWNER, run["id"], **selection(current, all_matching=True))
    monkeypatch.setattr(jobs, "RUNTIME_ID", "模拟重启")
    assert pending.get_operation(OWNER, run["id"], operation["id"])["deletion"] == operation["deletion"]
    assert flow.get_run(OWNER, run["id"])["summary"]["pending"] == 1


def test_removes_absent_original_without_deleting_newly_added_source(local, model, monkeypatch):
    _, path, _ = local
    _, run = ready(local)
    chosen = selection(run, all_matching=True)
    original = flow.archive_and_export
    new_source = path.parent / "新增来源_full_data.jsonl"
    def change(*args):
        original(*args)
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows if row["商品信息"]["商品ID"] != "6"), encoding="utf-8")
        new_source.write_text(json.dumps(product(6, "未知材质物品", "新来源"), ensure_ascii=False) + "\n", encoding="utf-8")
    monkeypatch.setattr(flow, "archive_and_export", change)
    operation = remove(run, chosen)
    assert operation["deletion"]["deleted_records"] == 0 and operation["deletion"]["already_absent_records"] == 1
    assert new_source.is_file() and new_source.read_text(encoding="utf-8")
    assert flow.result_page(OWNER, run["id"], "pending")["total_items"] == 0


def test_interrupted_operation_never_auto_resumes_deletion(local, model, monkeypatch):
    _, path, _ = local
    _, run = ready(local)
    before = path.read_bytes()
    chosen = selection(run, all_matching=True)
    checked = pending.preview(OWNER, run["id"], **chosen)
    launches = []
    monkeypatch.setattr(flow, "launch", lambda *args: launches.append(args))
    request = str(uuid.uuid4())
    async def claim():
        return await pending.start(OWNER, run["id"], **chosen, preview_token=checked["preview_token"],
                                   request_id=request, actor="审核员")
    operation = asyncio.run(claim())
    assert operation["status"] == "queued" and len(launches) == 1
    jobs.patch(OWNER, request, runtime_id="previous-process", created_at="2026-01-01T00:00:00+08:00")
    restored = pending.get_operation(OWNER, run["id"], request)
    assert restored["status"] == "interrupted" and restored["working_published"]
    assert asyncio.run(claim())["status"] == "interrupted" and len(launches) == 1
    assert path.read_bytes() == before
    assert pending.preview(OWNER, run["id"], **selection(flow.get_run(OWNER, run["id"]), all_matching=True))["products"] == 1


@pytest.mark.parametrize("all_matching", [False, True])
@pytest.mark.parametrize("change_kind", ["metadata", "text"])
def test_manually_delete_latest_record_after_old_batch_changed(local, model, all_matching, change_kind):
    _, path, save = local
    task, run = ready(local)
    old_snapshot = (jobs.directory(OWNER, run["id"]) / "snapshot.json").read_bytes()
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    current = next(row for row in rows if row["商品信息"]["商品ID"] == "6")
    current["商品信息"]["_dewu_comparison"] = {"status": "manual", "error": "后台补充了处理状态"}
    if change_kind == "text":
        current["商品信息"]["商品描述"] = "当前文案已经补充"
    current["公开信息浏览时间"] = "2026-10-23T12:00:00+08:00"
    save(*rows)
    item = flow.result_page(OWNER, run["id"], "pending")["items"][0]
    chosen = selection(run, all_matching=all_matching, ids=[] if all_matching else [item["selection_id"]])
    checked = pending.preview(OWNER, run["id"], **chosen)
    assert checked["changed_products"] == 1 and checked["items"][0]["current_versions"][0]["description"] == current["商品信息"]["商品描述"]
    operation = remove(run, chosen, preview=checked)
    assert operation["deletion"]["deleted_records"] == 1, operation
    archive = flow.read_payload(OWNER, operation["id"], "deletion-archive.json")
    assert archive["raw_records"][0]["record"] == current
    assert archive["outcomes"][0]["description"] == current["商品信息"]["商品描述"]
    assert (jobs.directory(OWNER, run["id"]) / "snapshot.json").read_bytes() == old_snapshot
    assert saved_ids(path) == {"4"} and not flow.result_page(OWNER, run["id"], "pending")["items"]


def test_changes_between_current_preview_and_confirmation_require_new_preview(local, model):
    _, path, save = local
    _, run = ready(local)
    chosen = selection(run, all_matching=True)
    checked = pending.preview(OWNER, run["id"], **chosen)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows[-1]["商品信息"]["商品描述"] = "预览后变了"
    save(*rows)
    with pytest.raises(cleaning.CleaningConflict, match="预览后"):
        remove(run, chosen, preview=checked)
    assert saved_ids(path) == {"4", "6"} and not flow.get_record(OWNER, run["id"]).get("result_operations")
    refreshed = pending.preview(OWNER, run["id"], **chosen)
    assert refreshed["preview_token"] != checked["preview_token"]
    assert remove(run, chosen, preview=refreshed)["deletion"]["deleted_records"] == 1


def test_updated_record_deletion_never_expands_to_new_source_or_other_task(local, model):
    _, path, save = local
    _, run = ready(local)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows[-1]["商品信息"]["商品描述"] = "当前待处理内容"
    save(*rows, product(6, "其他任务商品", task="其他任务"))
    new_source = path.parent / "本批新增来源_full_data.jsonl"
    new_source.write_text(json.dumps(product(6, "新来源商品"), ensure_ascii=False) + "\n", encoding="utf-8")
    checked = pending.preview(OWNER, run["id"], **selection(run, all_matching=True))
    assert checked["records"] == 1
    operation = remove(run, selection(run, all_matching=True), preview=checked)
    assert operation["deletion"]["deleted_records"] == 1 and new_source.read_text(encoding="utf-8")
    remaining = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert any(row["任务名称"] == "其他任务" and row["商品信息"]["商品ID"] == "6" for row in remaining)


def test_added_same_source_records_require_new_analysis_without_expanding_selection(local, model):
    _, path, save = local
    _, run = ready(local)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    save(*rows, product(6, "同来源新增记录"))
    with pytest.raises(cleaning.CleaningConflict, match="新增了记录"):
        pending.preview(OWNER, run["id"], **selection(run, all_matching=True))
    assert len(path.read_text(encoding="utf-8").splitlines()) == 3


def test_current_records_read_failure_never_creates_deletion_operation(local, model, monkeypatch):
    _, path, _ = local
    _, run = ready(local)
    before = path.read_bytes()
    original = cleaning.iter_rows
    def fail_read(owner):
        yield next(iter(original(owner)))
        raise OSError("隔离的原始记录读取失败")
    monkeypatch.setattr(cleaning, "iter_rows", fail_read)
    with pytest.raises(OSError):
        pending.preview(OWNER, run["id"], **selection(run, all_matching=True))
    assert path.read_bytes() == before and not flow.get_record(OWNER, run["id"]).get("result_operations")


def test_already_absent_at_preview_is_reconciled_without_deleting_other_goods(local, model):
    _, path, save = local
    _, run = ready(local)
    remaining = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                 if json.loads(line)["商品信息"]["商品ID"] != "6"]
    save(*remaining)
    chosen = selection(run, all_matching=True)
    checked = pending.preview(OWNER, run["id"], **chosen)
    assert checked["present_records"] == 0 and checked["absent_records"] == 1 and checked["items"][0]["absent_at_preview"]
    receipt = remove(run, chosen, preview=checked)["deletion"]
    assert receipt["deleted_records"] == 0 and receipt["already_absent_records"] == 1
    assert saved_ids(path) == {"4"} and not flow.result_page(OWNER, run["id"], "pending")["items"]


def test_unselected_record_changes_do_not_invalidate_current_preview(local, model):
    _, path, save = local
    _, run = ready(local)
    chosen = selection(run, all_matching=True)
    checked = pending.preview(OWNER, run["id"], **chosen)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows[0]["商品信息"]["商品描述"] = "未选择的保留商品正在更新"
    save(*rows)
    assert remove(run, chosen, preview=checked)["deletion"]["deleted_records"] == 1
    assert saved_ids(path) == {"4"}


def test_preview_financials_only_use_present_sources(local, model):
    _, path, save = local
    save(with_finance(product(1, "未知商品")))
    second = path.parent / "第二原始来源_full_data.jsonl"
    second.write_text(json.dumps(product(1, "未知商品", manual=True), ensure_ascii=False) + "\n", encoding="utf-8")
    configure(); run = start()
    assert run["status"] == "complete" and run["summary"]["pending"] == 1
    path.write_text("", encoding="utf-8")
    checked = pending.preview(OWNER, run["id"], **selection(run, all_matching=True))
    assert checked["present_records"] == checked["absent_records"] == 1
    assert checked["items"][0]["financial"]["status"] == "unknown"
