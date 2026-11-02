"""PG 分支的事务、权限及存储契约测试；不连接业务数据库。"""

import asyncio
import json
import uuid
from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from src import result_cleaning as cleaning
from src import result_cleaning_reports as reports
from src import result_cleaning_scheduler as scheduler
from src.storage import result_cleaning_state as state_store
from src.storage.postgres_adapter import PostgresAdapter
from src.storage.models import UserNotificationConfig


def test_pg_state_is_user_scoped_encrypted_and_row_locked(monkeypatch):
    records, locks, queries = {}, [], []
    owner_a, owner_b = str(uuid.uuid4()), str(uuid.uuid4())
    monkeypatch.setenv("ENCRYPTION_MASTER_KEY", "isolated-pg-contract-test-key")

    class Query:
        def filter(self, *expressions):
            self.values = {expression.left.name: expression.right.value for expression in expressions}
            return self

        def with_for_update(self):
            self.locked = True
            return self

        def first(self):
            assert self.locked
            queries.append(self.values)
            return records.get((self.values["user_id"], self.values["channel_type"]))

    class Session:
        def query(self, model):
            assert model is UserNotificationConfig
            return Query()

        def add(self, config):
            records[(str(config.user_id), config.channel_type)] = config

        def flush(self):
            pass

    @contextmanager
    def session_scope():
        yield Session()

    adapter = PostgresAdapter.__new__(PostgresAdapter)
    monkeypatch.setattr(adapter, "get_session", session_scope)
    monkeypatch.setattr(adapter, "_lock_user_api_config_writes", lambda session, owner: locks.append(owner))
    adapter.mutate_result_cleaning_state(owner_a, lambda state: state.update(rule={"min_profit": "10"}, secret="private"))
    adapter.mutate_result_cleaning_state(owner_a, lambda state: state.update(batches={"test": {"status": "generated"}}))
    adapter.mutate_result_cleaning_state(owner_b, lambda state: state.update(rule={"min_profit": "20"}))
    assert adapter.get_result_cleaning_state(owner_a)["rule"]["min_profit"] == "10"
    assert adapter.get_result_cleaning_state(owner_b) == {"rule": {"min_profit": "20"}}
    assert adapter.get_result_cleaning_state(owner_a)["batches"]["test"]["status"] == "generated"
    row = records[(owner_a, state_store.INTERNAL_CHANNEL)]
    assert "private" not in row.config_encrypted
    assert row.is_enabled is False and row.notify_on_complete is False and row.notify_on_recommend is False
    assert locks and all(value.startswith("result-cleaning:") for value in locks)
    assert all(value["channel_type"] == state_store.INTERNAL_CHANNEL for value in queries)


def test_internal_state_not_exposed_as_notification_channel(monkeypatch):
    adapter = PostgresAdapter.__new__(PostgresAdapter)
    query = Mock()
    query.filter.return_value = query
    query.all.return_value = []
    session = Mock()
    session.query.return_value = query

    @contextmanager
    def scope():
        yield session
    monkeypatch.setattr(adapter, "get_session", scope)
    owner = str(uuid.uuid4())
    assert adapter.get_user_notification_configs(owner) == []
    conditions = query.filter.call_args.args
    assert any(expression.left.name == "channel_type" and expression.right.value == state_store.INTERNAL_CHANNEL for expression in conditions)
    with pytest.raises(ValueError):
        adapter.save_user_notification_config(owner, {"channel_type": state_store.INTERNAL_CHANNEL})
    query.delete.return_value = 0
    assert not adapter.delete_user_notification_config(str(uuid.uuid4()), owner)
    assert any(expression.left.name == "channel_type" for expression in query.filter.call_args.args)


def test_revoked_permission_prevents_scheduled_send(monkeypatch):
    from src.web import auth
    storage = Mock()
    owner = str(uuid.uuid4())
    storage.get_user_by_id.return_value = {"id": owner, "is_active": True, "role": "viewer"}
    monkeypatch.setattr(scheduler, "get_storage", lambda: storage)
    monkeypatch.setattr(scheduler, "STORAGE_BACKEND", lambda: "postgres")
    monkeypatch.setattr(auth, "get_user_categories", lambda user: {"results"})
    assert not scheduler.allowed(owner)
    asyncio.run(scheduler.dispatch(owner, 1, "0900"))
    storage.get_result_cleaning_state.assert_not_called()
