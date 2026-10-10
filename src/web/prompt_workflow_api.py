"""用户隔离的工作流编排、运行历史和任务应用API。"""

import asyncio
import logging
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.routing import APIRoute

from src.file_safety import UnsafeFilePathError, validate_filename
from src.prompt_workflow import (
    AGENT_PROMPT_STAGES, DEFAULT_AGENT_PROMPT_TEMPLATE, PRESETS,
    WorkflowError, WorkflowManager, WorkflowStore, WorkflowStoreError,
    default_definition, graph_problems, normalize_definition, now,
)
from src.web.auth import require_auth, has_category, is_multi_user_mode
from src.workflow_application import WorkflowApplyConflict, apply_to_task, task_target

logger = logging.getLogger(__name__)
_manager = None
_startup_error = False
_application_lock = asyncio.Lock()


class WorkflowRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handle(request):
            try:
                return await original(request)
            except WorkflowApplyConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except WorkflowError as exc:
                raise HTTPException(status_code=409 if "已有工作流运行中" in str(exc) else 422, detail={"message": str(exc), "problems": exc.problems}) from exc
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail="流程、运行记录或参考模板不存在。") from exc
            except UnsafeFilePathError as exc:
                raise HTTPException(status_code=400, detail="工作流文件路径不安全。") from exc
            except (WorkflowStoreError, OSError) as exc:
                logger.error("工作流文件操作失败", extra={"event": "workflow_api_io_failed"})
                raise HTTPException(status_code=503, detail="无法访问工作流数据，请检查目录权限及磁盘空间。") from exc
            except HTTPException:
                raise
            except Exception as exc:
                logger.error("工作流接口操作失败", extra={"event": "workflow_api_failed", "error_type": type(exc).__name__})
                raise HTTPException(status_code=503, detail="工作流服务暂不可用，请检查运行日志后重试。") from exc

        return handle


def access(user=Depends(require_auth)):
    if not user:
        raise HTTPException(status_code=401, detail="未登录，请先登录")
    if not has_category(user, "tasks"):
        raise HTTPException(status_code=403, detail="需要任务权限。")
    if is_multi_user_mode():
        identity = str(user.get("user_id") or user.get("id") or "")
        try:
            uuid.UUID(identity)
        except ValueError as exc:
            raise HTTPException(status_code=401, detail="未识别当前用户。") from exc
        return {"scope": identity, "owner_id": identity}
    return {"scope": "local", "owner_id": None}


router = APIRouter(prefix="/api/prompt-workflows", route_class=WorkflowRoute)


def get_manager():
    global _manager
    if _startup_error:
        raise WorkflowStoreError("工作流服务未能启动，请检查运行日志。")
    if _manager is None:
        from src.portable.app_paths import get_portable_runtime_paths
        paths = get_portable_runtime_paths()
        root = paths.data_path("state", "prompt_workflows") if paths else Path(__file__).resolve().parents[2] / "state" / "prompt_workflows"
        _manager = WorkflowManager(WorkflowStore(root))
    return _manager


async def startup_workflows():
    global _startup_error
    _startup_error = False
    try:
        await get_manager().startup()
    except Exception:
        _startup_error = True
        logger.error("工作流服务未能启动，工作流接口暂不可用", extra={"event": "workflow_unavailable"})


async def shutdown_workflows():
    global _manager, _startup_error
    if _manager is not None:
        await _manager.shutdown()
        _manager = None
    _startup_error = False


def storage():
    from src.storage import get_storage
    return get_storage()


@router.get("/presets")
async def presets(context=Depends(access)):
    templates = await asyncio.to_thread(storage().list_prompt_templates, owner_id=context["owner_id"], include_system=True)
    agent_templates = await asyncio.to_thread(get_manager().store.list, context["scope"], "agent_templates")
    presets_with_prompt_templates = [{**preset, "prompt_template": DEFAULT_AGENT_PROMPT_TEMPLATE} for preset in PRESETS]
    return {
        "presets": presets_with_prompt_templates,
        "default_definition": default_definition(),
        "templates": [{"name": item["name"], "is_default": item.get("is_default", False)} for item in templates],
        "agent_prompt_templates": agent_templates,
    }


@router.post("/agent-prompt-templates")
async def save_agent_prompt_template(payload: dict, context=Depends(access)):
    stage = payload.get("stage")
    name = payload.get("name")
    content = payload.get("content")
    if stage not in AGENT_PROMPT_STAGES:
        raise WorkflowError("请选择有效的 Agent 阶段。")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
        raise WorkflowError("模板名称不能为空且不能超过120字符。")
    if not isinstance(content, str) or not content.strip() or len(content) > 30000:
        raise WorkflowError("实际提示词模板不能为空且不能超过30000字符。")
    created = now()
    record = {
        "id": str(uuid.uuid4()), "stage": stage, "name": name.strip(),
        "content": content, "created_at": created, "updated_at": created,
    }
    await asyncio.to_thread(get_manager().store.write, context["scope"], "agent_templates", record)
    return record


@router.post("/validate")
async def validate(payload: dict, context=Depends(access)):
    definition = normalize_definition(payload)
    problems = graph_problems(definition)
    return {"valid": not problems, "problems": problems}


@router.get("/definitions")
async def definitions(context=Depends(access)):
    return {"items": await asyncio.to_thread(get_manager().store.list, context["scope"], "definitions")}


async def save_definition(payload, context, identity=None):
    store = get_manager().store
    created = now()
    if identity:
        previous = await asyncio.to_thread(store.read, context["scope"], "definitions", identity)
        created = previous["created_at"]
    definition = normalize_definition(payload)
    definition.update(id=identity or str(uuid.uuid4()), created_at=created, updated_at=now())
    await asyncio.to_thread(store.write, context["scope"], "definitions", definition)
    return definition


@router.post("/definitions")
async def create_definition(payload: dict, context=Depends(access)):
    return await save_definition(payload, context)


@router.put("/definitions/{identity}")
async def update_definition(identity: str, payload: dict, context=Depends(access)):
    return await save_definition(payload, context, identity)


@router.get("/definitions/{identity}")
async def definition_detail(identity: str, context=Depends(access)):
    return await asyncio.to_thread(get_manager().store.read, context["scope"], "definitions", identity)


@router.post("/runs", status_code=202)
async def start_run(payload: dict, context=Depends(access)):
    from src.workflow_ai import WorkflowAIRuntime
    from src.config import PORTABLE_MODE
    name = payload.get("reference_name", "base_prompt.txt")
    if not isinstance(name, str) or not name.endswith(".txt"):
        raise WorkflowError("请选择有效的参考模板。")
    validate_filename(name)
    template = await asyncio.to_thread(storage().get_prompt_template, name, owner_id=context["owner_id"])
    if not template or not str(template.get("content") or "").strip():
        raise FileNotFoundError()

    def runtime_factory():
        try:
            return WorkflowAIRuntime(context["owner_id"])
        except Exception as exc:
            logger.error("无法初始化工作流AI配置", extra={"event": "workflow_ai_init_failed", "error_type": type(exc).__name__})
            raise WorkflowError("当前用户AI配置不可用，请先完成模型配置。") from exc

    tracker = None
    if PORTABLE_MODE:
        from src.portable.web_runtime import register_portable_background_task
        tracker = register_portable_background_task
    return await get_manager().start(context["scope"], payload.get("definition"), payload.get("description"), name, template["content"], runtime_factory, tracker)


@router.get("/runs")
async def runs(context=Depends(access), limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0)):
    records = await asyncio.to_thread(get_manager().store.list, context["scope"], "runs")
    items = [{key: item.get(key) for key in ("id", "status", "created_at", "started_at", "ended_at", "model", "error")} | {"name": item["definition"]["name"], "description": item["description"][:100]} for item in records[offset:offset + limit]]
    return {"items": items, "total": len(records)}


@router.get("/runs/{identity}")
async def run_detail(identity: str, context=Depends(access), after_revision: int = Query(-1, ge=-1)):
    record = await asyncio.to_thread(get_manager().store.read, context["scope"], "runs", identity)
    if record["revision"] == after_revision:
        return {"unchanged": True, "revision": record["revision"]}
    return record


@router.post("/runs/{identity}/cancel")
async def cancel_run(identity: str, context=Depends(access)):
    await get_manager().cancel(context["scope"], identity)
    return await asyncio.to_thread(get_manager().store.read, context["scope"], "runs", identity)


@router.get("/targets")
async def targets(context=Depends(access)):
    tasks = await asyncio.to_thread(storage().get_tasks, owner_id=context["owner_id"])
    return {"items": [task_target(task) for task in tasks]}


@router.post("/runs/{identity}/apply")
async def apply_run(identity: str, payload: dict, context=Depends(access)):
    from src.config import STORAGE_BACKEND
    from src.web.task_manager import _refresh_local_scheduler
    async with _application_lock:
        manager = get_manager()
        record = await asyncio.to_thread(manager.store.read, context["scope"], "runs", identity)
        result = await asyncio.to_thread(apply_to_task, record, payload, owner_id=context["owner_id"], storage=storage(), backend=STORAGE_BACKEND())
        record["applications"].append({"time": now(), "task_name": result["task_name"], "criteria_file": result["ai_prompt_criteria_file"]})
        record["revision"] += 1
        history_saved, scheduler_refreshed = True, True
        try:
            await asyncio.to_thread(manager.store.write, context["scope"], "runs", record)
        except WorkflowStoreError:
            history_saved = False
            logger.error("标准已应用但历史保存失败", extra={"event": "workflow_application_history_failed"})
        try:
            await _refresh_local_scheduler()
        except Exception:
            scheduler_refreshed = False
            logger.error("标准已应用但调度刷新失败", extra={"event": "workflow_application_scheduler_failed"})
        return {"applied": True, "history_saved": history_saved, "scheduler_refreshed": scheduler_refreshed, "task": result}
