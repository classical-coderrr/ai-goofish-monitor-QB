"""持久状态、作用域及连接配置；不初始化监控项目数据库。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import stat
import uuid
from datetime import datetime, timezone
from pathlib import Path

from filelock import FileLock

from src.file_safety import check_scoped_path

logger = logging.getLogger(__name__)
TASK_ID = "e2dd6cea-8411-44b5-aa17-60642d931e8d"
PROJECT = Path(__file__).resolve().parents[2]
TEMP_ROOT = PROJECT / ".tmp" / "dify-mardi" / "20261104" / "calls"


def credentials_path(environ=None):
    """在当前用户目录定位同一份配置，兼容 MSIX 文件重定向。"""
    values = os.environ if environ is None else environ
    primary = Path(values.get("LOCALAPPDATA") or str(Path.home())) / "Dify/mardi-bridge.json"

    def existing(path):
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                raise ValueError("Mardi 连接配置路径不是文件")
            # 将应用内的逻辑 AppData 转为应用外也能访问的物理路径。
            return path.resolve(strict=True)
        except FileNotFoundError:
            return None
        except OSError:
            logger.exception("无法检查 Mardi 连接配置路径")
            raise RuntimeError("无法访问 Mardi 连接配置，请检查当前 Windows 账号的文件权限") from None

    explicit = values.get("MARDI_SETTINGS_PATH")
    if explicit:
        path = Path(explicit)
        if not path.is_absolute():
            raise ValueError("MARDI_SETTINGS_PATH 必须是绝对路径")
        found = existing(path)
        if found is None:
            raise FileNotFoundError("指定的 Mardi 连接配置不存在，请检查 MARDI_SETTINGS_PATH")
        return found
    found = existing(primary)
    if found is not None:
        return found
    roots = {Path(values.get("LOCALAPPDATA") or str(Path.home())) / "Packages"}
    if values.get("USERPROFILE"):
        roots.add(Path(values["USERPROFILE"]) / "AppData/Local/Packages")
    matches = set()
    try:
        for root in roots:
            for package in sorted(root.glob("OpenAI.Codex_*")):
                found = existing(package / "LocalCache/Local/Dify/mardi-bridge.json")
                if found is not None:
                    matches.add(found)
    except OSError:
        logger.exception("检查当前用户的 Codex 应用配置目录失败")
        raise RuntimeError("无法检查 Codex 缓存中的 Mardi 配置") from None
    if len(matches) > 1:
        raise ValueError("找到多份 Mardi 连接配置，请通过 MARDI_SETTINGS_PATH 指定需要使用的原配置")
    return next(iter(matches)) if matches else primary


try:
    CREDENTIALS = credentials_path()
except (OSError, RuntimeError, ValueError) as error:
    if __name__ == "__main__":
        import sys
        sys.stderr.reconfigure(encoding="utf-8")
        print("Mardi 配置检查失败：" + str(error), file=sys.stderr)
        raise SystemExit(1)
    raise


def now():
    return datetime.now(timezone.utc).isoformat()


def identity(value):
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("无效的记录编号") from None


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.exception("读取 Mardi 状态失败")
        raise RuntimeError("无法读取本机工作流状态") from None


def atomic_json(path, value):
    path = Path(path)
    stage = path.with_name(path.name + "." + uuid.uuid4().hex + ".pending")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with stage.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stage, path)
    except (OSError, ValueError):
        logger.exception("保存 Mardi 状态失败")
        raise RuntimeError("无法保存本机工作流状态") from None
    finally:
        if stage.exists():
            try:
                stage.unlink()
            except OSError:
                logger.warning("Mardi 自有暂存文件清理失败")


class Store:
    def __init__(self, root, owner):
        self.anchor = Path(root).absolute()
        self.owner = str(owner)
        self.root = self.anchor / hashlib.sha256(self.owner.encode()).hexdigest()
        check_scoped_path(self.root, self.anchor, directory=True)
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = FileLock(str(self.root / "state.lock"), timeout=30)

    def path(self, kind, record_id, suffix=".json"):
        if kind not in {"batches", "jobs", "references", "exports", "assets", "sessions", "workflows"}:
            raise ValueError("无效记录类型")
        path = self.root / kind / (identity(record_id) + suffix)
        return check_scoped_path(path, self.anchor)

    def get(self, kind, record_id):
        path = self.path(kind, record_id)
        with self.lock:
            if not path.is_file():
                raise FileNotFoundError("记录不存在或不属于当前连接用户")
            value = read_json(path)
            if value.get("owner_id") != self.owner:
                raise PermissionError("记录不属于当前连接用户")
            return value

    def put(self, kind, value):
        with self.lock:
            value = {**value, "owner_id": self.owner, "updated_at": now()}
            atomic_json(self.path(kind, value["id"]), value)
        return value

    def update(self, kind, record_id, callback):
        with self.lock:
            value = self.get(kind, record_id)
            callback(value)
            return self.put(kind, value)

    def records(self, kind):
        directory = self.root / kind
        check_scoped_path(directory, self.anchor, directory=True)
        if not directory.exists():
            return []
        return [self.get(kind, path.stem) for path in sorted(directory.glob("*.json"))]


def load_settings(path=CREDENTIALS):
    settings = read_json(path)
    identity(settings["owner_id"])
    if settings.get("task_id") != TASK_ID or len(settings.get("token", "")) < 32:
        raise ValueError("Mardi 连接配置无效")
    return settings


def authorize(header, token):
    supplied = header[7:] if isinstance(header, str) and header.startswith("Bearer ") else ""
    if not secrets.compare_digest(supplied, token):
        raise PermissionError("连接令牌无效")


if __name__ == "__main__":
    import argparse
    import sys
    parser = argparse.ArgumentParser(description="检查并定位本机 Mardi 连接配置")
    parser.add_argument("--credentials-path", action="store_true", required=True)
    parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    try:
        if not CREDENTIALS.is_file():
            raise FileNotFoundError("未找到 Mardi 连接配置。请恢复原 mardi-bridge.json 后重试；首次安装才需要部署。")
        load_settings()
        print(CREDENTIALS)
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print("Mardi 配置检查失败：" + str(error), file=sys.stderr)
        raise SystemExit(1)
