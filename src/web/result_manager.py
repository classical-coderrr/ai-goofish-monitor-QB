import os
import re
import json
import stat
import tempfile
from contextlib import asynccontextmanager
import aiofiles
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Dict, Any, List, Optional
from fastapi import APIRouter, HTTPException, Request

from src.jsonl_result_lock import FileLockTimeout, async_jsonl_result_lock
from src.web.models import DeleteResultItemRequest, DeleteResultsBatchRequest, ReprocessResultsRequest
from src.storage import get_storage
from src.utils import build_result_dedup_item_id
from src.web.auth import get_current_user, is_multi_user_mode
from src.logging_config import get_logger


router = APIRouter()
logger = get_logger(__name__, service="web")

TASK_NAME_KEY = "任务名称"
KEYWORD_KEY = "搜索关键字"
CRITERIA_KEY = "AI标准"
PRODUCT_KEY = "商品信息"
LINK_KEY = "商品链接"
TITLE_KEY = "商品标题"
DESC_KEY = "商品描述"
SELLER_NAME_KEY = "卖家昵称"
PRICE_KEY = "当前售价"
PUBLISH_TIME_KEY = "发布时间"
CRAWL_TIME_KEY = "公开信息浏览时间"

RECOMMENDED_LEVELS = {"STRONG_BUY", "CAUTIOUS_BUY", "CONDITIONAL_BUY"}
USER_FEEDBACK_SOURCES = {"user", "user_feedback"}
FEEDBACK_STATUS_BY_LABEL = {1: "trusted", 0: "untrusted"}


def _get_owner_id(request: Optional[Request] = None) -> Optional[str]:
    if not is_multi_user_mode() or request is None:
        return None
    user = get_current_user(request)
    if not user:
        return None
    user_id = user.get("user_id") or user.get("id")
    return str(user_id) if user_id else None


def _safe_task_filename(task_name: str) -> str:
    safe = str(task_name or "").replace(" ", "_").replace("/", "_")
    return f"{safe}_full_data.jsonl"


@asynccontextmanager
async def _locked_result_file(filepath: str):
    try:
        async with async_jsonl_result_lock(filepath):
            yield
    except FileLockTimeout as exc:
        logger.warning(
            "等待本地结果文件锁超时",
            extra={"event": "jsonl_result_lock_timeout", "result_file": os.path.basename(filepath)},
        )
        raise HTTPException(status_code=503, detail="结果文件正在更新，请稍后重试。") from exc


def _is_ai_recommended(ai_analysis: dict) -> bool:
    from src.visual_filters import is_analysis_recommended
    return is_analysis_recommended(ai_analysis)


def _extract_item_id(item: Dict[str, Any]) -> str:
    info = item.get(PRODUCT_KEY, {}) if isinstance(item, dict) else {}
    link = str(info.get(LINK_KEY, ""))
    match = re.search(r"id=(\d+)", link)
    return match.group(1) if match else ""


def _decorate_record(record: Dict[str, Any], task: Dict[str, Any]) -> Dict[str, Any]:
    normalized = dict(record or {})
    normalized.setdefault(TASK_NAME_KEY, task.get("task_name"))
    normalized.setdefault(KEYWORD_KEY, task.get("keyword"))
    normalized.setdefault(CRITERIA_KEY, task.get("ai_prompt_criteria_file", "N/A"))
    if "ai_analysis" not in normalized and "AI分析" in normalized:
        normalized["ai_analysis"] = normalized.get("AI分析")
    if "AI分析" not in normalized and "ai_analysis" in normalized:
        normalized["AI分析"] = normalized.get("ai_analysis")
    normalized["_image_prefilter_required"] = task.get("image_prefilter_enabled") is True
    normalized["_workflow_bound"] = bool((task.get("workflow_binding") or {}).get("enabled"))
    return normalized


def _matches_filters(record: Dict[str, Any], filters) -> bool:
    from src.dify_mardi.stream_state import matches_view
    if not matches_view(record, getattr(filters, "workflow_view", "active"), record.get("_workflow_bound", False)):
        return False
    if isinstance(record, dict) and record.get("_image_prefilter_required") is True:
        analysis = record.get("ai_analysis") or record.get("AI分析") or {}
        prefilter = analysis.get("image_prefilter") if isinstance(analysis, dict) else None
        if prefilter is None:
            prefilter = record.get("image_prefilter")
        if not isinstance(prefilter, dict) or prefilter.get("status") != "PASS":
            return False

    if not filters:
        return True

    minimum = getattr(filters, "min_profit", None)
    sales_minimums = {day: getattr(filters, f"min_sales_{day}", None) for day in (7, 30, 60)}
    from src.dewu_comparison import matches_comparison_filters
    if not matches_comparison_filters(record, int(Decimal(str(minimum)) * 100) if minimum is not None else None, sales_minimums):
        return False

    ai_analysis = record.get("ai_analysis") or record.get("AI分析") or {}
    if filters.recommended_only and not _is_ai_recommended(ai_analysis):
        return False

    if filters.task_name and filters.task_name != "all":
        if record.get(TASK_NAME_KEY) != filters.task_name:
            return False

    if filters.keyword and filters.keyword != "all":
        if record.get(KEYWORD_KEY) != filters.keyword:
            return False

    if filters.ai_criteria and filters.ai_criteria != "all":
        if record.get(CRITERIA_KEY) != filters.ai_criteria:
            return False

    if filters.manual_keyword:
        manual_keyword_lower = filters.manual_keyword.lower()
        item_info = record.get(PRODUCT_KEY, {})
        product_title = str(item_info.get(TITLE_KEY, "")).lower()
        product_desc = str(item_info.get(DESC_KEY, "")).lower()
        seller_name = str(item_info.get(SELLER_NAME_KEY, "")).lower()
        current_price = str(item_info.get(PRICE_KEY, "")).lower()
        ai_reason = str(ai_analysis.get("reason", "")).lower()

        if (
            manual_keyword_lower not in product_title
            and manual_keyword_lower not in product_desc
            and manual_keyword_lower not in seller_name
            and manual_keyword_lower not in current_price
            and manual_keyword_lower not in ai_reason
        ):
            return False

    return True


def _has_active_delete_filter(filters) -> bool:
    if not filters:
        return False

    def get_value(name):
        if isinstance(filters, dict):
            return filters.get(name)
        return getattr(filters, name, None)

    if bool(get_value("recommended_only")):
        return True
    if get_value("min_profit") is not None:
        return True
    if any(get_value(f"min_sales_{day}") is not None for day in (7, 30, 60)):
        return True

    for name in ("task_name", "keyword", "ai_criteria", "manual_keyword"):
        value = str(get_value(name) or "").strip()
        if value and value.lower() != "all":
            return True
    return False


async def _load_records(filepath: str) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    async with aiofiles.open(filepath, "r", encoding="utf-8") as f:
        async for line in f:
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


async def _write_records(filepath: str, records: List[Dict[str, Any]]) -> None:
    """Atomically replace a JSONL snapshot; callers must hold its sidecar lock."""
    parent = os.path.dirname(os.path.abspath(filepath))
    original_mode = stat.S_IMODE(os.stat(filepath).st_mode) if os.path.exists(filepath) else None
    descriptor = None
    temporary_path = None
    try:
        descriptor, temporary_path = tempfile.mkstemp(
            prefix=f".{os.path.basename(filepath)}.",
            suffix=".tmp",
            dir=parent,
        )
        os.close(descriptor)
        descriptor = None

        async with aiofiles.open(temporary_path, "w", encoding="utf-8") as f:
            for record in records:
                await f.write(json.dumps(record, ensure_ascii=False) + "\n")
            await f.flush()
            os.fsync(f.fileno())

        if original_mode is not None:
            os.chmod(temporary_path, original_mode)
        os.replace(temporary_path, filepath)
        temporary_path = None
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError as exc:
                logger.warning(
                    "关闭结果文件临时句柄失败",
                    extra={"event": "jsonl_result_temp_close_failed", "error_type": type(exc).__name__},
                )
        if temporary_path is not None:
            try:
                os.remove(temporary_path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.error(
                    "清理结果文件临时文件失败",
                    extra={"event": "jsonl_result_temp_cleanup_failed", "error_type": type(exc).__name__},
                    exc_info=exc,
                )


async def _delete_records_in_file(
    filepath: str,
    filters,
    item_ids: List[str],
) -> int:
    try:
        async with _locked_result_file(filepath):
            if not os.path.exists(filepath):
                return 0
            records = await _load_records(filepath)
            initial_count = len(records)
            if item_ids:
                records = [record for record in records if _extract_item_id(record) not in item_ids]
            else:
                records = [record for record in records if not _matches_filters(record, filters)]
            deleted_count = initial_count - len(records)
            if deleted_count:
                await _write_records(filepath, records)
            return deleted_count
    except OSError as exc:
        logger.error(
            "删除本地结果记录失败",
            extra={"event": "local_jsonl_result_delete_failed", "result_file": os.path.basename(filepath)},
            exc_info=exc,
        )
        raise HTTPException(status_code=500, detail="读写本地结果文件失败。") from exc


def _resolve_task_by_filename(filename: str, tasks: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not filename.endswith(".jsonl") or "/" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="无效的文件名。")
    for task in tasks:
        if _safe_task_filename(task.get("task_name")) == filename:
            return task
    return None


def _sort_results(records: List[Dict[str, Any]], sort_by: str, sort_order: str) -> List[Dict[str, Any]]:
    def get_sort_key(item: Dict[str, Any]):
        info = item.get(PRODUCT_KEY, {})
        if sort_by == "publish_time":
            return info.get(PUBLISH_TIME_KEY, "0000-00-00 00:00")
        if sort_by == "price":
            price_str = str(info.get(PRICE_KEY, "0")).replace("￥", "").replace(",", "").strip()
            try:
                return float(price_str)
            except (ValueError, TypeError):
                return 0.0
        return item.get(CRAWL_TIME_KEY, "")

    records.sort(key=get_sort_key, reverse=(sort_order == "desc"))
    return records



def _parse_iso_datetime(value: Any) -> Optional[datetime]:
    """解析ISO时间字符串，兼容 Z 结尾。"""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.astimezone()
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def _build_feedback_status_map(owner_id: Optional[str]) -> Dict[str, str]:
    """构建 item_id -> feedback_status 映射，用于结果展示与过滤。"""
    storage = get_storage()
    status_map: Dict[str, str] = {}
    timestamp_map: Dict[str, Optional[datetime]] = {}

    # 兼容历史 v1、默认 bayes_v1，以及用户选用的其他 Bayes 模型。
    profile_versions = {"bayes_v1", "v1"}
    try:
        for profile in storage.list_bayes_profiles(owner_id=owner_id, include_system=True):
            version = str(profile.get("version") or "").removesuffix(".json").strip()
            if version:
                profile_versions.add(version)
    except Exception as e:
        logger.warning(
            "读取 Bayes 模型列表失败，将仅检查默认反馈样本",
            extra={"event": "result_feedback_profiles_load_failed", "owner_id": owner_id},
            exc_info=e,
        )

    for profile_version in sorted(profile_versions):
        try:
            samples = storage.get_bayes_samples(
                profile_version=profile_version,
                owner_id=owner_id,
                include_system=True
            )
        except Exception as e:
            logger.warning(
                "读取反馈样本失败，反馈状态将降级为空",
                extra={"event": "result_feedback_status_load_failed", "owner_id": owner_id, "profile_version": profile_version},
                exc_info=e
            )
            continue

        for sample in samples or []:
            source = str(sample.get("source") or "").strip().lower()
            if source not in USER_FEEDBACK_SOURCES:
                continue

            item_id = str(sample.get("item_id") or "").strip()
            if not item_id:
                continue

            label = sample.get("label")
            status = FEEDBACK_STATUS_BY_LABEL.get(label)
            if not status:
                continue

            current_time = _parse_iso_datetime(sample.get("created_at") or sample.get("timestamp"))
            previous_time = timestamp_map.get(item_id)
            should_update = item_id not in status_map
            if not should_update and current_time and previous_time:
                should_update = current_time >= previous_time
            elif not should_update and current_time and previous_time is None:
                should_update = True

            if should_update:
                status_map[item_id] = status
                timestamp_map[item_id] = current_time

    return status_map


def _attach_feedback_status(records: List[Dict[str, Any]], status_map: Dict[str, str]) -> List[Dict[str, Any]]:
    """将反馈状态附加到结果记录，与结果卡片使用相同的商品 ID。"""
    if not records:
        return records

    for record in records:
        if not isinstance(record, dict):
            continue
        info = record.get(PRODUCT_KEY) or {}
        item_id = _extract_item_id(record) or str(
            info.get("item_id") or info.get("id") or record.get("item_id") or ""
        ).strip()
        record["feedback_status"] = status_map.get(item_id, "") if item_id else ""

    return records


@router.get("/api/results/files")
async def list_result_files(request: Request):
    """列出结果文件列表"""
    owner_id = _get_owner_id(request)
    if owner_id:
        storage = get_storage()
        tasks = storage.get_tasks(owner_id=owner_id)
        files = [_safe_task_filename(task.get("task_name")) for task in tasks]
        availability = getattr(storage, "processed_history_available", None)
        return {"files": files, "dedup_history_supported": bool(callable(availability) and availability())}

    jsonl_dir = "jsonl"
    if not os.path.isdir(jsonl_dir):
        return {"files": []}
    files = [f for f in os.listdir(jsonl_dir) if f.endswith(".jsonl")]
    return {"files": files}


@router.post("/api/results/dedup/reprocess")
async def request_result_reprocess(payload: ReprocessResultsRequest, request: Request):
    """允许用户明确选择重新处理单件商品或整个去重历史。"""
    owner_id = _get_owner_id(request)
    if not owner_id:
        raise HTTPException(status_code=403, detail="仅多用户数据库模式支持重置去重历史。")
    storage = get_storage()
    requester = getattr(storage, "request_result_reprocess", None)
    if not callable(requester):
        raise HTTPException(status_code=503, detail="当前存储不支持重置去重历史。")
    item_ids = payload.item_ids
    if payload.reset_all == bool(item_ids):
        raise HTTPException(status_code=400, detail="请选择商品，或明确重置全部去重历史。")
    if item_ids is not None:
        if len(item_ids) > 1000 or any(
            not isinstance(item_id, str) or not re.fullmatch(r"[0-9]{1,30}|(?:link|legacy):[0-9a-f]{40}", item_id)
            for item_id in item_ids
        ):
            raise HTTPException(status_code=400, detail="商品 ID 无效或数量过多。")
    try:
        count = requester(owner_id, None if payload.reset_all else item_ids)
    except Exception as exc:
        logger.error("重置商品去重历史失败", extra={"event": "dedup_reprocess_request_failed"}, exc_info=exc)
        raise HTTPException(status_code=503, detail="去重历史暂时不可用，请稍后重试。") from None
    return {"count": count, "message": f"已允许 {count} 件商品在下次检索时重新处理；旧结果会保留至重新处理完成。"}


@router.delete("/api/results/files/{filename}")
async def delete_result_file(filename: str, request: Request):
    """删除结果文件"""
    owner_id = _get_owner_id(request)
    if owner_id:
        storage = get_storage()
        tasks = storage.get_tasks(owner_id=owner_id)
        target_tasks = tasks if filename == "all" else []
        if filename != "all":
            matched_task = _resolve_task_by_filename(filename, tasks)
            if not matched_task:
                raise HTTPException(status_code=404, detail="结果文件未找到。")
            target_tasks = [matched_task]

        deleted_count = 0
        for task in target_tasks:
            deleted = storage.delete_results(task.get("task_name"), owner_id=owner_id)
            if deleted != 0:
                deleted_count += 1
        return {"message": f"已删除 {deleted_count} 个任务结果。"}

    if filename == "all":
        jsonl_dir = "jsonl"
        if not os.path.isdir(jsonl_dir):
            return {"message": "结果文件目录未找到。"}

        files = [f for f in os.listdir(jsonl_dir) if f.endswith(".jsonl")]
        if not files:
            return {"message": "没有结果文件需要删除。"}

        deleted_count = 0
        for file in files:
            filepath = os.path.join(jsonl_dir, file)
            try:
                async with _locked_result_file(filepath):
                    if not os.path.exists(filepath):
                        continue
                    os.remove(filepath)
                    deleted_count += 1
            except OSError as exc:
                logger.warning(
                    "删除本地结果文件失败",
                    extra={"event": "local_jsonl_file_delete_failed", "result_file": file},
                    exc_info=exc,
                )
        return {"message": f"已成功删除 {deleted_count} 个结果文件。"}

    if not filename.endswith(".jsonl") or "/" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="无效的文件名。")

    filepath = os.path.join("jsonl", filename)
    if not os.path.exists(filepath):
        raise HTTPException(status_code=404, detail="结果文件未找到。")

    try:
        async with _locked_result_file(filepath):
            if not os.path.exists(filepath):
                raise HTTPException(status_code=404, detail="结果文件未找到。")
            os.remove(filepath)
    except HTTPException:
        raise
    except OSError as exc:
        logger.error(
            "删除本地结果文件失败",
            extra={"event": "local_jsonl_file_delete_failed", "result_file": filename},
            exc_info=exc,
        )
        raise HTTPException(status_code=500, detail="删除结果文件失败。") from exc
    return {"message": f"结果文件 '{filename}' 已成功删除。"}


@router.post("/api/results/delete")
async def delete_result_item(payload: DeleteResultItemRequest, request: Request):
    """删除单条结果记录"""
    owner_id = _get_owner_id(request)
    item_id_to_delete = _extract_item_id(payload.item)
    if not item_id_to_delete:
        raise HTTPException(status_code=400, detail="未识别到要删除的商品ID。")

    if owner_id:
        storage = get_storage()
        tasks = storage.get_tasks(owner_id=owner_id)
        target_tasks = tasks if payload.filename == "all" else []
        if payload.filename != "all":
            matched_task = _resolve_task_by_filename(payload.filename, tasks)
            if not matched_task:
                raise HTTPException(status_code=404, detail="结果文件未找到。")
            target_tasks = [matched_task]

        for task in target_tasks:
            deleted_count = storage.delete_results(task.get("task_name"), owner_id=owner_id, item_ids=[item_id_to_delete])
            if deleted_count > 0:
                return {"message": "商品记录已成功删除。", "file": _safe_task_filename(task.get("task_name"))}
        raise HTTPException(status_code=404, detail="商品记录未找到。")

    filename = payload.filename
    if filename == "all":
        jsonl_dir = "jsonl"
        if not os.path.isdir(jsonl_dir):
            raise HTTPException(status_code=404, detail="结果文件目录未找到。")

        files = [f for f in os.listdir(jsonl_dir) if f.endswith(".jsonl")]
        if not files:
            raise HTTPException(status_code=404, detail="没有结果文件需要删除。")

        for file in files:
            filepath = os.path.join(jsonl_dir, file)
            deleted_count = await _delete_records_in_file(
                filepath, filters=None, item_ids=[item_id_to_delete],
            )
            if deleted_count:
                return {"message": "商品记录已成功删除。", "file": file}
        raise HTTPException(status_code=404, detail="商品记录未找到。")

    if not filename.endswith(".jsonl") or "/" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="无效的文件名。")

    filepath = os.path.join("jsonl", filename)
    if not os.path.exists(filepath):
        raise HTTPException(status_code=404, detail="结果文件未找到。")

    deleted_count = await _delete_records_in_file(
        filepath, filters=None, item_ids=[item_id_to_delete],
    )
    if not deleted_count:
        raise HTTPException(status_code=404, detail="商品记录未找到。")

    return {"message": "商品记录已成功删除。"}


@router.post("/api/results/delete-batch")
async def delete_results_batch(payload: DeleteResultsBatchRequest, request: Request):
    """按筛选条件或勾选项批量删除结果记录"""
    owner_id = _get_owner_id(request)
    filename = payload.filename
    filters = payload.filters
    item_ids = [item_id for item_id in (payload.item_ids or []) if item_id]
    if not item_ids and not _has_active_delete_filter(filters):
        raise HTTPException(
            status_code=400,
            detail="请先勾选商品或设置有效筛选条件；未设置条件时已拒绝批量删除。",
        )

    if owner_id:
        storage = get_storage()
        tasks = storage.get_tasks(owner_id=owner_id)
        target_tasks = tasks if filename == "all" else []
        if filename != "all":
            matched_task = _resolve_task_by_filename(filename, tasks)
            if not matched_task:
                raise HTTPException(status_code=404, detail="结果文件未找到。")
            target_tasks = [matched_task]

        total_deleted = 0
        touched_files: List[str] = []

        for task in target_tasks:
            task_name = task.get("task_name")
            if item_ids:
                records = [_decorate_record(record, task) for record in storage.get_results(task_name, owner_id=owner_id, limit=50000, offset=0)]
                visible_ids = [value for record in records if (value := _extract_item_id(record)) in item_ids and _matches_filters(record, filters)]
                deleted_count = storage.delete_results(task_name, owner_id=owner_id, item_ids=visible_ids) if visible_ids else 0
            else:
                records = storage.get_results(task_name, owner_id=owner_id, limit=50000, offset=0)
                records = [_decorate_record(record, task) for record in records]
                matched_ids = [
                    _extract_item_id(record)
                    for record in records
                    if _extract_item_id(record) and _matches_filters(record, filters)
                ]
                deleted_count = storage.delete_results(task_name, owner_id=owner_id, item_ids=matched_ids) if matched_ids else 0

            if deleted_count > 0:
                total_deleted += deleted_count
                touched_files.append(_safe_task_filename(task_name))

        return {
            "message": f"已删除 {total_deleted} 条记录。",
            "deleted_count": total_deleted,
            "files": touched_files,
        }

    if filename != "all":
        if not filename.endswith(".jsonl") or "/" in filename or ".." in filename:
            raise HTTPException(status_code=400, detail="无效的文件名。")

        filepath = os.path.join("jsonl", filename)
        if not os.path.exists(filepath):
            raise HTTPException(status_code=404, detail="结果文件未找到。")

        deleted_count = await _delete_records_in_file(filepath, filters, item_ids)
        return {
            "message": f"已删除 {deleted_count} 条记录。",
            "deleted_count": deleted_count,
            "files": [filename],
        }

    jsonl_dir = "jsonl"
    if not os.path.isdir(jsonl_dir):
        raise HTTPException(status_code=404, detail="结果文件目录未找到。")

    files = [f for f in os.listdir(jsonl_dir) if f.endswith(".jsonl")]
    if not files:
        raise HTTPException(status_code=404, detail="没有结果文件需要删除。")

    total_deleted = 0
    touched_files = []
    for file in files:
        filepath = os.path.join(jsonl_dir, file)
        deleted_count = await _delete_records_in_file(filepath, filters, item_ids)
        if deleted_count:
            total_deleted += deleted_count
            touched_files.append(file)

    return {
        "message": f"已删除 {total_deleted} 条记录。",
        "deleted_count": total_deleted,
        "files": touched_files,
    }


@router.get("/api/results/{filename}")
async def get_result_file_content(
    filename: str,
    request: Request,
    page: int = 1,
    limit: int = 20,
    recommended_only: bool = False,
    task_name: str = None,
    keyword: str = None,
    ai_criteria: str = None,
    sort_by: str = "crawl_time",
    sort_order: str = "desc",
    manual_keyword: str = None,
    min_profit: str = None,
    min_sales_7: str = None,
    min_sales_30: str = None,
    min_sales_60: str = None,
    workflow_view: str = "active",
):
    """读取结果内容，支持分页、筛选和排序"""
    if workflow_view not in {"active", "archived", "all"}:
        raise HTTPException(status_code=422, detail="工作流查看范围无效")
    if min_profit is not None:
        try:
            value = Decimal(min_profit)
            if not value.is_finite() or value < 0 or value.as_tuple().exponent < -2:
                raise ValueError("invalid_profit")
        except (InvalidOperation, ValueError, TypeError, OverflowError) as exc:
            raise HTTPException(status_code=422, detail="最低差价须为非负金额，最多两位小数。") from exc
    from src.dewu_comparison import parse_sales_minimum
    try:
        sales_minimums = {day: parse_sales_minimum(raw) for day, raw in
                          ((7, min_sales_7), (30, min_sales_30), (60, min_sales_60))}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="最低销量须为非负整数；不限制时请省略参数。") from exc
    owner_id = _get_owner_id(request)
    results: List[Dict[str, Any]] = []
    tasks: List[Dict[str, Any]] = []

    if owner_id:
        storage = get_storage()
        tasks = storage.get_tasks(owner_id=owner_id)
        target_tasks = tasks if filename == "all" else []
        if filename != "all":
            matched_task = _resolve_task_by_filename(filename, tasks)
            if not matched_task:
                raise HTTPException(status_code=404, detail="结果文件未找到。")
            target_tasks = [matched_task]

        for task in target_tasks:
            task_records = storage.get_results(task.get("task_name"), owner_id=owner_id, limit=50000, offset=0)
            results.extend([_decorate_record(record, task) for record in task_records])
    else:
        if filename == "all":
            jsonl_dir = "jsonl"
            if not os.path.isdir(jsonl_dir):
                raise HTTPException(status_code=404, detail="结果文件目录未找到。")

            files = [f for f in os.listdir(jsonl_dir) if f.endswith(".jsonl")]
            for file in files:
                filepath = os.path.join(jsonl_dir, file)
                try:
                    loaded = await _load_records(filepath)
                    for record in loaded:
                        record["_dewu_source"] = file
                    results.extend(loaded)
                except Exception as e:
                    logger.warning(f"读取文件失败: {file}, 错误: {e}", extra={"event": "result_file_load_failed"})
        else:
            if not filename.endswith(".jsonl") or "/" in filename or ".." in filename:
                raise HTTPException(status_code=400, detail="无效的文件名。")
            filepath = os.path.join("jsonl", filename)
            if not os.path.exists(filepath):
                raise HTTPException(status_code=404, detail="结果文件未找到。")
            try:
                results = await _load_records(filepath)
                for record in results:
                    record["_dewu_source"] = filename
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"读取结果文件时出错: {e}")

        try:
            async with aiofiles.open("config.json", "r", encoding="utf-8") as f:
                tasks = json.loads(await f.read())
        except Exception:
            tasks = []

        task_by_name = {
            str(task.get("task_name")): task
            for task in tasks
            if isinstance(task, dict) and task.get("task_name")
        }
        results = [
            _decorate_record(record, task_by_name.get(str(record.get(TASK_NAME_KEY) or ""), {}))
            for record in results
        ]

    class _Filters:
        def __init__(self):
            self.workflow_view = workflow_view
            self.recommended_only = recommended_only
            self.task_name = task_name
            self.keyword = keyword
            self.ai_criteria = ai_criteria
            self.manual_keyword = manual_keyword
            self.min_profit = min_profit
            self.min_sales_7 = sales_minimums[7]
            self.min_sales_30 = sales_minimums[30]
            self.min_sales_60 = sales_minimums[60]

    feedback_status_map = _build_feedback_status_map(owner_id=owner_id)
    filtered_results = [record for record in results if _matches_filters(record, _Filters())]
    _attach_feedback_status(filtered_results, feedback_status_map)
    filtered_results = [record for record in filtered_results if record.get("feedback_status") != "untrusted"]
    from src.dewu_comparison import STATE_KEY, comparison
    for record in filtered_results:
        info = record.get(PRODUCT_KEY) or {}
        state = info.get(STATE_KEY) or {}
        record["dewu_comparison"] = {**comparison(info), "status": state.get("status", "queued"),
                                     "error": state.get("error", ""), "source": "",
                                     "item_id": build_result_dedup_item_id(record)}
        if owner_id:
            record["dewu_comparison"]["source"] = str(record.get("_dewu_source") or "")
        else:
            record["dewu_comparison"]["source"] = record.get("_dewu_source", "")
    _sort_results(filtered_results, sort_by, sort_order)

    total_items = len(filtered_results)
    start = max(0, (page - 1) * limit)
    end = start + max(1, limit)
    paginated_results = filtered_results[start:end]

    return {
        "total_items": total_items,
        "page": page,
        "limit": limit,
        "items": paginated_results,
        "tasks": tasks,
    }


