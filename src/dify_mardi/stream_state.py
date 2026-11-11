"""采集事务内的持久入队标记；不访问 Dify、不新增数据库表。"""

import copy
import os

from .common import Store, digest, identity, load_settings

KEY = "_dify_workflow"


def fingerprint(info):
    return digest({key: value for key, value in info.items() if not key.startswith("_")})


def stamp(info, owner, task_id, ready):
    run_id = os.environ.get("GOOFISH_WORKFLOW_SESSION_ID")
    if not run_id:
        return info
    settings = load_settings()
    if str(owner) != settings["owner_id"]:
        raise PermissionError("工作流连接不属于采集用户")
    session = Store(settings["state_root"], owner).get("sessions", identity(run_id))
    accepting = session["status"] == "collecting" or (session["status"] == "paused" and not session.get("closed_at"))
    if session["task_id"] != str(task_id) or not accepting:
        raise PermissionError("采集会话与任务不一致或已经关闭")
    info = copy.deepcopy(info)
    info[KEY] = {"session_id": run_id, "ready": bool(ready), "status": "queued" if ready else "collecting",
                 "archived": False, "fingerprint": fingerprint(info)}
    return info


def preserve(previous, incoming):
    """普通更新保留工作流状态，内容变化时撤销旧结论的归档。"""
    saved = previous.get(KEY)
    if saved and KEY not in incoming:
        saved = copy.deepcopy(saved)
        if saved.get("fingerprint") != fingerprint(incoming):
            saved.update(archived=False, status="review", reason="商品内容已变化，旧筛选结论需要复核")
        incoming[KEY] = saved
    return incoming


def matches_view(record, view="active", bound=False):
    marker = (record.get("商品信息") or {}).get(KEY) or {}
    if view == "all":
        return True
    if view == "archived":
        return marker.get("archived") is True
    if marker:
        return not marker.get("archived")
    return not bound
