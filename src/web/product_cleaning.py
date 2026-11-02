"""统一商品清理接口：查看沿用结果权限，写入沿用复核权限。"""

import logging
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from src import product_cleaning as service
from src import product_cleaning_reports as reports
from src import product_cleaning_keywords as keywords
from src import product_cleaning_pending as pending
from src import product_cleaning_exclusions as exclusions
from src import product_cleaning_keyword_refresh as keyword_refresh
from src import result_cleaning as cleaning
from src.web.result_cleaning import owner_id, can_review, require_review, work
from src.web.user_manager import get_current_user_required
from src.web.auth import has_category

router = APIRouter(prefix="/api/result-cleaning/workflows", tags=["product-cleaning"])
logger = logging.getLogger(__name__)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SettingsInput(Input):
    settings: service.Settings
    expected_revision: int = Field(ge=0, strict=True)


class RunInput(Input):
    request_id: UUID


class ContinueInput(RunInput):
    expected_revision: int = Field(ge=0, strict=True)


class KeywordCleanupInput(ContinueInput):
    task_key: str = Field(min_length=1, max_length=300)
    word: str = Field(min_length=1, max_length=120)
    sync_exclude_keywords: bool = Field(default=False, strict=True)


class PendingSelection(Input):
    task_key: str = Field(default="", max_length=300)
    selected_ids: list[str] = Field(default_factory=list, max_length=100000)
    all_matching: bool = Field(default=False, strict=True)
    excluded_ids: list[str] = Field(default_factory=list, max_length=100000)
    expected_revision: int = Field(ge=0, strict=True)


class PendingDeletionInput(PendingSelection):
    preview_token: str = Field(min_length=1, max_length=128)
    request_id: UUID


class PreviewInput(Input):
    task_key: str = Field(min_length=1, max_length=300)
    word: str = Field(min_length=1, max_length=120)


class TermInput(PreviewInput):
    action: Literal["confirm", "ignore", "restore"]
    excluded_ids: list[str] = Field(default_factory=list, max_length=100000)
    expected_revision: int = Field(ge=0, strict=True)
    preview_token: str = ""


class LibraryInput(PreviewInput):
    action: Literal["pause", "enable", "remove", "restore"]
    expected_revision: int = Field(ge=0, strict=True)


async def async_work(function, *args):
    try:
        return await function(*args)
    except cleaning.CleaningConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except FileNotFoundError:
        raise HTTPException(404, "批次不存在或无权访问") from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except Exception:
        logger.exception("商品清理请求失败")
        raise HTTPException(500, "商品清理请求失败，请查看日志") from None


@router.get("/settings")
async def settings(user=Depends(get_current_user_required)):
    return {**await work(service.get_settings, owner_id(user)), "can_review": can_review(user), "can_manage_tasks": has_category(user, "tasks")}


@router.post("/settings")
async def save_settings(payload: SettingsInput, user=Depends(get_current_user_required)):
    require_review(user)
    return {**await work(service.save_settings, owner_id(user), payload.settings, payload.expected_revision), "can_review": can_review(user), "can_manage_tasks": has_category(user, "tasks")}


@router.get("/runs")
async def runs(page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100), user=Depends(get_current_user_required)):
    return await work(service.history, owner_id(user), page, limit)


@router.post("/runs")
async def start(payload: RunInput, user=Depends(get_current_user_required)):
    require_review(user)
    owner = owner_id(user)
    return await async_work(service.start, owner, str(payload.request_id), str(user.get("username") or owner))


@router.get("/runs/{run_id}")
async def run(run_id: UUID, user=Depends(get_current_user_required)):
    return await work(service.get_run, owner_id(user), str(run_id))


@router.get("/runs/{run_id}/terms")
async def terms(run_id: UUID, task_key: str = "", status: Literal["pending", "all", "confirmed", "ignored"] = "pending",
                page: int = Query(1, ge=1), limit: int = Query(50, ge=1, le=100), user=Depends(get_current_user_required)):
    return await work(service.term_page, owner_id(user), str(run_id), task_key, status, page, limit)


@router.post("/runs/{run_id}/preview")
async def preview(run_id: UUID, payload: PreviewInput, page: int = Query(1, ge=1), limit: int = Query(100, ge=1, le=100), user=Depends(get_current_user_required)):
    return await work(service.preview, owner_id(user), str(run_id), payload.task_key, payload.word, page, limit)


@router.post("/runs/{run_id}/terms")
async def change_term(run_id: UUID, payload: TermInput, user=Depends(get_current_user_required)):
    require_review(user)
    owner = owner_id(user)
    return await work(service.update_term, owner, str(run_id), payload.task_key, payload.word, payload.action,
                      payload.excluded_ids, payload.expected_revision, payload.preview_token, str(user.get("username") or owner))


@router.post("/runs/{run_id}/continue")
async def proceed(run_id: UUID, payload: ContinueInput, user=Depends(get_current_user_required)):
    require_review(user)
    return await async_work(service.continue_run, owner_id(user), str(run_id), payload.expected_revision, str(payload.request_id))


@router.post("/runs/{run_id}/refresh-keywords")
async def refresh_keywords(run_id: UUID, payload: ContinueInput, user=Depends(get_current_user_required)):
    require_review(user)
    return await async_work(keyword_refresh.start, owner_id(user), str(run_id), payload.expected_revision, str(payload.request_id))


@router.post("/runs/{run_id}/refresh-keywords/{operation_id}/cancel")
async def cancel_keyword_refresh(run_id: UUID, operation_id: UUID, user=Depends(get_current_user_required)):
    require_review(user)
    return await work(keyword_refresh.cancel, owner_id(user), str(run_id), str(operation_id))


@router.post("/runs/{run_id}/keyword-cleanups")
async def cleanup_keyword(run_id: UUID, payload: KeywordCleanupInput, user=Depends(get_current_user_required)):
    require_review(user)
    if payload.sync_exclude_keywords and not has_category(user, "tasks"):
        raise HTTPException(403, "同步排除关键词需要任务管理权限")
    owner = owner_id(user)
    return await async_work(keywords.start, owner, str(run_id), payload.task_key, payload.word,
                            payload.expected_revision, str(payload.request_id), str(user.get("username") or owner), payload.sync_exclude_keywords)


@router.post("/runs/{run_id}/keyword-cleanups/{operation_id}/sync-exclusions")
async def retry_exclusion_sync(run_id: UUID, operation_id: UUID, payload: RunInput, user=Depends(get_current_user_required)):
    require_review(user)
    if not has_category(user, "tasks"):
        raise HTTPException(403, "同步排除关键词需要任务管理权限")
    return await work(exclusions.synchronize, owner_id(user), str(run_id), str(operation_id), retry_id=str(payload.request_id))


@router.get("/runs/{run_id}/keyword-cleanups/{operation_id}")
async def keyword_cleanup_status(run_id: UUID, operation_id: UUID, user=Depends(get_current_user_required)):
    return await work(keywords.get_operation, owner_id(user), str(run_id), str(operation_id))


@router.post("/runs/{run_id}/keyword-cleanups/{operation_id}/cancel")
async def cancel_keyword_cleanup(run_id: UUID, operation_id: UUID, user=Depends(get_current_user_required)):
    require_review(user)
    return await work(keywords.cancel, owner_id(user), str(run_id), str(operation_id))


@router.post("/runs/{run_id}/cancel")
async def cancel(run_id: UUID, user=Depends(get_current_user_required)):
    require_review(user)
    return await work(service.cancel, owner_id(user), str(run_id))


@router.get("/runs/{run_id}/results")
async def results(run_id: UUID, category: Literal["retained", "pending", "deleted", "all"] = "retained", task_key: str = "",
                  page: int = Query(1, ge=1), limit: int = Query(100, ge=1, le=100), user=Depends(get_current_user_required)):
    return await work(service.result_page, owner_id(user), str(run_id), category, task_key, page, limit)


@router.post("/runs/{run_id}/pending-deletions/preview")
async def preview_pending_deletion(run_id: UUID, payload: PendingSelection, page: int = Query(1, ge=1),
                                   limit: int = Query(30, ge=1, le=100), user=Depends(get_current_user_required)):
    require_review(user)
    return await work(pending.preview, owner_id(user), str(run_id), payload.task_key, payload.selected_ids,
                      payload.all_matching, payload.excluded_ids, payload.expected_revision, page, limit)


@router.post("/runs/{run_id}/pending-deletions")
async def delete_pending(run_id: UUID, payload: PendingDeletionInput, user=Depends(get_current_user_required)):
    require_review(user)
    owner = owner_id(user)
    return await async_work(pending.start, owner, str(run_id), payload.task_key, payload.selected_ids,
                            payload.all_matching, payload.excluded_ids, payload.expected_revision, payload.preview_token,
                            str(payload.request_id), str(user.get("username") or owner))


@router.get("/runs/{run_id}/pending-deletions/{operation_id}")
async def pending_deletion_status(run_id: UUID, operation_id: UUID, user=Depends(get_current_user_required)):
    return await work(pending.get_operation, owner_id(user), str(run_id), str(operation_id))


@router.post("/runs/{run_id}/pending-deletions/{operation_id}/cancel")
async def cancel_pending_deletion(run_id: UUID, operation_id: UUID, user=Depends(get_current_user_required)):
    require_review(user)
    return await work(pending.cancel, owner_id(user), str(run_id), str(operation_id))


@router.get("/libraries")
async def libraries(task_key: str = "", status: Literal["all", "enabled", "paused", "removed", "ignored"] = "all",
                    page: int = Query(1, ge=1), limit: int = Query(100, ge=1, le=100), user=Depends(get_current_user_required)):
    return await work(service.libraries, owner_id(user), task_key, status, page, limit)


@router.post("/libraries")
async def change_library(payload: LibraryInput, user=Depends(get_current_user_required)):
    require_review(user)
    return await work(service.update_library, owner_id(user), payload.task_key, payload.word, payload.action, payload.expected_revision)


@router.get("/libraries/versions")
async def versions(task_key: str, user=Depends(get_current_user_required)):
    return {"items": await work(reports.library_versions, owner_id(user), task_key)}


@router.post("/runs/{run_id}/acknowledge-deletion")
async def acknowledge(run_id: UUID, user=Depends(get_current_user_required)):
    require_review(user)
    owner = owner_id(user)
    return await work(service.acknowledge_deletion, owner, str(run_id), str(user.get("username") or owner))
