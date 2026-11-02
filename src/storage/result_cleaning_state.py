"""清洗规则与报表记录：本地原子文件、PG 既有用户配置扩展，不新增表。"""

from __future__ import annotations

import copy
import json
import logging
import os
import uuid
from pathlib import Path

from filelock import FileLock

from src.portable.app_paths import get_portable_runtime_paths
from src.portable.backup_archive import _assert_no_reparse_ancestry
from src.storage.utils import decrypt_sensitive, encrypt_sensitive

logger = logging.getLogger(__name__)
INTERNAL_CHANNEL = "result_cleaning_internal"


def validate_path(path: Path) -> None:
    """验证最近已存在祖先；允许创建新文件，拒绝链接及不可核验路径。"""
    current = path
    while True:
        try:
            current.lstat()
            break
        except FileNotFoundError:
            if current.parent == current:
                raise ValueError("数据目录不存在") from None
            current = current.parent
    _assert_no_reparse_ancestry(current, Path(current.anchor))


def data_root(storage) -> Path:
    paths = get_portable_runtime_paths()
    return paths.data_root if paths else Path(getattr(storage, "base_path", Path.cwd())).absolute()


def _decode(owner: str, encrypted: str | None) -> dict:
    value = json.loads(decrypt_sensitive(owner, encrypted)) if encrypted else {}
    if not isinstance(value, dict):
        raise ValueError("清洗配置格式无效")
    return value


def access(storage, owner: str, update=None) -> dict:
    """update 在存储锁内运行；读取失败必须报错，不能用空配置覆盖。"""
    try:
        if hasattr(storage, "get_session"):
            from src.storage.models import UserNotificationConfig

            with storage.get_session() as session:
                storage._lock_user_api_config_writes(session, "result-cleaning:" + owner)
                config = session.query(UserNotificationConfig).filter(
                    UserNotificationConfig.user_id == owner,
                    UserNotificationConfig.channel_type == INTERNAL_CHANNEL,
                ).with_for_update().first()
                state = _decode(owner, config.config_encrypted if config else None)
                if update is not None:
                    update(state)
                    if config is None:
                        config = UserNotificationConfig(user_id=owner, channel_type=INTERNAL_CHANNEL,
                            name="清洗报表内部状态", is_enabled=False, notify_on_complete=False, notify_on_recommend=False)
                        session.add(config)
                    config.config_encrypted = encrypt_sensitive(owner, json.dumps(state, ensure_ascii=False))
                    session.flush()
                return copy.deepcopy(state)

        if owner != "local_admin":
            raise PermissionError("本地清洗数据只属于本地管理员")
        root = data_root(storage) / "state" / "result_cleaning"
        validate_path(root)
        if not root.exists() and update is None:
            return {}
        root.mkdir(parents=True, exist_ok=True)
        _assert_no_reparse_ancestry(root, Path(root.anchor))
        path = root / "settings.json"
        with FileLock(str(root / ".state.lock"), timeout=15):
            validate_path(path)
            state = _decode(owner, path.read_text(encoding="utf-8")) if path.exists() else {}
            if update is not None:
                update(state)
                # 普通业务文件使用同目录新文件，继承项目权限，不移动私有临时目录。
                stage = root / (".settings-" + uuid.uuid4().hex)
                try:
                    with stage.open("x", encoding="utf-8", newline="\n") as stream:
                        stream.write(encrypt_sensitive(owner, json.dumps(state, ensure_ascii=False)))
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(stage, path)
                finally:
                    if stage.exists():
                        stage.unlink()
            return copy.deepcopy(state)
    except Exception:
        logger.exception("读取或保存数据清洗状态失败")
        raise
