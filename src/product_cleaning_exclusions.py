"""确认假货词后独立同步任务排除词；回执及重试不触发商品删除。"""

import copy
import logging
import uuid

from src import duplicate_review_jobs as jobs
from src import duplicate_review as review
from src import duplicate_review_tasks as tasks
from src import product_cleaning as flow
from src import result_cleaning as cleaning
from src.keyword_exclusion import normalize_exclusion_text

logger = logging.getLogger(__name__)


def allowed(owner):
    storage = jobs.get_storage()
    if not hasattr(storage, "get_session"):
        return owner == "local_admin"
    from src.web.auth import can_access_page, has_category
    user = storage.get_user_by_id(owner)
    return bool(user and user.get("is_active") and can_access_page(user, "results") and has_category(user, "tasks"))


def public_receipt(record):
    receipt = copy.deepcopy(record.get("exclude_keyword_sync") or {"status": "not_requested", "message": "本次未选择同步排除词"})
    if receipt["status"] in {"pending", "applying"} and record["status"] not in flow.ACTIVE:
        receipt.update(status="unknown" if receipt["status"] == "applying" else "failed",
                       message="同步中断或尚未执行；不会自动重试，可单独重试同步")
    return receipt


def synchronize(owner, parent_id, operation_id, *, retry_id=None):
    from src import product_cleaning_keywords as keywords
    with flow.action_lock(owner):
        parent = flow.get_record(owner, parent_id)
        record = flow.get_record(owner, operation_id)
        if record.get("parent_id") != parent_id or operation_id not in parent.get("keyword_operations", []):
            raise FileNotFoundError("同步操作不存在或无权访问")
        if not allowed(owner):
            raise PermissionError("同步排除关键词需要任务管理权限")
        if not record.get("sync_exclude_keywords") or not record.get("library_saved"):
            raise cleaning.CleaningConflict("本次未选择同步或假货词尚未确认保存")
        receipt = public_receipt(record)
        if retry_id is not None:
            retry_id = str(uuid.UUID(retry_id))
            if record["status"] in flow.ACTIVE:
                raise cleaning.CleaningConflict("关键词清理进行中，请等待完成后重试同步")
            keywords.ensure_idle(owner, parent, allowed=operation_id)
            if retry_id in record.get("exclude_sync_requests", []):
                return receipt
        if receipt["status"] == "succeeded":
            return receipt
        # 人工暂停、移除词条后不重新写入任务配置。
        identity = review.digest(normalize_exclusion_text(record["word"]))
        word = flow.state(owner).get("libraries", {}).get(record["task_key"], {}).get("words", {}).get(identity, {})
        if word.get("status") != "enabled" or not word.get("first_confirmed_at"):
            raise cleaning.CleaningConflict("该假货词已暂停、移除或不再有效，请先核对任务词表")
        attempts = [*record.get("exclude_sync_requests", []), *([retry_id] if retry_id else [])]
        receipt = {"status": "applying", "word": record["word"], "task_key": record["task_key"],
                   "updated_at": cleaning.now(), "message": "正在追加任务排除关键词"}
        jobs.patch(owner, operation_id, exclude_keyword_sync=receipt, exclude_sync_requests=attempts)
        try:
            outcome = tasks.append_preserving_switch(jobs.get_storage(), owner, record["task_key"], record["word"])
            if outcome["status"] != "succeeded":
                outcome = {**outcome, "status": "failed"}
        except Exception:
            logger.exception("确认词同步任务排除关键词失败（操作 %s）", operation_id)
            outcome = {"status": "unknown", "message": "任务排除词同步失败或结果未知，请核查任务配置后单独重试同步"}
        receipt.update(outcome, updated_at=cleaning.now())
        jobs.patch(owner, operation_id, exclude_keyword_sync=receipt)
        return receipt


def process_sync(owner, parent_id, operation_id):
    """同步失败单独记录；不绕过清理归档，也不回滚已确认词表。"""
    try:
        synchronize(owner, parent_id, operation_id)
    except Exception as exc:
        logger.exception("确认词排除同步未完成（操作 %s）", operation_id)
        message = str(exc) if isinstance(exc, (PermissionError, ValueError)) else "同步未完成，请查看日志后单独重试同步"
        jobs.patch(owner, operation_id, exclude_keyword_sync={"status": "failed", "word": flow.get_record(owner, operation_id)["word"],
                   "message": message, "updated_at": cleaning.now()})
