"""报表任务与采集任务共用调度器，使用独立前缀，停机期间不补发。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from datetime import datetime, timedelta

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from src import result_cleaning as cleaning
from src import result_cleaning_reports as reports
from src.config import STORAGE_BACKEND
from src.storage import get_storage

logger = logging.getLogger(__name__)
PREFIX = "result_cleaning_"


def owner_prefix(owner: str) -> str:
    return PREFIX + hashlib.sha256(owner.encode("utf-8")).hexdigest() + "_"


def owners() -> list[str]:
    if STORAGE_BACKEND() != "postgres":
        return ["local_admin"]
    storage = get_storage()
    result, offset = [], 0
    while True:
        users = storage.list_users(skip=offset, limit=100)
        result.extend(str(user["id"]) for user in users if user.get("is_active"))
        if len(users) < 100:
            return result
        offset += len(users)


def allowed(owner: str) -> bool:
    if STORAGE_BACKEND() != "postgres":
        return owner == "local_admin"
    from src.web.auth import can_access_page, has_category
    user = get_storage().get_user_by_id(owner)
    return bool(user and user.get("is_active") and can_access_page(user, "results") and has_category(user, "notify"))


async def dispatch(owner: str, revision: int, slot: str):
    try:
        from src.portable.app_paths import get_portable_runtime_paths
        if get_portable_runtime_paths() is not None:
            from src.portable.web_runtime import register_portable_background_task
            register_portable_background_task(asyncio.current_task())
        if not await asyncio.to_thread(allowed, owner):
            return
        state = await asyncio.to_thread(get_storage().get_result_cleaning_state, owner)
        delivery = cleaning.DeliverySettings.model_validate(state.get("delivery") or {})
        if delivery.mode != "scheduled" or state.get("delivery_revision") != revision:
            return
        moment = datetime.now(cleaning.BEIJING)
        key = delivery.schedule.once_at.isoformat() if delivery.schedule.kind == "once" else moment.strftime("%Y%m%d%H%M")
        batch_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"result-cleaning:{owner}:{revision}:{slot}:{key}"))
        await reports.run_batch(owner, batch_id, send=True, scheduled=True, expected_delivery_revision=revision)
    except Exception as exc:
        logger.error("执行清洗报表定时任务失败", extra={"error_type": type(exc).__name__})


async def reload_jobs(scheduler, owner: str | None = None):
    prefix = owner_prefix(owner) if owner else PREFIX
    for job in scheduler.get_jobs():
        if str(job.id).startswith(prefix):
            scheduler.remove_job(job.id)
    try:
        targets = [owner] if owner else await asyncio.to_thread(owners)
        for target in targets:
            try:
                state = await asyncio.to_thread(get_storage().get_result_cleaning_state, target)
                delivery = cleaning.DeliverySettings.model_validate(state.get("delivery") or {})
                rule = cleaning.CleaningRule.model_validate(state.get("rule") or {})
            except Exception as exc:
                logger.error("当前用户报表调度不可用", extra={"error_type": type(exc).__name__})
                if owner:
                    raise
                continue
            if delivery.mode != "scheduled" or not rule.ready:
                continue
            schedule = delivery.schedule
            revision = state.get("delivery_revision", 0)
            current = datetime.now(cleaning.BEIJING)
            triggers = []
            if schedule.kind == "once":
                if schedule.once_at > current:
                    triggers.append(("once", DateTrigger(run_date=schedule.once_at)))
            else:
                for value in schedule.times:
                    hour, minute = map(int, value.split(":"))
                    options = {"hour": hour, "minute": minute, "second": 0, "timezone": cleaning.BEIJING,
                               "start_date": current + timedelta(seconds=1)}
                    if schedule.kind == "weekly":
                        options["day_of_week"] = ",".join(map(str, schedule.weekdays))
                    triggers.append((value.replace(":", ""), CronTrigger(**options)))
            for slot, trigger in triggers:
                scheduler.add_job(dispatch, trigger=trigger, args=[target, revision, slot],
                                  id=owner_prefix(target) + slot, name="清洗报表推送", replace_existing=True,
                                  coalesce=True, max_instances=1, misfire_grace_time=1)
    except Exception as exc:
        logger.error("加载清洗报表定时任务失败", extra={"error_type": type(exc).__name__})
        raise
