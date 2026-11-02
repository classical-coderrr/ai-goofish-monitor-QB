"""统一清理工作流离线验收；模型替身、原始记录及报表全部隔离。"""

import asyncio
import copy
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

import pytest

from src import data_tables
from src import dewu_comparison as comparison
from src import duplicate_review as review
from src import duplicate_review_jobs as jobs
from src import product_cleaning as flow
from src import product_cleaning_reports as reports
from src import product_organize_agent_ai as ai
from src import product_organize_deletion as deletion
from src import result_cleaning as cleaning
from tests.test_duplicate_review import local, product, OWNER
from tests.test_product_cleaning_rules import financial_info


@pytest.fixture
def model(monkeypatch):
    calls = []
    @asynccontextmanager
    async def runtime(owner):
        yield {"identity": "cleaning-test-model", "model": "离线测试", "client": None, "codex": None}
    async def classify(context, entries, instructions, checkpoint):
        checkpoint()
        calls.append(copy.deepcopy(entries))
        return [{"id": entry["id"], "conclusion": "irrelevant" if "书包" in entry["title"] else
                 "uncertain" if "未知" in entry["title"] else "related", "reason": "仅按商品标题判定",
                 "evidence": [{"field": "title", "quote": entry["title"]}], "cached": False} for entry in entries]
    monkeypatch.setattr(ai, "runtime", runtime)
    monkeypatch.setattr(ai, "classify", classify)
    return calls


def configure(names=("任务一",), **changes):
    # 合成夹具模拟已具有稳定身份的本地任务；实际服务不会绕过维护升级去改旧任务。
    storage = jobs.get_storage()
    if not hasattr(storage, "get_session"):
        path = storage._get_config_path()
        values = json.loads(path.read_text(encoding="utf-8"))
        for value in values:
            value.setdefault("stable_task_id", str(uuid.uuid4()))
        path.write_text(json.dumps(values, ensure_ascii=False), encoding="utf-8")
    tasks = flow.legacy.task_choices(OWNER)
    selected = [task for task in tasks if task["name"] in names]
    settings = flow.Settings(all_tasks=False, task_keys=[task["key"] for task in selected],
        rules={task["key"]: {"target": "只要运动鞋", "min_profit": "100.00", "sales_minimums": {"7": 10, "30": 50}}
               for task in selected}, **changes)
    flow.save_settings(OWNER, settings, flow.state(OWNER).get("revision", 0))
    return selected


def start(request_id=None):
    async def execute():
        record = await flow.start(OWNER, request_id or str(uuid.uuid4()), "测试审核员")
        await asyncio.gather(*list(jobs._tasks))
        return flow.get_run(OWNER, record["id"])
    return asyncio.run(execute())


def proceed(record, request_id=None):
    async def execute():
        await flow.continue_run(OWNER, record["id"], record["revision"], request_id or str(uuid.uuid4()))
        await asyncio.gather(*list(jobs._tasks))
        return flow.get_run(OWNER, record["id"])
    return asyncio.run(execute())


def mark(record, task_key, word, action="confirm", excluded_ids=()):
    checked = flow.preview(OWNER, record["id"], task_key, word)
    return flow.update_term(OWNER, record["id"], task_key, word, action, list(excluded_ids),
                            record["revision"], checked["preview_token"], "测试审核员")


def with_finance(row, **kwargs):
    row["商品信息"].update(financial_info(**kwargs))
    return row


def goods():
    # 归档、取消、幂等用例的待清理商品具有明确失败依据；未知和达标保护另有专项矩阵。
    return [with_finance(product(1, "工厂直销专业定制运动鞋", "完全重复的说明"), profit=0),
            with_finance(product(2, "工厂直销专业定制运动鞋", "完全重复的说明"), profit=0),
            with_finance(product(3, "唯一折扣鞋", "工厂直销的低价商品"), profit=0),
            with_finance(product(4, "独立篮球鞋现货", "实拍图")),
            with_finance(product(5, "登山书包大容量", "书本储物袋"), profit=0), product(6, "未知材质物品", "请自行确认")]


def saved_ids(path):
    return {row["商品信息"]["商品ID"] for row in (json.loads(line) for line in path.read_text(encoding="utf-8").splitlines())}


def test_keyword_gate_archive_before_delete_and_current_task_table(local, model, monkeypatch):
    _, path, save = local
    rows = goods()
    save(*rows)
    task = configure()[0]
    before = path.read_bytes()
    run = start()
    assert run["status"] == "awaiting_keywords", run
    assert path.read_bytes() == before and not model
    run = mark(run, task["key"], "工厂直销")
    assert path.read_bytes() == before
    table_before = flow.libraries(OWNER, task["key"])["table_id"]
    original = deletion._local_delete
    verified = []
    def delete_checked(targets, **kwargs):
        archive = flow.read_payload(OWNER, run["id"], "deletion-archive.json")
        path_to_file, _ = data_tables.resolve(OWNER, data_tables.get_record(OWNER, archive["export"]["table_id"]))
        assert path_to_file.is_file()
        assert {ref["item_id"] for ref in archive["raw_records"]} == {"1", "2", "3", "5"}
        verified.append(True)
        return original(targets, **kwargs)
    monkeypatch.setattr(deletion, "_local_delete", delete_checked)
    result = proceed(run)
    assert result["status"] == "complete", result
    assert verified and saved_ids(path) == {"4", "6"}
    assert result["deletion"]["deleted_records"] == 4
    assert result["deletion"]["by_reason"] == {"duplicate": 2, "keyword": 1, "irrelevant": 1}
    assert flow.libraries(OWNER, task["key"])["table_id"] == table_before
    assert flow.result_page(OWNER, run["id"], "retained")["total_items"] == 1
    assert flow.result_page(OWNER, run["id"], "pending")["total_items"] == 1
    assert flow.result_page(OWNER, run["id"], "deleted")["total_items"] == 4


@pytest.mark.parametrize("failure", ["report", "archive"])
def test_export_or_archive_failure_never_deletes(local, model, monkeypatch, failure):
    _, path, save = local
    save(*goods())
    configure()
    run = start()
    before = path.read_bytes()
    def fail(*args, **kwargs):
        raise ValueError("隔离验收模拟归档失败")
    if failure == "report":
        monkeypatch.setattr(reports, "export_run", fail)
    else:
        original = flow.write_payload
        def archive_failure(owner, run_id, name, value):
            if name == "deletion-archive.json":
                fail()
            return original(owner, run_id, name, value)
        monkeypatch.setattr(flow, "write_payload", archive_failure)
    result = proceed(run)
    assert result["status"] == "failed" and "归档失败" in result["message"]
    assert path.read_bytes() == before


def test_numeric_duplicate_group_without_terms_still_archives_and_deletes(local, model):
    _, path, save = local
    save(with_finance(product(1, "123456789"), profit=0), with_finance(product(2, "123456789"), profit=0))
    configure()
    result = start()
    assert result["status"] == "complete", result
    assert result["summary"]["keywords"] == 0 and result["summary"]["groups"] == 1
    assert result["deletion"]["deleted_records"] == 2 and not path.read_text(encoding="utf-8")
    assert not model


def test_financial_or_missing_zero_and_model_uncertainty(local, model):
    _, path, save = local
    rows = [with_finance(product(1, "甲"), sales={"7": 0, "30": 50}),
            with_finance(product(2, "乙"), sales={"7": 0, "30": 0}),
            with_finance(product(3, "丙"), sales={"7": 0, "30": None}),
            with_finance(product(4, "丁"), profit=0, sales={"7": None, "30": None}),
            product(5, "戊"), with_finance(product(6, "未知物体"), profit=0)]
    save(*rows)
    configure()
    result = start()
    assert result["status"] == "complete", result
    assert saved_ids(path) == {"1", "3", "5", "6"}
    assert result["deletion"]["by_reason"] == {"sales": 1, "profit": 1}
    assert flow.result_page(OWNER, result["id"], "retained")["items"][0]["item_id"] == "1"
    assert flow.result_page(OWNER, result["id"], "pending")["total_items"] == 3


def test_unselected_sources_preserved_and_cross_task_same_id_is_independent(local, model):
    _, path, save = local
    save(product(1, "书包", task="任务一"), with_finance(product(1, "运动鞋", task="运行任务")),
         product(1, "书包", task="未选任务"))
    configure(("任务一", "运行任务"))
    result = start()
    assert result["status"] == "complete", result
    assert result["summary"]["products"] == 2
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert {row["任务名称"] for row in rows} == {"运行任务", "未选任务"}
    assert result["deletion"]["deleted_records"] == 1


def test_changed_source_skipped_and_new_source_preserved(local, model, monkeypatch):
    _, path, save = local
    rows = goods()
    save(*rows)
    configure()
    run = start()
    original = flow.archive_and_export
    def change_after_archive(*args):
        original(*args)
        rows[0]["商品信息"]["商品描述"] = "采集过程中已变更的文案"
        save(*rows, product("new", "刚刚新增"))
    monkeypatch.setattr(flow, "archive_and_export", change_after_archive)
    result = proceed(run)
    assert result["status"] == "complete", result
    assert result["delete_phase"] == "partial"
    assert "1" in saved_ids(path) and "new" in saved_ids(path) and "2" not in saved_ids(path)
    assert result["deletion"]["errors"][0]["item_id"] == "1"
    assert any(row["item_id"] == "1" for row in flow.result_page(OWNER, run["id"], "pending")["items"])


def test_start_and_continue_requests_are_idempotent(local, model):
    _, path, save = local
    save(*goods())
    configure()
    request_id = str(uuid.uuid4())
    run = start(request_id)
    assert start(request_id)["id"] == run["id"]
    assert start()["id"] == run["id"]
    continue_id = str(uuid.uuid4())
    result = proceed(run, continue_id)
    calls = len(model)
    again = proceed(run, continue_id)
    assert result["status"] == again["status"] == "complete"
    assert result["deletion"] == again["deletion"] and len(model) == calls


def test_cancel_at_review_preserves_originals(local, model):
    _, path, save = local
    save(*goods())
    configure()
    run = start()
    before = path.read_bytes()
    assert flow.cancel(OWNER, run["id"])["status"] == "cancelled"
    with pytest.raises(cleaning.CleaningConflict):
        proceed(run)
    assert path.read_bytes() == before and not model


def test_restart_keeps_awaiting_review_and_can_continue(local, model, monkeypatch):
    _, _, save = local
    save(*goods())
    configure()
    run = start()
    monkeypatch.setattr(jobs, "RUNTIME_ID", "new-offline-runtime")
    assert flow.get_run(OWNER, run["id"])["status"] == "awaiting_keywords"
    assert proceed(run)["status"] == "complete"


def test_concurrent_term_edits_require_current_revision(local, model):
    _, path, save = local
    save(*goods())
    task = configure()[0]
    run = start()
    before = path.read_bytes()
    def edit():
        try:
            return mark(run, task["key"], "工厂直销")
        except cleaning.CleaningConflict:
            return "conflict"
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: edit(), range(2)))
    assert sum(result == "conflict" for result in results) == 1
    assert flow.get_run(OWNER, run["id"])["revision"] == run["revision"] + 1
    assert path.read_bytes() == before


def test_stale_preview_and_changed_product_cannot_confirm(local, model):
    _, _, save = local
    rows = goods()
    save(*rows)
    task = configure()[0]
    run = start()
    with pytest.raises(cleaning.CleaningConflict, match="预览"):
        flow.update_term(OWNER, run["id"], task["key"], "工厂直销", "confirm", [], run["revision"], "invalid", "验收员")
    checked = flow.preview(OWNER, run["id"], task["key"], "工厂直销")
    rows[0]["商品信息"]["商品描述"] = "内容更新"
    save(*rows)
    with pytest.raises(cleaning.CleaningConflict, match="变化"):
        flow.update_term(OWNER, run["id"], task["key"], "工厂直销", "confirm", [], run["revision"], checked["preview_token"], "验收员")
    assert not flow.libraries(OWNER, task["key"])["items"]


def test_confirmed_library_reused_ignored_words_not_proposed_again(local, model):
    _, path, save = local
    save(*goods())
    task = configure()[0]
    run = start()
    run = mark(run, task["key"], "工厂直销")
    run = mark(run, task["key"], "完全重复", "ignore")
    run = mark(run, task["key"], "重复", "ignore")
    first_table = flow.libraries(OWNER, task["key"])["table_id"]
    assert proceed(run)["status"] == "complete"
    save(with_finance(product(7, "特价商品", "工厂直销"), profit=0), product(8, "完全重复甲", "新增共同短语"), product(9, "完全重复乙", "新增共同短语"))
    next_run = start()
    assert next_run["status"] == "awaiting_keywords", next_run
    terms = flow.term_page(OWNER, next_run["id"], task["key"], "all")["items"]
    assert next(row for row in terms if row["word"] == "重复")["status"] == "ignored"
    # 旧手工词仍保留忽略记录，但不能把未通过分词的拼接片段重新带入自动榜单。
    assert "完全重复" not in {row["word"] for row in terms}
    assert next(row for row in flow.libraries(OWNER, task["key"])["items"] if row["word"] == "完全重复")["status"] == "ignored"
    finished = proceed(next_run)
    assert finished["status"] == "complete", finished
    assert "7" not in saved_ids(path)
    library = flow.libraries(OWNER, task["key"])
    assert library["table_id"] == first_table
    word = next(row for row in library["items"] if row["word"] == "工厂直销")
    assert word["hit_count"] == 4


def test_permission_revoked_after_analysis_prevents_deletion(local, model, monkeypatch):
    _, path, save = local
    save(*goods())
    configure()
    run = start()
    before = path.read_bytes()
    monkeypatch.setattr(flow.legacy, "allowed", lambda owner: False)
    with pytest.raises(PermissionError):
        proceed(run)
    assert path.read_bytes() == before
    with pytest.raises((FileNotFoundError, PermissionError)):
        flow.get_run("different-user", run["id"])
