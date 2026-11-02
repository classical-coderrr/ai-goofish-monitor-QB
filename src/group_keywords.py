"""整组共同短语、永久消费记录及单任务单表导出。"""

from __future__ import annotations

import os
import uuid
from datetime import datetime
from typing import Literal

from filelock import FileLock, Timeout
from pydantic import BaseModel, ConfigDict, Field

from src import duplicate_review as review
from src import duplicate_review_jobs as jobs
from src import result_cleaning as cleaning

ACTIVE = {"queued", "running", "cancelling"}


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    all_filtered: bool = False
    group_ids: list[str] = Field(default_factory=list)
    exclude_ids: list[str] = Field(default_factory=list)
    review_status: Literal["all", "pending", "fake", "deferred"] = "all"


def identity(owner: str, members: list[str]) -> str:
    return review.digest([owner, sorted(set(members))])


def lock_info(value: dict, key: str) -> dict:
    record = (value.get("group_extractions") or {}).get(key)
    if not record:
        return {"status": "unextracted"}
    if record["status"] == "complete":
        return {**record, "status": "extracted"}
    job = (value.get("jobs") or {}).get(record["job_id"], {})
    return {**record, "status": "processing"} if job.get("status") in ACTIVE else {"status": "unextracted"}


def selected_groups(owner: str, original: dict, selection: Selection, live: dict) -> list[dict]:
    groups = {group["id"]: group for group in original["groups"]}
    included, excluded = set(selection.group_ids), set(selection.exclude_ids)
    if not set(selection.group_ids + selection.exclude_ids) <= groups.keys():
        raise ValueError("所选组不属于当前分析")
    if selection.all_filtered and selection.group_ids:
        raise ValueError("全选与指定组不能同时提交")
    selected = []
    documents = {row["item_id"]: row for row in original["documents"]}
    for group in original["groups"]:
        if group["id"] in excluded:
            continue
        if not selection.all_filtered and group["id"] not in included:
            continue
        states = [jobs.annotate(documents[item], live)["review_status"] for item in group["members"]]
        status = "fake" if all(state == "fake" for state in states) else "deferred" if all(state == "deferred" for state in states) else "pending"
        if selection.all_filtered and selection.review_status not in {"all", status}:
            continue
        selected.append({**group, "group_key": identity(owner, group["members"])})
    return selected


def validate_documents(original: dict, groups: list[dict], live: dict):
    by_id = {row["item_id"]: row for row in original["documents"]}
    changed = [item for group in groups for item in group["members"]
               if item not in live or by_id[item]["fingerprint"] != live[item]["fingerprint"]]
    if changed:
        raise cleaning.CleaningConflict("所选商品已变化或无权访问，请重新分析：" + "、".join(changed[:20]))


def prepare(owner: str, parent: str, selection: Selection) -> list[dict]:
    original = jobs.load_result(owner, parent)
    if "groups" not in original:
        raise ValueError("请选择重复文案分析")
    live = jobs.live_documents(owner, original)
    groups = selected_groups(owner, original, selection, live)
    # 全选排除已占用组后再检查所选内容，其他组变化不能阻塞本次提取。
    value = jobs.state(owner)
    if selection.all_filtered:
        groups = [group for group in groups if lock_info(value, group["group_key"])["status"] == "unextracted"]
    validate_documents(original, groups, live)
    if not groups:
        raise cleaning.CleaningConflict("没有可提取的组，请选择尚未提取的组")
    return groups


def reserve(value: dict, job_id: str, groups: list[dict], all_filtered: bool) -> list[dict]:
    available, blocked = [], []
    for group in groups:
        if lock_info(value, group["group_key"])["status"] == "unextracted":
            available.append(group)
        else:
            blocked.append(group["number"])
    if blocked and not all_filtered:
        raise cleaning.CleaningConflict("所选组已提取或正在提取：" + "、".join(map(str, blocked)))
    if not available:
        raise cleaning.CleaningConflict("没有可提取的组")
    records = value.setdefault("group_extractions", {})
    for group in available:
        records[group["group_key"]] = {"job_id": job_id, "status": "reserved"}
    return available


def release(value: dict, job_id: str):
    for key, record in list((value.get("group_extractions") or {}).items()):
        if record["job_id"] == job_id and record["status"] == "reserved":
            del value["group_extractions"][key]


def extract(documents: list[dict], groups: list[dict], progress=lambda *_: None) -> dict:
    by_id = {row["item_id"]: row for row in documents}
    rows, summaries = [], []
    for index, group in enumerate(sorted(groups, key=lambda entry: entry["number"])):
        progress("逐组提取共同关键词", index, len(groups))
        members = [by_id[item] for item in group["members"]]
        originals = {}
        for member in members:
            progress("核对组内全部商品", index, len(groups))
            for key, raw in review.phrase_map(member).items():
                originals.setdefault(key, raw)
        shared = []
        for number, word in enumerate(sorted(originals, key=lambda text: (-len(text), text))):
            if number % 100 == 0:
                progress("整理完整共同短语", index, len(groups))
            if any(word in longer for longer in shared):
                continue
            if all(review.matches(member, [word]) for member in members):
                shared.append(word)
        base = {"group_number": group["number"], "group_id": group["id"], "group_key": group["group_key"], "member_count": len(members)}
        for word in shared:
            example = members[0]
            field = "title" if review.matches({**example, "description": ""}, [word]) else "description"
            rows.append({**base, "word": originals[word], "hit_count": len(members), "coverage": 100,
                         "example": example[field], "example_link": example.get("link", ""), "message": "已提取"})
        if not shared:
            rows.append({**base, "word": "", "hit_count": None, "coverage": None, "example": "", "example_link": "", "message": "未发现共同关键词"})
        summaries.append({**base, "keyword_count": len(shared)})
    return {"group_keyword_rows": rows, "extraction_groups": summaries}


def execute(owner: str, job_id: str, parent: str, live_documents: list[dict], progress):
    original = jobs.load_result(owner, parent)
    metadata = jobs.get_job(owner, job_id)
    selected = set(metadata["group_ids"])
    groups = [{**group, "group_key": identity(owner, group["members"])} for group in original["groups"] if group["id"] in selected]
    validate_documents(original, groups, {row["item_id"]: row for row in live_documents})
    result = extract(original["documents"], groups, progress)
    progress("提交前复核所选商品", len(groups), len(groups))
    validate_documents(original, groups, jobs.live_documents(owner, original))
    result.update(parent=parent)
    return result


def publish(value: dict, job_id: str, result: dict):
    for group in result["extraction_groups"]:
        previous = value["group_extractions"].get(group["group_key"])
        if not previous or previous["job_id"] != job_id or previous["status"] != "reserved":
            raise cleaning.CleaningConflict("组的提取占用已变化，请刷新")
    for group in result["extraction_groups"]:
        value["group_extractions"][group["group_key"]] = {"job_id": job_id, "status": "complete",
            "extracted_at": result["created_at"], "keyword_count": group["keyword_count"]}


def result_page(owner: str, job_id: str, page: int, limit: int) -> dict:
    result = jobs.load_result(owner, job_id)
    if "group_keyword_rows" not in result:
        raise ValueError("该任务不是整组共同关键词提取")
    rows = result["group_keyword_rows"]
    return {"items": rows[(page - 1) * limit:page * limit], "total_items": len(rows), "groups": result["extraction_groups"],
            "created_at": result["created_at"], "parent": result["parent"]}


HEADERS = ["提取批次", "来源分析编号", "组号", "组标识", "组内商品数", "共同关键词", "命中商品数", "覆盖率（%）", "示例原文", "示例商品链接", "提取时间", "结果说明"]


def export(owner: str, job_id: str) -> dict:
    from src.duplicate_review_exports import workbook
    from src import data_tables
    result = jobs.load_result(owner, job_id)
    if "group_keyword_rows" not in result:
        raise ValueError("该任务不是整组共同关键词提取")
    if len(result["group_keyword_rows"]) > 1048575:
        raise ValueError("结果超过单张 Excel 工作表行数限制，无法完整导出")
    root = jobs.directory(owner, job_id)
    export_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "group-keywords:" + owner + ":" + job_id))
    stamp = datetime.fromisoformat(result["created_at"]).strftime("%Y%m%d_%H%M%S")
    filename = f"分组共同关键词_{stamp}_{job_id[:8]}.xlsx"
    target = root / filename
    from src.storage.result_cleaning_state import validate_path
    validate_path(target)
    try:
        with FileLock(str(root / ".group-export.lock"), timeout=0):
            if not target.exists():
                stage = root / ("." + uuid.uuid4().hex + ".xlsx")
                try:
                    rows = ([job_id, result["parent"], row["group_number"], row["group_key"], row["member_count"], row["word"], row["hit_count"],
                             row["coverage"], row["example"], row["example_link"], result["created_at"], row["message"]] for row in result["group_keyword_rows"])
                    workbook(stage, HEADERS, rows, "分组共同关键词")
                    os.replace(stage, target)
                finally:
                    stage.unlink(missing_ok=True)
            def register(value):
                value.setdefault("exports", {}).setdefault(export_id, {"job_id": job_id, "filename": filename,
                    "kind": "group_keywords", "created_at": cleaning.now(), "rows": len(result["group_keyword_rows"]),
                    "group_count": len(result["extraction_groups"])})
            jobs.mutate(owner, register)
            data_tables.register_duplicate(owner, export_id)
            return {"id": export_id, "filename": filename, "table_id": data_tables.table_id(owner, "duplicate", export_id)}
    except Timeout:
        raise cleaning.CleaningConflict("正在生成这份表格，请稍后重试") from None
