"""重复文案的精确分组与人工样本，独立于利润筛选及 AI 反馈。"""

from __future__ import annotations

import copy
import hashlib
import heapq
import json
import logging
import re
import unicodedata
from collections import Counter, defaultdict
from difflib import SequenceMatcher

from pydantic import BaseModel, ConfigDict, Field

from src import result_cleaning as cleaning
from src import dewu_comparison as comparison
from src.keyword_exclusion import normalize_exclusion_text, matching_excluded_keywords

logger = logging.getLogger(__name__)
REVIEW_KEY = "_duplicate_review"


class AnalysisOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tasks: list[str] = Field(default_factory=list, max_length=200)
    threshold: int = Field(default=80, ge=50, le=100, strict=True)
    min_group_size: int = Field(default=2, ge=2, strict=True)


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def evidence(info: dict) -> str:
    return digest({key: info.get(key) for key in ("商品标题", "商品描述", "商品链接", "商品主图链接", "商品图片列表", "货号", "鞋码", "规格")})


def normalize(text: str) -> str:
    return "".join(character for character in unicodedata.normalize("NFKC", text).casefold()
                   if unicodedata.category(character)[0] in {"L", "N"})


def features(document: dict) -> set[str]:
    result = set()
    for prefix, key in (("t:", "title"), ("d:", "description")):
        text = normalize(document[key])
        if text:
            result.update(prefix + text[index:index + 3] for index in range(max(1, len(text) - 2)))
    return result


def mode(document: dict) -> str:
    return "combined" if normalize(document["description"]) else "title"


def similarity(left: dict, right: dict) -> tuple[int, int]:
    """返回交集/并集，阈值用整数比较，避免显示四舍五入放宽门槛。"""
    if mode(left) != mode(right):
        return 0, 1
    a, b = features(left), features(right)
    if not a or not b:
        return 0, 1
    if any(len(normalize(row[key])) in (1, 2) for row in (left, right) for key in ("title", "description")):
        return (1, 1) if (normalize(left["title"]), normalize(left["description"])) == (normalize(right["title"]), normalize(right["description"])) else (0, 1)
    overlap = len(a & b)
    return overlap, len(a) + len(b) - overlap


def catalog(owner: str, tasks: list[str] | None = None, progress=lambda *_: None, *, rows=None) -> list[dict]:
    """相同商品取最新观测文本，记录所有来源；不套用清洗/人工处理过滤。"""
    grouped = defaultdict(list)
    try:
        for index, ref in enumerate(cleaning.iter_rows(owner) if rows is None else rows):
            record, info = ref["record"], ref["record"]["商品信息"]
            if tasks and record.get("任务名称") not in tasks:
                continue
            fp = evidence(info)
            images = info.get("商品图片列表") or []
            label = info.get(REVIEW_KEY) or {}
            grouped[ref["item_id"]].append({
                "item_id": ref["item_id"], "title": str(info.get("商品标题") or ""),
                "description": str(info.get("商品描述") or ""), "task": str(record.get("任务名称") or ""),
                "seller": str(info.get("卖家昵称") or (record.get("卖家信息") or {}).get("卖家昵称") or ""), "link": str(info.get("商品链接") or ""),
                "image_link": str(images[0] if isinstance(images, list) and images else info.get("商品主图链接") or ""),
                "fingerprint": fp, "source": ref["source"], "mark": label,
                "observed_at": str(record.get("公开信息浏览时间") or ""),
            })
            if index % 100 == 0:
                progress("读取商品", index + 1, 0)
        documents = []
        for item_id, rows in sorted(grouped.items()):
            current = copy.deepcopy(max(rows, key=lambda row: (row["observed_at"], row["source"])))
            marks = [row["mark"] for row in rows if row["mark"].get("fingerprint") == current["fingerprint"]]
            mark = max(marks, key=lambda entry: entry.get("reviewed_at", ""), default={})
            current.update(tasks=sorted({row["task"] for row in rows}), refs=[
                {**{key: row[key] for key in ("source", "item_id", "fingerprint")}, "review_revision": digest(row["mark"])} for row in rows],
                review_status=mark.get("status", "pending"), review_reason=mark.get("reason", ""),
                reviewed_at=mark.get("reviewed_at", ""), reviewed_by=mark.get("reviewed_by", ""),
                review_stale=bool(any(row["mark"] for row in rows) and not marks))
            current.pop("mark", None)
            documents.append(current)
        return documents
    except Exception:
        logger.exception("读取重复文案数据失败，未发布部分结果")
        raise


def signature(documents: list[dict], *, labels=False) -> str:
    return digest([[row["item_id"], row["fingerprint"], row["tasks"],
                    [row["review_status"], row["reviewed_at"]] if labels else None] for row in documents])


def review_revision(document: dict) -> str:
    return digest([document[key] for key in ("fingerprint", "review_status", "review_reason", "reviewed_at", "reviewed_by")])


def common_fragments(documents: list[dict], key: str) -> list[str]:
    """保留代表原文中每一条成员都包含的连续文本，不拼接离散片段。"""
    fragments = [documents[0][key]]
    for text in dict.fromkeys(row[key] for row in documents[1:]):
        pieces = []
        for fragment in fragments:
            if fragment in text:
                pieces.append(fragment)
                continue
            for block in SequenceMatcher(None, fragment, text, autojunk=False).get_matching_blocks():
                part = fragment[block.a:block.a + block.size].strip()
                if len(normalize(part)) >= 3:
                    pieces.append(part)
        fragments = list(dict.fromkeys(pieces))
        if not fragments:
            break
    return [part.strip() for part in fragments if len(normalize(part)) >= 3]


def group_documents(documents: list[dict], options: AnalysisOptions, progress=lambda *_: None) -> dict:
    buckets = defaultdict(list)
    for row in documents:
        if normalize(row["title"]) or normalize(row["description"]):
            buckets[(mode(row), normalize(row["title"]), normalize(row["description"]))].append(row)
    keys = sorted(buckets)
    representatives = [buckets[key][0] for key in keys]
    token_sets = [features(row) for row in representatives]
    sizes = [len(buckets[key]) for key in keys]
    adjacency = [set() for _ in keys]
    frequencies = Counter(token for tokens in token_sets for token in tokens)
    inverted = defaultdict(list)
    for index, tokens in enumerate(token_sets):
        if index % 10 == 0:
            progress("比较相似文案", index, len(keys))
        # 全局稀有片段优先的前缀过滤；达标文档的两个前缀必有交集。
        prefix_length = len(tokens) - (options.threshold * len(tokens) + 99) // 100 + 1
        prefix = sorted(tokens, key=lambda token: (frequencies[token], token))[:prefix_length]
        candidates = set()
        for token in prefix:
            progress("比较相似文案", index, len(keys))
            for other in inverted[(keys[index][0], token)]:
                if 100 * min(len(tokens), len(token_sets[other])) >= options.threshold * max(len(tokens), len(token_sets[other])):
                    candidates.add(other)
        for number, other in enumerate(candidates):
            if number % 1000 == 0:
                progress("比较相似文案", index, len(keys))
            overlap = len(tokens & token_sets[other])
            union = len(tokens) + len(token_sets[other]) - overlap
            if 100 * overlap >= options.threshold * union:
                numerator, denominator = similarity(representatives[index], representatives[other])
                if 100 * numerator >= options.threshold * denominator:
                    adjacency[index].add(other)
                    adjacency[other].add(index)
        for token in prefix:
            inverted[(keys[index][0], token)].append(index)

    available = set(range(len(keys)))
    heap = [(-(sizes[index] + sum(sizes[other] for other in adjacency[index])), index) for index in available]
    heapq.heapify(heap)
    groups = []
    processed = 0
    while heap:
        negative, center = heapq.heappop(heap)
        if center not in available:
            continue
        neighbors = adjacency[center] & available
        size = sizes[center] + sum(sizes[other] for other in neighbors)
        if -negative != size:
            heapq.heappush(heap, (-size, center))
            continue
        if size < options.min_group_size:
            break
        indices = [center] + sorted(neighbors)
        available.difference_update(indices)
        members = [row for index in indices for row in buckets[keys[index]]]
        representative = representatives[center]
        scores = {}
        for row in members:
            numerator, denominator = similarity(representative, row)
            scores[row["item_id"]] = round(100 * numerator / denominator, 2)
        groups.append({"id": digest([options.model_dump(), sorted((row["item_id"], row["fingerprint"]) for row in members)])[:24],
                       "representative_id": representative["item_id"], "mode": keys[center][0],
                       "members": [row["item_id"] for row in members], "scores": scores, "size": size,
                       "min_similarity": min(scores.values()),
                       "common_title": common_fragments(members, "title"),
                       "common_description": common_fragments(members, "description")})
        processed += size
        progress("整理审核组", processed, len(documents))
    groups.sort(key=lambda row: (-row["size"], -row["min_similarity"], row["id"]))
    for index, group in enumerate(groups, 1):
        group["number"] = index
    return {"groups": groups, "documents": documents, "data_signature": signature(documents),
            "total_documents": len(documents), "grouped_documents": sum(group["size"] for group in groups),
            "empty_documents": sum(not normalize(row["title"]) and not normalize(row["description"]) for row in documents)}


def review_items(owner: str, actor: str, documents: list[dict], status: str, reason: str, expected_versions=None) -> dict:
    outcomes = []
    # 当前去重商品必须仍与快照一致，不能把旧标题的结论传播到最新观测。
    current = {row["item_id"]: row for row in catalog(owner)}
    for document in documents:
        latest = current.get(document["item_id"])
        if latest is None or latest["fingerprint"] != document["fingerprint"]:
            outcomes.append({"item_id": document["item_id"], "success": False, "error": "商品已变化或不存在，请重新分析"})
            continue
        if expected_versions is not None and expected_versions.get(document["item_id"]) != review_revision(latest):
            outcomes.append({"item_id": document["item_id"], "success": False, "error": "审核状态已被修改，请刷新该组后重试"})
            continue
        details = []
        for source in latest["refs"]:
            try:
                ref = comparison.find_row(source["source"], source["item_id"], owner)
                if ref is None:
                    raise cleaning.CleaningConflict("商品不存在或无权访问")

                def update(info):
                    if evidence(info) != document["fingerprint"]:
                        raise cleaning.CleaningConflict("该来源内容已变化，请重新审核")
                    if digest(info.get(REVIEW_KEY) or {}) != source["review_revision"]:
                        raise cleaning.CleaningConflict("审核状态已被并发修改，请刷新后重试")
                    info[REVIEW_KEY] = {"status": status, "reason": reason, "fingerprint": document["fingerprint"],
                                        "reviewed_at": cleaning.now(), "reviewed_by": actor}
                    return True
                if not comparison.mutate(ref, update):
                    raise cleaning.CleaningConflict("商品已变化或不存在")
                details.append({"source": source["source"], "success": True})
            except cleaning.CleaningConflict as exc:
                details.append({"source": source["source"], "success": False, "error": str(exc)})
            except Exception:
                logger.exception("保存重复文案人工审核失败")
                details.append({"source": source["source"], "success": False, "error": "保存失败，请查看服务日志"})
        outcomes.append({"item_id": document["item_id"], "success": all(row["success"] for row in details), "sources": details})
    return {"items": outcomes, "saved": sum(row["success"] for row in outcomes)}


def diff_parts(reference: str, text: str) -> list[dict]:
    return [{"kind": tag, "before": reference[a:b], "text": text[c:d]}
            for tag, a, b, c, d in SequenceMatcher(None, reference, text, autojunk=False).get_opcodes()]


def phrase_map(document: dict) -> dict[str, str]:
    result = {}
    for key in ("title", "description"):
        text = document[key]
        for match in re.finditer(r"[㐀-鿿]+", text):
            span = match.group()
            for length in range(2, 13):
                for index in range(len(span) - length + 1):
                    raw = span[index:index + length]
                    result.setdefault(normalize_exclusion_text(raw), raw)
        atom = r"[A-Za-zＡ-Ｚａ-ｚ][A-Za-z0-9Ａ-Ｚａ-ｚ０-９-]*"
        for match in re.finditer(atom + r"(?:[ \t]+" + atom + r")*", text):
            words = list(re.finditer(atom, match.group()))
            for index in range(len(words)):
                for end in range(index, min(index + 3, len(words))):
                    word = match.group()[words[index].start():words[end].end()]
                    if 2 <= len(word) <= 120:
                        result.setdefault(normalize_exclusion_text(word), word)
    return result


def phrases(document: dict) -> set[str]:
    return set(phrase_map(document))


def keyword_candidates(documents: list[dict], groups: list[dict], progress=lambda *_: None) -> dict:
    fake = [row for row in documents if row["review_status"] == "fake"]
    occurrences = defaultdict(set)
    originals = {}
    for index, row in enumerate(fake):
        progress("提取假货共同短语", index, len(fake))
        for word, raw in phrase_map(row).items():
            occurrences[word].add(row["item_id"])
            originals.setdefault(word, raw)
    occurrences = {word: ids for word, ids in occurrences.items() if len(ids) >= 2}
    # 相同命中集合只展示较完整短语；不把不相邻文字拼成新关键词。
    equivalents = defaultdict(list)
    for word, ids in occurrences.items():
        equivalents[frozenset(ids)].append(word)
    selected = {}
    for ids, words in equivalents.items():
        kept = []
        for word in sorted(words, key=lambda value: (-len(value), value)):
            if not any(word in existing for existing in kept):
                selected[word] = set(ids)
                kept.append(word)
    background = Counter()
    actual_fake = defaultdict(set)
    words = list(selected)
    for index, row in enumerate(documents):
        if index % 100 == 0:
            progress("统计未标注商品命中", index, len(documents))
        # 词条是字面子串：英文词即使出现在另一个长词内部，也必须计入真实命中。
        hits = matches(row, words)
        if row["review_status"] != "fake":
            background.update(hits)
        else:
            for word in hits:
                actual_fake[word].add(row["item_id"])
    membership = {item_id: group["id"] for group in groups for item_id in group["members"]}
    by_id = {row["item_id"]: row for row in documents}
    candidates = []
    for word in selected:
        ids = actual_fake[word]
        covered = {membership[item_id] for item_id in ids if item_id in membership}
        candidates.append({"word": originals[word], "fake_count": len(ids), "fake_group_count": len(covered),
                           "unmarked_count": background[word], "example_ids": sorted(ids)[:3],
                           "examples": [{"item_id": item_id, "title": by_id[item_id]["title"], "description": by_id[item_id]["description"]}
                                        for item_id in sorted(ids)[:3]]})
    candidates.sort(key=lambda row: (-row["fake_group_count"], -row["fake_count"], row["unmarked_count"], -len(row["word"]), row["word"]))
    return {"candidates": candidates, "fake_documents": len(fake), "documents": documents,
            "data_signature": signature(documents, labels=True)}


def matches(document: dict, words: list[str]) -> list[str]:
    return matching_excluded_keywords({"exclude_keywords_enabled": True, "exclude_keywords": words},
                                      {"商品标题": document["title"], "商品描述": document["description"]})
