"""统一商品清理的纯分析规则：任务内词频、保守分组及三值财务判定。"""

from __future__ import annotations

import copy
import re
from collections import defaultdict, deque
from datetime import datetime, timezone
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src import dewu_comparison as comparison
from src import duplicate_review as review
from src.keyword_exclusion import normalize_exclusion_text


class TaskRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: str = Field(min_length=1, max_length=4000, strict=True)
    min_profit: Decimal = Field(ge=0, decimal_places=2, allow_inf_nan=False)
    sales_minimums: dict[str, int]

    @field_validator("target")
    @classmethod
    def valid_target(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("请填写商品目标")
        return value

    @field_validator("min_profit", mode="before")
    @classmethod
    def valid_profit(cls, value):
        if isinstance(value, bool):
            raise ValueError("最低差价须为非负金额")
        return value

    @field_validator("sales_minimums", mode="before")
    @classmethod
    def valid_sales(cls, value):
        if not isinstance(value, dict) or not value:
            raise ValueError("请至少选择一个销量周期")
        if any(day not in {"7", "30", "60"} or type(count) is not int or count < 0
               for day, count in value.items()):
            raise ValueError("销量周期仅支持 7、30、60 天，最低销量须为非负整数")
        return value


def _variants(document):
    return document.get("variants") or [document]


def word_hits(documents: list[dict], word: str) -> list[str]:
    """与任务排除词相同的字面匹配；不同文案版本仍按商品 ID 去重。"""
    return sorted({row["item_id"] for row in documents
                   if any(review.matches(variant, [word]) for variant in _variants(row))})


def _similar(left, right, threshold):
    numerator, denominator = review.similarity(left, right)
    return 100 * numerator >= threshold * denominator


def ranked_phrase(word):
    """自动排行榜仅接受连续 2～4 个汉字。"""
    return isinstance(word, str) and re.fullmatch(r"[㐀-䶿一-鿿]{2,4}", word) is not None


def extract_terms(documents, progress):
    """完整词候选复用多模式字面扫描及不同商品频次统计。"""
    from src import product_cleaning_terms as terms
    originals, buckets, variants = {}, {}, defaultdict(list)
    for index, document in enumerate(documents):
        if index % 100 == 0:
            progress("统计任务内重复短语", index, len(documents))
        texts = tuple(normalize_exclusion_text(document[field]) for field in ("title", "description"))
        variants[document["item_id"]].append(document)
        if texts in buckets:
            buckets[texts].add(document["item_id"])
            continue
        buckets[texts] = {document["item_id"]}
        for key, raw in terms.phrase_map(document).items():
            if ranked_phrase(raw):
                originals.setdefault(key, raw)
    edges, failures, endings = [{}], [0], [[]]
    for index, word in enumerate(originals):
        if index % 1000 == 0:
            progress("构建任务短语索引", index, len(originals))
        node = 0
        for character in word:
            if character not in edges[node]:
                edges[node][character] = len(edges)
                edges.append({}); failures.append(0); endings.append([])
            node = edges[node][character]
        endings[node].append(word)
    queue = deque(edges[0].values())
    visited = 0
    while queue:
        node = queue.popleft()
        visited += 1
        if visited % 1000 == 0:
            progress("建立短语匹配索引", visited, len(edges))
        for character, child in edges[node].items():
            queue.append(child)
            failure = failures[node]
            while failure and character not in edges[failure]:
                failure = failures[failure]
            failures[child] = edges[failure].get(character, 0)
            endings[child].extend(endings[failures[child]])
    hits = defaultdict(set)
    for index, (texts, ids) in enumerate(buckets.items()):
        progress("核对任务关键词命中", index, len(buckets))
        found = set()
        for text in texts:
            node = 0
            for offset, character in enumerate(text):
                if offset and offset % 10000 == 0:
                    progress("核对任务关键词命中", index, len(buckets))
                while node and character not in edges[node]:
                    node = failures[node]
                node = edges[node].get(character, 0)
                found.update(endings[node])
        for word in found:
            hits[word].update(ids)
    kept, terms = defaultdict(list), []
    for index, word in enumerate(sorted(originals, key=lambda value: (-len(value), value))):
        if index % 100 == 0:
            progress("整理完整关键词", index, len(originals))
        ids = tuple(sorted(hits[word]))
        if len(ids) < 2 or any(word in longer for longer in kept[ids]):
            continue
        kept[ids].append(word)
        example = next(row for row in variants[ids[0]] if review.matches(row, [word]))
        field = "title" if review.matches({**example, "description": ""}, [word]) else "description"
        terms.append({"word": originals[word], "hit_ids": list(ids), "hit_count": len(ids),
                      "coverage": round(100 * len(ids) / len(variants), 2), "example": example[field],
                      "example_id": example["item_id"], "example_link": example.get("link", "")})
    return terms


def analyze_task(owner: str, raw: list[dict], task: dict, threshold: int, progress) -> dict:
    """仅分析调用方给出的固定快照，不读写存储，也不混入其他任务文案。"""
    options = review.AnalysisOptions(tasks=[task["name"]], threshold=threshold)
    records = defaultdict(list)
    for ref in raw:
        if ref["record"].get("任务名称") != task["name"]:
            continue
        if ref.get("owner_id") and ref["owner_id"] != owner:
            raise PermissionError("商品快照不属于当前用户")
        records[ref["item_id"]].append(copy.deepcopy(ref))
    selected = [ref for refs in records.values() for ref in refs]
    documents = review.catalog(owner, [task["name"]], progress, rows=selected)
    for document in documents:
        variants = {}
        for ref in records[document["item_id"]]:
            info = ref["record"]["商品信息"]
            title, description = str(info.get("商品标题") or ""), str(info.get("商品描述") or "")
            key = review.digest([title, description])
            variant = variants.setdefault(key, {
                **document, "title": title, "description": description, "text_fingerprint": key,
                "fingerprint": review.evidence(info), "link": str(info.get("商品链接") or ""),
                "source": ref["source"], "observed_at": str(ref["record"].get("公开信息浏览时间") or ""),
                "refs": [],
            })
            variant["refs"].append({"source": ref["source"], "item_id": ref["item_id"],
                                    "fingerprint": review.evidence(info)})
        document.update(variants=list(variants.values()), variant_count=len(variants))

    # 相同商品存在差异很大的旧文案时，不把最新版本的相似性扩大到全部来源。
    stable = [row for row in documents if all(_similar(left, right, threshold)
              for left in _variants(row) for right in _variants(row))]
    groups = review.group_documents(stable, options, progress)["groups"]
    by_id = {row["item_id"]: row for row in documents}
    safe_groups = []
    for group in groups:
        representative = by_id[group["representative_id"]]
        members = [item for item in group["members"] if all(
            _similar(left, right, threshold) for left in _variants(representative)
            for right in _variants(by_id[item]))]
        if len(members) < 2:
            continue
        scores = {}
        for item in members:
            scores[item] = min(round(100 * numerator / denominator, 2)
                               for left in _variants(representative) for right in _variants(by_id[item])
                               for numerator, denominator in [review.similarity(left, right)])
        group.update(members=members, size=len(members), scores=scores,
                     min_similarity=min(scores.values()),
                     common_title=review.common_fragments([by_id[item] for item in members], "title"),
                     common_description=review.common_fragments([by_id[item] for item in members], "description"))
        group["id"] = review.digest([task["key"], threshold, sorted(
            (item, sorted(variant["text_fingerprint"] for variant in _variants(by_id[item])))
            for item in members)])[:24]
        safe_groups.append(group)
    safe_groups.sort(key=lambda row: (-row["size"], -row["min_similarity"], row["id"]))
    for number, group in enumerate(safe_groups, 1):
        group["number"] = number

    terms = task_terms(documents, safe_groups, progress)
    for group in safe_groups:
        members = set(group["members"])
        group["keyword_count"] = sum(len(members.intersection(term["hit_ids"])) >= 2 for term in terms)
    from src import product_cleaning_terms as vocabulary
    return {"task_key": task["key"], "task_name": task["name"], "documents": documents,
            "groups": safe_groups, "terms": terms, "total_documents": len(documents),
            "keyword_version": dict(vocabulary.VERSION), "records_by_item": dict(records)}


def task_terms(documents, groups, progress):
    """只更新关键词，不重新分组或修改证据；同一商品的文案版本仍合并计数。"""
    terms = extract_terms([variant for doc in documents for variant in _variants(doc)], progress)
    by_id = {row["item_id"]: row for row in documents}
    membership = {item: group["id"] for group in groups for item in group["members"]}
    for term in terms:
        ids = term["hit_ids"]
        example = next(variant for variant in _variants(by_id[ids[0]]) if review.matches(variant, [term["word"]]))
        field = "title" if review.matches({**example, "description": ""}, [term["word"]]) else "description"
        term.update(id=review.digest(normalize_exclusion_text(term["word"])), hit_ids=ids,
                    hit_count=len(ids), coverage=round(100 * len(ids) / len(documents), 2),
                    group_count=len({membership[item] for item in ids if item in membership}),
                    example=example[field], example_id=example["item_id"], example_link=example["link"])
    terms.sort(key=lambda row: (-row["hit_count"], -row["group_count"], -len(row["word"]), row["word"]))
    return terms


def _expired(value: dict) -> bool:
    if value.get("stale") is True or value.get("expired") is True:
        return True
    deadline = value.get("expires_at")
    if deadline is None or deadline == "":
        return False
    try:
        parsed = datetime.fromisoformat(str(deadline).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return True
        return parsed <= datetime.now(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return True


def financial(info: dict, rule: dict | TaskRule) -> dict:
    """差价达标且任一所选销量周期达标；未知不作零，已知失败可独立确定淘汰。"""
    # 独立调用允许只传财务规则，完整设置仍必须通过 TaskRule 校验目标。
    settings = rule if isinstance(rule, TaskRule) else TaskRule.model_validate({"target": "财务判定", **rule})
    state = info.get(comparison.STATE_KEY)
    state = state if isinstance(state, dict) else {}
    result = state.get("result")
    result = result if isinstance(result, dict) else {}
    outcome = {"status": "unknown", "reason": "missing", "message": "比较数据不足或已失效，保留待补充",
               "profit_cents": None, "sales": {day: None for day in settings.sales_minimums}}
    if state.get("status") not in {"complete", "partial"} or _expired(state) or _expired(result):
        return outcome
    try:
        current = comparison.inputs(info)
    except (AttributeError, TypeError, ValueError):
        return outcome
    if (not current["article_no"] or not current["size"]
            or (result.get("article_no"), result.get("size")) != (current["article_no"], current["size"])
            or current["sku_id"] and result.get("sku_id") != current["sku_id"]):
        return outcome
    errors = result.get("errors") or []
    if not isinstance(errors, list):
        return outcome
    error_fields = {str(error.get("field") or "") for error in errors if isinstance(error, dict)}
    valid = comparison.comparison(info)
    profit = valid.get("profit_cents") if "prices" not in error_fields else None
    if type(result.get("net_price_cents")) is not int or result["net_price_cents"] < 0:
        profit = None
    sales = result.get("sales")
    sales = sales if isinstance(sales, dict) else {}
    counts = {}
    for day in settings.sales_minimums:
        count = sales.get(day, sales.get(int(day)))
        counts[day] = count if type(count) is int and count >= 0 and "sales" not in error_fields and "sales" + day not in error_fields else None
    outcome.update(profit_cents=profit, sales=counts)
    if profit is not None and profit < int(settings.min_profit * 100):
        outcome.update(status="failed", reason="profit", message=f"差价未达标：最低 {settings.min_profit:.2f} 元")
        return outcome
    sales_passed = any(count is not None and count >= settings.sales_minimums[day] for day, count in counts.items())
    if not sales_passed and all(count is not None for count in counts.values()):
        outcome.update(status="failed", reason="sales", message="所选销量周期均未达到最低销量")
    elif profit is not None and sales_passed:
        outcome.update(status="passed", reason="", message="差价达标且至少一个所选销量周期达标")
    return outcome


FINANCIAL_PROTECTION_VERSION = 1


def financial_product(records, rule):
    """同任务同商品聚合：任一达标优先，其次待补全，全部明确失败才允许清理。"""
    sources = [{"source": ref.get("source", ""),
                "financial": financial(ref["record"]["商品信息"], rule)} for ref in records]
    values = [row["financial"] for row in sources]
    chosen = next((value for value in values if value["status"] == "passed"), None)
    chosen = chosen or next((value for value in values if value["status"] == "unknown"), None)
    chosen = chosen or (values[0] if values else {
        "status": "unknown", "reason": "missing", "message": "没有有效比较数据，保留待补全",
        "profit_cents": None, "sales": {}})
    settings = rule if isinstance(rule, TaskRule) else TaskRule.model_validate({"target": "财务判定", **rule})
    return {**chosen, "sources": sources, "rule": settings.model_dump(mode="json"),
            "protection_version": FINANCIAL_PROTECTION_VERSION}


def task_financials(task, rule):
    records = defaultdict(list)
    for ref in task["raw"]:
        records[ref["item_id"]].append(ref)
    overrides = task.get("financial_records_by_item", {})
    return {doc["item_id"]: financial_product(overrides.get(doc["item_id"], records[doc["item_id"]]), rule)
            for doc in task["documents"]}


def financial_counts(ids, financials):
    counts = {"total": 0, "eligible": 0, "protected": 0, "pending": 0}
    for item in set(ids):
        counts["total"] += 1
        status = financials.get(item, {}).get("status", "unknown")
        counts[{"failed": "eligible", "passed": "protected"}.get(status, "pending")] += 1
    return counts
