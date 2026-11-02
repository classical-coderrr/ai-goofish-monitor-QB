"""重复商品自动提词、单条人工提词和固定版本导出；不写商品审核结论。"""

from __future__ import annotations

import copy
import logging
import os
import re
import uuid
from collections import defaultdict
from datetime import datetime

from filelock import FileLock, Timeout

from src import duplicate_review as review
from src import duplicate_review_jobs as jobs
from src import result_cleaning as cleaning
from src.keyword_exclusion import normalize_exclusion_text

logger = logging.getLogger(__name__)
ALGORITHM_VERSION = 1
LABELS = {"pending": "待处理", "extracted": "已提取", "skipped": "已跳过"}


def text_fingerprint(document: dict) -> str:
    return review.digest([document["title"], document["description"]])


def manual_key(document: dict) -> str:
    return review.digest([document["item_id"], text_fingerprint(document)])


def group_key(documents: list[dict]) -> str:
    return review.digest([ALGORITHM_VERSION, sorted((row["item_id"], text_fingerprint(row)) for row in documents)])


def extract_terms(documents: list[dict], progress=lambda *_: None) -> list[dict]:
    """按不同商品计数；只在命中集合相同时压缩被更长短语包含的片段。"""
    originals, hits, buckets = {}, defaultdict(set), defaultdict(list)
    for index, document in enumerate(documents):
        progress("统计组内重复短语", index, len(documents))
        buckets[(normalize_exclusion_text(document["title"]), normalize_exclusion_text(document["description"]))].append(document)
    for bucket in buckets.values():
        for key, raw in review.phrase_map(bucket[0]).items():
            originals.setdefault(key, raw)
        # 旧候选器略过单字母，新流程的“1 个拉丁词”也允许独立的 A、X 等词。
        for field in ("title", "description"):
            for match in re.finditer(r"(?<![A-Za-zＡ-Ｚａ-ｚ0-9０-９-])[A-Za-zＡ-Ｚａ-ｚ](?![A-Za-zＡ-Ｚａ-ｚ0-9０-９-])", bucket[0][field]):
                originals.setdefault(normalize_exclusion_text(match.group()), match.group())
    # 用既有字面匹配复核；候选可能位于更长拉丁词内部，不能只数生成次数。
    for index, word in enumerate(originals):
        if index % 100 == 0:
            progress("核对关键词命中", index, len(originals))
        for number, bucket in enumerate(buckets.values()):
            if number % 1000 == 0:
                progress("核对关键词命中", index, len(originals))
            if review.matches(bucket[0], [word]):
                hits[word].update(document["item_id"] for document in bucket)
    kept_by_hits, terms = defaultdict(list), []
    for index, word in enumerate(sorted(originals, key=lambda value: (-len(value), value))):
        if index % 100 == 0:
            progress("整理完整短语", index, len(originals))
        ids = tuple(sorted(hits[word]))
        if len(ids) < 2 or any(word in longer for longer in kept_by_hits[ids]):
            continue
        kept_by_hits[ids].append(word)
        example = next(document for document in documents if document["item_id"] == ids[0])
        field = "title" if review.matches({**example, "description": ""}, [word]) else "description"
        terms.append({"word": originals[word], "hit_ids": list(ids), "hit_count": len(ids),
                      "coverage": round(100 * len(ids) / len(documents), 2), "example": example[field],
                      "example_id": example["item_id"], "example_link": example.get("link", "")})
    return sorted(terms, key=lambda row: (-row["hit_count"], -len(row["word"]), row["word"]))


def analyze(owner: str, documents: list[dict], options: review.AnalysisOptions, progress) -> dict:
    result = review.group_documents(documents, options, progress)
    index = jobs.state(owner).get("organize_groups", {})
    by_document_id = {row["item_id"]: row for row in documents}
    cached_results = {}
    for number, group in enumerate(result["groups"]):
        progress("自动提取重复组关键词", number, len(result["groups"]))
        members = [by_document_id[item] for item in group["members"]]
        key = group_key(members)
        cached = index.get(key)
        terms = None
        if cached:
            try:
                if cached["job_id"] not in cached_results:
                    cached_results[cached["job_id"]] = load(owner, cached["job_id"])
                previous = cached_results[cached["job_id"]]
                old_group = next(row for row in previous["groups"] if row.get("cache_key") == key)
                terms = copy.deepcopy(old_group["keywords"])
            except (FileNotFoundError, ValueError, KeyError, StopIteration, cleaning.CleaningConflict):
                logger.exception("历史提词缓存不可用，将重新统计当前组")
        reused = terms is not None
        if terms is None:
            terms = extract_terms(members, progress)
        # 链接或来源变化不影响词频，但示例必须来自当前批次。
        by_id = {row["item_id"]: row for row in members}
        for term in terms:
            term["example_link"] = by_id[term["example_id"]].get("link", "")
        group.update(keywords=terms, cache_key=key, reused=reused)
    grouped = {item for group in result["groups"] for item in group["members"]}
    result.update(kind="organize", algorithm_version=ALGORITHM_VERSION,
                  single_ids=[row["item_id"] for row in documents if row["item_id"] not in grouped])
    return result


def publish(value: dict, job_id: str, result: dict):
    index = value.setdefault("organize_groups", {})
    for group in result["groups"]:
        index[group["cache_key"]] = {"job_id": job_id}
    saved = value.get("organize_manual", {})
    documents = {row["item_id"]: row for row in result["documents"]}
    value.setdefault("organize_batches", {})[job_id] = {"version": 0, "singles": {
        item: copy.deepcopy(saved.get(manual_key(documents[item]), {
            "status": "pending", "words": [], "revision": "", "updated_at": "", "updated_by": ""}))
        for item in result["single_ids"]}}


def load(owner: str, job_id: str) -> dict:
    result = jobs.load_result(owner, job_id)
    if result.get("kind") != "organize":
        raise ValueError("请选择商品分组与提词批次")
    return result


def batch_state(owner: str, job_id: str) -> dict:
    batch = (jobs.state(owner).get("organize_batches") or {}).get(job_id)
    if batch is None:
        raise cleaning.CleaningConflict("批次处理状态不存在，请重新分析")
    return batch


def active_groups(result: dict, batch: dict) -> list[dict]:
    removed = set(batch.get("deleted_groups", []))
    return [group for group in result["groups"] if group["id"] not in removed]


def active_singles(result: dict, batch: dict) -> list[str]:
    removed = set(batch.get("deleted_singles", []))
    return [item for item in result["single_ids"] if item not in removed]


def summary(result: dict, batch: dict) -> dict:
    groups, singles = active_groups(result, batch), active_singles(result, batch)
    states = [batch["singles"][item] for item in singles]
    grouped = sum(group["size"] for group in groups)
    return {"total_documents": grouped + len(singles), "group_count": len(groups),
            "grouped_documents": grouped, "single_count": len(singles),
            "keyword_count": sum(len(group["keywords"]) for group in groups),
            "deleted_documents": result["total_documents"] - grouped - len(singles),
            "delete_active": bool(batch.get("delete_active")), "requires_reanalysis": bool(batch.get("delete_incomplete")),
            "pending": sum(row["status"] == "pending" for row in states),
            "extracted": sum(row["status"] == "extracted" for row in states),
            "skipped": sum(row["status"] == "skipped" for row in states), "version": batch["version"]}


def job_info(owner: str, job_id: str) -> dict:
    record = jobs.get_job(owner, job_id)
    if record["kind"] not in {"organize", "organize_agent"}:
        raise ValueError("请选择商品分组与提词批次")
    if record["status"] == "complete":
        result = load(owner, job_id)
        record["summary"] = summary(result, batch_state(owner, job_id))
    return record


def history(owner: str, page: int, limit: int) -> dict:
    rows = sorted((row for row in (jobs.state(owner).get("jobs") or {}).values() if row["kind"] == "organize"),
                  key=lambda row: row["created_at"], reverse=True)
    return {"items": rows[(page - 1) * limit:page * limit], "total_items": len(rows)}


def group_page(owner: str, job_id: str, page: int, limit: int) -> dict:
    result = load(owner, job_id)
    batch = batch_state(owner, job_id)
    groups = active_groups(result, batch)
    documents = {row["item_id"]: row for row in result["documents"]}
    rows = []
    for group in groups[(page - 1) * limit:page * limit]:
        rows.append({**group, "keywords": group["keywords"][:20], "keyword_count": len(group["keywords"]),
                     "representative": documents[group["representative_id"]]})
    return {"items": rows, "total_items": len(groups), "version": batch["version"]}


def group_detail(owner: str, job_id: str, group_id: str, kind: str, page: int, limit: int) -> dict:
    result = load(owner, job_id)
    group = next((row for row in active_groups(result, batch_state(owner, job_id)) if row["id"] == group_id), None)
    if group is None:
        raise FileNotFoundError("分组不存在或无权访问")
    if kind == "terms":
        rows = group["keywords"]
    else:
        ids = set(group["members"])
        rows = [{**row, "similarity": group["scores"][row["item_id"]]} for row in result["documents"] if row["item_id"] in ids]
    return {"items": rows[(page - 1) * limit:page * limit], "total_items": len(rows)}


def single_page(owner: str, job_id: str, status: str, page: int, limit: int) -> dict:
    result, batch = load(owner, job_id), batch_state(owner, job_id)
    current = {row["item_id"]: row for row in review.catalog(owner, result["options"]["tasks"])}
    singles = set(active_singles(result, batch))
    rows = []
    for document in result["documents"]:
        item = document["item_id"]
        if item not in singles:
            continue
        mark = batch["singles"][item]
        if status != "all" and mark["status"] != status:
            continue
        stale = item not in current or text_fingerprint(current[item]) != text_fingerprint(document)
        rows.append({**document, "text_fingerprint": text_fingerprint(document), "processing": mark, "stale": stale,
                     "agent_decisions": batch.get("agent_decisions", {}).get(item, [])})
    return {"items": rows[(page - 1) * limit:page * limit], "total_items": len(rows), "summary": summary(result, batch)}


def save_single(owner: str, actor: str, job_id: str, item_id: str, status: str, words: list[str],
                fingerprint: str, expected_revision: str) -> dict:
    result = load(owner, job_id)
    document = next((row for row in result["documents"] if row["item_id"] == item_id and item_id in result["single_ids"]), None)
    if document is None:
        raise FileNotFoundError("该商品不属于本批次单条列表")
    if fingerprint != text_fingerprint(document):
        raise cleaning.CleaningConflict("页面商品版本不一致，请刷新")
    if status not in {"extracted", "skipped"}:
        raise ValueError("处理状态无效")
    cleaned = {}
    for word in words:
        word = word.strip()
        if not word or len(word) > 120 or any(ord(character) < 32 for character in word):
            raise ValueError("关键词须为 1～120 字的单行原文")
        if not review.matches(document, [word]):
            raise ValueError("关键词必须存在于该商品的标题或描述中，不能跨字段拼接")
        cleaned.setdefault(normalize_exclusion_text(word), word)
    if status == "extracted" and not cleaned:
        raise ValueError("请添加至少一个关键词，或选择“不提取，跳过”")
    if status == "skipped" and cleaned:
        raise ValueError("跳过商品时不能同时提交关键词")
    saved = None

    def update(value):
        nonlocal saved
        if any(row.get("kind") == "organize_agent" and row.get("status") in {"running", "cancelling"}
               and row.get("delete_phase") == "deleting" for row in value.get("jobs", {}).values()):
            raise cleaning.CleaningConflict("Agent 正在归档删除原始记录，请等待本轮写入结束后再保存人工提词")
        batch = value["organize_batches"][job_id]
        if item_id in batch.get("deleted_singles", []):
            raise FileNotFoundError("该商品已从当前批次删除")
        if batch.get("delete_active"):
            raise cleaning.CleaningConflict("当前批次正在删除，请等待完成")
        old = batch["singles"][item_id]
        if old["revision"] != expected_revision:
            raise cleaning.CleaningConflict("这条商品已被其他操作修改，请刷新后重试")
        current = next((row for row in review.catalog(owner, result["options"]["tasks"]) if row["item_id"] == item_id), None)
        if current is None or text_fingerprint(current) != fingerprint:
            raise cleaning.CleaningConflict("该商品文案已变化或无权访问，请重新分析；其他已处理结果仍保留")
        if old["status"] == status and old["words"] == list(cleaned.values()):
            saved = copy.deepcopy(old)
            return
        saved = {"status": status, "words": list(cleaned.values()), "revision": uuid.uuid4().hex,
                 "updated_at": cleaning.now(), "updated_by": actor}
        batch["singles"][item_id] = saved
        batch["version"] += 1
        value.setdefault("organize_manual", {})[manual_key(document)] = copy.deepcopy(saved)

    jobs.mutate(owner, update)
    return {"item_id": item_id, "processing": saved}


HEADERS = ["批次", "来源类型", "组号或商品 ID", "关键词", "命中商品数", "组内商品数", "覆盖率（%）", "来源任务",
           "原文示例", "示例商品链接", "处理状态", "处理时间"]


def export_rows(job_id: str, result: dict, batch: dict):
    documents = {row["item_id"]: row for row in result["documents"]}
    for group in active_groups(result, batch):
        for term in group["keywords"] or [None]:
            ids = term["hit_ids"] if term else group["members"]
            example = documents[term["example_id"] if term else group["representative_id"]]
            tasks = sorted({task for item in ids for task in documents[item]["tasks"]})
            yield [job_id, "重复商品", group["number"], term["word"] if term else "", term["hit_count"] if term else 0,
                   group["size"], term["coverage"] if term else None, "；".join(tasks),
                   term["example"] if term else example["title"], example.get("link", ""),
                   "自动提取" if term else "未发现重复关键词", result["created_at"]]
    for item in active_singles(result, batch):
        mark, document = batch["singles"][item], documents[item]
        if mark["status"] == "pending":
            continue
        for word in mark["words"] or [""]:
            field = "title" if not word or review.matches({**document, "description": ""}, [word]) else "description"
            yield [job_id, "单条商品", item, word, 1 if word else 0, 1, 100 if word else None,
                   "；".join(document["tasks"]), document[field], document.get("link", ""), LABELS[mark["status"]], mark["updated_at"]]


def export(owner: str, job_id: str) -> dict:
    from src.duplicate_review_exports import workbook
    from src import data_tables
    from src.storage.result_cleaning_state import validate_path

    result, batch = load(owner, job_id), batch_state(owner, job_id)
    if batch.get("delete_active") or batch.get("delete_incomplete"):
        raise cleaning.CleaningConflict("本批次有删除尚未确认或未完成，请核查并重新分析后导出；已有历史 Excel 保留")
    version = batch["version"]
    export_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"organize:{owner}:{job_id}:{version}"))
    stamp = datetime.fromisoformat(result["created_at"]).strftime("%Y%m%d_%H%M%S")
    filename = f"关键词整理_{stamp}_{job_id[:8]}_v{version}.xlsx"
    root = jobs.directory(owner, job_id)
    target = root / filename
    validate_path(target)
    groups, singles = active_groups(result, batch), active_singles(result, batch)
    row_count = sum(max(1, len(group["keywords"])) for group in groups) + sum(
        max(1, len(batch["singles"][item]["words"])) for item in singles if batch["singles"][item]["status"] != "pending")
    if row_count > 1048575:
        raise ValueError("结果超过单张 Excel 工作表行数限制，无法完整导出")
    try:
        with FileLock(str(root / ".organize-export.lock"), timeout=0):
            if not target.exists():
                stage = root / ("." + uuid.uuid4().hex + ".xlsx")
                try:
                    workbook(stage, HEADERS, export_rows(job_id, result, batch), "关键词整理")
                    os.replace(stage, target)
                finally:
                    stage.unlink(missing_ok=True)
            def register(value):
                value.setdefault("exports", {}).setdefault(export_id, {"job_id": job_id, "filename": filename, "kind": "organize",
                    "version": version, "created_at": cleaning.now(), "rows": row_count, "group_count": len(groups),
                    "task_count": len({task for document in result["documents"] for task in document["tasks"]})})
            jobs.mutate(owner, register)
            data_tables.register_duplicate(owner, export_id)
            return {"id": export_id, "filename": filename, "version": version,
                    "table_id": data_tables.table_id(owner, "duplicate", export_id)}
    except Timeout:
        raise cleaning.CleaningConflict("正在生成这份表格，请稍后重试") from None
