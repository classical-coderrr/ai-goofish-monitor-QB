"""只读访问固定用户、固定卫衣任务；不调用 create_tables。"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone

from dotenv import dotenv_values
from sqlalchemy import create_engine, text

from .common import PROJECT, TASK_ID, logger


class Source:
    task_id = TASK_ID
    def __init__(self, owner=None, task_id=TASK_ID):
        self.values = dotenv_values(PROJECT / ".env")
        self.engine = create_engine(self.values.get("DATABASE_URL"), pool_pre_ping=True,
                                    connect_args={"connect_timeout": 10})
        self.owner = str(owner) if owner else None
        self.task_id = str(task_id)

    @contextmanager
    def connection(self):
        try:
            with self.engine.connect() as connection, connection.begin():
                connection.execute(text("SET TRANSACTION READ ONLY"))
                yield connection
        except Exception:
            logger.exception("读取 Mardi 商品数据失败")
            raise

    def task(self):
        with self.connection() as conn:
            row = conn.execute(text("SELECT id,owner_id,task_name,keyword FROM tasks WHERE id=:id"),
                               {"id": self.task_id}).mappings().one_or_none()
        if row is None or not row["owner_id"] or (self.task_id == TASK_ID and row["keyword"].lower() != "mardi卫衣"):
            raise ValueError("绑定的 Mardi 卫衣任务不存在或关键词已变化")
        if self.owner and str(row["owner_id"]) != self.owner:
            raise PermissionError("卫衣任务不属于当前连接用户")
        return {key: str(value) for key, value in row.items()}

    def model(self):
        task = self.task()
        with self.connection() as conn:
            row = conn.execute(text("SELECT id,extra_config FROM user_api_configs "
                                    "WHERE user_id=:owner AND is_default=true ORDER BY updated_at DESC LIMIT 1"),
                               {"owner": task["owner_id"]}).mappings().first()
        options = row["extra_config"] if row else None
        if isinstance(options, str):
            options = json.loads(options)
        options = options or {}
        provider = options.get("AI_PROVIDER") if row else self.values.get("AI_PROVIDER")
        if provider != "codex":
            raise ValueError("当前用户默认配置不是 Codex CLI，请先在监控项目中选择 Codex")
        return {"provider": "codex", "model": str(options.get("CODEX_MODEL_NAME", "") if row
                else self.values.get("CODEX_MODEL_NAME", "") or ""),
                "service_tier": str(options.get("CODEX_SERVICE_TIER", "") if row
                else self.values.get("CODEX_SERVICE_TIER", "") or ""),
                "config_id": str(row["id"]) if row else "environment"}

    @staticmethod
    def date(value):
        if not value:
            return None
        try:
            result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            # Dify 表单未写时区时按上海时间解释。
            if result.tzinfo is None:
                from zoneinfo import ZoneInfo
                result = result.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
            return result.astimezone(timezone.utc)
        except (ValueError, TypeError):
            raise ValueError("日期须为 YYYY-MM-DD 或 ISO 日期时间") from None

    def snapshot(self, limit=5, item_ids=None, date_from="", date_to=""):
        self.task()
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("每批商品数量须为1至20")
        ids = list(dict.fromkeys(str(value).strip() for value in (item_ids or []) if str(value).strip()))
        if len(ids) > 20:
            raise ValueError("每批最多指定20个商品编号")
        start, end = self.date(date_from), self.date(date_to)
        if start and end and start > end:
            raise ValueError("开始日期不能晚于结束日期")
        sql = "SELECT item_id,product_info,crawled_at FROM monitoring_results WHERE task_id=:task AND owner_id=:owner"
        params = {"task": self.task_id, "owner": self.owner, "limit": limit}
        if start:
            sql += " AND crawled_at>=:start"
            params["start"] = start
        if end:
            sql += " AND crawled_at<=:end"
            params["end"] = end
        if ids:
            sql += " AND item_id=ANY(:ids)"
            params["ids"] = ids
        sql += " ORDER BY crawled_at DESC,item_id LIMIT :limit"
        with self.connection() as conn:
            rows = conn.execute(text(sql), params).mappings().all()
        if ids and set(ids) != {row["item_id"] for row in rows}:
            raise ValueError("指定商品不在当前用户的卫衣任务或日期范围内，或数量超过所选上限")
        result = []
        for row in rows:
            info = row["product_info"] or {}
            images = info.get("商品图片列表") or [info.get("商品主图链接")]
            images = list(dict.fromkeys(x for x in images if isinstance(x, str) and x.strip()))
            result.append({"item_id": row["item_id"], "title": str(info.get("商品标题") or ""),
                           "description": str(info.get("商品描述") or ""),
                           "price": info.get("当前售价", info.get("商品价格", info.get("价格", ""))),
                           "link": str(info.get("商品链接") or ""), "images": images,
                           "crawled_at": row["crawled_at"].isoformat()})
        if not result:
            raise ValueError("所选范围没有可分析商品")
        return result
