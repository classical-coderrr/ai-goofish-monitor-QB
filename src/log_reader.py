"""日志字节游标：完整行分页，并在保留的轮转文件间连续读取。"""

import base64
import hashlib
import json
import re
from pathlib import Path

from src.log_pipeline import FILE_LOCK, FILE_GENERATIONS, FILE_CHANGE_REASONS, PRUNED_FILE_IDS


_ANSI = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")


def _identity(stat):
    return f"{stat.st_dev}:{stat.st_ino}"


def _anchor(stream, position):
    stream.seek(max(0, position - 64))
    return hashlib.sha256(stream.read(min(position, 64))).hexdigest()


def _encode(kind, identity, position, generation, stream):
    payload = [1, kind, identity, position, generation, _anchor(stream, position)]
    return base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")


def _decode(cursor, kind):
    try:
        if len(cursor) > 2048:
            raise ValueError()
        data = json.loads(base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True))
        if (not isinstance(data, list) or len(data) != 6 or data[0] != 1 or data[1] != kind
                or not isinstance(data[2], str) or type(data[3]) is not int or data[3] < 0
                or type(data[4]) is not int or not isinstance(data[5], str)):
            raise ValueError()
        return data
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ValueError("日志游标无效，请刷新后重试。") from exc


def _matches(line, task, level):
    if not line.strip():
        return False
    if task:
        if task == "系统":
            if not any(part in line for part in ('[系统]', '"service": "system"', '"service": "web"')):
                return False
        elif task.casefold() not in line.casefold():
            return False
    if level:
        return f"[{level.upper()}]" in line or bool(re.search(r'"level"\s*:\s*"' + re.escape(level.upper()) + '"', line))
    return True


def _recent_lines(stream, limit, task, level, active=True):
    """从末尾按块找最近的匹配行，不在持锁期间扫描整个普通日志文件。"""
    stream.seek(0, 2)
    end = stream.tell()
    # 活跃文件末尾的半行不展示，且游标只推进到最后一个完整行之后。
    position = end if not active else 0
    while active and end:
        start = max(0, end - 65536)
        stream.seek(start)
        chunk = stream.read(end - start)
        newline = chunk.rfind(b"\n")
        if newline >= 0:
            position = start + newline + 1
            break
        end = start
    if not position:
        return [], 0
    stream.seek(position - 1)
    end = position - 1 if stream.read(1) == b"\n" else position
    pending, recent = b"", []
    while end or pending:
        if end:
            start = max(0, end - 65536)
            stream.seek(start)
            pending = stream.read(end - start) + pending
            end = start
        while True:
            newline = pending.rfind(b"\n")
            if newline < 0 and end:
                break
            raw = pending[newline + 1:] if newline >= 0 else pending
            pending = pending[:newline] if newline >= 0 else b""
            line = _ANSI.sub("", raw.decode("utf-8", errors="replace").rstrip("\r"))
            if _matches(line, task, level):
                recent.append(line)
                if len(recent) >= limit:
                    return list(reversed(recent)), position
            if newline < 0:
                break
    return list(reversed(recent)), position


def read_logs(path, kind, *, from_pos=0, limit=100, cursor=None, tail=False, task_name=None, level=None):
    path = Path(path).resolve()
    limit = limit if limit > 0 else 1000
    # 保留既有 UI 上限，避免单请求无界占用；后续页继续取。
    limit = min(limit, 1000)
    with FILE_LOCK:
        generation = FILE_GENERATIONS.get(str(path), 0)
        rotated = []
        for candidate in path.parent.glob(path.name + ".*"):
            suffix = candidate.name[len(path.name) + 1:]
            if suffix.isdecimal():
                rotated.append((int(suffix), candidate))
        paths = [candidate for _, candidate in sorted(rotated, reverse=True)]
        if path.exists():
            paths.append(path)
        if not paths:
            return {"new_content": "", "new_pos": 0, "next_cursor": None, "has_more": False, "reset_reason": None}

        # 写入与轮转均持同一锁；不长期持有 Windows 文件句柄阻挡重命名。
        identities = [_identity(candidate.stat()) for candidate in paths]
        index = len(paths) - 1
        position = max(0, from_pos)
        reason = None
        decoded = _decode(cursor, kind) if cursor else None
        if decoded:
            _, _, identity, position, old_generation, anchor = decoded
            # 服务重启后内存代次归零，仍可凭文件身份和内容锚点续读。
            if identity in PRUNED_FILE_IDS or (old_generation < generation and FILE_CHANGE_REASONS.get(str(path)) == "auto_pruned"):
                reason, index, position = "auto_pruned", len(paths) - 1, 0
            elif old_generation < generation:
                reason, position = "cleared", 0
            elif identity not in identities:
                reason, index, position = "history_unavailable", 0, 0
            else:
                index = identities.index(identity)
                with paths[index].open("rb") as stream:
                    if position > paths[index].stat().st_size or _anchor(stream, position) != anchor:
                        reason, position = "truncated", 0

        lines = []
        if tail and not cursor:
            with paths[index].open("rb") as stream:
                lines, position = _recent_lines(stream, limit, task_name, level, active=paths[index] == path)
        else:
            scanned = 0
            while index < len(paths):
                candidate = paths[index]
                with candidate.open("rb") as stream:
                    if position > candidate.stat().st_size:
                        reason, position = "truncated", 0
                    stream.seek(position)
                    while raw := stream.readline():
                        if not raw.endswith(b"\n") and candidate == path:
                            break
                        position = stream.tell()
                        scanned += 1
                        line = _ANSI.sub("", raw.decode("utf-8", errors="replace").rstrip("\r\n"))
                        if _matches(line, task_name, level):
                            lines.append(line)
                        if len(lines) >= limit or scanned >= 2000:
                            break
                if len(lines) >= limit or scanned >= 2000 or index == len(paths) - 1:
                    break
                index += 1
                position = 0

        has_more = False
        for remaining in range(index, len(paths)):
            with paths[remaining].open("rb") as stream:
                stream.seek(position if remaining == index else 0)
                raw = stream.readline()
                if raw and (raw.endswith(b"\n") or paths[remaining] != path):
                    has_more = True
                    break
        with paths[index].open("rb") as stream:
            next_cursor = _encode(kind, identities[index], position, generation, stream)
        return {"new_content": "\n".join(lines), "new_pos": position,
                "next_cursor": next_cursor, "has_more": has_more, "reset_reason": reason}
