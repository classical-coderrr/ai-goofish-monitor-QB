"""整批分组、重复词频、单条人工选择和固定版本导出。"""

import asyncio
import copy
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from openpyxl import load_workbook

from src import product_organize as organize
from src import duplicate_review as review
from src import duplicate_review_jobs as jobs
from src import duplicate_review_exports as exports
from src import result_cleaning as cleaning
from src import data_tables
from tests.test_duplicate_review import local, product, document, OWNER, api_client


def complete(owner=OWNER, options=None, request_id=None):
    async def run():
        value = await jobs.start_job(owner, request_id or str(uuid.uuid4()), options or review.AnalysisOptions(), kind="organize")
        await asyncio.gather(*list(jobs._tasks))
        return organize.job_info(owner, value["id"])
    result = asyncio.run(run())
    assert result["status"] == "complete", result
    return result


def data():
    return [product(1, "工厂直销专业定制鞋", "重复商品共同描述", manual=True),
            product(2, "工厂直销专业定制鞋", "重复商品共同描述"),
            product(3, "独立球鞋只有这一件", "可以选择原文短语"), product(4, "其他商品奶粉"), product(5, "", "")]


def save_words(job, item="3", words=None, status="extracted", owner=OWNER):
    row = next(row for row in organize.single_page(owner, job["id"], "all", 1, 100)["items"] if row["item_id"] == item)
    return organize.save_single(owner, "提词员", job["id"], item, status, words if words is not None else ["独立球鞋"],
                                row["text_fingerprint"], row["processing"]["revision"])


def test_distinct_item_frequency_same_hits_compression_and_two_of_three():
    rows = [document(1, "工厂直销工厂直销 Alpha Batch"), document(2, "工厂直销 Alpha Batch"), document(3, "工厂现货 Alpha")]
    terms = organize.extract_terms(rows)
    words = {row["word"]: row for row in terms}
    assert words["工厂直销"]["hit_count"] == 2 and words["工厂直销"]["coverage"] == 66.67
    assert words["工厂"]["hit_count"] == 3 and words["工厂"]["coverage"] == 100
    assert "工厂直" not in words and "Alpha Batch" in words and "Alpha" in words
    assert [row["hit_count"] for row in terms] == sorted((row["hit_count"] for row in terms), reverse=True)
    for term in terms:
        assert set(term["hit_ids"]) == {row["item_id"] for row in rows if review.matches(row, [term["word"]])}


def test_normalized_phrases_no_field_join_and_cross_group_same_terms(local):
    _, _, save = local
    terms = organize.extract_terms([document(1, "ＡＢＣ X", "中文短语"), document(2, "abc x", "中文短语")])
    assert any(review.normalize(row['word']) == 'abcx' for row in terms)
    letters = organize.extract_terms([document(1, 'X'), document(2, 'ｘ')])
    assert len(letters) == 1 and review.normalize(letters[0]['word']) == 'x'
    assert not any('X中文' in row['word'] for row in terms)
    save(product(1, "1111111111111111 工厂直销"), product(2, "1111111111111111 工厂直销"),
         product(3, "9999999999999999 工厂直销"), product(4, "9999999999999999 工厂直销"))
    job = complete()
    result = organize.load(OWNER, job['id'])
    assert len(result['groups']) == 2
    assert sum(term['word'] == '工厂直销' for group in result['groups'] for term in group['keywords']) == 2


def test_partition_all_pages_scope_description_and_no_product_changes(local):
    storage, path, save = local
    rows = data() + [product(f"single-{i}", f"{i:05d}") for i in range(23)]
    save(*rows)
    before = path.read_bytes()
    duplicate = path.with_name("任务二_full_data.jsonl")
    duplicate.write_text(json.dumps(product(1, rows[0]["商品信息"]["商品标题"], "重复商品共同描述", task="任务二"), ensure_ascii=False) + "\n", encoding="utf-8")
    job = complete()
    result = organize.load(OWNER, job["id"])
    grouped = {item for group in result["groups"] for item in group["members"]}
    assert grouped == {"1", "2"} and not grouped.intersection(result["single_ids"])
    assert len(result["documents"]) == 28 and len(result["single_ids"]) == 26
    assert len(organize.single_page(OWNER, job["id"], "all", 2, 20)["items"]) == 6
    assert next(row for row in result["documents"] if row["item_id"] == "1")["tasks"] == ["任务一", "任务二"]
    assert path.read_bytes() == before and jobs.library(OWNER) == []
    assert organize.group_page(OWNER, job["id"], 1, 10)["items"][0]["keyword_count"] > 0
    selected = complete(options=review.AnalysisOptions(tasks=["任务二"]))
    assert selected["summary"]["single_count"] == 1 and selected["summary"]["group_count"] == 0


def test_manual_add_remove_skip_refresh_and_text_only_reuse(local):
    _, _, save = local
    rows = data()
    save(*rows)
    job = complete()
    saved = save_words(job, words=["独立球鞋", "可以选择", "独立球鞋"])
    assert saved["processing"]["words"] == ["独立球鞋", "可以选择"]
    save_words(job, words=["独立球鞋"])
    save_words(job, item="5", words=[], status="skipped")
    info = organize.job_info(OWNER, job["id"])
    assert (info["summary"]["extracted"], info["summary"]["skipped"], info["summary"]["pending"]) == (1, 1, 1)
    version = info["summary"]["version"]
    save_words(job)
    assert organize.job_info(OWNER, job["id"])["summary"]["version"] == version
    rows[2]["商品信息"]["商品图片列表"] = ["https://example.test/new.jpg"]
    save(*rows)
    latest = complete(options=review.AnalysisOptions(threshold=90))
    assert organize.single_page(OWNER, latest["id"], "extracted", 1, 20)["items"][0]["processing"]["words"] == ["独立球鞋"]
    rows[2]["商品信息"]["商品描述"] += "内容发生变化"
    save(*rows)
    changed = complete()
    single = next(row for row in organize.single_page(OWNER, changed["id"], "all", 1, 20)["items"] if row["item_id"] == "3")
    assert single["processing"]["status"] == "pending"
    assert organize.single_page(OWNER, changed["id"], "skipped", 1, 20)["items"][0]["item_id"] == "5"
    assert organize.single_page(OWNER, job["id"], "extracted", 1, 20)["items"][0]["stale"]


@pytest.mark.parametrize("words,status", [([], "extracted"), (["凭空生成"], "extracted"), (["独立球鞋"], "skipped"), (["这一件可以"], "extracted")])
def test_manual_validation(local, words, status):
    _, _, save = local
    save(*data())
    job = complete()
    with pytest.raises(ValueError):
        save_words(job, words=words, status=status)


def test_concurrent_manual_cas_and_changed_item_conflict(local):
    _, _, save = local
    rows = data()
    save(*rows)
    job = complete()
    row = organize.single_page(OWNER, job["id"], "all", 1, 20)["items"][0]
    barrier = threading.Barrier(2)
    def write(words):
        barrier.wait()
        try:
            return organize.save_single(OWNER, "甲", job["id"], row["item_id"], "extracted", words, row["text_fingerprint"], "")
        except cleaning.CleaningConflict as error:
            return error
    with ThreadPoolExecutor(max_workers=2) as executor:
        attempts = list(executor.map(write, [["独立球鞋"], ["可以选择"]]))
    assert sum(isinstance(value, dict) for value in attempts) == 1
    assert sum(isinstance(value, cleaning.CleaningConflict) for value in attempts) == 1
    rows[2]["商品信息"]["商品标题"] += "改动"
    save(*rows)
    with pytest.raises(cleaning.CleaningConflict, match="重新分析"):
        save_words(job)


def test_reanalyze_reuses_terms_ignores_old_permanent_lock_and_keeps_history(local, monkeypatch):
    _, _, save = local
    save(*data())
    job = complete()
    first = organize.load(OWNER, job["id"])
    jobs.mutate(OWNER, lambda state: state.__setitem__("group_extractions", {"unrelated": {"status": "complete", "job_id": job["id"]}}))
    monkeypatch.setattr(organize, "extract_terms", lambda *args: pytest.fail("相同组应复用已保存词频"))
    repeated = complete()
    assert organize.load(OWNER, repeated["id"])["groups"][0]["reused"]
    assert first["groups"][0]["keywords"] == organize.load(OWNER, repeated["id"])["groups"][0]["keywords"]
    assert organize.history(OWNER, 1, 20)["total_items"] == 2
    assert organize.load(OWNER, job["id"])["groups"][0]["keywords"] == first["groups"][0]["keywords"]


def test_single_to_group_not_double_exported_and_duplicate_keywords_per_group(local):
    _, _, save = local
    rows = data()
    save(*rows)
    old = complete()
    save_words(old)
    rows.append(product(6, "独立球鞋只有这一件", "可以选择原文短语"))
    save(*rows)
    current = complete()
    result, batch = organize.load(OWNER, current["id"]), organize.batch_state(OWNER, current["id"])
    assert "3" not in result["single_ids"]
    assert not any(row[1] == "单条商品" and row[2] == "3" for row in organize.export_rows(current["id"], result, batch))
    assert organize.single_page(OWNER, old["id"], "extracted", 1, 20)["items"][0]["processing"]["words"] == ["独立球鞋"]


def test_export_one_sheet_versions_literal_text_empty_rows_and_center(local):
    _, _, save = local
    rows = data()
    rows[2]["商品信息"]["商品标题"] = '=HYPERLINK("https://example.test")<script>独立球鞋</script>'
    save(*rows)
    job = complete()
    first = organize.export(OWNER, job["id"])
    assert organize.export(OWNER, job["id"])["id"] == first["id"]
    save_words(job)
    save_words(job, item="5", status="skipped", words=[])
    second = organize.export(OWNER, job["id"])
    assert first["id"] != second["id"]
    path, _ = exports.download(OWNER, second["id"])
    book = load_workbook(path)
    assert len(book.sheetnames) == 1 and book.active.title == "关键词整理"
    sheet = book.active
    assert sheet.freeze_panes == "A2" and sheet.auto_filter.ref
    item_rows = [row for row in sheet.iter_rows(min_row=2) if row[1].value == "单条商品"]
    assert len(item_rows) == 2 and {row[2].value for row in item_rows} == {"3", "5"}
    single = next(row for row in item_rows if row[2].value == "3")
    assert single[8].data_type == "s" and single[8].value == rows[2]["商品信息"]["商品标题"]
    assert single[9].hyperlink.target.startswith("https://")
    skipped = next(row for row in item_rows if row[2].value == "5")
    assert skipped[3].value is None and skipped[10].value == "已跳过"
    book.close()
    table = data_tables.list_tables(OWNER, "organize", "keyword_summary", "", None, None, 1, 20)
    assert table["total_items"] == 2 and data_tables.preview(OWNER, second["table_id"], 1)["rows"]
    assert exports.download(OWNER, first["id"])[0].exists()
    save()
    empty = complete()
    file = organize.export(OWNER, empty["id"])
    assert data_tables.preview(OWNER, file["table_id"], 1)["rows"] == []


def test_api_roles_inputs_members_and_missing_batches(local, monkeypatch):
    _, _, save = local
    save(*data())
    job = complete()
    base = f"/api/result-cleaning/duplicates/organize/jobs/{job['id']}"
    client = api_client(monkeypatch)
    assert client.get(base).json()["summary"]["single_count"] == 3
    group = client.get(base + "/groups").json()["items"][0]
    assert client.get(base + f"/groups/{group['id']}/items").json()["total_items"] == 2
    assert client.get(base + f"/groups/{group['id']}/terms").json()["total_items"] == group["keyword_count"]
    row = client.get(base + "/singles").json()["items"][0]
    payload = {"status": "extracted", "words": ["独立球鞋"], "fingerprint": row["text_fingerprint"], "expected_revision": ""}
    readonly = api_client(monkeypatch, {"results"})
    assert readonly.get(base).status_code == 200
    assert readonly.post(base + "/export", json={}).status_code == 200
    assert readonly.post(base + "/singles/3/terms", json=payload).status_code == 403
    forbidden = api_client(monkeypatch, set())
    assert forbidden.get(base).status_code == 403
    assert forbidden.post(base + "/export", json={}).status_code == 403
    permitted = api_client(monkeypatch)
    assert permitted.post(base + "/singles/3/terms", json=payload).status_code == 200
    assert permitted.post(base + "/singles/3/terms", json=payload).status_code == 409
    assert permitted.get(f"/api/result-cleaning/duplicates/organize/jobs/{uuid.uuid4()}").status_code == 404


def test_api_create_full_batch_and_strict_inputs(local, monkeypatch):
    _, _, save = local
    save(*data())
    base = '/api/result-cleaning/duplicates/organize/jobs'
    with api_client(monkeypatch, {'results'}) as client:
        payload = {'request_id': str(uuid.uuid4()), 'options': {'tasks': ['任务一'], 'threshold': 80}}
        response = client.post(base, json=payload)
        assert response.status_code == 200 and response.json()['kind'] == 'organize'
        for _ in range(100):
            value = client.get(base + '/' + payload['request_id']).json()
            if value['status'] not in {'queued', 'running'}:
                break
            time.sleep(.01)
        assert value['status'] == 'complete' and value['summary']['total_documents'] == 5
        assert client.post(base, json=payload).json()['id'] == value['id']
        payload['options']['threshold'] = 80.5
        assert client.post(base, json=payload).status_code == 422
        payload['options']['threshold'] = 80
        payload['options']['min_group_size'] = 1
        assert client.post(base, json=payload).status_code == 422


def test_export_excel_cell_limit_rejects_without_partial_index(local):
    _, _, save = local
    save(product(3, '独立球鞋', '长文' * 20000))
    job = complete()
    save_words(job, words=['长文'])
    with pytest.raises(ValueError, match='32767'):
        organize.export(OWNER, job['id'])
    assert not jobs.state(OWNER).get('exports')
    assert not list(jobs.directory(OWNER, job['id']).glob('*.xlsx'))


def test_idempotency_cancel_failure_and_interrupted_results_not_published(local, monkeypatch):
    _, _, save = local
    save(*data())
    first = complete()
    repeated = complete(request_id=first["id"])
    assert repeated["id"] == first["id"]
    async def cancel():
        value = await jobs.start_job(OWNER, str(uuid.uuid4()), review.AnalysisOptions(), kind="organize")
        jobs.cancel(OWNER, value["id"])
        await asyncio.gather(*list(jobs._tasks))
        assert jobs.get_job(OWNER, value["id"])["status"] == "cancelled"
        with pytest.raises(cleaning.CleaningConflict):
            organize.load(OWNER, value["id"])
        assert value["id"] not in jobs.state(OWNER)["organize_batches"]
    asyncio.run(cancel())
    orphan = str(uuid.uuid4())
    jobs.mutate(OWNER, lambda value: value['jobs'].__setitem__(orphan, {
        'id': orphan, 'kind': 'organize', 'status': 'running', 'runtime_id': '已结束的隔离运行时',
        'created_at': '2020-01-01T00:00:00+08:00', 'options': review.AnalysisOptions().model_dump()}))
    assert jobs.get_job(OWNER, orphan)['status'] == 'interrupted'
    assert orphan not in jobs.state(OWNER)['organize_batches']
    with pytest.raises(cleaning.CleaningConflict):
        organize.load(OWNER, orphan)
    def fail(*args):
        raise OSError("隔离模拟统计失败")
    monkeypatch.setattr(organize, "analyze", fail)
    async def failed():
        value = await jobs.start_job(OWNER, str(uuid.uuid4()), review.AnalysisOptions(), kind="organize")
        await asyncio.gather(*list(jobs._tasks))
        assert jobs.get_job(OWNER, value["id"])["status"] == "failed"
        assert value["id"] not in jobs.state(OWNER)["organize_batches"]
    asyncio.run(failed())
