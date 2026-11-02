"""统一商品清理报表的合成数据验收，不读取真实结果或调用模型。"""

import copy
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from openpyxl import load_workbook

from src import data_tables
from src import duplicate_review_jobs as jobs
from src import product_cleaning_reports as reports
from src import result_cleaning as cleaning
from src.storage.local_adapter import LocalStorageAdapter

OWNER = "local_admin"


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    storage = LocalStorageAdapter(str(tmp_path))
    monkeypatch.setattr(jobs, "get_storage", lambda: storage)
    monkeypatch.setattr(data_tables, "get_storage", lambda: storage)
    monkeypatch.setenv("ENCRYPTION_MASTER_KEY", "unified-report-isolated-test-key")
    return storage


def library():
    return {"name": "运动鞋", "revision": 1, "words": {"w": {"id": "w", "word": "原厂复刻", "status": "enabled",
        "first_confirmed_at": "2026-10-22T09:00:00+08:00", "last_seen_at": "2026-10-22T09:30:00+08:00",
        "hit_ids": ["a", "b", "a"], "example": "=商品原厂复刻", "example_link": "https://example.test/item?id=a"},
        "ignored": {"id": "ignored", "word": "通用鞋款", "status": "ignored"}}}


def payload():
    return {"created_at": "2026-10-22T09:30:00+08:00", "tasks": [{"key": "task1", "name": "运动鞋"}],
        "terms": [{"task_key": "task1", "id": "word1", "word": "原厂复刻", "hit_ids": ["a", "b"], "total": 3,
            "coverage": 66.67, "status": "confirmed", "example": "商品原厂复刻", "hint": "重复宣传文案"}],
        "groups": [{"task_key": "task1", "number": 1, "size": 2, "members": ["a", "b"], "scores": {"a": 100, "b": 80},
            "representative_id": "a", "mode": "title", "documents": [
                {"item_id": "a", "title": "=商品原厂复刻", "description": "共同商品文案", "link": "https://example.test/a"},
                {"item_id": "b", "title": "商品原厂复刻", "description": "共同商品文案", "link": "https://example.test/b"}],
            "keywords": [{"word": "原厂复刻", "hit_count": 2, "coverage": 100, "example_id": "a", "example": "商品原厂复刻"}]}],
        "outcomes": [{"task_key": "task1", "item_id": "c", "title": "运动鞋", "description": "蓝色", "link": "https://example.test/c",
            "conclusion": "related", "reason": "profit", "action": "delete", "message": "差价低于门槛", "profit_cents": 123,
            "sales": {"7": 0, "30": 1}, "evidence": [{"field": "title", "quote": "运动鞋"}]}]}


def listing():
    return data_tables.list_tables(OWNER, "product_cleaning", "", "", None, None, 1, 100)


def test_library_stable_entry_versions_and_deduplication(storage):
    first = reports.export_library(OWNER, "task1", library())
    old_path, _ = reports.download_library(OWNER, "task1")
    old_bytes = old_path.read_bytes()
    again = reports.export_library(OWNER, "task1", {**library(), "revision": 2})
    assert first == again
    changed = library()
    changed["name"] = "任务已更名"
    changed["words"]["w"].update(status="paused", hit_ids=["a", "b", "c"])
    second = reports.export_library(OWNER, "task1", changed)
    assert second["table_id"] == first["table_id"] and second["version"] != first["version"]
    assert old_path.read_bytes() == old_bytes
    assert reports.download_library(OWNER, "task1", first["version"])[0] == old_path
    versions = reports.library_versions(OWNER, "task1")
    assert len(versions) == 2 and versions[0]["current"]
    assert listing()["total_items"] == 1
    assert listing()["items"][0]["version"] == second["version"]
    historical = data_tables.preview(OWNER, versions[1]["table_id"], 1)
    assert historical["rows"][0][4] == 2
    assert historical["rows"][0][5] == "=商品原厂复刻"
    assert historical["rows"][0][-1] == "已启用"
    assert data_tables.preview(OWNER, second["table_id"], 1)["rows"][0][-1] == "已暂停"


def test_empty_library_and_user_isolation(storage):
    empty = reports.export_library(OWNER, "empty", {"name": "空词表", "words": {}})
    assert empty["rows"] == 0
    assert data_tables.preview(OWNER, empty["table_id"], 1)["headers"] == reports.LIBRARY_HEADERS
    assert data_tables.preview(OWNER, empty["table_id"], 1)["rows"] == []
    with pytest.raises((FileNotFoundError, PermissionError)):
        data_tables.get_record("other-user", empty["table_id"])
    with pytest.raises((FileNotFoundError, PermissionError)):
        reports.download_library("other-user", "empty")
    with pytest.raises(PermissionError):
        reports.library_versions("other-user", "empty")


def test_complete_run_single_sheet_links_and_formulas(storage):
    run_id = str(uuid.uuid4())
    report = reports.export_run(OWNER, run_id, payload())
    assert report["rows"] == 5
    path, filename = reports.download_run(OWNER, run_id)
    assert filename.startswith("商品清理_20261022_093000_")
    original = path.read_bytes()
    assert reports.export_run(OWNER, run_id, payload()) == report
    assert path.read_bytes() == original
    book = load_workbook(path, data_only=False)
    try:
        sheet = book.active
        assert len(book.worksheets) == 1 and sheet.freeze_panes == "A2" and sheet.auto_filter.ref == "A1:X6"
        assert sheet["I3"].data_type == "s" and sheet["I3"].value == "=商品原厂复刻"
        assert sheet["K3"].hyperlink.target == "https://example.test/a"
        assert sheet["S6"].value == 1.23 and sheet["S6"].number_format == "0.00"
        assert sheet["T6"].value == 0 and sheet["U6"].value == 1 and sheet["V6"].value is None
        assert sheet["W6"].value == "归档后删除"
    finally:
        book.close()
    edited = payload()
    edited["outcomes"][0]["message"] = "改变判定"
    with pytest.raises(cleaning.CleaningConflict):
        reports.export_run(OWNER, run_id, edited)
    assert path.read_bytes() == original


def test_registration_failure_retry_keeps_original_file(storage, monkeypatch):
    register = data_tables.register
    monkeypatch.setattr(data_tables, "register", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("模拟登记失败")))
    run_id = str(uuid.uuid4())
    with pytest.raises(OSError, match="登记失败"):
        reports.export_run(OWNER, run_id, payload())
    path, _ = reports.download_run(OWNER, run_id)
    original = path.read_bytes()
    monkeypatch.setattr(data_tables, "register", register)
    result = reports.export_run(OWNER, run_id, payload())
    assert path.read_bytes() == original and data_tables.get_record(OWNER, result["table_id"])


def test_missing_and_modified_files_keep_history(storage):
    exported = reports.export_library(OWNER, "task1", library())
    path, _ = reports.download_library(OWNER, "task1")
    original = path.read_bytes()
    path.unlink()
    assert listing()["items"][0]["status"] == "missing"
    with pytest.raises(FileNotFoundError, match="文件缺失"):
        reports.export_library(OWNER, "task1", library())
    assert len(reports.library_versions(OWNER, "task1")) == 1
    path.write_bytes(original + b"changed")
    with pytest.raises(ValueError, match="发生变化"):
        data_tables.download(OWNER, exported["table_id"])


@pytest.mark.parametrize("kind", ["rows", "columns", "cell", "control"])
def test_excel_limits_abort_without_registering(storage, monkeypatch, kind):
    run_id = str(uuid.uuid4())
    value = payload()
    if kind == "rows":
        monkeypatch.setattr(reports, "MAX_ROWS", 4)
    elif kind == "columns":
        monkeypatch.setattr(reports, "MAX_COLUMNS", 2)
    else:
        value["outcomes"][0]["description"] = "文" * 32768 if kind == "cell" else "不应丢失\x01字符"
    with pytest.raises(ValueError, match="Excel"):
        reports.export_run(OWNER, run_id, value)
    assert not reports._workflow(OWNER).get("reports")
    assert not list(jobs.directory(OWNER).rglob("*.xlsx"))


def test_preview_pagination_and_task_separation(storage):
    left = library()
    left["words"] = {str(i): {**copy.deepcopy(left["words"]["w"]), "id": str(i), "word": "词条" + str(i)} for i in range(105)}
    first = reports.export_library(OWNER, "task1", left)
    second = reports.export_library(OWNER, "task2", library())
    assert first["table_id"] != second["table_id"]
    preview = data_tables.preview(OWNER, first["table_id"], 2)
    assert preview["page_size"] == 100 and len(preview["rows"]) == 5 and preview["total_items"] == 105
    assert listing()["total_items"] == 2


def test_concurrent_library_exports_share_one_file_and_entry(storage):
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: reports.export_library(OWNER, "task1", library()), range(2)))
    assert results[0] == results[1]
    assert len(reports.library_versions(OWNER, "task1")) == 1
    assert len(list(jobs.directory(OWNER).rglob("*.xlsx"))) == 1


def test_current_metadata_not_overridden_by_stale_index(storage, monkeypatch):
    first = reports.export_library(OWNER, "task1", library())
    changed = library()
    changed["words"]["w"]["status"] = "removed"
    monkeypatch.setattr(data_tables, "register", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("登记失败")))
    with pytest.raises(OSError):
        reports.export_library(OWNER, "task1", changed)
    # 已保存的真实版本仍可下载；旧目录缓存不能覆盖文件身份或版本。
    preview = data_tables.preview(OWNER, first["table_id"], 1)
    assert preview["table"]["version"] != first["version"]
    assert preview["rows"][0][-1] == "已移除"
