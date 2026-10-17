"""识别货号页面接口和后台任务生命周期。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from src import article_recognition as recognition
from src.config import STORAGE_BACKEND, get_env_value, save_env_settings
from src.logging_config import get_logger
from src.storage import get_storage
from src.web.auth import can_access_page, has_category
from src.web.user_manager import get_current_user_required


router = APIRouter(prefix="/api/article-recognition", tags=["article-recognition"])
logger = get_logger(__name__, service="web")
_worker_task: asyncio.Task | None = None
_worker_stop: asyncio.Event | None = None


class SelectionInput(BaseModel):
    config_id: str = ""


class ModelConfigInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    provider: str = "openai_compatible"
    model: str = Field(min_length=1, max_length=100)
    api_base_url: str = ""
    api_key: str = ""


class RetryInput(BaseModel):
    source: str
    item_id: str


def _user(user: dict) -> str:
    if not can_access_page(user, "article-recognition"):
        raise HTTPException(status_code=403, detail="无权访问识别货号。")
    return str(user.get("user_id") or user.get("id") or "local_admin")


def _writer(user: dict) -> str:
    owner_id = _user(user)
    if not (has_category(user, "tasks") or has_category(user, "ai")):
        raise HTTPException(status_code=403, detail="当前账号只能查看识别结果。")
    return owner_id


def _public_config(config: dict) -> dict:
    raw_provider = str(config.get("provider") or "").lower()
    provider = "codex" if raw_provider == "codex" else "openai_compatible"
    return {
        "id": str(config.get("id") or ""), "name": str(config.get("name") or ""),
        "provider": provider, "model": str(config.get("model") or ""),
        "available": raw_provider in {"codex", "openai_compatible", "openai", "custom", "ollama"}
                     and bool(config.get("model")) and (provider == "codex" or bool(config.get("api_base_url") and config.get("api_key"))),
    }


def _safe_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname) and not any((parsed.username, parsed.password, parsed.query, parsed.fragment))
    except ValueError:
        return False


def _single_line(value: str) -> bool:
    return isinstance(value, str) and not any(ord(character) < 32 or ord(character) == 127 for character in value)


@router.get("/settings")
def get_settings(user: dict = Depends(get_current_user_required)):
    owner_id = _user(user)
    can_manage = has_category(user, "tasks") or has_category(user, "ai")
    if STORAGE_BACKEND() == "postgres":
        try:
            storage = get_storage()
            default = storage.get_default_api_config(owner_id) or {}
            extra = default.get("extra_config") if isinstance(default.get("extra_config"), dict) else {}
            configs = [_public_config(item) for item in storage.get_user_api_configs(owner_id)]
            return {"selected_config_id": str(extra.get("ARTICLE_RECOGNITION_CONFIG_ID") or ""), "configs": configs, "can_manage": can_manage}
        except Exception as exc:
            logger.error("读取货号识别模型配置失败", extra={"event": "article_recognition_settings_failed"}, exc_info=exc)
            raise HTTPException(status_code=500, detail="读取模型配置失败。") from exc
    selected = str(get_env_value("ARTICLE_RECOGNITION_USE_CUSTOM", "false") or "").lower() == "true"
    custom = {
        "id": "local_custom", "name": get_env_value("ARTICLE_RECOGNITION_NAME", "识别专用模型"),
        "provider": get_env_value("ARTICLE_RECOGNITION_PROVIDER", "openai_compatible"),
        "model": get_env_value("ARTICLE_RECOGNITION_MODEL", ""),
        "api_base_url": get_env_value("ARTICLE_RECOGNITION_BASE_URL", ""),
        "api_key": get_env_value("ARTICLE_RECOGNITION_API_KEY", ""),
    }
    configs = [_public_config(custom)] if custom["model"] else []
    return {"selected_config_id": "local_custom" if selected else "", "configs": configs, "can_manage": can_manage}


@router.put("/settings")
def set_settings(payload: SelectionInput, user: dict = Depends(get_current_user_required)):
    owner_id = _writer(user)
    config_id = payload.config_id.strip()
    if STORAGE_BACKEND() == "postgres":
        try:
            storage = get_storage()
            if config_id and not any(str(item.get("id")) == config_id and _public_config(item)["available"] for item in storage.get_user_api_configs(owner_id)):
                raise HTTPException(status_code=404, detail="可用模型配置不存在。")
            default = storage.get_default_api_config_with_revision(owner_id) or {}
            storage.update_default_api_config_fields(
                owner_id, int(default.get("config_revision") or 0), str(default.get("id") or ""),
                {"extra_config": {"ARTICLE_RECOGNITION_CONFIG_ID": config_id or None}},
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("保存货号识别模型选择失败", extra={"event": "article_recognition_selection_failed"}, exc_info=exc)
            raise HTTPException(status_code=409, detail="配置已变化，请刷新后重试。") from exc
    else:
        if config_id not in {"", "local_custom"}:
            raise HTTPException(status_code=400, detail="无效的模型配置。")
        if config_id and not get_env_value("ARTICLE_RECOGNITION_MODEL", ""):
            raise HTTPException(status_code=400, detail="请先创建识别专用模型配置。")
        try:
            save_env_settings({"ARTICLE_RECOGNITION_USE_CUSTOM": "true" if config_id else "false"}, ["ARTICLE_RECOGNITION_USE_CUSTOM"])
        except Exception as exc:
            logger.error("保存本地识别模型选择失败", extra={"event": "article_recognition_local_selection_failed"}, exc_info=exc)
            raise HTTPException(status_code=500, detail="保存模型选择失败。") from exc
    return {"selected_config_id": config_id}


@router.post("/model-configs")
def create_model_config(payload: ModelConfigInput, user: dict = Depends(get_current_user_required)):
    owner_id = _writer(user)
    provider = payload.provider.strip().lower()
    if not all(_single_line(value) for value in (payload.name, payload.provider, payload.model, payload.api_base_url, payload.api_key)):
        raise HTTPException(status_code=400, detail="模型配置不能包含控制字符。")
    if provider not in {"openai_compatible", "codex"}:
        raise HTTPException(status_code=400, detail="仅支持 OpenAI 兼容接口或 Codex CLI。")
    if provider == "openai_compatible" and (not _safe_url(payload.api_base_url.strip()) or not payload.api_key.strip()):
        raise HTTPException(status_code=400, detail="请填写有效的服务地址和 API Key。")
    try:
        if STORAGE_BACKEND() == "postgres":
            config = get_storage().save_user_api_config(owner_id, {
                "provider": provider, "name": payload.name.strip(), "model": payload.model.strip(),
                "api_base_url": payload.api_base_url.strip() if provider == "openai_compatible" else "",
                "api_key": payload.api_key.strip() if provider == "openai_compatible" else "",
                "is_default": False,
            })
            return {"config": _public_config({**config, "api_key": payload.api_key.strip()})}
        values = {
            "ARTICLE_RECOGNITION_NAME": payload.name.strip(),
            "ARTICLE_RECOGNITION_PROVIDER": provider,
            "ARTICLE_RECOGNITION_MODEL": payload.model.strip(),
            "ARTICLE_RECOGNITION_BASE_URL": payload.api_base_url.strip() if provider == "openai_compatible" else "",
            "ARTICLE_RECOGNITION_API_KEY": payload.api_key.strip() if provider == "openai_compatible" else "",
        }
        save_env_settings(values, list(values))
        return {"config": _public_config({"id": "local_custom", "name": values["ARTICLE_RECOGNITION_NAME"], "provider": provider,
                                          "model": values["ARTICLE_RECOGNITION_MODEL"], "api_base_url": values["ARTICLE_RECOGNITION_BASE_URL"],
                                          "api_key": values["ARTICLE_RECOGNITION_API_KEY"]})}
    except Exception as exc:
        logger.error("创建货号识别模型配置失败", extra={"event": "article_recognition_config_create_failed"}, exc_info=exc)
        raise HTTPException(status_code=500, detail="创建模型配置失败。") from exc


def _row_item(record: dict, source: str, task_name: str) -> dict:
    info = record.get("商品信息") or {}
    meta = info.get(recognition.STATE_KEY) or {}
    images = info.get("商品图片列表") if isinstance(info.get("商品图片列表"), list) else []
    return {
        "source": source, "item_id": recognition.build_result_dedup_item_id(record),
        "task_name": task_name, "title": str(info.get("商品标题") or ""),
        "description": str(info.get("商品描述") or ""),
        "shoe_size": str(info.get("商品鞋码") or info.get("鞋码") or ""),
        "image_url": images[0] if images else str(info.get("商品主图链接") or ""),
        "link": str(info.get("商品链接") or ""),
        "sku": str(meta.get("sku") or ""), "upc": str(meta.get("upc") or ""),
        "sku_variant": str(meta.get("sku_variant") or ""),
        "candidate_sku": str(meta.get("candidate_sku") or ""),
        "candidate_source_url": recognition._public_source_url(meta.get("candidate_source_url")),
        "candidate_evidence": str(meta.get("candidate_evidence") or "")[:500],
        "evidence": str(meta.get("evidence") or ""), "evidence_type": str(meta.get("evidence_type") or ""),
        "source_url": recognition._public_source_url(meta.get("source_url")),
        "source_title": str(meta.get("source_title") or "")[:200],
        "variant_evidence": str(meta.get("variant_evidence") or "")[:300],
        "search_note": str(meta.get("search_note") or "")[:500],
        "status": str(meta.get("status") or ""), "attempts": int(meta.get("attempts") or 0),
        "updated_at": str(meta.get("updated_at") or ""), "error_code": str(meta.get("error_code") or ""),
    }


@router.get("")
def list_recognitions(
    task_name: str = "", status: str = "", page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100), user: dict = Depends(get_current_user_required),
):
    owner_id = _user(user)
    if status and status not in {"queued", "running", *recognition.TERMINAL_STATUSES}:
        raise HTTPException(status_code=400, detail="无效的识别状态。")
    if STORAGE_BACKEND() == "postgres":
        from src.storage.models import MonitoringResult, Task
        try:
            storage = get_storage()
            with storage.get_session() as session:
                query = session.query(MonitoringResult, Task.task_name).outerjoin(Task, MonitoringResult.task_id == Task.id)
                query = query.filter(MonitoringResult.owner_id == owner_id, MonitoringResult.product_info.has_key(recognition.STATE_KEY))
                if task_name:
                    query = query.filter(Task.task_name == task_name)
                if status:
                    query = query.filter(MonitoringResult.product_info[recognition.STATE_KEY]["status"].astext == status)
                total = query.count()
                rows = query.order_by(MonitoringResult.crawled_at.desc()).offset((page - 1) * limit).limit(limit).all()
                items = [_row_item({"商品信息": row.product_info or {}}, str(row.id), name or "") for row, name in rows]
            tasks = [str(task.get("task_name") or "") for task in storage.get_tasks(owner_id=owner_id)]
            return {"items": items, "total_items": total, "page": page, "tasks": tasks}
        except Exception as exc:
            logger.error("读取货号识别列表失败", extra={"event": "article_recognition_postgres_list_failed"}, exc_info=exc)
            raise HTTPException(status_code=500, detail="读取识别列表失败。") from exc

    items = []
    tasks = set()
    try:
        local_files = recognition._local_files()
    except OSError as exc:
        logger.error("枚举本地识别结果失败", extra={"event": "article_recognition_local_enumeration_failed"}, exc_info=exc)
        raise HTTPException(status_code=500, detail="读取识别列表失败。") from exc
    for path in local_files:
        try:
            with recognition.sync_jsonl_result_lock(str(path)):
                for line in path.read_text(encoding="utf-8").splitlines():
                    try:
                        record = json.loads(line)
                    except (ValueError, TypeError):
                        continue
                    meta = recognition._metadata(record)
                    if meta is None:
                        continue
                    name = str(record.get("任务名称") or path.stem.replace("_full_data", ""))
                    tasks.add(name)
                    if (task_name and name != task_name) or (status and meta.get("status") != status):
                        continue
                    items.append(_row_item(record, path.name, name))
        except OSError as exc:
            logger.error("读取本地货号识别结果失败", extra={"event": "article_recognition_list_failed", "file": path.name}, exc_info=exc)
    items.sort(key=lambda item: item["updated_at"], reverse=True)
    return {"items": items[(page - 1) * limit:page * limit], "total_items": len(items), "page": page, "tasks": sorted(tasks)}


@router.post("/retry")
def retry_recognition(payload: RetryInput, user: dict = Depends(get_current_user_required)):
    owner_id = _writer(user)
    if STORAGE_BACKEND() == "postgres":
        from src.storage.models import MonitoringResult
        try:
            import uuid
            result_id = uuid.UUID(payload.source)
        except ValueError:
            raise HTTPException(status_code=400, detail="无效的结果标识。")
        try:
            storage = get_storage()
            with storage.get_session() as session:
                row = session.query(MonitoringResult).filter(MonitoringResult.id == result_id, MonitoringResult.owner_id == owner_id).with_for_update().first()
                if row is None or row.item_id != payload.item_id:
                    raise HTTPException(status_code=404, detail="结果不存在。")
                info = dict(row.product_info or {})
                meta = info.get(recognition.STATE_KEY)
                if not isinstance(meta, dict) or meta.get("status") not in recognition.TERMINAL_STATUSES:
                    raise HTTPException(status_code=409, detail="该结果当前不能重新识别。")
                info[recognition.STATE_KEY] = recognition.new_recognition_state()
                row.product_info = info
            return {"status": "queued"}
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("重新识别数据库结果失败", extra={"event": "article_recognition_postgres_retry_failed"}, exc_info=exc)
            raise HTTPException(status_code=500, detail="重新识别失败。") from exc

    try:
        available_files = {path.name for path in recognition._local_files()}
    except OSError as exc:
        logger.error("枚举本地识别文件失败", extra={"event": "article_recognition_local_retry_enumeration_failed"}, exc_info=exc)
        raise HTTPException(status_code=500, detail="读取结果文件失败。") from exc
    if payload.source not in available_files:
        raise HTTPException(status_code=404, detail="结果文件不存在。")
    path = Path("jsonl") / payload.source
    try:
        with recognition.sync_jsonl_result_lock(str(path)):
            lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
            for index, line in enumerate(lines):
                try:
                    record = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if recognition.build_result_dedup_item_id(record) != payload.item_id:
                    continue
                meta = recognition._metadata(record)
                if not isinstance(meta, dict) or meta.get("status") not in recognition.TERMINAL_STATUSES:
                    raise HTTPException(status_code=409, detail="该结果当前不能重新识别。")
                record["商品信息"][recognition.STATE_KEY] = recognition.new_recognition_state()
                lines[index] = json.dumps(record, ensure_ascii=False) + "\n"
                recognition._rewrite_lines(path, lines)
                return {"status": "queued"}
    except OSError as exc:
        logger.error("重新识别本地结果失败", extra={"event": "article_recognition_retry_failed"}, exc_info=exc)
        raise HTTPException(status_code=500, detail="重新识别失败。") from exc
    raise HTTPException(status_code=404, detail="结果不存在。")


async def startup_recognition() -> None:
    global _worker_task, _worker_stop
    if _worker_task and not _worker_task.done():
        return
    recognition.set_admission_paused(False)
    _worker_stop = asyncio.Event()
    _worker_task = asyncio.create_task(recognition.worker(_worker_stop), name="article-recognition")


async def shutdown_recognition() -> None:
    global _worker_task, _worker_stop
    recognition.set_admission_paused(True)
    if _worker_stop:
        _worker_stop.set()
    if _worker_task:
        try:
            await asyncio.wait_for(_worker_task, timeout=5)
        except asyncio.TimeoutError:
            _worker_task.cancel()
            await asyncio.gather(_worker_task, return_exceptions=True)
        _worker_task = None
        _worker_stop = None
