"""四字排行榜上限、历史分页和人工长词兼容。所有商品及文件均为隔离夹具。"""

import copy

import pytest
from openpyxl import load_workbook

from src import data_tables
from src import duplicate_review as review
from src import duplicate_review_jobs as jobs
from src import product_cleaning as flow
from src import product_cleaning_rules as rules
from tests.test_duplicate_review import local, product, OWNER
from tests.test_product_cleaning import model, configure, start, proceed, mark, with_finance


def test_semantic_candidates_preserve_complete_four_character_words():
    docs = [{"item_id": str(i), "title": "原厂直销货 原厂直销货", "description": "", "link": ""} for i in range(2)]
    terms = rules.extract_terms(docs, lambda *_: None)
    by_word = {row["word"]: row for row in terms}
    assert "原厂直销" in by_word and "厂直销货" not in by_word
    assert all(rules.ranked_phrase(word) for word in by_word)
    assert by_word["原厂直销"]["hit_ids"] == ["0", "1"]
    assert by_word["原厂直销"]["hit_count"] == 2 and by_word["原厂直销"]["coverage"] == 100
    assert "原厂直" not in by_word


def test_short_phrase_with_broader_coverage_is_not_removed():
    docs = [{"item_id": str(i), "title": text, "description": "", "link": ""}
            for i, text in enumerate(["工厂直销工厂直销", "工厂直销", "工厂备用"])]
    terms = {row["word"]: row for row in rules.extract_terms(docs, lambda *_: None)}
    assert terms["工厂"]["hit_ids"] == ["0", "1", "2"]
    assert terms["工厂直销"]["hit_ids"] == ["0", "1"]
    assert "厂直销" not in terms


def test_historical_rank_paginates_after_length_filter_and_preserves_snapshot(local, model):
    _, _, save = local
    words = ["原" + chr(0x4e00 + i) for i in range(35)]
    text = " ".join([*words, "厂家直销货", "Nike", "鞋", "123"])
    save(with_finance(product(1, text), profit=0), with_finance(product(2, text), profit=0))
    configure(); run = start()
    snapshot = flow.read_payload(OWNER, run["id"], "snapshot.json")
    task = snapshot["tasks"][0]
    template = copy.deepcopy(task["terms"][0])
    task["terms"] = [{**template, "id": review.digest(word), "word": word, "hit_count": 2} for word in
                     ["厂家直销货", "Nike", "鞋", "123", *words]]
    flow.write_payload(OWNER, run["id"], "snapshot.json", snapshot)
    path = jobs.directory(OWNER, run["id"]) / "snapshot.json"
    before = path.read_bytes()
    first = flow.term_page(OWNER, run["id"], status="all", page=1, limit=30)
    second = flow.term_page(OWNER, run["id"], status="all", page=2, limit=30)
    assert first["total_items"] == second["total_items"] == 35
    assert [row["word"] for row in first["items"] + second["items"]] == sorted(words)
    assert len(first["items"]) == 30 and len(second["items"]) == 5
    summary = flow.get_run(OWNER, run["id"])["summary"]
    assert summary["keywords"] == summary["pending_keywords"] == 35
    assert path.read_bytes() == before and not model


@pytest.mark.parametrize("legacy_candidate", [False, True])
def test_manual_long_word_hidden_from_rank_but_saved_matched_and_archived(local, model, legacy_candidate):
    _, path, save = local
    word = "原厂直销专业"
    save(with_finance(product(1, "1" * 24 + " " + word), profit=0),
         with_finance(product(2, "9" * 24 + " " + word), profit=0))
    task = configure()[0]; run = start()
    assert run["status"] == "awaiting_keywords" and run["summary"]["groups"] == 0
    snapshot = flow.read_payload(OWNER, run["id"], "snapshot.json")
    if legacy_candidate:
        # 历史已有长候选及新手工编辑的长词均须保留归档依据。
        snapshot["tasks"][0]["terms"].append({**snapshot["tasks"][0]["terms"][0], "word": word, "id": review.digest(word)})
        flow.write_payload(OWNER, run["id"], "snapshot.json", snapshot)
    run = mark(run, task["key"], word)
    library = flow.libraries(OWNER, task["key"])
    entry = next(row for row in library["items"] if row["word"] == word)
    assert entry["status"] == "enabled" and flow.preview(OWNER, run["id"], task["key"], word)["total_items"] == 2
    library_path, _ = data_tables.download(OWNER, library["table_id"])
    original_excel = library_path.read_bytes()
    rows = flow.term_page(OWNER, run["id"], status="all", limit=100)["items"]
    assert all(rules.ranked_phrase(row["word"]) for row in rows)
    assert flow.term_page(OWNER, run["id"], status="confirmed")["total_items"] == 0
    assert word in {row["word"] for row in flow.all_terms(flow.get_record(OWNER, run["id"]), snapshot)}
    summary = flow.get_run(OWNER, run["id"])["summary"]
    assert summary["keywords"] == len(rows) and summary["pending_keywords"] == sum(row["status"] == "pending" for row in rows)
    completed = proceed(run)
    assert completed["status"] == "complete", completed
    assert completed["deletion"]["by_reason"] == {"keyword": 2}
    assert not path.read_text(encoding="utf-8") and not model
    assert library_path.read_bytes() == original_excel
    report_path, _ = data_tables.download(OWNER, completed["export"]["table_id"])
    workbook = load_workbook(report_path, read_only=True, data_only=False)
    try:
        assert any(row[4] == word for row in workbook.active.iter_rows(min_row=2, values_only=True))
    finally:
        workbook.close()
