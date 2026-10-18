"""环节日志生命周期；只发送日志事件，不改变业务执行和重试。"""

import logging
import threading
import uuid

from src.log_context import log_context


_logger = logging.getLogger(__name__)
_jobs = {}
_lock = threading.RLock()


def _job_key(job, stage):
    return (stage, str(job.get("owner_id") or ""), str(job.get("source") or ""),
            str(job.get("item_id") or ""), str(job.get("task_name") or ""))


def begin_operation(task_name, stage, *, owner_id="", item_id="", unsafe=False):
    operation_id = uuid.uuid4().hex
    _logger.info("日志环节开始", extra={
        "log_control": "begin", "operation_id": operation_id, "task_name": task_name,
        "stage": stage, "owner_id": owner_id or "", "item_id": str(item_id or ""), "operation_unsafe": unsafe,
    })
    return operation_id


def finish_operation(operation_id, *, success=False, result="", pending=False):
    if operation_id:
        _logger.info("日志环节结束", extra={
            "log_control": "finish", "operation_id": operation_id, "operation_success": bool(success),
            "operation_result": str(result), "operation_pending": bool(pending),
        })


def collector_succeeded(reason):
    # 保守白名单：退出码 0、日志中的“正常结束”都不能代替业务成功。
    return reason == "完成了全部设置商品分析"


def job_operation(job, stage):
    key = _job_key(job, stage)
    with _lock:
        if job.get("_log_operations", {}).get(stage):
            return job["_log_operations"][stage]
        if int(job.get("attempts") or 1) <= 1 and key in _jobs:
            finish_operation(_jobs.pop(key), result="旧环节被新的处理替代")
        if key not in _jobs:
            _jobs[key] = begin_operation(job.get("task_name") or "未知任务", stage,
                                        owner_id=job.get("owner_id"), item_id=job.get("item_id"),
                                        unsafe=int(job.get("attempts") or 1) > 1)
        job.setdefault("_log_operations", {})[stage] = _jobs[key]
        return _jobs[key]


def finish_job_operation(job, stage, *, success=False, result="", pending=False):
    key = _job_key(job, stage)
    with _lock:
        operation_id = job.get("_log_operations", {}).get(stage) or _jobs.get(key)
        finish_operation(operation_id, success=success, result=result, pending=pending)
        if not pending and _jobs.get(key) == operation_id:
            _jobs.pop(key, None)


def job_log_context(job, stage):
    return log_context(operation_id=job_operation(job, stage), owner_id=job.get("owner_id") or "",
                       task_name=job.get("task_name") or "未知任务", item_id=job.get("item_id") or "", stage=stage)
