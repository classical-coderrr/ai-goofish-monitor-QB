"""任务级词频及财务门槛纯规则验收，仅使用内存合成商品。"""

import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from src import article_recognition as recognition
from src import dewu_comparison as comparison
from src import duplicate_review as review
from src import product_cleaning_rules as rules


TASK = {"key": "task-one", "name": "鞋子任务", "target": "只要运动鞋"}


def raw(item, title, description="", *, task="鞋子任务", source=None, observed="2026-10-22T09:00:00+08:00", owner="tester"):
    return {"owner_id": owner, "item_id": str(item), "source": source or f"source-{item}",
            "record": {"任务名称": task, "公开信息浏览时间": observed, "商品信息": {
                "商品ID": str(item), "商品标题": title, "商品描述": description,
                "商品链接": f"https://example.test/item/{item}"}}}


def analyze(rows, threshold=80):
    return rules.analyze_task("tester", rows, TASK, threshold, lambda *_: None)


def financial_info(profit=10000, sales=None):
    return {"当前售价": "200.00", "商品鞋码": "42",
            recognition.STATE_KEY: {"status": "found", "sku": "TEST-01"},
            comparison.STATE_KEY: {"status": "complete", "result": {
                "article_no": "TEST-01", "size": "42", "sku_id": 100,
                "net_price_cents": 20000 + profit, "sales": sales if sales is not None else {"7": 10, "30": 50},
                "queried_at": "2026-10-19T09:00:00+08:00"}}}


def finance(info, *, profit="100", sales=None):
    return rules.financial(info, {"min_profit": profit, "sales_minimums": sales or {"7": 10, "30": 50}})


def test_task_wide_frequency_counts_distinct_goods_not_groups_or_repetition():
    result = analyze([raw(1, "11111111111111 工厂直销工厂直销"),
                      raw(2, "99999999999999 工厂直销"), raw(3, "独立全新运动鞋")])
    assert not result["groups"]
    term = next(row for row in result["terms"] if row["word"] == "工厂直销")
    assert term["hit_ids"] == ["1", "2"]
    assert term["hit_count"] == 2 and term["coverage"] == 66.67 and term["group_count"] == 0
    assert "工厂直" not in {row["word"] for row in result["terms"]}


def test_task_scope_manual_and_cross_task_same_id():
    rows = [raw(1, "任务内文案", "工厂直销"), raw(2, "任务内文案", "工厂直销"),
            raw(1, "不同任务标题", "其他独占词", task="背包任务")]
    rows[0]["record"]["商品信息"][comparison.STATE_KEY] = {"status": "manual"}
    original = copy.deepcopy(rows)
    result = analyze(rows)
    assert result["total_documents"] == 2
    assert len(result["groups"]) == 1
    assert all(row["tasks"] == [TASK["name"]] for row in result["documents"])
    assert rules.word_hits(result["documents"], "其他独占词") == []
    assert rows == original
    assert len(result["records_by_item"]["1"]) == 1


def test_all_text_versions_count_once_and_example_really_contains_term():
    result = analyze([raw(1, "普通运动鞋", source="one-old"),
                      raw(1, "特殊共同短语", source="one-new", observed="2026-10-22T10:00:00+08:00"),
                      raw(2, "特殊共同短语", source="two-old"),
                      raw(2, "其他书包", source="two-new", observed="2026-10-22T10:00:00+08:00")])
    term = next(row for row in result["terms"] if row["word"] == "短语")
    assert term["hit_count"] == 2 and term["coverage"] == 100
    assert term["word"] in term["example"]
    assert all(row["variant_count"] == 2 for row in result["documents"])
    assert rules.word_hits(result["documents"], "特殊共同短语") == ["1", "2"]
    assert "特殊共同短语" not in {row["word"] for row in result["terms"]}
    assert not result["groups"]


def test_same_product_variants_do_not_create_false_repeated_term():
    result = analyze([raw(1, "工厂直销", source="first"), raw(1, "工厂直销鞋", source="second"), raw(2, "完全不同的背包")])
    assert all("工厂" not in row["word"] for row in result["terms"])
    assert result["total_documents"] == 2


def test_literal_matching_does_not_use_group_punctuation_normalization():
    result = analyze([raw(1, "ＡＢＣ", "共同文字"), raw(2, "abc", "共同文字"), raw(3, "ab-c", "共同文字")])
    assert rules.word_hits(result["documents"], "ABC") == ["1", "2"]
    assert rules.word_hits(result["documents"], "ABC共同") == []


def test_identical_numeric_group_with_no_keywords_is_retained_and_empty_is_present():
    result = analyze([raw(1, "123456"), raw(2, "123456"), raw(3, "", "")], threshold=100)
    assert result["total_documents"] == 3
    assert len(result["groups"]) == 1
    assert result["groups"][0]["members"] == ["1", "2"]
    assert not result["terms"]


def test_group_member_variants_all_meet_exact_threshold():
    result = analyze([raw(1, "运动球鞋", "共同文案"), raw(2, "运动球鞋", "共同文案"),
                      raw(2, "运动，球鞋", "共同文案", source="variant"),
                      raw(3, "运动球鞋", ""), raw(4, "运动球鞋", "")])
    by_id = {row["item_id"]: row for row in result["documents"]}
    assert {group["mode"] for group in result["groups"]} == {"title", "combined"}
    for group in result["groups"]:
        for item in group["members"]:
            for left in by_id[group["representative_id"]]["variants"]:
                for right in by_id[item]["variants"]:
                    numerator, denominator = review.similarity(left, right)
                    assert 100 * numerator >= 80 * denominator


def test_similarity_eighty_percent_boundary_is_inclusive():
    rows = [raw(1, "abcdefghij"), raw(2, "abcdefghijkl")]
    assert len(analyze(rows, threshold=80)["groups"]) == 1
    assert not analyze(rows, threshold=81)["groups"]


def test_unowned_selected_rows_rejected_and_cancel_propagates():
    with pytest.raises(PermissionError):
        analyze([raw(1, "商品", owner="someone-else")])
    def stop(*_):
        raise RuntimeError("已取消")
    with pytest.raises(RuntimeError, match="已取消"):
        rules.analyze_task("tester", [raw(1, "商品标题")], TASK, 80, stop)


@pytest.mark.parametrize("changes", [
    {"target": "  "}, {"target": False}, {"min_profit": True}, {"min_profit": "-0.01"},
    {"min_profit": "0.001"}, {"min_profit": "NaN"}, {"sales_minimums": {}},
    {"sales_minimums": {"7": True}}, {"sales_minimums": {"7": "1"}},
    {"sales_minimums": {"7": 1.0}}, {"sales_minimums": {"14": 1}}, {"sales_minimums": {7: 1}},
])
def test_task_rule_invalid_values_rejected(changes):
    with pytest.raises(ValidationError):
        rules.TaskRule.model_validate({"target": "运动鞋", "min_profit": "0.00", "sales_minimums": {"7": 0}, **changes})


def test_task_rule_decimal_and_trim():
    rule = rules.TaskRule(target="  运动鞋  ", min_profit="10.10", sales_minimums={"7": 0, "60": 1})
    assert rule.target == "运动鞋" and rule.min_profit == Decimal("10.10")


def test_profit_boundary_and_sales_or_with_partial_unknown():
    assert finance(financial_info(sales={"7": 9, "30": 50}))["status"] == "passed"
    assert finance(financial_info(sales={"7": None, "30": 50}))["status"] == "passed"
    assert finance(financial_info(profit=9999))["reason"] == "profit"
    assert finance(financial_info(sales={"7": 9, "30": 49}))["reason"] == "sales"
    assert finance(financial_info(sales={"7": 9, "30": None}))["status"] == "unknown"


def test_known_failure_wins_over_other_missing_metric():
    assert finance(financial_info(profit=0, sales={"7": None, "30": None}))["reason"] == "profit"
    info = financial_info(sales={"7": 0, "30": 0})
    info["当前售价"] = "面议"
    result = finance(info)
    assert result["status"] == "failed" and result["reason"] == "sales" and result["profit_cents"] is None
    assert finance(info, sales={"7": 0})["status"] == "unknown"


@pytest.mark.parametrize("value", [None, True, -1, "0", 0.0])
def test_missing_or_invalid_sales_is_not_zero(value):
    result = finance(financial_info(sales={"7": value}), sales={"7": 0})
    assert result["status"] == "unknown" and result["sales"]["7"] is None
    assert finance(financial_info(sales={"7": 0}), sales={"7": 0})["status"] == "passed"


@pytest.mark.parametrize("status", ["queued", "running", "manual", "error", "expired"])
def test_inactive_comparison_does_not_reuse_old_result(status):
    info = financial_info(profit=0, sales={"7": 0, "30": 0})
    info[comparison.STATE_KEY]["status"] = status
    assert finance(info)["status"] == "unknown"


def test_matching_changes_invalidate_but_price_change_recalculates():
    info = financial_info()
    info["当前售价"] = "200.01"
    assert finance(info)["profit_cents"] == 9999
    info["商品鞋码"] = "43"
    assert finance(info)["status"] == "unknown"
    info = financial_info()
    info[comparison.STATE_KEY]["manual"] = {"sku_id": 101}
    assert finance(info)["status"] == "unknown"


@pytest.mark.parametrize("flag,value", [("stale", True), ("expired", True),
    ("expires_at", "2020-01-01T00:00:00+00:00"), ("expires_at", "bad-date"),
    ("expires_at", "2020-01-01T00:00:00")])
def test_explicit_expiration_never_becomes_a_failure(flag, value):
    info = financial_info(profit=0)
    info[comparison.STATE_KEY]["result"][flag] = value
    assert finance(info)["status"] == "unknown"


def test_no_invented_age_limit_and_valid_partial_result():
    info = financial_info()
    info[comparison.STATE_KEY].update(status="partial")
    info[comparison.STATE_KEY]["result"]["queried_at"] = "2000-01-01T00:00:00+00:00"
    info[comparison.STATE_KEY]["expires_at"] = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    assert finance(info)["status"] == "passed"
    info[comparison.STATE_KEY]["result"]["errors"] = [{"field": "sales7", "code": "NETWORK_ERROR"}]
    assert finance(info, sales={"7": 1})["status"] == "unknown"
    assert finance(info)["status"] == "passed"


def test_errored_price_keeps_known_sales_and_invalid_net_price_is_unknown():
    info = financial_info(sales={"7": 0, "30": 0})
    info[comparison.STATE_KEY]["result"]["errors"] = [{"field": "prices", "code": "NETWORK_ERROR"}]
    assert finance(info)["reason"] == "sales"
    info = financial_info()
    info[comparison.STATE_KEY]["result"]["net_price_cents"] = -1
    assert finance(info)["status"] == "unknown"


def test_malformed_saved_matching_metadata_is_unknown():
    info = financial_info()
    info[comparison.STATE_KEY]["manual"] = ["invalid"]
    assert finance(info)["status"] == "unknown"
    info = financial_info()
    info[comparison.STATE_KEY]["result"]["errors"] = {"unexpected": True}
    assert finance(info)["status"] == "unknown"
