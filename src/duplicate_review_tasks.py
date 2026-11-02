"""词库的影响预览及锁内追加任务排除词。"""

from __future__ import annotations

import copy
import logging
import sys
import uuid
from datetime import datetime, timedelta

from filelock import FileLock, Timeout

from src import duplicate_review as review
from src import duplicate_review_jobs as jobs
from src import result_cleaning as cleaning
from src.keyword_exclusion import clean_exclude_keywords
from src.storage import get_storage

logger = logging.getLogger(__name__)


def task_key(task: dict) -> str:
    return str(task.get("id") or task.get("stable_task_id") or "name:" + task["task_name"])


def task_signature(task: dict) -> str:
    return review.digest(task)


def busy(owner: str, task: dict, index=None) -> bool:
    if task.get("is_running") or task.get("generating_ai_criteria"):
        return True
    # 不导入主服务；运行态检查仅在服务已加载时使用，补足状态落盘前的窗口。
    main = sys.modules.get("src.web.main")
    processes = getattr(main, "fetcher_processes", {})
    key = index if owner == "local_admin" else f"{owner}:{task['task_name']}"
    process = processes.get(key)
    return process is not None and process.returncode is None


def task_choices(owner: str) -> list[dict]:
    if not hasattr(get_storage(), "get_session") and owner != "local_admin":
        raise ValueError("本地模式仅支持当前本地用户")
    return [{"key": task_key(task), "name": task["task_name"],
             "running": busy(owner, task, index)}
            for index, task in enumerate(get_storage().get_tasks(owner_id=owner))]


def confirmed_words(owner: str, words: list[str]) -> list[str]:
    entries = {jobs.normalize_key(row["word"]): row for row in jobs.library(owner) if row["status"] == "confirmed"}
    selected = clean_exclude_keywords(words)
    if not selected or any(jobs.normalize_key(word) not in entries for word in selected):
        raise ValueError("请选择已确认入库的词条；词库有变化时请刷新")
    return [entries[jobs.normalize_key(word)]["word"] for word in selected]


def preview(owner: str, words: list[str], keys: list[str]) -> dict:
    words = confirmed_words(owner, words)
    tasks = {task_key(task): task for task in get_storage().get_tasks(owner_id=owner)}
    indices = {key: index for index, key in enumerate(tasks)}
    if not keys or len(set(keys)) != len(keys) or any(key not in tasks for key in keys):
        raise ValueError("所选任务不存在或无权访问")
    documents = review.catalog(owner)
    rows = []
    for key in keys:
        task = tasks[key]
        old = clean_exclude_keywords(task.get("exclude_keywords") or [])
        combined = clean_exclude_keywords(old + words)
        hits = [row for row in documents if task["task_name"] in row["tasks"] and review.matches(row, words)]
        rows.append({"key": key, "name": task["task_name"], "expected": task_signature(task),
                     "running": busy(owner, task, indices[key]),
                     "existing_words": old, "added_words": [word for word in combined if word not in old],
                     "hit_count": len(hits), "unmarked_count": sum(row["review_status"] != "fake" for row in hits),
                     "examples": [{"item_id": row["item_id"], "title": row["title"], "words": review.matches(row, words)} for row in hits[:5]]})
    value = {"id": str(uuid.uuid4()), "status": "preview", "words": words, "tasks": rows,
             "created_at": cleaning.now(), "expires_at": (datetime.now(cleaning.BEIJING) + timedelta(hours=1)).isoformat()}
    jobs.mutate(owner, lambda state: state.setdefault("previews", {}).__setitem__(value["id"], value))
    return value


def _edit_exclusions_locked(storage, owner: str, key: str, update, *, stable_only=False) -> dict:
    """仅在锁内合并排除字段，保留其他配置及实时运行状态。"""
    if hasattr(storage, "get_session"):
        from src.storage.models import Task
        with storage.get_session() as session:
            query = session.query(Task).filter(Task.owner_id == owner)
            if key.startswith("name:"):
                query = query.filter(Task.task_name == key[5:])
            else:
                query = query.filter(Task.id == str(uuid.UUID(key)))
            task = query.with_for_update().first()
            if task is None:
                return {"status": "conflict", "message": "任务不存在或无权访问"}
            latest = storage._merge_task_filters(storage._to_dict(task))
            outcome, patch = update(latest)
            if patch:
                task.filters = {**(task.filters or {}), **patch}
            return outcome
    if owner != "local_admin":
        raise ValueError("本地模式仅支持当前本地用户")
    from src.storage.upstream_local import mutate_local_task_config
    def transform(tasks):
        matches = [(index, task) for index, task in enumerate(tasks)
                   if (str(task.get("stable_task_id") or task.get("id")) if stable_only else task_key(task)) == key]
        if len(matches) != 1:
            return {"status": "conflict", "message": "任务不存在、重名或已变化，请重新预览"}, False
        task, index = matches[0][1], matches[0][0]
        outcome, patch = update(task, index)
        task.update(patch)
        return outcome, bool(patch)
    return mutate_local_task_config(storage._get_config_path(), transform)


def append_locked(storage, owner: str, key: str, expected: str, words: list[str]) -> dict:
    """旧词库入口仍跳过运行任务，并追加、启用排除词。"""
    def update(task, index=None):
        if busy(owner, task, index):
            return {"status": "skipped", "message": "任务正在运行或生成标准，已跳过"}, {}
        if task_signature(task) != expected:
            return {"status": "conflict", "message": "任务配置已变化，请重新预览"}, {}
        return {"status": "applied", "message": "已追加并启用排除词"}, {
            "exclude_keywords": clean_exclude_keywords((task.get("exclude_keywords") or []) + words),
            "exclude_keywords_enabled": True}
    return _edit_exclusions_locked(storage, owner, key, update)


def append_preserving_switch(storage, owner: str, key: str, word: str) -> dict:
    """商品清理专用：按稳定身份追加，运行中可保存，不更改开关。"""
    key = str(uuid.UUID(key))  # 不降级为名称查找，避免同名任务误写。
    def update(task, index=None):
        old = clean_exclude_keywords(task.get("exclude_keywords") or [])
        words = clean_exclude_keywords(old + [word])
        enabled = task.get("exclude_keywords_enabled") is True
        running = busy(owner, task, index)
        added = len(words) > len(old)
        message = "已追加" if added else "关键词已存在，无需重复追加"
        message += ("，运行中的任务下次启动生效" if running else "，下次采集启动时读取") if enabled else "，排除关键词仍未启用"
        return {"status": "succeeded", "task_key": key, "task_name": task["task_name"],
                "added": added, "enabled": enabled, "running": running, "message": message}, {
                    "exclude_keywords": words} if added else {}
    return _edit_exclusions_locked(storage, owner, key, update, stable_only=True)


def apply(owner: str, preview_id: str) -> dict:
    preview_id = str(uuid.UUID(preview_id))
    root = jobs.directory(owner)
    root.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(str(root / ".apply.lock"), timeout=0):
            value = copy.deepcopy((jobs.state(owner).get("previews") or {}).get(preview_id))
            if value is None:
                raise FileNotFoundError("预览不存在或无权访问")
            if value["status"] != "preview":
                # 中断后不自动重复；已经记下的任务结果仍可核查。
                if value["status"] == "applying":
                    value.update(status="unknown", message="上次应用未完成，请核查任务配置后重新预览")
                    jobs.mutate(owner, lambda state: state["previews"].__setitem__(preview_id, value))
                return value
            if datetime.fromisoformat(value["expires_at"]) <= datetime.now(cleaning.BEIJING):
                raise cleaning.CleaningConflict("预览已过期，请重新预览")
            if confirmed_words(owner, value["words"]) != value["words"]:
                raise cleaning.CleaningConflict("词库已变化，请重新预览")
            value.update(status="applying", results=[])
            jobs.mutate(owner, lambda state: state["previews"].__setitem__(preview_id, value))
            for task in value["tasks"]:
                try:
                    outcome = append_locked(get_storage(), owner, task["key"], task["expected"], value["words"])
                except Exception:
                    logger.exception("追加任务排除词失败")
                    outcome = {"status": "unknown", "message": "应用失败或结果未知，请核查配置后重新预览"}
                value["results"].append({"key": task["key"], "name": task["name"], **outcome})
                jobs.mutate(owner, lambda state: state["previews"].__setitem__(preview_id, value))
            value.update(status="complete", applied_at=cleaning.now())
            jobs.mutate(owner, lambda state: state["previews"].__setitem__(preview_id, value))
            return value
    except Timeout:
        raise cleaning.CleaningConflict("正在应用排除词，请稍后核查结果") from None
