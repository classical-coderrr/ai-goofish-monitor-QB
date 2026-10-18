"""按异步任务隔离商品日志上下文，不改变业务执行顺序。"""

import builtins
import contextvars
import functools
import inspect
import logging
import re
import os
from contextlib import contextmanager


_context = contextvars.ContextVar("product_log_context", default={})


def current_context():
    return dict(_context.get())


def set_item_context(item_id):
    _context.set({**_context.get(), "item_id": str(item_id or "")})


@contextmanager
def log_context(**values):
    token = _context.set({**_context.get(), **values})
    try:
        yield
    finally:
        _context.reset(token)


def product_scope(stage):
    """覆盖整个协程，确保提前返回、异常和取消后也能恢复上下文。"""
    def decorate(function):
        signature = inspect.signature(function)

        @functools.wraps(function)
        async def wrapped(*args, **kwargs):
            arguments = signature.bind(*args, **kwargs).arguments
            job = arguments.get("job") or {}
            task = arguments.get("task_config") or {}
            task_name = job.get("task_name") or task.get("task_name") or task.get("keyword") or arguments.get("task_name") or "未知任务"
            own_operation = stage == "采集" and os.getenv("GOOFISH_MANAGED_LOGGING") != "1" and not _context.get().get("operation_id")
            values = {}
            if own_operation:
                from src.log_operations import begin_operation, finish_operation, collector_succeeded
                values["operation_id"] = begin_operation(task_name, stage, owner_id=os.getenv("GOOFISH_OWNER_ID", ""))
            with log_context(
                **values,
                stage=stage,
                task_name=task_name,
                item_id=str(job.get("item_id") or ""),
            ):
                try:
                    result = await function(*args, **kwargs)
                    if own_operation:
                        processed, recommended, reason = result
                        logging.getLogger("collector.output").info(
                            "采集完成：处理=%s，推荐=%s，结束原因=%s", processed, recommended, reason,
                            extra={"event": "task_complete", "end_reason": reason},
                        )
                        finish_operation(values["operation_id"], success=collector_succeeded(reason))
                    return result
                except BaseException:
                    if own_operation:
                        finish_operation(values["operation_id"], result="独立采集中断")
                    raise
        return wrapped
    return decorate


def contextual_print(*values, sep=" ", end="\n", file=None, flush=False):
    """商品处理中的旧 print 进入统一日志；显式文件输出仍遵循 print 语义。"""
    if file is not None:
        return builtins.print(*values, sep=sep, end=end, file=file, flush=flush)
    message = sep.join(str(value) for value in values)
    logging.getLogger("collector.output").log(legacy_level(message), message)


def legacy_level(message):
    """兼容旧的明确失败提示；不把“未找到货号”等正常业务结果当成异常。"""
    if "Traceback (most recent call last)" in message or "Exception Group Traceback" in message:
        return logging.ERROR
    if re.search(r"^\s*(?:LOG:\s*)?(?:\[(?:错误|API错误)\]|错误[:：]|(?:->\s*)?AI分析过程中发生严重错误)", message):
        return logging.ERROR
    if re.search(r"^\s*(?:LOG:\s*)?(?:\[(?:警告|商品列表未确认完整|评价列表未确认完整)\]|警告[:：])", message):
        return logging.WARNING
    if re.search(r"^\s*(?:LOG:\s*)?[^:\n：]{0,100}(?:失败|发生(?:未知|严重)?错误|数据处理异常|响应解析失败)[:：（，]", message):
        return logging.WARNING
    return logging.INFO
