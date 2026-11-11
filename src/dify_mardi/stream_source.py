"""持续会话的数据库出站标记与条件归档，所有操作均绑定用户和稳定任务 ID。"""

import json

from sqlalchemy import text

from .common import logger
from .stream_state import KEY, fingerprint


class StreamSource:
    def __init__(self, source):
        self.engine, self.owner = source.engine, source.owner

    def task(self, task_id):
        with self.engine.connect() as connection:
            row = connection.execute(text("SELECT id,owner_id,task_name,filters FROM tasks WHERE id=:task AND owner_id=:owner"),
                                     {"task": task_id, "owner": self.owner}).mappings().one_or_none()
        if not row:
            raise PermissionError("监控任务不存在或不属于当前连接用户")
        return {**dict(row), "id": str(row["id"]), "owner_id": str(row["owner_id"])}

    def rows(self, run):
        with self.engine.connect() as connection:
            rows = connection.execute(text("SELECT id,item_id,product_info,crawled_at FROM monitoring_results "
                "WHERE owner_id=:owner AND task_id=:task AND product_info->'_dify_workflow'->>'session_id'=:run "
                "AND product_info->'_dify_workflow'->>'status' IN ('collecting','queued','processing') "
                "AND (product_info->'_dify_workflow'->>'ready'='true' OR :closed=true) "
                "ORDER BY crawled_at,id LIMIT 10"), {"owner": self.owner, "task": run["task_id"], "run": run["id"], "closed": bool(run["closed_at"])}).mappings().all()
        return [self.item(row) for row in rows]

    @staticmethod
    def item(row):
        info = row["product_info"] or {}
        marker = info.get(KEY) or {}
        images = info.get("商品图片列表") or [info.get("商品主图链接")]
        return {"result_id": str(row["id"]), "item_id": row["item_id"], "title": str(info.get("商品标题") or ""),
                "description": str(info.get("商品描述") or ""), "price": info.get("当前售价", ""),
                "link": str(info.get("商品链接") or ""), "images": list(dict.fromkeys(x for x in images if isinstance(x, str) and x.strip())),
                "crawled_at": row["crawled_at"].isoformat(), "fingerprint": marker.get("fingerprint"),
                "ready": marker.get("ready", False), "batch_id": marker.get("batch_id")}

    def patch(self, run, item, outcome=None, batch_id=None):
        try:
            with self.engine.begin() as connection:
                row = connection.execute(text("SELECT product_info FROM monitoring_results WHERE id=:id AND owner_id=:owner "
                    "AND task_id=:task FOR UPDATE"), {"id": item["result_id"], "owner": self.owner, "task": run["task_id"]}).mappings().one_or_none()
                if not row:
                    return False
                info = dict(row["product_info"] or {})
                marker = dict(info.get(KEY) or {})
                if marker.get("session_id") != run["id"]:
                    return False
                unchanged = fingerprint(info) == item["fingerprint"]
                if not unchanged:
                    marker.update(status="review", archived=False, reason="商品内容已变化，未归档新版本")
                    outcome = None
                elif outcome:
                    marker.update(status=outcome["decision"], reason=outcome["reason"],
                                  archived=outcome["decision"] in {"pass", "exclude"} and not outcome.get("error"))
                elif unchanged:
                    marker.update(status="processing", batch_id=batch_id)
                info[KEY] = marker
                connection.execute(text("UPDATE monitoring_results SET product_info=CAST(:info AS jsonb) "
                    "WHERE id=:id AND owner_id=:owner AND task_id=:task"),
                    {"info": json.dumps(info, ensure_ascii=False, allow_nan=False), "id": item["result_id"], "owner": self.owner, "task": run["task_id"]})
            return unchanged
        except Exception:
            logger.exception("工作流商品状态保存失败，原结果仍保留")
            raise
