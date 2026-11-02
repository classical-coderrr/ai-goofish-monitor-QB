"""分组提词、永久防重及统一表格目录的隔离验收。"""

import asyncio
import copy
import hashlib
import json
import os
import threading
import uuid
from datetime import date, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from src import data_tables as tables
from src import group_keywords as common
from src import duplicate_review as review
from src import duplicate_review_jobs as jobs
from src import duplicate_review_exports as exports
from src import result_cleaning as cleaning
from src import result_cleaning_reports as reports
from src.web import duplicate_review as api
from src.web import data_tables as table_api
from tests.test_duplicate_review import local, product, document, completed, api_client, OWNER


def groups_data(count=2):
    return [product(f"{group}-{item}", f"{hashlib.sha256(str(group).encode()).hexdigest()}，工厂直销", manual=True)
            for group in range(count) for item in range(2)]


def extract_job(parent, selection=None, request_id=None):
    async def run():
        job = await jobs.start_job(OWNER, request_id or str(uuid.uuid4()), review.AnalysisOptions(), kind="group_keywords",
                                   parent=parent["id"], selection=selection or common.Selection(all_filtered=True), actor="提取员")
        await asyncio.gather(*list(jobs._tasks))
        return jobs.get_job(OWNER, job["id"])
    return asyncio.run(run())


def test_per_group_all_hits_no_cross_group_dedup_and_zero_rows():
    rows = [document(i, "工厂直销 red batch" if i < 5 else "甲 乙") for i in range(1, 7)]
    rows[3]["title"] = "工厂直销 infrared batch"
    rows[5]["title"] = "甲，乙"
    groups = [{"id": str(i) * 24, "number": i, "members": [str(2*i-1), str(2*i)], "group_key": str(i) * 64} for i in range(1, 4)]
    value = common.extract(rows, groups)
    matching = [row for row in value["group_keyword_rows"] if row["word"] == "工厂直销"]
    assert len(matching) == 2 and [row["group_number"] for row in matching] == [1, 2]
    assert all(row["coverage"] == 100 and row["hit_count"] == 2 for row in matching)
    assert not any(row["word"] == "工厂" for row in value["group_keyword_rows"])
    zero = value["group_keyword_rows"][-1]
    assert zero["word"] == "" and zero["message"] == "未发现共同关键词"
    assert value["extraction_groups"][-1]["keyword_count"] == 0
    by_id = {row["item_id"]: row for row in rows}
    for group in groups:
        for row in value["group_keyword_rows"]:
            if row["group_id"] == group["id"] and row["word"]:
                assert all(review.matches(by_id[item], [row["word"]]) for item in group["members"])


def test_permanent_same_member_set_despite_content_threshold_and_restart(local):
    _, path, save = local
    save(*groups_data())
    parent = completed()
    group = jobs.load_result(OWNER, parent["id"])["groups"][0]
    job = extract_job(parent, common.Selection(group_ids=[group["id"]]))
    assert job["status"] == "complete" and job["summary"]["group_count"] == 1
    first = jobs.group_page(OWNER, parent["id"], "all", 1, 100)["items"][0]
    assert first["extraction"]["status"] == "extracted"
    assert all(row["review_status"] == "pending" for row in review.catalog(OWNER))
    with pytest.raises(cleaning.CleaningConflict):
        extract_job(parent, common.Selection(group_ids=[group["id"]]))
    updated = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    for row in updated:
        if row["商品信息"]["商品ID"] in group["members"]:
            row["商品信息"]["商品标题"] = "完全改变文案但成员相同"
    save(*updated)
    new_parent = completed(options=review.AnalysisOptions(threshold=100))
    same = next(row for row in jobs.load_result(OWNER, new_parent["id"])["groups"] if set(row["members"]) == set(group["members"]))
    with pytest.raises(cleaning.CleaningConflict):
        extract_job(new_parent, common.Selection(group_ids=[same["id"]]))
    key = common.identity(OWNER, group["members"])
    assert common.lock_info(jobs.state(OWNER), key)["job_id"] == job["id"]
    # 成功记录不依赖原进程；新成员形成不同集合，可以再提取。
    save(*updated, product("new-member", "完全改变文案但成员相同"))
    latest = completed(options=review.AnalysisOptions(threshold=100))
    grown = next(row for row in jobs.load_result(OWNER, latest["id"])["groups"] if len(row["members"]) == 3)
    assert extract_job(latest, common.Selection(group_ids=[grown["id"]]))["status"] == "complete"


def test_full_selection_cross_pages_exclusion_and_changed_other_group(local):
    _, path, save = local
    rows = groups_data(23)
    save(*rows)
    parent = completed()
    groups = jobs.load_result(OWNER, parent["id"])["groups"]
    assert len(groups) == 23
    selected, excluded = groups[0], groups[-1]
    for row in rows:
        if row["商品信息"]["商品ID"] in excluded["members"]:
            row["商品信息"]["商品标题"] += "变化"
    save(*rows)
    first = extract_job(parent, common.Selection(group_ids=[selected["id"]]))
    assert first["status"] == "complete"
    rest = extract_job(parent, common.Selection(all_filtered=True, exclude_ids=[excluded["id"]]))
    assert rest["status"] == "complete" and rest["summary"]["group_count"] == 21
    assert len(common.result_page(OWNER, rest["id"], 1, 100)["groups"]) == 21
    assert jobs.group_page(OWNER, parent["id"], "all", 1, 10)["extractable_groups"] == 1
    with pytest.raises(cleaning.CleaningConflict, match="变化"):
        extract_job(parent, common.Selection(group_ids=[excluded["id"]]))


def test_concurrent_request_idempotency_and_cancel_releases(local, monkeypatch):
    _, _, save = local
    save(*groups_data(1))
    parent = completed()
    selection = common.Selection(all_filtered=True)
    async def race():
        identifiers = [str(uuid.uuid4()), str(uuid.uuid4())]
        outcomes = await asyncio.gather(*[jobs.start_job(OWNER, identity, review.AnalysisOptions(), kind="group_keywords", parent=parent["id"], selection=selection) for identity in identifiers], return_exceptions=True)
        await asyncio.gather(*list(jobs._tasks))
        assert sum(isinstance(value, dict) for value in outcomes) == 1
        return next(value for value in outcomes if isinstance(value, dict))
    first = asyncio.run(race())
    assert extract_job(parent, selection, first["id"])["id"] == first["id"]
    # 新的一组验证取消，不移除已有的永久成功记录。
    save(*groups_data(1), product("new", groups_data(1)[0]["商品信息"]["商品标题"]))
    second = completed()
    entered = threading.Event()
    original = common.extract
    def slow(documents, groups, progress):
        entered.set()
        while True:
            progress("等待取消验收", 0, 1)
            threading.Event().wait(.01)
    monkeypatch.setattr(common, "extract", slow)
    async def cancel():
        value = await jobs.start_job(OWNER, str(uuid.uuid4()), review.AnalysisOptions(), kind="group_keywords", parent=second["id"], selection=selection)
        for _ in range(200):
            if entered.is_set():
                break
            await asyncio.sleep(.01)
        jobs.cancel(OWNER, value["id"])
        await jobs.shutdown()
        assert jobs.get_job(OWNER, value["id"])["status"] == "cancelled"
        assert all(row["status"] == "complete" for row in jobs.state(OWNER)["group_extractions"].values())
    asyncio.run(cancel())
    monkeypatch.setattr(common, "extract", original)
    assert extract_job(second)["status"] == "complete"


def test_zero_keywords_is_success_and_export_retry_keeps_one_workbook(local, monkeypatch):
    _, _, save = local
    save(product(1, "甲 乙"), product(2, "甲，乙"))
    parent = completed()
    job = extract_job(parent)
    assert job["status"] == "complete" and job["summary"]["keyword_count"] == 0
    original = exports.workbook
    monkeypatch.setattr(exports, "workbook", lambda *args: (_ for _ in ()).throw(ValueError("模拟导出失败")))
    with pytest.raises(ValueError):
        common.export(OWNER, job["id"])
    with pytest.raises(cleaning.CleaningConflict):
        extract_job(parent)
    monkeypatch.setattr(exports, "workbook", original)
    first = common.export(OWNER, job["id"])
    second = common.export(OWNER, job["id"])
    assert first == second
    root = jobs.directory(OWNER, job["id"])
    assert len(list(root.glob("*.xlsx"))) == 1
    book = load_workbook(exports.download(OWNER, first["id"])[0])
    assert len(book.worksheets) == 1 and book.active.max_row == 2
    assert book.active["F2"].value is None and book.active["L2"].value == "未发现共同关键词"
    assert book.active.freeze_panes == "A2"
    book.close()
    # 原文件缺失也只从原结果恢复，不因当前商品变化重新提取。
    file_path, _ = exports.download(OWNER, first["id"])
    file_path.unlink()
    save(product(1, "后续变化"), product(2, "后续变化"))
    assert common.export(OWNER, job["id"]) == first
    assert len(list(root.glob("*.xlsx"))) == 1


def test_interrupted_group_job_releases_reservation_for_restart(local):
    _, _, save = local
    save(*groups_data(1))
    parent = completed()
    group = jobs.load_result(OWNER, parent["id"])["groups"][0]
    key = common.identity(OWNER, group["members"])
    job_id = str(uuid.uuid4())
    moment = (datetime.now(cleaning.BEIJING) - timedelta(minutes=2)).isoformat()
    def abandoned(state):
        state["jobs"][job_id] = {"id": job_id, "kind": "group_keywords", "status": "queued", "runtime_id": "old-process",
                                  "created_at": moment, "updated_at": moment}
        state.setdefault("group_extractions", {})[key] = {"job_id": job_id, "status": "reserved"}
    jobs.mutate(OWNER, abandoned)
    assert jobs.get_job(OWNER, job_id)["status"] == "interrupted"
    assert common.lock_info(jobs.state(OWNER), key)["status"] == "unextracted"
    assert extract_job(parent)["status"] == "complete"


def test_data_changed_during_extraction_releases_permanent_claim(local, monkeypatch):
    _, _, save = local
    rows = groups_data(1)
    save(*rows)
    parent = completed()
    original = common.extract
    def change(documents, groups, progress):
        value = original(documents, groups, progress)
        rows[0]["商品信息"]["商品描述"] = "执行中变化"
        save(*rows)
        return value
    monkeypatch.setattr(common, "extract", change)
    job = extract_job(parent)
    assert job["status"] == "failed" and not jobs.state(OWNER).get("group_extractions")
    with pytest.raises(cleaning.CleaningConflict):
        jobs.load_result(OWNER, job["id"])


def test_table_center_all_types_legacy_missing_and_actual_preview(local, monkeypatch):
    storage, _, save = local
    save(*groups_data(2))
    parent = completed()
    job = extract_job(parent)
    common_file = common.export(OWNER, job["id"])
    details = exports.export(OWNER, parent["id"], "groups")
    library = exports.export(OWNER, None, "library")
    monkeypatch.setattr(reports, "get_storage", lambda: storage)
    cleaning.save_rule(OWNER, cleaning.CleaningRule(min_profit="0", min_sales=0))
    batch = asyncio.run(reports.run_batch(OWNER, str(uuid.uuid4())))
    assert batch["status"] == "generated"
    listing = tables.list_tables(OWNER, "", "", "", None, None, 1, 20)
    assert {row["category"] for row in listing["items"]} == {"approved", "rejected", "review_details", "group_keywords", "keyword_library"}
    assert all(row["status"] == "available" for row in listing["items"])
    assert len(tables.list_tables(OWNER, "duplicates", "group_keywords", "", None, None, 1, 20)["items"]) == 1
    preview = tables.preview(OWNER, common_file["table_id"], 1)
    assert "共同关键词" in preview["headers"] and preview["total_items"] == len(jobs.load_result(OWNER, job["id"])["group_keyword_rows"])
    # 模拟旧登记：移除新索引及新增字段，用文件时间恢复，文件仍留原路径。
    def legacy(state):
        state.pop("data_tables", None)
        record = state["duplicate_review"]["exports"][details["id"]]
        for key in ("created_at", "rows", "kind"):
            record.pop(key, None)
    storage.mutate_result_cleaning_state(OWNER, legacy)
    detail_id = tables.table_id(OWNER, "duplicate", details["id"])
    old_path, _ = exports.download(OWNER, details["id"])
    os.utime(old_path, (1704067200, 1704067200))
    recovered = tables.describe(OWNER, tables.get_record(OWNER, detail_id), inspect_rows=True)
    assert recovered["time_source"] == "file_mtime" and recovered["rows"] == 4
    filtered = tables.list_tables(OWNER, "", "", "", date(2024, 1, 1), date(2024, 1, 1), 1, 20)
    assert filtered["items"][0]["time_source"] == "file_mtime"
    old_path.unlink()
    missing = tables.describe(OWNER, tables.get_record(OWNER, detail_id))
    assert missing["status"] == "missing"
    assert tables.get_record(OWNER, detail_id)["filename"]


def test_preview_pagination_literal_formula_and_empty_headers(local):
    _, _, save = local
    save(product(1), product(2))
    parent = completed()
    file = exports.export(OWNER, parent["id"], "groups")
    path, _ = exports.download(OWNER, file["id"])
    exports.workbook(path, ["中文", "公式字面量"], [[str(i), '=HYPERLINK("https://example.test")<script>'] for i in range(205)], "表")
    identity = tables.table_id(OWNER, "duplicate", file["id"])
    first, last = tables.preview(OWNER, identity, 1), tables.preview(OWNER, identity, 3)
    assert len(first["rows"]) == 100 and len(last["rows"]) == 5
    assert last["rows"][-1][0] == "204"
    assert first["rows"][0][1].startswith("=HYPERLINK") and first["headers"][0] == "中文"
    empty = exports.export(OWNER, None, "library")
    assert tables.preview(OWNER, tables.table_id(OWNER, "duplicate", empty["id"]), 1)["rows"] == []


def test_api_permissions_selection_validation_and_result_links(local, monkeypatch):
    _, _, save = local
    save(*groups_data(1))
    parent = completed()
    job = extract_job(parent)
    output = common.export(OWNER, job["id"])
    client = api_client(monkeypatch)
    client.app.include_router(table_api.router)
    assert client.get("/api/data-tables").json()["total_items"] == 1
    assert client.get(f"/api/data-tables/{output['table_id']}/preview").status_code == 200
    assert client.get(f"/api/data-tables/{uuid.uuid4()}/download").status_code == 404
    readonly = api_client(monkeypatch, {"results"})
    readonly.app.include_router(table_api.router)
    assert readonly.get("/api/data-tables").status_code == 200
    assert readonly.post("/api/result-cleaning/duplicates/group-keywords/jobs", json={"request_id": str(uuid.uuid4()), "parent_job": parent["id"], "selection": {"all_filtered": True}}).status_code == 403
    forbidden = api_client(monkeypatch, set())
    forbidden.app.include_router(table_api.router)
    assert forbidden.get("/api/data-tables").status_code == 403
    assert forbidden.get(f"/api/data-tables/{output['table_id']}/preview").status_code == 403
