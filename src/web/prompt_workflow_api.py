"""用户隔离的工作流编排、运行历史和任务应用API。"""

import asyncio
import hashlib
import logging
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.routing import APIRoute
from fastapi.responses import FileResponse

from src.file_safety import UnsafeFilePathError, validate_filename
from src.prompt_workflow import (
    AGENT_PROMPT_STAGES, DEFAULT_AGENT_PROMPT_TEMPLATE, PRESETS,
    WorkflowError, WorkflowManager, WorkflowStore, WorkflowStoreError,
    default_definition, graph_problems, normalize_definition, now,
    default_workflow_template, normalize_workflow_template, build_agent_input_parts,
    validate_reference_name, apply_workflow_template, legacy_workflow_template, agent_stage,
)
from src.web.auth import require_auth, has_category, is_multi_user_mode
from src.workflow_application import WorkflowApplyConflict, apply_to_task, task_target

logger = logging.getLogger(__name__)
_manager = None
_startup_error = False
_application_lock = asyncio.Lock()
_attachment_lock = asyncio.Lock()


class WorkflowRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handle(request):
            try:
                return await original(request)
            except WorkflowApplyConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except WorkflowError as exc:
                conflict_phrases = ("已有工作流运行中", "没有等待此用户的回答", "问题批次已过期", "运行记录已更新", "当前不在等待回答状态", "模型配置与本次运行不一致", "模板版本冲突", "重跑请求已提交", "来源运行仍在执行")
                raise HTTPException(status_code=409 if any(phrase in str(exc) for phrase in conflict_phrases) else 422, detail={"message": str(exc), "problems": exc.problems}) from exc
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
        from src.workflow_assets import WorkflowAssetStore
        assets = WorkflowAssetStore(root)
        _manager._asset_store = assets
        _manager.attachment_loader = assets.resolve_model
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
        "workflow_templates": [default_workflow_template(), legacy_workflow_template()] + await asyncio.to_thread(get_manager().store.list, context["scope"], "workflow_templates"),
        "view_scope": hashlib.sha256(context["scope"].encode("utf-8")).hexdigest(),
    }


@router.post("/agent-prompt-templates")
async def save_agent_prompt_template(payload: dict, context=Depends(access)):
    stage = payload.get("stage")
    name = payload.get("name")
    content = payload.get("content")
    if not isinstance(stage, str) or stage not in AGENT_PROMPT_STAGES:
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
    if "instructions" in payload:
        instructions = payload["instructions"]
        if not isinstance(instructions, str) or not instructions.strip() or len(instructions) > 30000:
            raise WorkflowError("阶段目标不能为空且不能超过30000字符。")
        record["instructions"] = instructions
    await asyncio.to_thread(get_manager().store.write, context["scope"], "agent_templates", record)
    return record


@router.get("/workflow-templates")
async def workflow_templates(context=Depends(access)):
    return {"items": [default_workflow_template(), legacy_workflow_template()] + await asyncio.to_thread(get_manager().store.list, context["scope"], "workflow_templates")}


async def read_workflow_template(identity, context):
    if identity == "builtin:five-stage":
        return default_workflow_template()
    if identity == "builtin:four-stage":
        return legacy_workflow_template()
    return await asyncio.to_thread(get_manager().store.read, context["scope"], "workflow_templates", identity)


@router.get("/workflow-templates/{identity}")
async def workflow_template_detail(identity: str, context=Depends(access)):
    return await read_workflow_template(identity, context)


@router.post("/workflow-templates")
async def create_workflow_template(payload: dict, context=Depends(access)):
    record = normalize_workflow_template(payload)
    record.update(id=str(uuid.uuid4()), version=1, created_at=now(), updated_at=now())
    await asyncio.to_thread(get_manager().store.write, context["scope"], "workflow_templates", record)
    return record


@router.put("/workflow-templates/{identity}")
async def update_workflow_template(identity: str, payload: dict, context=Depends(access)):
    if identity in {"builtin:four-stage", "builtin:five-stage"}:
        raise WorkflowError("系统模板请另存为个人模板后修改。")
    clean = normalize_workflow_template(payload)
    def update(previous):
        if type(payload.get("version")) is not int or payload["version"] != previous["version"]:
            raise WorkflowError("模板版本冲突，请重新载入后保存。")
        return {**clean, "id": previous["id"], "version": previous["version"] + 1, "created_at": previous["created_at"], "updated_at": now()}
    return await asyncio.to_thread(get_manager().store.mutate, context["scope"], "workflow_templates", identity, update)


@router.delete("/workflow-templates/{identity}")
async def delete_workflow_template(identity: str, version: int = Query(..., ge=1), context=Depends(access)):
    if identity in {"builtin:four-stage", "builtin:five-stage"}:
        raise WorkflowError("系统模板不能删除。")
    def remove(previous):
        if previous["version"] != version:
            raise WorkflowError("模板版本冲突，请重新载入后删除。")
        return None
    await asyncio.to_thread(get_manager().store.mutate, context["scope"], "workflow_templates", identity, remove)
    return {"deleted": True}


@router.post("/workflow-templates/{identity}/load")
async def load_workflow_template(identity: str, payload: dict, context=Depends(access)):
    template = await read_workflow_template(identity, context)
    definition, missing = apply_workflow_template(normalize_definition(payload.get("definition")), template)
    return {"definition": definition, "missing_stages": missing}


async def load_reference(name, context, source=None):
    if name is None:
        return ""
    validate_reference_name(name)
    validate_filename(name)
    if source and source.get("reference_name") == name:
        return source["reference_text"]
    template = await asyncio.to_thread(storage().get_prompt_template, name, owner_id=context["owner_id"])
    if not template or not str(template.get("content") or "").strip():
        raise FileNotFoundError()
    return template["content"]


def asset_store():
    manager = get_manager()
    if not hasattr(manager, "_asset_store"):
        from src.workflow_assets import WorkflowAssetStore
        manager._asset_store = WorkflowAssetStore(manager.store.root)
        manager.attachment_loader = manager._asset_store.resolve_model
    return manager._asset_store


async def resolve_attachments(identities, context):
    from src.workflow_assets import MAX_IMAGES_PER_RUN
    if identities is None:
        return []
    if not isinstance(identities, list) or len(identities) > MAX_IMAGES_PER_RUN or any(not isinstance(identity, str) for identity in identities):
        raise WorkflowError("每次运行最多选择3张参考图片。")
    if len(set(identities)) != len(identities):
        raise WorkflowError("图片附件编号重复。")
    result = []
    for identity in identities:
        manifest, _, _ = await asyncio.to_thread(asset_store().get, context["scope"], identity)
        result.append(manifest)
    return result


@router.post("/attachments", status_code=201)
async def upload_attachments(files: list[UploadFile] = File(...), context=Depends(access)):
    from src.workflow_assets import MAX_IMAGES_PER_RUN, MAX_UPLOAD_BYTES
    if not files or len(files) > MAX_IMAGES_PER_RUN:
        raise WorkflowError("每次最多上传3张参考图片。")
    created = []
    async with _attachment_lock:
        try:
            for uploaded in files:
                data = await uploaded.read(MAX_UPLOAD_BYTES + 1)
                if len(data) > MAX_UPLOAD_BYTES:
                    raise WorkflowError("每张图片不能超过10 MiB。")
                manifest = await asyncio.to_thread(asset_store().create, context["scope"], uploaded.filename or "image", uploaded.content_type, data)
                created.append(manifest)
        except Exception:
            for item in created:
                try:
                    await asyncio.to_thread(asset_store().delete, context["scope"], item["id"])
                except Exception:
                    logger.error("清理未完成上传的图片失败", extra={"event": "workflow_attachment_batch_cleanup_failed"})
            raise
    return {"items": created}


@router.get("/attachments/{identity}/{variant}")
async def read_attachment(identity: str, variant: str, context=Depends(access)):
    if variant not in {"original", "model"}:
        raise HTTPException(status_code=404, detail="图片附件不存在。")
    manifest, original, model = await asyncio.to_thread(asset_store().get, context["scope"], identity)
    return FileResponse(original if variant == "original" else model, media_type=manifest["mime_type"], filename=manifest["filename"], content_disposition_type="inline", headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.delete("/attachments/{identity}")
async def delete_attachment(identity: str, context=Depends(access)):
    async with _attachment_lock:
        store = asset_store()
        await asyncio.to_thread(store.get, context["scope"], identity)
        if await asyncio.to_thread(store.referenced, context["scope"], identity):
            raise HTTPException(status_code=409, detail="此图片已被运行历史引用，请保留历史证据后再处理。")
        await asyncio.to_thread(store.delete, context["scope"], identity)
    return {"deleted": True}


@router.post("/preview")
async def preview_input(payload: dict, context=Depends(access)):
    manager = get_manager()
    if payload.get("run_id"):
        record = await asyncio.to_thread(manager.store.read, context["scope"], "runs", payload["run_id"])
        definition = record["definition"]
    else:
        definition = normalize_definition(payload.get("definition"))
        source = await asyncio.to_thread(manager.store.read, context["scope"], "runs", payload["source_run_id"]) if payload.get("source_run_id") else None
        description = source["description"] if source else payload.get("description", "")
        if not isinstance(description, str) or len(description) > 30000:
            raise WorkflowError("购买需求不能超过30000字符。")
        name = payload.get("reference_name", definition["reference_name"])
        reference = await load_reference(name, context, source)
        attachment_ids = payload.get("attachment_ids")
        if attachment_ids is None and source:
            attachment_ids = [item["id"] for item in source.get("attachments", [])]
        attachments = await resolve_attachments(attachment_ids or [], context)
        from src.prompt_workflow import effective_answers
        record = {"definition": definition, "description": description, "reference_text": reference, "attachments": attachments,
                  "image_hint": payload.get("image_hint", source.get("image_hint", "") if source else ""),
                  "requirement_overrides": None,
                  "inherited_answers": effective_answers(source) if source else [], "answers": [], "clarification_rounds": 0,
                  "node_runs": manager._fresh_node_runs(definition)}
    node = next((item for item in definition["nodes"] if item["id"] == payload.get("node_id") and item["type"] == "agent"), None)
    if not node:
        raise WorkflowError("请选择有效的 Agent 节点。")
    parents = [edge["source"] for edge in definition["edges"] if edge["target"] == node["id"]]
    parts = build_agent_input_parts(node, record, parents, preview=True)
    if not record["description"].strip() and not record.get("attachments"):
        parts["complete"] = False
        parts["missing_description"] = True
    return parts


@router.post("/validate")
async def validate(payload: dict, context=Depends(access)):
    definition = normalize_definition(payload.get("definition", payload))
    problems = graph_problems(definition)
    if payload.get("attachment_ids"):
        vision_nodes = [node for node in definition["nodes"] if node["type"] == "agent" and agent_stage(node) == "vision"]
        from src.prompt_workflow import _vision_precedes_analysis
        if len(vision_nodes) != 1:
            problems.append({"message": "已添加参考图片，请加入一个参考图解析Agent并连接到四个分析阶段之前。", "node_ids": [node["id"] for node in vision_nodes] or ["input"]})
        elif not _vision_precedes_analysis(definition, vision_nodes[0]["id"]):
            problems.append({"message": "参考图解析Agent需要位于四个分析阶段之前。", "node_ids": [vision_nodes[0]["id"]]})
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
    definition_payload = payload.get("definition") or {}
    name = payload.get("reference_name", definition_payload.get("reference_name"))
    reference = await load_reference(name, context)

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
    async with _attachment_lock:
        attachments = await resolve_attachments(payload.get("attachment_ids", []), context)
        return await get_manager().start(context["scope"], payload.get("definition"), payload.get("description", ""), name, reference, runtime_factory, tracker,
                                        attachments=attachments, image_hint=payload.get("image_hint", ""))


@router.post("/runs/{identity}/rerun", status_code=202)
async def rerun_workflow(identity: str, payload: dict, context=Depends(access)):
    from src.workflow_ai import WorkflowAIRuntime
    from src.config import PORTABLE_MODE
    manager = get_manager()
    source = await asyncio.to_thread(manager.store.read, context["scope"], "runs", identity)
    definition = normalize_definition(payload.get("definition", source["definition"]))
    name = payload.get("reference_name", definition.get("reference_name", source.get("reference_name")))
    reference = await load_reference(name, context, source)
    def runtime_factory():
        try:
            return WorkflowAIRuntime(context["owner_id"])
        except Exception as exc:
            logger.error("无法初始化重跑模型配置", extra={"event": "workflow_rerun_ai_init_failed", "error_type": type(exc).__name__})
            raise WorkflowError("来源运行的模型配置不可用，请恢复后重跑。") from exc
    tracker = None
    if PORTABLE_MODE:
        from src.portable.web_runtime import register_portable_background_task
        tracker = register_portable_background_task
    async with _attachment_lock:
        attachment_ids = payload.get("attachment_ids", [item["id"] for item in source.get("attachments", [])])
        attachments = await resolve_attachments(attachment_ids, context)
        return await manager.rerun(context["scope"], identity, {**payload, "definition": definition, "attachments": attachments}, name, reference, runtime_factory, tracker)


@router.get("/runs")
async def runs(context=Depends(access), limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0)):
    records = await asyncio.to_thread(get_manager().store.list, context["scope"], "runs")
    items = [{key: item.get(key) for key in ("id", "status", "created_at", "started_at", "ended_at", "model", "error", "clarification_rounds", "can_apply", "source_run_id")} | {"pending_question_count": len(item.get("pending_questions", [])), "name": item["definition"]["name"], "description": item["description"][:100]} for item in records[offset:offset + limit]]
    return {"items": items, "total": len(records)}


@router.get("/runs/{identity}")
async def run_detail(identity: str, context=Depends(access), after_revision: int = Query(-1, ge=-1)):
    record = await asyncio.to_thread(get_manager().store.read, context["scope"], "runs", identity)
    if record["revision"] == after_revision:
        return {"unchanged": True, "revision": record["revision"]}
    return record


@router.post("/runs/{identity}/answers", status_code=202)
async def answer_run(identity: str, payload: dict, context=Depends(access)):
    from src.workflow_ai import WorkflowAIRuntime
    from src.config import PORTABLE_MODE

    def runtime_factory():
        try:
            return WorkflowAIRuntime(context["owner_id"])
        except Exception as exc:
            logger.error("无法恢复工作流AI配置", extra={"event": "workflow_ai_resume_failed", "error_type": type(exc).__name__})
            raise WorkflowError("当前用户AI配置不可用，请恢复本次运行使用的模型配置后重试。") from exc

    tracker = None
    if PORTABLE_MODE:
        from src.portable.web_runtime import register_portable_background_task
        tracker = register_portable_background_task
    return await get_manager().answer(context["scope"], identity, payload, runtime_factory, tracker)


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
