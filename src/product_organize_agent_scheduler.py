"""旧商品整理定时入口兼容层；统一商品清理仅允许手动启动。"""

import logging

from src import duplicate_review as review

logger = logging.getLogger(__name__)
PREFIX = "organize_agent_"


async def dispatch(owner, revision):
    logger.info("旧商品整理定时任务已停用，请从商品清理页面手动运行")


async def reload_jobs(scheduler, owner=None):
    prefix = PREFIX + review.digest(owner) + "_" if owner else PREFIX
    for job in scheduler.get_jobs():
        if str(job.id).startswith(prefix):
            scheduler.remove_job(job.id)
    # 只移除本模块的旧任务，采集与原清洗报表推送调度继续保留。
