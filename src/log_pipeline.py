"""单写入线程、受管采集输出及日志文件同步边界。"""

import asyncio
import atexit
import copy
import json
import logging
import os
import queue
import re
import sys
import threading
from concurrent.futures import Future
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from pathlib import Path

from src.log_context import current_context, legacy_level


FRAME_PREFIX = "@GOOFISH_LOG:"
FILE_LOCK = threading.RLock()
FILE_GENERATIONS = {}
FILE_CHANGE_REASONS = {}
PRUNED_FILE_IDS = set()
_listener = None
_queue_handler = None
_monitors = set()
_receivers = {}


def redact(text):
    """异常文本同样可能包含请求 URL；仅保留可诊断的结构。"""
    text = re.sub(r"(?im)(\b(?:authorization|cookie|set-cookie)\b[\"']?\s*[:=]\s*)[^\r\n]+", r"\1[已脱敏]", str(text))
    return re.sub(
        r"(?i)(\b(?:sign|signature|token|access_token|refresh_token|api_key|authorization|cookie|secret|password)\b[\"']?\s*[:=]\s*[\"']?)([^\s&\"'<>;,}]+)",
        r"\1[已脱敏]", str(text),
    )


def managed_collector():
    return os.environ.get("GOOFISH_MANAGED_LOGGING") == "1"


def emergency(message):
    try:
        sys.__stderr__.write(f"日志写入异常：{message}\n")
        sys.__stderr__.flush()
    except (OSError, ValueError, AttributeError):
        pass


class ProducerFilter(logging.Filter):
    def filter(self, record):
        for key, value in current_context().items():
            if not hasattr(record, key):
                setattr(record, key, value)
        if managed_collector() and not getattr(record, "operation_id", None):
            record.operation_id = os.getenv("GOOFISH_LOG_OPERATION_ID", "")
        # HTTPX 会自动输出含签名的完整 URL；得物详情由业务白名单事件替代。
        if record.name.startswith(("httpx", "httpcore")):
            if "mendaoapp.com" in record.getMessage() or getattr(record, "dewu_request", False):
                return False
            if current_context().get("dewu_request"):
                return False
        record.msg = redact(record.getMessage())
        record.args = None
        for key in ("operation_result", "end_reason"):
            if hasattr(record, key):
                setattr(record, key, redact(getattr(record, key)))
        if record.exc_info:
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = redact(record.exc_text)
        return True


class SnapshotQueueHandler(QueueHandler):
    def prepare(self, record):
        snapshot = copy.copy(record)
        snapshot.msg = record.getMessage()
        snapshot.args = None
        if record.exc_info:
            snapshot.exc_text = logging.Formatter().formatException(record.exc_info)
        snapshot.exc_info = None
        return snapshot


class TransportFormatter(logging.Formatter):
    def format(self, record):
        payload = {key: getattr(record, key) for key in (
            "name", "levelno", "created", "task_name", "task_id", "item_id", "stage", "service", "event", "diagnostic", "task_log",
            "operation_id", "processed_count", "recommended_count", "end_reason"
        ) if hasattr(record, key)}
        payload["message"] = record.getMessage()
        payload["error"] = self.formatException(record.exc_info) if record.exc_info else record.exc_text
        return FRAME_PREFIX + json.dumps(payload, ensure_ascii=False)


class FileCommand:
    def __init__(self, action):
        self.action = action
        self.result = Future()


class LogWriter(logging.Handler):
    """所有文件处理器只由监听线程调用，清空也在队列中执行。"""
    def __init__(self, handlers, task_dir, max_bytes, backup_count):
        super().__init__()
        self.handlers = handlers
        self.task_dir = task_dir
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self.task_handlers = {}
        self.pending_queue = None
        self.prune_scheduled = False
        from src.log_archive import LogArchive
        self.archive = LogArchive(Path(task_dir).parent, self._invalidate, PRUNED_FILE_IDS)
        for handler in handlers:
            self.archive.register(handler)
        self.archive.recover(handlers)

    @staticmethod
    def _invalidate(path):
        FILE_GENERATIONS[path] = FILE_GENERATIONS.get(path, 0) + 1
        FILE_CHANGE_REASONS[path] = "auto_pruned"

    def _write(self, handler, record):
        before = None
        if hasattr(handler, "baseFilename"):
            try:
                before = Path(handler.baseFilename).stat()
            except FileNotFoundError:
                pass
            except OSError as exc:
                self.archive.fail(exc)
        try:
            handler.handle(record)
            self.archive.written(handler, record, before)
        except Exception as exc:
            self.archive.fail(exc)
            emergency(type(exc).__name__)

    def _schedule_prune(self):
        if self.pending_queue is not None and self.archive.pending and not self.prune_scheduled:
            self.prune_scheduled = True
            self.pending_queue.put(FileCommand(self._prune_next))

    def _prune_next(self):
        try:
            self.archive.prune_one([*self.handlers, *self.task_handlers.values()])
        finally:
            self.prune_scheduled = False
            self._schedule_prune()

    def handle(self, record):
        with FILE_LOCK:
            if isinstance(record, FileCommand):
                try:
                    record.result.set_result(record.action())
                except Exception as exc:
                    record.result.set_exception(exc)
                return
            control = getattr(record, "log_control", "")
            if control == "begin":
                self.archive.begin(record)
                return
            if control == "finish":
                state = self.archive.finish(record)
                if state is not None:
                    from datetime import datetime
                    start = datetime.fromtimestamp(state["started_at"]).astimezone().isoformat()
                    end = datetime.fromtimestamp(state["ended_at"]).astimezone().isoformat()
                    summary = logging.LogRecord("log.summary", logging.INFO, "", 0,
                                                redact(f"环节摘要：开始={start}，结束={end}，结果={state.get('result') or '未确认完成'}"), (), None)
                    for key in ("task_name", "stage", "owner_id", "item_id"):
                        setattr(summary, key, state.get(key, ""))
                    summary.operation_id = record.operation_id
                    summary.log_summary = True
                    summary.event = "operation_summary"
                    self.handle(summary)
                    for task_id in state.get("task_ids", []):
                        if task_id in self.task_handlers:
                            self._write(self.task_handlers[task_id], summary)
                    if not getattr(summary, "summary_persisted", False):
                        state["unsafe"] = True  # 没有落盘摘要时不能删除过程记录。
                    self.archive.enqueue_finished()
                    self._schedule_prune()
                return
            self.archive.note(record)
            diagnostic = getattr(record, "diagnostic", False) or False
            for handler in self.handlers:
                if getattr(handler, "diagnostic", False) != diagnostic:
                    continue
                if record.levelno >= handler.level:
                    self._write(handler, record)
            if getattr(record, "task_log", False) and not diagnostic:
                task_id = str(getattr(record, "task_id", ""))
                if not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
                    return
                if task_id not in self.task_handlers:
                    from src.log_formatters import JSONLinesFormatter
                    handler = RotatingFileHandler(
                        self.task_dir / f"task_{task_id}.log", maxBytes=self.max_bytes,
                        backupCount=self.backup_count, encoding="utf-8",
                    )
                    handler.setFormatter(JSONLinesFormatter())
                    self.task_handlers[task_id] = handler
                    self.archive.register(handler)
                self._write(self.task_handlers[task_id], record)

    def close(self):
        with FILE_LOCK:
            for handler in [*self.handlers, *self.task_handlers.values()]:
                handler.close()
        super().close()


class SafeListener(QueueListener):
    def handle(self, record):
        try:
            super().handle(record)
        except Exception as exc:
            emergency(type(exc).__name__)


def start_writer(handlers, task_dir, max_bytes, backup_count):
    global _listener, _queue_handler
    writer = LogWriter(handlers, task_dir, max_bytes, backup_count)
    pending = queue.Queue()
    writer.pending_queue = pending
    _queue_handler = SnapshotQueueHandler(pending)
    _queue_handler.addFilter(ProducerFilter())
    _listener = SafeListener(pending, writer)
    _listener.start()
    writer.archive.start(pending)
    return _queue_handler


def writer_command(action):
    listener = _listener
    if listener is None:
        with FILE_LOCK:
            return action()
    command = FileCommand(action)
    listener.queue.put(command)
    return command.result.result()


def flush_logs(wait_for_pruning=False):
    writer_command(lambda: None)  # 文件处理器逐条 flush；此处是队列屏障。
    if wait_for_pruning and _listener is not None:
        _listener.queue.join()


def file_handlers():
    listener = _listener
    if listener is None:
        return []
    return [handler for writer in listener.handlers
            for handler in [*writer.handlers, *writer.task_handlers.values()]]


def clear_log(path):
    path = str(Path(path).resolve())
    def clear():
        with open(path, "w", encoding="utf-8"):
            pass
        FILE_GENERATIONS[path] = FILE_GENERATIONS.get(path, 0) + 1
        FILE_CHANGE_REASONS[path] = "cleared"
        if _listener is not None:
            for writer in _listener.handlers:
                writer.archive.files = {key: meta for key, meta in writer.archive.files.items()
                                        if meta["base"] != str(Path(path).relative_to(writer.archive.root))}
                writer.archive.pending.intersection_update(writer.archive.files)
                writer.archive.hashers.clear()
                writer.archive.checkpoint()
    writer_command(clear)


def shutdown_logging():
    global _listener, _queue_handler
    if _listener is None:
        return
    listener = _listener
    _listener = None
    root = logging.getLogger()
    root.removeHandler(_queue_handler)
    listener.queue.join()  # 包括已排队的按文件清理，不让停止标记截断清理队列。
    listener.stop()
    for handler in listener.handlers:
        handler.close()
    _queue_handler = None


atexit.register(shutdown_logging)


def _receive_line(line, task_name, is_error, operation_id=None):
    logger = logging.getLogger("collector.output")
    if line.startswith(FRAME_PREFIX):
        try:
            payload = json.loads(line[len(FRAME_PREFIX):])
            message = payload["message"]
            if not isinstance(message, str):
                raise ValueError("invalid log message")
            level = payload.get("levelno", logging.INFO)
            if type(level) is not int or level not in (10, 20, 30, 40, 50):
                raise ValueError("invalid log level")
            record = logging.LogRecord("collector.output", level, "", 0, message, (), None)
            if isinstance(payload.get("name"), str):
                record.name = payload["name"]
            for key in ("created", "task_id", "item_id", "stage", "service", "event", "diagnostic", "task_log",
                        "processed_count", "recommended_count", "end_reason"):
                if key in payload:
                    setattr(record, key, payload[key])
            record.task_name = task_name
            record.operation_id = operation_id or ""
            record.exc_text = payload.get("error")
            logger.handle(record)
            return
        except (ValueError, TypeError, KeyError):
            pass
    logger.log(logging.ERROR if is_error else legacy_level(line), line,
               extra={"task_name": task_name, "stage": "采集", "service": "collector", "operation_id": operation_id or ""})


async def receive_output(process, task_name):
    async def read(stream, is_error):
        if stream is None:
            return
        pending = bytearray()
        try:
            while chunk := await stream.read(65536):
                pending.extend(chunk)
                while (end := pending.find(b"\n")) >= 0:
                    raw = pending[:end]
                    del pending[:end + 1]
                    _receive_line(raw.decode("utf-8", errors="replace").rstrip("\r"), task_name, is_error, getattr(process, "_log_operation_id", None))
        except (OSError, RuntimeError) as exc:
            logging.getLogger(__name__).error("读取采集输出失败", extra={"task_name": task_name, "operation_id": getattr(process, "_log_operation_id", "")}, exc_info=exc)
        finally:
            if pending:
                _receive_line(pending.decode("utf-8", errors="replace"), task_name, is_error, getattr(process, "_log_operation_id", None))
    await asyncio.gather(read(process.stdout, False), read(process.stderr, True))


def start_output_receiver(process, task_name):
    task = asyncio.create_task(receive_output(process, task_name))
    _receivers[process] = task
    return task


async def drain_output(process):
    task = _receivers.get(process)
    if task is not None:
        try:
            await asyncio.shield(task)
        finally:
            if task.done():
                _receivers.pop(process, None)


def track_monitor(task):
    _monitors.add(task)
    def finished(completed):
        _monitors.discard(completed)
        if not completed.cancelled():
            error = completed.exception()
            if error:
                logging.getLogger(__name__).error("采集进程结束后的状态清理失败", exc_info=(type(error), error, error.__traceback__))
    task.add_done_callback(finished)


async def drain_monitors():
    if _monitors:
        await asyncio.gather(*tuple(_monitors), return_exceptions=True)
