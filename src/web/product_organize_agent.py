"""商品整理 Agent 接口；查询沿用结果权限，写入沿用复核权限。"""

from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from src import duplicate_review_jobs as jobs
from src import product_organize_agent as agent
from src import product_organize_agent_reports as reports
from src.web.result_cleaning import owner_id, can_review, require_review, work
from src.web.user_manager import get_current_user_required

router = APIRouter(prefix="/api/result-cleaning/duplicates/organize/agent", tags=["product-organize-agent"])


class SettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    settings: agent.Settings
    expected_revision: int = Field(ge=0, strict=True)


class RunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID


@router.get("/settings")
async def settings(user=Depends(get_current_user_required)):
    return {**await work(agent.get_settings, owner_id(user)), "can_review": can_review(user)}


@router.post("/settings")
async def save_settings(payload: SettingsInput, user=Depends(get_current_user_required)):
    owner = owner_id(user)
    require_review(user)
    value = await work(agent.save_settings, owner, payload.settings, payload.expected_revision)
    # 无需导入主服务；离线测试或其他入口没有调度器时仅保存，启动时会恢复。
    import sys
    main = sys.modules.get("src.web.main")
    scheduler = getattr(main, "scheduler", None)
    if scheduler is not None:
        from src.product_organize_agent_scheduler import reload_jobs
        await reload_jobs(scheduler, owner)
    return {**value, "can_review": can_review(user)}


@router.get("/runs")
async def runs(page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100), user=Depends(get_current_user_required)):
    return await work(agent.history, owner_id(user), page, limit)


@router.post("/runs")
async def start_run(payload: RunInput, user=Depends(get_current_user_required)):
    owner = owner_id(user)
    require_review(user)
    # start 为异步调用，保持与既有 work 相同的安全错误映射。
    from fastapi import HTTPException
    from src import result_cleaning as cleaning
    try:
        return await agent.start(owner, str(payload.request_id), str(user.get("username") or owner))
    except cleaning.CleaningConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except (ValueError, PermissionError) as exc:
        raise HTTPException(status_code=422 if isinstance(exc, ValueError) else 403, detail=str(exc)) from None
    except Exception:
        import logging
        logging.getLogger(__name__).exception("启动商品整理 Agent 失败")
        raise HTTPException(status_code=500, detail="启动失败，请查看服务日志") from None


@router.get("/runs/{run_id}")
async def run_info(run_id: UUID, user=Depends(get_current_user_required)):
    return await work(agent.get_run, owner_id(user), str(run_id))


@router.get("/runs/{run_id}/decisions")
async def decisions(run_id: UUID, page: int = Query(1, ge=1), limit: int = Query(100, ge=1, le=100), user=Depends(get_current_user_required)):
    return await work(agent.decisions_page, owner_id(user), str(run_id), page, limit)


@router.post("/runs/{run_id}/cancel")
async def cancel(run_id: UUID, user=Depends(get_current_user_required)):
    owner = owner_id(user)
    require_review(user)
    await work(agent.get_run, owner, str(run_id))
    await work(jobs.cancel, owner, str(run_id))
    return await work(agent.get_run, owner, str(run_id))


@router.post("/runs/{run_id}/export")
async def export(run_id: UUID, user=Depends(get_current_user_required)):
    return await work(reports.export, owner_id(user), str(run_id))


@router.post("/runs/{run_id}/acknowledge-deletion")
async def acknowledge_deletion(run_id: UUID, user=Depends(get_current_user_required)):
    owner = owner_id(user)
    require_review(user)
    return await work(agent.acknowledge_deletion, owner, str(run_id), str(user.get("username") or owner))
