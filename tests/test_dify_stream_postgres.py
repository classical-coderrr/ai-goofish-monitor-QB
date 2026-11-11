"""现有 PostgreSQL 的真实事务验收；所有新增及修改均回滚，不留测试商品。"""

import copy
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.dify_mardi.common import Store, load_settings
from src.dify_mardi.source import Source
from src.dify_mardi.stream_source import StreamSource
from src.dify_mardi.stream_state import KEY, fingerprint
from src.storage.postgres_adapter import PostgresAdapter


def test_postgres_outbox_and_archive_are_scoped_and_rollback(monkeypatch):
    settings = load_settings()
    source = Source(settings["owner_id"])
    task = source.task()
    run_id = str(uuid.uuid4())
    root = Path(__file__).resolve().parents[1] / ".tmp/dify-stream/20261106/tests" / uuid.uuid4().hex
    store = Store(root, settings["owner_id"])
    store.put("sessions", {"id": run_id, "task_id":task["id"], "status":"collecting"})
    monkeypatch.setenv("GOOFISH_WORKFLOW_SESSION_ID", run_id)
    monkeypatch.setattr("src.dify_mardi.stream_state.load_settings", lambda: {**settings, "state_root":str(root)})
    item_id = "stream-test-" + uuid.uuid4().hex
    run = {"id":run_id, "task_id":task["id"], "closed_at":""}
    with source.engine.connect() as connection:
        transaction = connection.begin()
        try:
            @contextmanager
            def session_scope():
                with Session(bind=connection, join_transaction_mode="create_savepoint") as session, session.begin():
                    yield session

            adapter = PostgresAdapter.__new__(PostgresAdapter)
            adapter.get_session = session_scope
            adapter.processed_history_available = lambda: True
            payload = {"商品信息":{"商品ID":item_id, "商品标题":"持续筛选事务验收", "商品描述":"全新", "商品图片列表":[]}, "_workflow_ready":False}
            saved, created = adapter.save_result_if_absent(task["task_name"], payload, settings["owner_id"])
            assert created and saved["商品信息"][KEY]["status"] == "collecting"
            saved2, created2 = adapter.save_result_if_absent(task["task_name"], payload, settings["owner_id"])
            assert not created2

            @contextmanager
            def begin():
                with connection.begin_nested():
                    yield connection

            repository = StreamSource(SimpleNamespace(engine=SimpleNamespace(connect=lambda: None, begin=begin), owner=settings["owner_id"]))
            # rows() 在连接上下文内查询，复用外层未提交事务。
            @contextmanager
            def connect():
                yield connection
            repository.engine.connect = connect
            assert repository.rows(run) == []
            assert adapter.update_result_if_exists(task["task_name"], {**payload, "_workflow_ready":True}, settings["owner_id"])
            rows = repository.rows(run)
            assert len(rows) == 1 and rows[0]["ready"]
            item = rows[0]
            assert not repository.patch({**run,"task_id":str(uuid.uuid4())}, item, {"decision":"pass","reason":"依据"})
            assert repository.patch(run, item, {"decision":"pass", "reason":"依据"})
            info = connection.execute(text("SELECT product_info FROM monitoring_results WHERE item_id=:item AND owner_id=:owner"), {"item":item_id,"owner":settings["owner_id"]}).scalar_one()
            assert info[KEY]["archived"]
            # 内容改变后旧结论不得继续隐藏新商品。
            info["商品描述"] = "穿过"
            import json
            connection.execute(text("UPDATE monitoring_results SET product_info=CAST(:info AS jsonb) WHERE id=:id"), {"info":json.dumps(info,ensure_ascii=False),"id":item["result_id"]})
            assert not repository.patch(run,item,{"decision":"pass","reason":"旧版本"})
            changed = connection.execute(text("SELECT product_info FROM monitoring_results WHERE id=:id"), {"id":item["result_id"]}).scalar_one()
            assert changed[KEY]["status"] == "review" and not changed[KEY]["archived"]
        finally:
            transaction.rollback()
        assert connection.execute(text("SELECT count(*) FROM monitoring_results WHERE item_id=:id"), {"id":item_id}).scalar_one() == 0
        assert connection.execute(text("SELECT count(*) FROM processed_items WHERE item_id=:id"), {"id":item_id}).scalar_one() == 0
    source.engine.dispose()
