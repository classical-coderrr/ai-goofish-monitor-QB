"""唯一写入线程使用的日志范围索引与安全压缩；不按文本猜测记录归属。"""

import hashlib
import json
import logging
import os
import re
import shutil
from pathlib import Path
import uuid

from src.log_retention import has_reparse_ancestor


def identity(stat):
    return f"{stat.st_dev}:{stat.st_ino}"


def safe_path(path):
    path = Path(path)
    while not path.exists() and not path.is_symlink():
        if path == path.parent:
            return False
        path = path.parent
    return not has_reparse_ancestor(path)


class LogArchive:
    def __init__(self, root, invalidate, pruned_ids):
        self.root = Path(root).absolute()
        self.index = self.root / ".log_index.json"
        self.scratch = self.root.parent / ".tmp" / "log-pruning" / "runtime"
        self.invalidate = invalidate
        self.pruned_ids = pruned_ids
        self.bases = set()
        self.operations = {}
        self.files = {}
        self.hashers = {}
        self.pending = set()
        self.disabled = False
        self.index_hash = None
        self.transaction = None
        self.ready = False
        self.notices = []
        try:
            if has_reparse_ancestor(self.root) or self.index.is_symlink():
                raise ValueError("日志索引路径不安全")
            if self.index.exists():
                raw = self.index.read_bytes()
                data = json.loads(raw)
                if data.get("version") != 1 or not isinstance(data.get("files"), dict) or not isinstance(data.get("operations"), dict):
                    raise ValueError("日志索引格式不匹配")
                for state in data["operations"].values():
                    if not isinstance(state, dict) or not isinstance(state.get("started_at"), (int, float)):
                        raise ValueError("日志环节索引无效")
                for meta in data["files"].values():
                    if (not isinstance(meta, dict) or not isinstance(meta.get("base"), str)
                            or not isinstance(meta.get("size"), int) or not isinstance(meta.get("mtime"), int)
                            or not isinstance(meta.get("ranges"), list)):
                        raise ValueError("日志文件索引无效")
                    position = 0
                    for entry in meta["ranges"]:
                        if (not isinstance(entry, list) or len(entry) != 4
                                or type(entry[0]) is not int or type(entry[1]) is not int
                                or not position <= entry[0] < entry[1] <= meta["size"]
                                or entry[2] not in data["operations"] or not isinstance(entry[3], str)
                                or len(entry[3]) != 64):
                            raise ValueError("日志范围索引无效")
                        position = entry[1]
                if not isinstance(data.get("pruned_ids", []), list):
                    raise ValueError("日志代次索引无效")
                # 重启后不继续清理旧环节；保留其索引仅为后续压缩时调整范围。
                self.files = data["files"]
                self.operations = data["operations"]
                for state in self.operations.values():
                    state.update(status="interrupted", unsafe=True)
                self.pruned_ids.update(data.get("pruned_ids", [])[-256:])
                self.index_hash = hashlib.sha256(raw).hexdigest()
                self.transaction = data.get("pending_prune")
        except Exception as exc:
            self.fail(exc)

    def fail(self, exc):
        first = not self.disabled
        self.disabled = True
        for state in self.operations.values():
            if isinstance(state, dict):
                state["unsafe"] = True
        self.pending.clear()
        if first:
            filename = Path(getattr(exc, "filename", "") or "未知文件").name
            self._warning("正常日志自动清理已停止，原始记录保留（%s，errno=%s，文件=%s）",
                          type(exc).__name__, getattr(exc, "errno", None), filename)

    def _warning(self, message, *args):
        if not self.ready:
            self.notices.append((message, args))
        else:
            logging.getLogger(__name__).warning(message, *args, extra={"event": "log_pruning_notice"})

    def start(self, pending):
        self.ready = True
        for message, args in self.notices:
            record = logging.LogRecord(__name__, logging.WARNING, "", 0, message, args, None)
            record.event = "log_pruning_notice"
            pending.put(record)
        self.notices.clear()

    def register(self, handler):
        if hasattr(handler, "baseFilename"):
            base = Path(handler.baseFilename).absolute()
            if base.parent not in {self.root, self.root / "tasks"}:
                self.fail(ValueError("日志文件不在允许目录"))
                return
            self.bases.add(base)

    def _temporary(self):
        if not safe_path(self.scratch):
            raise ValueError("日志暂存路径不安全")
        self.scratch.mkdir(parents=True, exist_ok=True)
        # Docker 日志目录可能是独立挂载；原子替换要求暂存文件与日志在同一文件系统。
        if self.scratch.stat().st_dev != self.root.stat().st_dev:
            self.scratch = self.root / ".tmp" / "log-pruning" / "runtime"
            if not safe_path(self.scratch):
                raise ValueError("日志暂存路径不安全")
            self.scratch.mkdir(parents=True, exist_ok=True)
        path = self.scratch / (uuid.uuid4().hex + ".tmp")
        return path

    def _backup_path(self):
        folder = self.root / ".tmp" / "log-pruning" / "runtime"
        if not safe_path(folder):
            raise ValueError("日志回退暂存路径不安全")
        folder.mkdir(parents=True, exist_ok=True)
        return folder / (uuid.uuid4().hex + ".tmp")

    @staticmethod
    def _digest(path):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(65536):
                digest.update(chunk)
        return digest.hexdigest()

    def recover(self, handlers):
        """提交索引前被中断的替换，必须先恢复原文再接受新日志。"""
        transaction = self.transaction
        if transaction is None or self.disabled:
            return
        matching = []
        try:
            if (not isinstance(transaction, dict)
                    or not re.fullmatch(r"[0-9a-f]{32}\.tmp", transaction.get("backup", ""))
                    or not re.fullmatch(r"(?:[A-Za-z_]+\.log|tasks[/\\]task_[A-Za-z0-9_-]+\.log)(?:\.\d+)?", transaction.get("path", ""))):
                raise ValueError("日志清理事务索引无效")
            path = self.root / transaction["path"]
            backup = self.root / ".tmp" / "log-pruning" / "runtime" / transaction["backup"]
            if not safe_path(path) or not safe_path(backup):
                raise ValueError("日志恢复路径不安全")
            old_id = transaction["identity"]
            if backup.exists():
                if backup.stat().st_size != transaction["size"] or self._digest(backup) != transaction["digest"]:
                    raise ValueError("日志原文备份校验失败")
                matching = [handler for handler in handlers if getattr(handler, "baseFilename", None) == str(path)]
                for handler in matching:
                    if handler.stream:
                        handler.stream.close()
                        handler.stream = None
                os.replace(backup, path)
            elif not path.exists() or identity(path.stat()) != old_id or self._digest(path) != transaction["digest"]:
                raise ValueError("未完成清理的原文备份缺失")
            restored = path.stat()
            meta = self.files.pop(old_id, None)
            if meta:
                self.files[identity(restored)] = {**meta, "size": restored.st_size, "mtime": restored.st_mtime_ns}
            self.transaction = None
            if self.checkpoint():
                backup.unlink(missing_ok=True)
            self._warning("已恢复中断清理的原始日志：%s", path.name)
        except Exception as exc:
            self.fail(exc)
        finally:
            for handler in matching:
                if handler.stream is None:
                    try:
                        handler.stream = handler._open()
                    except Exception as exc:
                        self.fail(exc)

    def checkpoint(self):
        if self.disabled:
            return False
        temporary = None
        try:
            if not safe_path(self.index):
                raise ValueError("日志索引路径不安全")
            if self.index_hash is not None:
                if hashlib.sha256(self.index.read_bytes()).hexdigest() != self.index_hash:
                    raise ValueError("日志索引被修改")
            elif self.index.exists():
                raise ValueError("日志索引意外出现")
            data = {"version": 1, "operations": self.operations, "files": self.files,
                    "pruned_ids": sorted(self.pruned_ids)[-256:], "pending_prune": self.transaction}
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            temporary = self._temporary()
            with temporary.open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.index)
            self.index_hash = hashlib.sha256(raw).hexdigest()
            return True
        except Exception as exc:
            self.fail(exc)
            return False
        finally:
            if temporary and temporary.exists():
                try:
                    temporary.unlink()
                except OSError as exc:
                    self.fail(exc)

    def begin(self, record):
        operation = record.operation_id
        if operation in self.operations:
            self.operations[operation]["unsafe"] = True
            return
        self.operations[operation] = {
            "task_name": getattr(record, "task_name", "未知任务"), "stage": getattr(record, "stage", ""),
            "owner_id": getattr(record, "owner_id", ""), "item_id": getattr(record, "item_id", ""),
            "started_at": record.created, "status": "running", "unsafe": bool(getattr(record, "operation_unsafe", False)),
        }
        self.checkpoint()

    def note(self, record):
        state = self.operations.get(getattr(record, "operation_id", ""))
        if state is None or getattr(record, "log_summary", False):
            return
        if getattr(record, "task_log", False):
            task_id = str(getattr(record, "task_id", ""))
            if task_id not in state.setdefault("task_ids", []):
                state["task_ids"].append(task_id)
        if (record.levelno >= logging.WARNING or record.exc_info or record.exc_text
                or "Traceback (most recent call last)" in record.getMessage() or "Exception Group Traceback" in record.getMessage()
                or state["status"] not in {"running", "pending"}):
            state["unsafe"] = True
        if getattr(record, "event", "") == "task_complete":
            from src.log_operations import collector_succeeded
            state["collector_complete"] = collector_succeeded(getattr(record, "end_reason", None))
            state["result"] = record.getMessage()
            if not state["collector_complete"]:
                state["unsafe"] = True

    def finish(self, record):
        state = self.operations.get(record.operation_id)
        if not state:
            return None
        pending = bool(getattr(record, "operation_pending", False))
        success = bool(getattr(record, "operation_success", False))
        if state["stage"] == "采集":
            success = success and state.get("collector_complete", False)
        state["ended_at"] = record.created
        state["status"] = "pending" if pending else "complete"
        if not success:
            state["unsafe"] = True
        state["result"] = getattr(record, "operation_result", "") or state.get("result", "")
        if pending:
            self.checkpoint()
            return None
        return state

    def catalogue(self):
        paths = {}
        for base in self.bases:
            for path in [base, *base.parent.glob(base.name + ".*")]:
                suffix = path.name[len(base.name) + 1:]
                if path != base and not suffix.isdecimal():
                    continue
                if not path.exists():
                    continue
                if has_reparse_ancestor(path):
                    raise ValueError("日志文件路径不安全")
                paths[identity(path.stat())] = (path, base)
        return paths

    def written(self, handler, record, before):
        if self.disabled or not hasattr(handler, "baseFilename"):
            return
        path = Path(handler.baseFilename)
        try:
            after = path.stat()
            file_id = identity(after)
            start = before.st_size if before and identity(before) == file_id else 0
            meta = self.files.get(file_id)
            if meta and meta["size"] != start:
                raise ValueError("日志在写入线程之外被改写")
            if meta:
                meta.update(size=after.st_size, mtime=after.st_mtime_ns)
            operation = getattr(record, "operation_id", "")
            if operation not in self.operations or path.name == "error.log":
                return
            if after.st_size <= start:
                raise OSError("日志写入没有完整落盘")
            with path.open("rb") as stream:
                stream.seek(start)
                raw = stream.read(after.st_size - start)
            expected = (handler.format(record) + handler.terminator).replace("\n", os.linesep).encode("utf-8")
            if raw != expected:
                raise ValueError("日志记录字节范围不完整")
            if getattr(record, "log_summary", False):
                record.summary_persisted = True
                return
            meta = self.files.setdefault(file_id, {"base": str(path.relative_to(self.root)), "size": after.st_size,
                                                  "mtime": after.st_mtime_ns, "ranges": []})
            ranges = meta["ranges"]
            if ranges and ranges[-1][1] == start and ranges[-1][2] == operation:
                entry = ranges[-1]
                last = self.hashers.get(file_id)
                hasher = last[1] if last and last[0] == start else None
                if hasher is None:
                    # 仅本进程新建的范围才合并；重启后的旧范围不参与新记录归属。
                    hasher = hashlib.sha256()
                    with path.open("rb") as stream:
                        stream.seek(entry[0])
                        hasher.update(stream.read(start - entry[0]))
                hasher.update(raw)
                entry[1], entry[3] = after.st_size, hasher.hexdigest()
            else:
                hasher = hashlib.sha256(raw)
                ranges.append([start, after.st_size, operation, hasher.hexdigest()])
            self.hashers[file_id] = (after.st_size, hasher)
        except Exception as exc:
            self.fail(exc)

    def enqueue_finished(self):
        if self.disabled:
            return
        try:
            paths = self.catalogue()
            self.files = {key: value for key, value in self.files.items() if key in paths}
            self.hashers = {key: value for key, value in self.hashers.items() if key in paths}
            referenced = {entry[2] for meta in self.files.values() for entry in meta["ranges"]}
            self.operations = {key: state for key, state in self.operations.items()
                               if key in referenced or state["status"] in {"running", "pending"}}
            for file_id, meta in self.files.items():
                if any(self._eligible(entry[2]) for entry in meta["ranges"]):
                    self.pending.add(file_id)
            self.checkpoint()
        except Exception as exc:
            self.fail(exc)

    def _eligible(self, operation):
        state = self.operations.get(operation, {})
        return state.get("status") == "complete" and state.get("unsafe") is False

    @staticmethod
    def _copy(stream, target, length, digest=None):
        while length:
            chunk = stream.read(min(length, 65536))
            if not chunk:
                raise OSError("日志在压缩期间被截断")
            if target:
                target.write(chunk)
            if digest:
                digest.update(chunk)
            length -= len(chunk)

    def prune_one(self, handlers):
        if self.disabled or not self.pending:
            return
        file_id = self.pending.pop()
        temporary = None
        backup = None
        replaced = False
        matching = []
        old_pruned = set(self.pruned_ids)
        old_meta = None
        new_file_id = None
        try:
            # 清理之前再次验证磁盘索引；失配不能用内存索引覆盖后继续删除。
            if self.index_hash is None or hashlib.sha256(self.index.read_bytes()).hexdigest() != self.index_hash:
                raise ValueError("日志索引缺失或失配")
            located = self.catalogue().get(file_id)
            if located is None:
                self.files.pop(file_id, None)
                return  # 既有轮转已淘汰，不扩大保留策略。
            path, base = located
            meta = self.files[file_id]
            old_meta = meta
            stat = path.stat()
            if (stat.st_size, stat.st_mtime_ns) != (meta["size"], meta["mtime"]):
                raise ValueError("日志文件已被外部修改")
            if not any(self._eligible(entry[2]) for entry in meta["ranges"]):
                return
            temporary = self._temporary()
            retained, position, removed = [], 0, 0
            with path.open("rb") as source, temporary.open("xb") as target:
                for start, end, operation, expected in meta["ranges"]:
                    if not (position <= start < end <= stat.st_size):
                        raise ValueError("日志范围索引无效")
                    self._copy(source, target, start - position)
                    if self._eligible(operation):
                        digest = hashlib.sha256()
                        self._copy(source, None, end - start, digest)
                        if digest.hexdigest() != expected:
                            raise ValueError("日志范围内容与索引不符")
                        removed += end - start
                    else:
                        digest = hashlib.sha256()
                        self._copy(source, target, end - start, digest)
                        if digest.hexdigest() != expected:
                            raise ValueError("日志保留范围内容与索引不符")
                        retained.append([start - removed, end - removed, operation, expected])
                    position = end
                self._copy(source, target, stat.st_size - position)
                target.flush()
                os.fsync(target.fileno())
            if identity(path.stat()) != file_id or path.stat().st_mtime_ns != stat.st_mtime_ns:
                raise ValueError("日志在压缩期间发生变化")
            matching = [handler for handler in handlers if getattr(handler, "baseFilename", None) == str(path)]
            backup = self._backup_path()
            try:
                os.link(path, backup)
            except OSError:
                shutil.copy2(path, backup)
            self.transaction = {"path": str(path.relative_to(self.root)), "backup": backup.name,
                                "identity": file_id, "size": stat.st_size, "digest": self._digest(backup)}
            if not self.checkpoint():
                raise OSError("清理事务未确认保存")
            for handler in matching:
                if handler.stream:
                    handler.stream.close()
                    handler.stream = None
            os.replace(temporary, path)
            replaced = True
            for handler in matching:
                handler.stream = handler._open()
            new_stat = path.stat()
            new_file_id = identity(new_stat)
            self.files.pop(file_id)
            self.files[new_file_id] = {**meta, "size": new_stat.st_size, "mtime": new_stat.st_mtime_ns, "ranges": retained}
            self.hashers.pop(file_id, None)
            self.pruned_ids.add(file_id)
            while len(self.pruned_ids) > 512:
                self.pruned_ids.remove(next(value for value in self.pruned_ids if value != file_id))
            self.transaction = None
            if not self.checkpoint() or self.disabled:
                raise OSError("清理索引未确认保存")
            self.invalidate(str(base))
        except Exception as exc:
            if replaced:
                try:
                    for handler in matching:
                        if handler.stream:
                            handler.stream.close()
                            handler.stream = None
                    os.replace(backup, path)
                    restored = path.stat()
                    if new_file_id is not None:
                        self.files.pop(new_file_id, None)
                    self.files.pop(file_id, None)
                    self.files[identity(restored)] = {**old_meta, "size": restored.st_size, "mtime": restored.st_mtime_ns}
                    self.pruned_ids.clear()
                    self.pruned_ids.update(old_pruned)
                except Exception as rollback_error:
                    # 恢复失败时保留原文备份，不能把最后一份原始记录作为临时文件删除。
                    logging.getLogger(__name__).warning("日志清理回退失败，原文备份保留于 %s：%s", backup, type(rollback_error).__name__)
                    backup = None
            for handler in matching:
                if handler.stream is None:
                    try:
                        handler.stream = handler._open()
                    except Exception as reopen_error:
                        self.fail(reopen_error)
            self.fail(exc)
        finally:
            for candidate in (temporary, backup):
                if not candidate:
                    continue
                try:
                    candidate.unlink(missing_ok=True)
                except OSError as exc:
                    self.fail(exc)
