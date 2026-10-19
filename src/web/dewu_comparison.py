"""差价比较和人工处理接口。"""

import asyncio
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from src import dewu_comparison as comparison
from src.config import STORAGE_BACKEND
from src.logging_config import get_logger
from src.web.auth import can_access_page, has_category
from src.web.user_manager import get_current_user_required
from src.web.models import SalesThresholdFilters

router = APIRouter(prefix="/api/dewu-comparison", tags=["dewu-comparison"])
logger = get_logger(__name__, service="web")


class ItemInput(BaseModel):
    source: str = Field(max_length=255)
    item_id: str = Field(max_length=128)


class CorrectionInput(ItemInput):
    article_no: str = Field(min_length=1, max_length=100)
    size: str = Field(min_length=1, max_length=30)
    sku_id: int | None = Field(default=None, gt=0)


class AutoCalculationInput(BaseModel):
    auto_calculate: bool = Field(strict=True)


class RefreshInput(SalesThresholdFilters):
    filename: str = "all"
    recommended_only: bool = False
    task_name: str = "all"
    keyword: str = "all"
    ai_criteria: str = "all"
    manual_keyword: str = ""
    min_profit: Decimal | None = Field(default=None, ge=0, decimal_places=2, allow_inf_nan=False)


def _owner(user: dict, *, write: bool = False) -> str:
    if not can_access_page(user, "results"):
        raise HTTPException(status_code=403, detail="无权访问结果。")
    if write and not (has_category(user, "tasks") or has_category(user, "ai")):
        raise HTTPException(status_code=403, detail="当前账号只能查看比较结果。")
    return str(user.get("user_id") or user.get("id") or "local_admin")


def _row(payload: ItemInput, owner: str) -> dict:
    row = comparison.find_row(payload.source, payload.item_id, owner)
    if row is None:
        raise HTTPException(status_code=404, detail="结果不存在。")
    return row


def _runtime(owner: str) -> dict:
    return {**comparison.runtime_status(), "auto_calculate": comparison.get_auto_calculate(owner)}


def _list(owner: str, page: int, limit: int) -> dict:
    items = []
    counts = {"queued": 0, "running": 0, "manual": 0, "complete": 0, "partial": 0}
    for row in comparison.iter_rows(owner if STORAGE_BACKEND() == "postgres" else None):
        info = row["record"].get("商品信息") or {}
        state = info.get(comparison.STATE_KEY) or {}
        status = state.get("status", "queued")
        counts[status] = counts.get(status, 0) + 1
        if status != "manual":
            continue
        values = comparison.inputs(info)
        images = info.get("商品图片列表") or []
        items.append({"source": row["source"], "item_id": row["item_id"],
                      "title": str(info.get("商品标题") or ""), "price": str(info.get("当前售价") or ""),
                      "image_url": images[0] if isinstance(images, list) and images else str(info.get("商品主图链接") or ""),
                      "link": str(info.get("商品链接") or ""), "reason": state.get("error", ""),
                      "article_no": values["article_no"], "size": values["size"],
                      "recognition": info.get(comparison.recognition.STATE_KEY) or {},
                      "candidates": state.get("candidates") or [], "updated_at": state.get("updated_at", "")})
    items.sort(key=lambda row: row["updated_at"], reverse=True)
    return {"items": items[(page - 1) * limit:page * limit], "total_items": len(items),
            "page": page, "counts": counts, "runtime": _runtime(owner)}


@router.get("")
async def list_manual(page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100), user: dict = Depends(get_current_user_required)):
    owner = _owner(user)
    try:
        report = await asyncio.to_thread(_list, owner, page, limit)
        report["can_manage"] = has_category(user, "tasks") or has_category(user, "ai")
        return report
    except Exception as exc:
        logger.exception("读取人工处理列表失败")
        raise HTTPException(status_code=500, detail="读取人工处理列表失败。") from exc


@router.get("/status")
async def get_status(user: dict = Depends(get_current_user_required)):
    owner = _owner(user)
    try:
        runtime = await asyncio.to_thread(_runtime, owner)
        return {**runtime, "can_manage": has_category(user, "tasks") or has_category(user, "ai")}
    except Exception as exc:
        logger.exception("读取自动计算差价设置失败")
        raise HTTPException(status_code=500, detail="读取自动计算差价设置失败，请稍后重试。") from exc


@router.post("/settings")
async def set_settings(payload: AutoCalculationInput, user: dict = Depends(get_current_user_required)):
    owner = _owner(user, write=True)
    try:
        await asyncio.to_thread(comparison.set_auto_calculate, owner, payload.auto_calculate)
        return {"auto_calculate": payload.auto_calculate}
    except Exception as exc:
        logger.exception("保存自动计算差价设置失败")
        if STORAGE_BACKEND() == "postgres":
            from src.storage.postgres_adapter import ApiConfigRevisionConflict
            if isinstance(exc, ApiConfigRevisionConflict):
                raise HTTPException(status_code=409, detail="配置已变化，请刷新后重试。") from exc
        raise HTTPException(status_code=500, detail="保存自动计算差价设置失败，请刷新后重试。") from exc


async def _enqueue(payload: ItemInput, owner: str, manual=None):
    def work():
        row = _row(payload, owner)
        if not comparison.enqueue(row, manual):
            raise HTTPException(status_code=409, detail="结果已变化，请刷新后重试。")
    try:
        await asyncio.to_thread(work)
        return {"status": "queued"}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("提交得物查询任务失败")
        raise HTTPException(status_code=500, detail="提交查询失败。") from exc


@router.post("/correct")
async def correct(payload: CorrectionInput, user: dict = Depends(get_current_user_required)):
    from src.web.mendao_query import _valid_article, MendaoQueryError
    owner = _owner(user, write=True)
    try:
        article = _valid_article(payload.article_no)
    except MendaoQueryError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    size = comparison.normalize_size(payload.size)
    if not size:
        raise HTTPException(status_code=422, detail="请输入单一明确的欧码，不支持尺码范围或自动换算。")
    # 所有规格选择均由后台针对本次货号、鞋码重新查询核验，绝不使用浏览器报价。
    return await _enqueue(payload, owner, {"article_no": article, "size": size, "sku_id": payload.sku_id})


@router.post("/refresh-item")
async def refresh_item(payload: ItemInput, user: dict = Depends(get_current_user_required)):
    return await _enqueue(payload, _owner(user, write=True))


@router.post("/resume")
async def resume(user: dict = Depends(get_current_user_required)):
    _owner(user, write=True)
    comparison.resume()
    return {"status": "resumed"}


@router.post("/refresh")
async def refresh_range(payload: RefreshInput, user: dict = Depends(get_current_user_required)):
    owner = _owner(user, write=True)
    from src.web import result_manager

    def work():
        # 与结果页使用相同筛选与不可信反馈规则；不套用页面条数上限。
        status_map = result_manager._build_feedback_status_map(owner if STORAGE_BACKEND() == "postgres" else None)
        selected = []
        for row in comparison.iter_rows(owner if STORAGE_BACKEND() == "postgres" else None):
            record = row["record"]
            name = record.get("任务名称") or row["source"].removesuffix("_full_data.jsonl")
            if payload.filename != "all":
                expected = result_manager._safe_task_filename(name) if STORAGE_BACKEND() == "postgres" else row["source"]
                if expected != payload.filename:
                    continue
            selected.append(row)
        tasks = comparison.get_storage().get_tasks(owner_id=owner) if STORAGE_BACKEND() == "postgres" else []
        if STORAGE_BACKEND() != "postgres":
            from pathlib import Path
            try:
                tasks = comparison.json.loads(Path("config.json").read_text(encoding="utf-8"))
            except FileNotFoundError:
                tasks = []
        by_name = {task.get("task_name"): task for task in tasks}
        count = 0
        for row in selected:
            record = result_manager._decorate_record(row["record"], by_name.get(row["record"].get("任务名称"), {}))
            if not result_manager._matches_filters(record, payload):
                continue
            result_manager._attach_feedback_status([record], status_map)
            if record.get("feedback_status") != "untrusted" and comparison.enqueue(row):
                count += 1
        return count
    try:
        count = await asyncio.to_thread(work)
        return {"status": "queued", "queued_count": count}
    except Exception as exc:
        logger.exception("更新筛选范围的得物数据失败")
        raise HTTPException(status_code=500, detail="部分更新可能已入队，请刷新查看状态。") from exc
