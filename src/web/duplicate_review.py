"""重复文案审核接口，所有快照及操作均限定当前用户。"""

import asyncio
import logging
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from src import duplicate_review as analysis
from src import duplicate_review_jobs as jobs
from src import duplicate_review_exports as exports
from src import duplicate_review_tasks as tasks
from src import group_keywords
from src import product_organize as organize
from src import product_organize_deletion as organize_deletion
from src import result_cleaning as cleaning
from src.web.auth import has_category
from src.web.result_cleaning import owner_id, can_review, require_review, work
from src.web.user_manager import get_current_user_required

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/result-cleaning/duplicates", tags=["duplicate-review"])


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class JobInput(Input):
    request_id: UUID
    options: analysis.AnalysisOptions = Field(default_factory=analysis.AnalysisOptions)


class KeywordsInput(Input):
    request_id: UUID
    parent_job: UUID


class GroupKeywordsInput(KeywordsInput):
    selection: group_keywords.Selection


class OrganizeOptions(Input):
    tasks: list[str] = Field(default_factory=list, max_length=200)
    threshold: int = Field(default=80, ge=50, le=100, strict=True)


class OrganizeInput(Input):
    request_id: UUID
    options: OrganizeOptions = Field(default_factory=OrganizeOptions)


class OrganizeDeleteSelection(Input):
    kind: Literal["groups", "singles"]
    all_filtered: bool = False
    ids: list[str] = Field(default_factory=list, max_length=10000)
    exclude_ids: list[str] = Field(default_factory=list, max_length=10000)
    status: Literal["all", "pending", "extracted", "skipped"] = "all"
    expected_version: int = Field(ge=0, strict=True)


class OrganizeDeletePreviewInput(Input):
    request_id: UUID
    selection: OrganizeDeleteSelection


class OrganizeDeleteInput(Input):
    preview_id: UUID


@router.post("/organize/jobs/{job_id}/delete-preview")
async def organize_delete_preview(job_id: UUID, payload: OrganizeDeletePreviewInput, user=Depends(get_current_user_required)):
    owner = owner_id(user)
    require_review(user)
    return await work(organize_deletion.preview, owner, str(user.get("username") or owner), str(job_id),
                      str(payload.request_id), payload.selection.model_dump())


@router.post("/organize/jobs/{job_id}/delete")
async def organize_delete(job_id: UUID, payload: OrganizeDeleteInput, user=Depends(get_current_user_required)):
    owner = owner_id(user)
    require_review(user)
    task = asyncio.create_task(work(organize_deletion.execute, owner, str(job_id), str(payload.preview_id), str(user.get("username") or owner)))
    jobs._tasks.add(task)
    task.add_done_callback(jobs._tasks.discard)
    from src.portable.web_runtime import register_portable_background_task
    register_portable_background_task(task)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


@router.post("/organize/jobs")
async def organize_start(payload: OrganizeInput, user=Depends(get_current_user_required)):
    return await launch(owner_id(user), payload.request_id, analysis.AnalysisOptions(**payload.options.model_dump()), kind="organize")


@router.get("/organize/jobs")
async def organize_history(page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100), user=Depends(get_current_user_required)):
    return await work(organize.history, owner_id(user), page, limit)


@router.get("/organize/jobs/{job_id}")
async def organize_job(job_id: UUID, user=Depends(get_current_user_required)):
    return await work(organize.job_info, owner_id(user), str(job_id))


@router.get("/organize/jobs/{job_id}/groups")
async def organize_groups(job_id: UUID, page: int = Query(1, ge=1), limit: int = Query(10, ge=1, le=100), user=Depends(get_current_user_required)):
    return await work(organize.group_page, owner_id(user), str(job_id), page, limit)


@router.get("/organize/jobs/{job_id}/groups/{group_id}/{kind}")
async def organize_group_detail(job_id: UUID, group_id: str, kind: Literal["terms", "items"],
                                page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100), user=Depends(get_current_user_required)):
    return await work(organize.group_detail, owner_id(user), str(job_id), group_id, kind, page, limit)


@router.get("/organize/jobs/{job_id}/singles")
async def organize_singles(job_id: UUID, status: Literal["all", "pending", "extracted", "skipped"] = "all",
                           page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100), user=Depends(get_current_user_required)):
    return await work(organize.single_page, owner_id(user), str(job_id), status, page, limit)


class SingleTermsInput(Input):
    status: Literal["extracted", "skipped"]
    words: list[str] = Field(default_factory=list, max_length=200)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_revision: str = Field(default="", max_length=64)


@router.post("/organize/jobs/{job_id}/singles/{item_id}/terms")
async def organize_save_single(job_id: UUID, item_id: str, payload: SingleTermsInput, user=Depends(get_current_user_required)):
    owner = owner_id(user)
    require_review(user)
    return await work(organize.save_single, owner, str(user.get("username") or owner), str(job_id), item_id,
                      payload.status, payload.words, payload.fingerprint, payload.expected_revision)


@router.post("/organize/jobs/{job_id}/export")
async def organize_export(job_id: UUID, user=Depends(get_current_user_required)):
    return await work(organize.export, owner_id(user), str(job_id))


@router.post("/group-keywords/jobs")
async def group_keywords_start(payload: GroupKeywordsInput, user=Depends(get_current_user_required)):
    owner = owner_id(user)
    require_review(user)
    return await launch(owner, payload.request_id, analysis.AnalysisOptions(), kind="group_keywords", parent=str(payload.parent_job),
                        selection=payload.selection, actor=str(user.get("username") or owner))


@router.get("/group-keywords/jobs/{job_id}/terms")
async def group_keywords_terms(job_id: UUID, page: int = Query(1, ge=1), limit: int = Query(100, ge=1, le=100), user=Depends(get_current_user_required)):
    return await work(group_keywords.result_page, owner_id(user), str(job_id), page, limit)


@router.post("/group-keywords/jobs/{job_id}/export")
async def group_keywords_export(job_id: UUID, user=Depends(get_current_user_required)):
    return await work(group_keywords.export, owner_id(user), str(job_id))


@router.get("/settings")
async def settings(user=Depends(get_current_user_required)):
    owner = owner_id(user)
    available = await work(tasks.task_choices, owner)
    documents = await work(analysis.catalog, owner)
    return {"can_review": can_review(user), "can_manage_tasks": has_category(user, "tasks"), "tasks": available,
            "result_tasks": sorted({name for row in documents for name in row["tasks"]}),
            "defaults": analysis.AnalysisOptions().model_dump()}


async def launch(owner, request_id, options, **kwargs):
    try:
        return await jobs.start_job(owner, str(request_id), options, **kwargs)
    except cleaning.CleaningConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except FileNotFoundError:
        raise HTTPException(404, "分析任务不存在或无权访问") from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except Exception:
        logger.exception("启动重复文案分析失败")
        raise HTTPException(500, "启动分析失败，请查看服务日志") from None


@router.post("/jobs")
async def start(payload: JobInput, user=Depends(get_current_user_required)):
    owner = owner_id(user)
    return await launch(owner, payload.request_id, payload.options)


@router.get("/jobs")
async def history(page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100), user=Depends(get_current_user_required)):
    value = await work(jobs.state, owner_id(user))
    rows = sorted((value.get("jobs") or {}).values(), key=lambda row: row["created_at"], reverse=True)
    return {"items": rows[(page - 1) * limit:page * limit], "total_items": len(rows)}


@router.get("/jobs/{job_id}")
async def job(job_id: UUID, user=Depends(get_current_user_required)):
    return await work(jobs.get_job, owner_id(user), str(job_id))


@router.post("/jobs/{job_id}/cancel")
async def cancel(job_id: UUID, user=Depends(get_current_user_required)):
    owner = owner_id(user)
    return await work(jobs.cancel, owner, str(job_id))


@router.get("/jobs/{job_id}/groups")
async def groups(job_id: UUID, status: Literal["all", "pending", "fake", "deferred"] = "all",
                 page: int = Query(1, ge=1), limit: int = Query(10, ge=1, le=100), user=Depends(get_current_user_required)):
    return await work(jobs.group_page, owner_id(user), str(job_id), status, page, limit)


@router.get("/jobs/{job_id}/groups/{group_id}")
async def members(job_id: UUID, group_id: str, page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100), user=Depends(get_current_user_required)):
    return await work(jobs.group_members, owner_id(user), str(job_id), group_id, page, limit)


class GroupSelection(Input):
    group_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    all_members: bool = False
    item_ids: list[str] = Field(default_factory=list, max_length=1000)
    exclude_ids: list[str] = Field(default_factory=list, max_length=1000)
    review_versions: dict[str, str] = Field(default_factory=dict)


class ReviewInput(Input):
    job_id: UUID
    selections: list[GroupSelection] = Field(min_length=1, max_length=100)
    status: Literal["fake", "deferred", "pending"]
    reason: str = Field(default="", max_length=2000)


def submit_review(owner, actor, payload):
    result = jobs.load_result(owner, str(payload.job_id))
    groups = {group["id"]: group for group in result.get("groups", [])}
    selected = set()
    expected_versions = {}
    for selection in payload.selections:
        group = groups.get(selection.group_id)
        if group is None or not set(selection.item_ids + selection.exclude_ids) <= set(group["members"]):
            raise ValueError("所选商品不属于该审核组，请刷新列表")
        selected.update((set(group["members"]) if selection.all_members else set(selection.item_ids)) - set(selection.exclude_ids))
        expected_versions.update(selection.review_versions)
    if not selected:
        raise ValueError("请至少选择一件商品")
    return analysis.review_items(owner, actor, [row for row in result["documents"] if row["item_id"] in selected], payload.status, payload.reason, expected_versions)


@router.post("/review")
async def review(payload: ReviewInput, user=Depends(get_current_user_required)):
    owner = owner_id(user)
    require_review(user)
    return await work(submit_review, owner, str(user.get("username") or owner), payload)


@router.post("/keywords/jobs")
async def mine(payload: KeywordsInput, user=Depends(get_current_user_required)):
    owner = owner_id(user)
    require_review(user)
    return await launch(owner, payload.request_id, analysis.AnalysisOptions(), kind="keywords", parent=str(payload.parent_job))


@router.get("/keywords/jobs/{job_id}/terms")
async def candidates(job_id: UUID, page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100), user=Depends(get_current_user_required)):
    owner = owner_id(user)
    result = await work(jobs.load_result, owner, str(job_id))
    if "candidates" not in result:
        raise HTTPException(422, "该任务不是关键词分析")
    live = await work(jobs.live_documents, owner, result)
    rows = result["candidates"]
    return {"items": rows[(page - 1) * limit:page * limit], "total_items": len(rows),
            "data_changed": analysis.signature(list(live.values()), labels=True) != result["data_signature"]}


@router.get("/keywords/library")
async def library(user=Depends(get_current_user_required)):
    return {"items": await work(jobs.library, owner_id(user))}


class WordInput(Input):
    word: str = Field(min_length=1, max_length=120)
    status: Literal["confirmed", "ignored"] = "confirmed"
    original_word: str | None = Field(default=None, max_length=120)
    source_job: UUID | None = None


def store_word(owner, actor, payload):
    source = None
    if payload.source_job:
        source = jobs.load_result(owner, str(payload.source_job))
        if "candidates" not in source:
            raise ValueError("词条来源分析无效")
        live = jobs.live_documents(owner, source)
        if analysis.signature(list(live.values()), labels=True) != source["data_signature"]:
            raise cleaning.CleaningConflict("商品或假货标记已变化，请重新提取候选词")
        if (payload.original_word or payload.word) not in {row["word"] for row in source["candidates"]}:
            raise ValueError("候选词不属于该分析")
    return jobs.save_word(owner, actor, payload.word, payload.status,
                          payload.original_word, source_job=str(payload.source_job) if source else None)


@router.post("/keywords/library")
async def save_word(payload: WordInput, user=Depends(get_current_user_required)):
    owner = owner_id(user)
    require_review(user)
    return await work(store_word, owner, str(user.get("username") or owner), payload)


class WordsInput(Input):
    words: list[str] = Field(min_length=1, max_length=200)
    tasks: list[str] = Field(default_factory=list, max_length=200)


@router.post("/keywords/matches")
async def matches(payload: WordsInput, page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100), user=Depends(get_current_user_required)):
    documents = await work(analysis.catalog, owner_id(user), payload.tasks)
    hits = [{**row, "matched_words": analysis.matches(row, payload.words)} for row in documents if analysis.matches(row, payload.words)]
    return {"items": hits[(page - 1) * limit:page * limit], "total_items": len(hits),
            "unmarked_count": sum(row["review_status"] != "fake" for row in hits)}


class TaskPreviewInput(Input):
    words: list[str] = Field(min_length=1, max_length=200)
    task_keys: list[str] = Field(min_length=1, max_length=200)


def require_tasks(user):
    if not has_category(user, "tasks"):
        raise HTTPException(403, "应用排除词需要任务管理权限")


@router.post("/keywords/task-preview")
async def task_preview(payload: TaskPreviewInput, user=Depends(get_current_user_required)):
    owner = owner_id(user)
    require_tasks(user)
    return await work(tasks.preview, owner, payload.words, payload.task_keys)


class ApplyInput(Input):
    preview_id: UUID


@router.post("/keywords/apply")
async def apply(payload: ApplyInput, user=Depends(get_current_user_required)):
    owner = owner_id(user)
    require_tasks(user)
    result = await work(tasks.apply, owner, str(payload.preview_id))
    if any(row["status"] == "applied" for row in result.get("results", [])):
        try:
            from src.web.task_manager import _refresh_local_scheduler
            await _refresh_local_scheduler()
        except Exception:
            logger.exception("排除词已保存，但调度刷新失败")
            result["scheduler_message"] = "排除词已保存，调度刷新失败，请查看日志"
    return result


class ExportInput(Input):
    job_id: UUID | None = None
    kind: Literal["groups", "library"] = "groups"


@router.post("/exports")
async def export(payload: ExportInput, user=Depends(get_current_user_required)):
    return await work(exports.export, owner_id(user), str(payload.job_id) if payload.job_id else None, payload.kind)


@router.get("/exports/{export_id}/download")
async def download(export_id: UUID, user=Depends(get_current_user_required)):
    path, name = await work(exports.download, owner_id(user), str(export_id))
    return FileResponse(path, filename=name, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
