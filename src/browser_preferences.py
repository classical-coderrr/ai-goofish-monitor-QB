"""当前账号的采集窗口偏好；不改变登录和人工验证窗口。"""

from src.config import STORAGE_BACKEND, RUNNING_IN_DOCKER, get_bool_env_value, save_env_settings, reload_config
from src.logging_config import get_logger
from src.storage import get_storage


KEY = "XIANYU_RUN_HEADLESS"
RUNTIME_KEY = "GOOFISH_RUN_HEADLESS"
logger = get_logger(__name__, service="web")


def _hidden(config):
    extra = config.get("extra_config") or {}
    value = extra.get(KEY, get_bool_env_value("RUN_HEADLESS", True))
    if type(value) is not bool:
        raise ValueError("浏览器窗口偏好不是布尔值")
    return True if RUNNING_IN_DOCKER() else value


def _response(config, private):
    return {
        "hide_window": _hidden(config), "can_show_window": not RUNNING_IN_DOCKER(),
        "scope": "user" if private else "local",
        "config_id": str(config.get("id") or "") if private else None,
        "config_revision": int(config.get("config_revision") or 0) if private else None,
    }


def read_browser_settings(owner_id):
    private = STORAGE_BACKEND() == "postgres"
    if private and not owner_id:
        raise ValueError("缺少当前用户身份")
    config = (get_storage().get_default_api_config_with_revision(owner_id) or {}) if private else {}
    return _response(config, private)


def save_browser_settings(owner_id, hidden, config_id=None, revision=None):
    if RUNNING_IN_DOCKER() and not hidden:
        raise ValueError("当前 Docker 部署不支持显示采集窗口")
    if STORAGE_BACKEND() == "postgres":
        if not owner_id:
            raise ValueError("缺少当前用户身份")
        config = get_storage().update_default_api_config_fields(
            owner_id, revision, config_id, {"extra_config": {KEY: hidden}},
        )
        return _response(config, True)
    save_env_settings({"RUN_HEADLESS": hidden}, ["RUN_HEADLESS"])
    reload_config()
    return _response({}, False)


def apply_browser_environment(child_env, owner_id=None):
    """每次启动独立解析，不允许继承其他任务的覆盖值。"""
    child_env.pop(RUNTIME_KEY, None)
    try:
        if STORAGE_BACKEND() == "postgres" and owner_id:
            hidden = read_browser_settings(owner_id)["hide_window"]
        else:
            hidden = _hidden({})
        child_env[RUNTIME_KEY] = "true" if hidden else "false"
    except Exception as exc:
        logger.error("读取采集窗口设置失败", extra={"owner_id": owner_id, "event": "browser_preference_read_failed"}, exc_info=exc)
        raise RuntimeError("读取浏览器窗口设置失败，请稍后重试。") from exc
