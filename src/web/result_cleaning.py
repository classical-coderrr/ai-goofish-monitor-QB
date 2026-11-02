"""数据清洗接口，与结果、通知权限分别校验。"""

import asyncio
import logging
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from src import result_cleaning as cleaning
from src import result_cleaning_reports as reports
from src.web.auth import can_access_page, has_category, is_multi_user_mode
from src.web.user_manager import get_current_user_required

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/result-cleaning", tags=["result-cleaning"])


def owner_id(user: dict) -> str:
    if not can_access_page(user, "results"):
        raise HTTPException(status_code=403, detail="无权访问结果")
    if not is_multi_user_mode():
        return "local_admin"
    value = user.get("user_id") or user.get("id")
    if not value:
        raise HTTPException(status_code=401, detail="未识别当前用户")
    return str(value)


def can_review(user: dict) -> bool:
    return has_category(user, "tasks") or has_category(user, "ai")


def require_review(user: dict):
    if not can_review(user):
        raise HTTPException(status_code=403, detail="修改清洗规则或人工复核需要任务或 AI 管理权限")


def require_notify(user: dict):
    if not has_category(user, "notify"):
        raise HTTPException(status_code=403, detail="需要通知配置权限")


async def work(function, *args, **kwargs):
    try:
        return await asyncio.to_thread(function, *args, **kwargs)
    except cleaning.CleaningConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="报表或数据不存在") from None
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except Exception as exc:
        logger.error("数据清洗操作失败", extra={"error_type": type(exc).__name__})
        raise HTTPException(status_code=500, detail="操作失败，请查看服务日志后重试") from None


@router.get("/settings")
async def settings(user: dict = Depends(get_current_user_required)):
    owner = owner_id(user)
    rule = await work(cleaning.get_rule, owner)
    value = {"rule": rule.model_dump(mode="json"), "can_review": can_review(user), "can_notify": has_category(user, "notify")}
    if value["can_notify"]:
        value["delivery"] = await work(reports.public_delivery, owner)
        from src.storage import get_storage
        configs = await work(get_storage().get_user_notification_configs, owner)
        value["wecom_configs"] = [{"id": str(config.get("id") or ""), "name": config.get("name") or "企业微信群机器人"}
                                  for config in configs if config.get("channel_type") == "wx_bot"]
    return value


@router.post("/rule")
async def save_rule(payload: cleaning.CleaningRule, user: dict = Depends(get_current_user_required)):
    owner = owner_id(user)
    require_review(user)
    return await work(cleaning.save_rule, owner, payload)


@router.post("/delivery")
async def save_delivery(payload: cleaning.DeliverySettings, request: Request, user: dict = Depends(get_current_user_required)):
    owner = owner_id(user)
    require_notify(user)
    value = await work(reports.save_delivery, owner, payload)
    scheduler = getattr(request.app.state, "result_cleaning_scheduler", None)
    if scheduler is not None:
        from src.result_cleaning_scheduler import reload_jobs
        try:
            await reload_jobs(scheduler, owner)
        except Exception as exc:
            logger.error("清洗发送设置已保存但调度加载失败", extra={"error_type": type(exc).__name__})
            raise HTTPException(status_code=500, detail="设置已保存，但定时任务加载失败；请查看日志后重新保存") from None
    return value


@router.get("/items")
async def items(category: Literal["pending", "approved", "rejected", "all"] = "pending", page: int = Query(1, ge=1),
                limit: int = Query(20, ge=1, le=100), user: dict = Depends(get_current_user_required)):
    report = await work(cleaning.collect, owner_id(user))
    selected = report["items"] if category == "all" else [row for row in report["items"] if row["category"] == category]
    return {**report, "items": selected[(page - 1) * limit:page * limit], "total_items": len(selected), "page": page}


class ReviewItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(min_length=1, max_length=255)
    item_id: str = Field(min_length=1, max_length=128)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[ReviewItem] = Field(min_length=1, max_length=100)
    status: Literal["approved", "rejected", "pending"]
    reason: str = Field(default="", max_length=2000)


@router.post("/review")
async def review(payload: ReviewInput, user: dict = Depends(get_current_user_required)):
    owner = owner_id(user)
    require_review(user)
    return await work(cleaning.review_items, owner, str(user.get("username") or owner),
                      [item.model_dump() for item in payload.items], payload.status, payload.reason)


class BatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    send: bool = False


@router.post("/batches")
async def create_batch(payload: BatchInput, user: dict = Depends(get_current_user_required)):
    owner = owner_id(user)
    if payload.send:
        require_notify(user)
    try:
        return await reports.run_batch(owner, str(payload.request_id), send=payload.send)
    except cleaning.CleaningConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except Exception as exc:
        logger.error("创建清洗报表失败", extra={"error_type": type(exc).__name__})
        raise HTTPException(status_code=500, detail="创建报表失败，请查看服务日志") from None


@router.get("/batches")
async def list_batches(page: int = Query(1, ge=1), limit: int = Query(10, ge=1, le=100), user: dict = Depends(get_current_user_required)):
    rows = await work(reports.batches, owner_id(user))
    return {"items": rows[(page - 1) * limit:page * limit], "total_items": len(rows), "page": page}


@router.get("/batches/{batch_id}/{category}/download")
async def download(batch_id: UUID, category: Literal["approved", "rejected"], user: dict = Depends(get_current_user_required)):
    path, filename = await work(reports.download_path, owner_id(user), str(batch_id), category)
    return FileResponse(path, filename=filename, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
