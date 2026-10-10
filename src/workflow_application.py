"""将已检查的工作流结果应用到一个任务，不再次调用AI。"""

import hashlib
import json
import logging
import os
import uuid
from pathlib import Path

from filelock import FileLock

from src.file_safety import check_scoped_path
from src.prompt_workflow import WorkflowError, validate_final_prompt, effective_answers

logger = logging.getLogger(__name__)


class WorkflowApplyConflict(WorkflowError):
    pass


def task_fingerprint(task):
    identity = task.get("stable_task_id") or (task.get("id") if isinstance(task.get("id"), str) else None)
    selected = {key: task.get(key) for key in ("task_name", "description", "ai_prompt_base_file", "ai_prompt_criteria_file")}
    selected["identity"] = identity
    return hashlib.sha256(json.dumps(selected, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def task_target(task):
    return {"task_name": task["task_name"], "stable_task_id": task.get("stable_task_id") or (task.get("id") if isinstance(task.get("id"), str) else None), "fingerprint": task_fingerprint(task), "is_running": bool(task.get("is_running")), "generating_ai_criteria": bool(task.get("generating_ai_criteria"))}


def select_task(tasks, target):
    identity = target.get("stable_task_id")
    matches = [task for task in tasks if (str(task.get("stable_task_id") or task.get("id")) == identity if identity else task.get("task_name") == target.get("task_name"))]
    if len(matches) != 1:
        raise WorkflowApplyConflict("目标任务已删除、更名或无法唯一定位，请刷新任务列表。")
    task = matches[0]
    if task.get("is_running") or task.get("generating_ai_criteria"):
        raise WorkflowApplyConflict("任务正在运行或生成标准，请结束后再应用。")
    if target.get("fingerprint") != task_fingerprint(task):
        raise WorkflowApplyConflict("目标任务已被修改，请刷新任务列表后重新选择。")
    return task


def _write_criteria(path, text):
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".pending")
    try:
        check_scoped_path(path, path.parent)
        lock = check_scoped_path(path.with_suffix(".lock"), path.parent)
        with FileLock(str(lock), timeout=10):
            check_scoped_path(temporary, path.parent)
            with temporary.open("x", encoding="utf-8", newline="\n") as writer:
                writer.write(text)
                writer.flush()
                os.fsync(writer.fileno())
            check_scoped_path(path, path.parent)
            os.replace(temporary, path)
    except Exception:
        logger.error("写入工作流任务标准失败", extra={"event": "workflow_criteria_write_failed"})
        raise
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            logger.warning("工作流标准临时文件清理失败", extra={"event": "workflow_criteria_cleanup_failed"})


def apply_to_task(record, target, *, owner_id, storage, backend, config_path=None, path_resolver=None):
    if record.get("status") != "completed":
        raise WorkflowApplyConflict("本次运行尚未完成，暂时不能应用。")
    if record.get("can_apply", True) is False:
        raise WorkflowApplyConflict("存在未解决冲突，不能将该草稿应用到任务。")
    if validate_final_prompt(record.get("result", "")):
        raise WorkflowError("最终提示词未通过程序检查，不能应用到任务。")
    if path_resolver is None:
        from src.user_file_store import resolve_virtual_task_file
        path_resolver = resolve_virtual_task_file
    reference_name = record.get("reference_name")
    latest_answers = {}
    for answer in effective_answers(record):
        if isinstance(answer, dict) and answer.get("field_key"):
            latest_answers[answer["field_key"]] = answer
    resolved_description = str(record.get("description") or "")
    if latest_answers:
        additions = ["", "【用户补充确认】"]
        for answer in latest_answers.values():
            disposition = "（不作为筛选限制）" if answer.get("answer_type") == "unknown" else ""
            additions.append(f"- {answer.get('question') or answer.get('field_key')}：{answer.get('answer', '')}{disposition}")
        resolved_description += "\n" + "\n".join(additions)
    confirmed_requirements = [item for item in record.get("requirements", [])
                              if item.get("confirmation") == "confirmed" and item.get("source") in {"user_text", "clarification", "manual"}]
    confirmed_requirements = [item for item in confirmed_requirements
                              if not (item.get("source") == "user_text" and item.get("value") == str(record.get("description") or "").strip())]
    if confirmed_requirements:
        additions = ["", "【工作流整理后的已确认需求】"]
        for item in confirmed_requirements:
            if item.get("importance") in {"unlimited", "unknown"}:
                disposition = "（不作为筛选限制）"
            elif item.get("importance") == "preference":
                disposition = "（偏好）"
            else:
                disposition = "（硬要求）"
            additions.append(f"- {item.get('name', '需求')}：{item.get('value', '')}{disposition}")
        resolved_description += "\n" + "\n".join(additions)

    def prepare(task):
        task_identity = str(task.get("stable_task_id") or task.get("id") or task["task_name"])
        suffix = hashlib.sha256(task_identity.encode("utf-8")).hexdigest()[:16]
        filename = f"criteria/workflow_{uuid.UUID(record['id']).hex}_{suffix}.txt"
        path = path_resolver(filename, owner_id=owner_id, for_write=True)
        _write_criteria(Path(path), record["result"])
        updates = {"description": resolved_description, "ai_prompt_criteria_file": filename}
        if reference_name:
            updates["ai_prompt_base_file"] = "prompts/" + reference_name
        return updates

    if backend == "postgres":
        from src.storage.models import Task
        with storage.get_session() as session:
            query = session.query(Task).filter(Task.owner_id == owner_id)
            if target.get("stable_task_id"):
                try:
                    query = query.filter(Task.id == uuid.UUID(target["stable_task_id"]))
                except ValueError as exc:
                    raise WorkflowApplyConflict("目标任务标识无效。") from exc
            else:
                query = query.filter(Task.task_name == target.get("task_name"))
            rows = query.with_for_update().all()
            values = [storage._to_dict(row) for row in rows]
            selected = select_task(values, target)
            updates = prepare(selected)
            for key, value in updates.items():
                setattr(rows[0], key, value)
            session.flush()
            return {"task_name": selected["task_name"], **updates}

    from src.storage.upstream_local import mutate_local_task_config
    if config_path is None:
        from src.config import CONFIG_FILE
        config_path = CONFIG_FILE

    def transform(tasks):
        # 本地配置写入器会包装回调异常；将业务冲突带出锁后再报告409。
        try:
            selected = select_task(tasks, target)
        except WorkflowApplyConflict as exc:
            return exc, False
        updates = prepare(selected)
        selected.update(updates)
        return {"task_name": selected["task_name"], **updates}, True

    result = mutate_local_task_config(Path(config_path), transform)
    if isinstance(result, WorkflowApplyConflict):
        raise result
    return result
