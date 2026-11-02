"""关键词及重复组财务保护；合成隔离数据，不连接业务服务。"""

import json

import pytest

from src import data_tables
from src import dewu_comparison as comparison
from src import duplicate_review_jobs as jobs
from src import product_cleaning as flow
from src import product_cleaning_reports as reports
from src import product_cleaning_rules as rules
from src import product_organize_deletion as deletion
from tests.test_duplicate_review import local, product, OWNER
from tests.test_product_cleaning import configure, model, start, proceed, with_finance, saved_ids
from tests.test_product_cleaning_keywords import clean


def row(item, status="failed", title="共同关键词运动鞋"):
    value = product(item, title, "共同重复原文")
    if status == "unknown":
        return value
    return with_finance(value, profit=10000 if status == "passed" else 9999)


@pytest.mark.parametrize("statuses,expected", [(["failed", "passed"], "passed"),
    (["failed", "unknown"], "unknown"), (["failed", "failed"], "failed"), ([], "unknown")])
def test_aggregate_source_precedence(statuses, expected):
    records = [{"source": str(i), "record": row(i, status)} for i, status in enumerate(statuses)]
    actual = rules.financial_product(records, {"min_profit": "100", "sales_minimums": {"7": 10, "30": 50}})
    assert actual["status"] == expected
    assert len(actual["sources"]) == len(statuses)


def test_ranking_preview_archive_and_zero_delete_still_saves_word(local, model):
    _, path, save = local
    save(row(1, "passed"), product(2, "共同关键词运动鞋", "共同重复原文", manual=True))
    task = configure()[0]; run = start()
    counts = {"total": 2, "eligible": 0, "protected": 1, "pending": 1}
    preview = flow.preview(OWNER, run["id"], task["key"], "共同关键词")
    assert preview["financial_counts"] == counts
    assert {entry["financial"]["status"] for entry in preview["items"]} == {"passed", "unknown"}
    assert all(entry["financial_counts"] == counts for entry in flow.term_page(OWNER, run["id"], status="all")["items"])
    before = path.read_bytes()
    operation = clean(run, task, "共同关键词")
    assert operation["status"] == "complete", operation
    assert operation["summary"]["financial_counts"] == counts
    assert operation["deletion"]["deleted_records"] == 0 and path.read_bytes() == before
    assert not model
    assert flow.libraries(OWNER, task["key"])["items"][0]["word"] == "共同关键词"
    assert data_tables.download(OWNER, operation["export"]["table_id"])[0].is_file()
    exported_rows = data_tables.preview(OWNER, operation["export"]["table_id"], 1)["rows"]
    assert len(exported_rows) == 2
    assert any("财务达标保护" in entry[16] for entry in exported_rows)
    assert all(json.loads(entry[17])["财务保护"]["rule"]["sales_minimums"] == {"7": 10, "30": 50}
               and entry[22] == "待补全／无法判断" for entry in exported_rows)
    archive = flow.read_payload(OWNER, operation["id"], "deletion-archive.json")
    assert archive["financial_protection"]["version"] == rules.FINANCIAL_PROTECTION_VERSION
    assert not archive["targets"]
    assert all(entry["action"] == "pending" and entry["financial"]["sources"] for entry in archive["outcomes"])
    assert flow.result_page(OWNER, run["id"], "retained")["total_items"] == 0
    # 受保护的组成员仍需要后续 AI；不能再由重复组步骤删除。
    completed = proceed(flow.get_run(OWNER, run["id"]))
    assert completed["status"] == "complete" and completed["deletion"]["deleted_records"] == 0
    assert flow.result_page(OWNER, run["id"], "retained")["total_items"] == 1
    assert flow.result_page(OWNER, run["id"], "pending")["total_items"] == 1


def test_financial_matrix_and_cross_page_counts(local, model):
    _, path, save = local
    values = [row(1, "passed"), row(2), row(3, "unknown"),
              with_finance(row(4), sales={"7": 0, "30": 0}),
              with_finance(row(5), sales={"30": 50}),
              with_finance(row(6), sales={"7": 0}), row(7, "passed"), row(8, "passed")]
    values[6]["商品信息"][comparison.STATE_KEY]["result"]["size"] = "43"
    values[7]["商品信息"][comparison.STATE_KEY]["expired"] = True
    save(*values); task = configure()[0]; run = start()
    preview = flow.preview(OWNER, run["id"], task["key"], "共同关键词", page=2, limit=3)
    assert preview["financial_counts"] == {"total": 8, "eligible": 2, "protected": 2, "pending": 4}
    assert len(preview["items"]) == 3
    operation = clean(run, task, "共同关键词")
    assert operation["deletion"]["deleted_records"] == 2, operation
    assert saved_ids(path) == {"1", "3", "5", "6", "7", "8"}
    assert not model
    remaining = flow.preview(OWNER, run["id"], task["key"], "共同关键词")
    assert remaining["financial_counts"] == {"total": 6, "eligible": 0, "protected": 2, "pending": 4}


def test_same_product_multiple_sources_and_task_isolation(local, model):
    _, path, save = local
    save(row(1), row(2), row(3), product(4, "共同关键词运动鞋", task="未选任务"))
    second = path.parent / "第二份_full_data.jsonl"
    second.write_text("\n".join(json.dumps(value, ensure_ascii=False) for value in
                               [row(1, "passed"), row(2, "unknown"), row(3)]) + "\n", encoding="utf-8")
    task = configure()[0]; run = start(); operation = clean(run, task, "共同关键词")
    assert operation["summary"]["financial_counts"] == {"total": 3, "eligible": 1, "protected": 1, "pending": 1}
    assert operation["deletion"]["deleted_records"] == 2
    assert saved_ids(path) == {"1", "2", "4"} and saved_ids(second) == {"1", "2"}


@pytest.mark.parametrize("new_status", ["passed", "unknown"])
def test_latest_financial_state_checked_under_local_lock(local, model, monkeypatch, new_status):
    _, path, save = local
    save(row(1), row(2)); task = configure()[0]; run = start()
    original = flow.archive_and_export
    def changed_after_archive(*args):
        original(*args)
        save(row(1, new_status), row(2))
    monkeypatch.setattr(flow, "archive_and_export", changed_after_archive)
    from src import jsonl_result_lock
    original_lock = jsonl_result_lock.sync_jsonl_result_lock
    held = []
    class ObservedLock:
        def __init__(self, value): self.value = original_lock(value)
        def __enter__(self): self.value.acquire(); held.append(True); return self
        def __exit__(self, *args): held.pop(); self.value.release()
    monkeypatch.setattr(jsonl_result_lock, "sync_jsonl_result_lock", ObservedLock)
    financial = rules.financial_product
    def checked(records, rule):
        if records and records[0]["record"]["商品信息"].get("商品ID") == "1" and held:
            checked.called = True
        return financial(records, rule)
    checked.called = False
    monkeypatch.setattr(rules, "financial_product", checked)
    operation = clean(run, task, "共同关键词")
    assert operation["status"] == "complete" and checked.called, operation
    assert operation["deletion"]["deleted_records"] == 1 and saved_ids(path) == {"1"}
    protected = list(operation["deletion"]["financial_protections"].values())
    assert protected[0]["financial"]["status"] == new_status
    assert not operation["deletion"]["errors"]
    assert flow.result_page(OWNER, run["id"], "deleted")["total_items"] == 1
    assert "删除前财务检查保留" in flow.result_page(OWNER, run["id"], "pending")["items"][0]["message"]
    counts = flow.preview(OWNER, run["id"], task["key"], "共同关键词")["financial_counts"]
    assert counts == {"total": 1, "eligible": 0, "protected": int(new_status == "passed"), "pending": int(new_status == "unknown")}
    monkeypatch.setattr(flow, "archive_and_export", original)
    completed = proceed(flow.get_run(OWNER, run["id"]))
    assert completed["status"] == "complete" and model
    assert saved_ids(path) == {"1"}
    assert flow.result_page(OWNER, run["id"], "retained")["total_items"] == int(new_status == "passed")


def test_protected_duplicate_can_still_be_removed_as_ai_irrelevant(local, model):
    _, path, save = local
    save(row(1, "passed", "共同书包"), row(2, "passed", "共同书包"))
    configure(); run = start(); completed = proceed(run)
    assert completed["status"] == "complete", completed
    assert completed["deletion"]["by_reason"] == {"irrelevant": 2}
    assert not saved_ids(path) and model


def test_old_manifest_without_protection_never_executes(local, model, monkeypatch):
    _, path, save = local
    save(row(1), row(2)); task = configure()[0]; run = start(); before = path.read_bytes()
    original = flow.archive_and_export
    def old_manifest(owner, identity, *args):
        original(owner, identity, *args)
        archive = flow.read_payload(owner, identity, "deletion-archive.json")
        archive.pop("financial_protection")
        flow.write_payload(owner, identity, "deletion-archive.json", archive)
        jobs.patch(owner, identity, archive_sha256=reports.file_digest(jobs.directory(owner, identity) / "deletion-archive.json"))
    monkeypatch.setattr(flow, "archive_and_export", old_manifest)
    operation = clean(run, task, "共同关键词")
    assert operation["status"] == "failed" and "财务保护" in operation["message"]
    assert path.read_bytes() == before
