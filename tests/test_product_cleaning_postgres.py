"""真实 PostgreSQL 验收：使用独立临时集群，不读取或连接业务 DSN。"""

import asyncio
import os
import socket
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from src import data_tables
from src import dewu_comparison as comparison
from src import duplicate_review_jobs as jobs
from src import product_cleaning as flow
from src import product_cleaning_keywords as keywords
from src import product_cleaning_pending as pending
from src import product_cleaning_reports as reports
from src import result_cleaning as cleaning
from src.storage.models import User, Task, MonitoringResult
from src.storage.postgres_adapter import PostgresAdapter
from src.web import auth
from tests.test_product_cleaning import model
from tests.test_product_cleaning_rules import financial_info

ROOT = Path(__file__).resolve().parents[1]


def test_real_pg_full_workflow_restart_rename_and_owner_isolation(tmp_path, monkeypatch, model):
    binary = ROOT / ".tmp/dependencies/portable-pg/postgresql-17.11-3-windows-x64/bin"
    if sys.platform != "win32" or not (binary / "initdb.exe").is_file():
        pytest.skip("未缓存用于隔离验证的 PostgreSQL 二进制")
    cluster = tmp_path / "cluster"
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    def command(name, *args):
        with (tmp_path / "commands.log").open("ab") as stream:
            completed = subprocess.run([str(binary / (name + ".exe")), *map(str, args)], env=environment,
                stdout=stream, stderr=stream, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
        assert completed.returncode == 0, f"隔离 PostgreSQL {name} 失败"
    command("initdb", "-D", cluster, "-U", "postgres", "-A", "trust", "--encoding=UTF8", "--no-locale")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0)); port = listener.getsockname()[1]
    adapters, started = [], False
    try:
        started = True
        command("pg_ctl", "-D", cluster, "-l", tmp_path / "postgres.log", "-o", f"-h 127.0.0.1 -p {port} -F", "-w", "start")
        url = f"postgresql+psycopg2://postgres@127.0.0.1:{port}/postgres"
        monkeypatch.setenv("DATABASE_URL", url)
        monkeypatch.setenv("STORAGE_BACKEND", "postgres")
        storage = PostgresAdapter(url); storage.base_path = tmp_path; adapters.append(storage)
        storage.create_tables()
        monkeypatch.setenv("ENCRYPTION_MASTER_KEY", "product-cleaning-isolated-pg-test")
        for module in (cleaning, comparison):
            monkeypatch.setattr(module, "STORAGE_BACKEND", lambda: "postgres")
        for module in (jobs, cleaning, comparison, data_tables, auth):
            monkeypatch.setattr(module, "get_storage", lambda: storage)
        monkeypatch.setattr("src.storage.get_storage", lambda: storage)
        owner, other = str(uuid.uuid4()), str(uuid.uuid4())
        with storage.get_session() as session:
            for value in (owner, other):
                session.add(User(id=uuid.UUID(value), username="隔离清理用户" + value[:8], password_hash="isolated-no-login", role="admin", is_active=True))
        selected = storage.save_task({"task_name": "鞋子任务", "keyword": "鞋"}, owner)
        unselected = storage.save_task({"task_name": "未选任务", "keyword": "鞋"}, owner)
        foreign = storage.save_task({"task_name": "鞋子任务", "keyword": "鞋"}, other)
        with storage.get_session() as session:
            for i in range(125):
                session.add(MonitoringResult(owner_id=uuid.UUID(owner), task_id=uuid.UUID(selected["id"]), item_id=str(i),
                    product_info={"商品ID": str(i), "商品标题": "工厂直销私人定制运动鞋", "商品描述": "不支持鉴定",
                                  **financial_info(profit=0)}))
            for item, title, info in (("keep", "甲", financial_info()), ("wrong", "书包", {}), ("missing", "丙", {})):
                session.add(MonitoringResult(owner_id=uuid.UUID(owner), task_id=uuid.UUID(selected["id"]), item_id=item,
                    product_info={"商品ID": item, "商品标题": title, "商品描述": "", **info}))
            for who, task in ((owner, unselected), (other, foreign)):
                item = "outside" if who == owner else "0"
                session.add(MonitoringResult(owner_id=uuid.UUID(who), task_id=uuid.UUID(task["id"]), item_id=item,
                    product_info={"商品ID": item, "商品标题": "工厂直销私人定制运动鞋"}))
        rule = {"target": "只要运动鞋", "min_profit": "100", "sales_minimums": {"7": 10, "30": 50}}
        flow.save_settings(owner, flow.Settings(all_tasks=False, task_keys=[selected["id"]], rules={selected["id"]: rule}), 0)
        async def begin():
            row = await flow.start(owner, str(uuid.uuid4()), "隔离审核员")
            await asyncio.gather(*list(jobs._tasks))
            return flow.get_run(owner, row["id"])
        run = asyncio.run(begin())
        assert run["status"] == "awaiting_keywords", run
        assert run["summary"]["products"] == 128 and run["summary"]["duplicate_products"] == 125
        preview = flow.preview(owner, run["id"], selected["id"], "私人定制", 2, 100)
        assert len(preview["items"]) == 25 and preview["total_items"] == 125
        assert preview["financial_counts"] == {"total": 125, "eligible": 125, "protected": 0, "pending": 0}
        run = flow.update_term(owner, run["id"], selected["id"], "私人定制", "confirm", [], run["revision"], preview["preview_token"], "隔离审核员")
        table = flow.libraries(owner, selected["id"])["table_id"]
        # 旧待审核批次在 PostgreSQL 中只重提关键词，原分组、词表和原始文件不改变。
        from src import product_cleaning_keyword_refresh as keyword_refresh
        legacy_snapshot = flow.working_snapshot(owner, run["id"])
        legacy_snapshot.pop("keyword_version")
        legacy_snapshot["tasks"][0]["terms"].append({**legacy_snapshot["tasks"][0]["terms"][0], "id": "old-fragment", "word": "厂直销私"})
        flow.write_payload(owner, run["id"], "snapshot.json", legacy_snapshot)
        jobs.patch(owner, run["id"], keyword_version=None)
        original_snapshot = (jobs.directory(owner, run["id"]) / "snapshot.json").read_bytes()
        async def refresh_legacy_keywords():
            await keyword_refresh.start(owner, run["id"], run["revision"], str(uuid.uuid4()))
            await asyncio.gather(*list(jobs._tasks))
            return flow.get_run(owner, run["id"])
        run = asyncio.run(refresh_legacy_keywords())
        assert run["keyword_refresh"]["status"] == "complete" and run["status"] == "awaiting_keywords", run
        assert flow.working_snapshot(owner, run["id"])["tasks"][0]["groups"] == legacy_snapshot["tasks"][0]["groups"]
        assert (jobs.directory(owner, run["id"]) / "snapshot.json").read_bytes() == original_snapshot
        assert "厂直销私" not in {row["word"] for row in flow.term_page(owner, run["id"], status="all")["items"]}
        assert flow.libraries(owner, selected["id"])["table_id"] == table
        with pytest.raises((FileNotFoundError, PermissionError)):
            flow.get_run(other, run["id"])
        with pytest.raises(FileNotFoundError):
            data_tables.download(other, table)
        async def proceed():
            await flow.continue_run(owner, run["id"], run["revision"], str(uuid.uuid4()))
            await asyncio.gather(*list(jobs._tasks))
            return flow.get_run(owner, run["id"])
        completed = asyncio.run(proceed())
        assert completed["status"] == "complete", completed
        assert completed["deletion"]["deleted_records"] == 126
        assert completed["deletion"]["by_reason"] == {"duplicate": 125, "irrelevant": 1}
        assert flow.result_page(owner, run["id"], "retained")["total_items"] == 1
        assert flow.result_page(owner, run["id"], "pending")["total_items"] == 1
        with storage.get_session() as session:
            assert session.query(MonitoringResult).filter(MonitoringResult.owner_id == owner).count() == 3
            assert session.query(MonitoringResult).filter(MonitoringResult.owner_id == other).count() == 1
            for index in range(6):
                session.add(MonitoringResult(owner_id=uuid.UUID(owner), task_id=uuid.UUID(selected["id"]), item_id="new-" + str(index),
                    product_info={"商品ID": "new-" + str(index), "商品标题": "专属假货短语现货", "商品描述": "中文共同说明",
                                  **(financial_info(profit=0 if index < 4 else 10000) if index < 5 else
                                     {comparison.STATE_KEY: {"status": "manual"}})}))
            for who, task in ((owner, unselected), (other, foreign)):
                item = "outside-new" if who == owner else "new-0"
                session.add(MonitoringResult(owner_id=uuid.UUID(who), task_id=uuid.UUID(task["id"]), item_id=item,
                    product_info={"商品ID": item, "商品标题": "专属假货短语现货"}))
        keyword_run = asyncio.run(begin())
        assert keyword_run["status"] == "awaiting_keywords"
        calls_before = len(model)
        original_archive = flow.archive_and_export
        def change_financial_after_archive(who, identity, *args):
            original_archive(who, identity, *args)
            with storage.get_session() as session:
                for row in session.query(MonitoringResult).filter(MonitoringResult.owner_id == owner,
                        MonitoringResult.item_id.in_(["new-1", "new-2"])).all():
                    row.product_info = {**row.product_info, **(financial_info() if row.item_id == "new-1" else
                        {comparison.STATE_KEY: {"status": "manual"}})}
        monkeypatch.setattr(flow, "archive_and_export", change_financial_after_archive)
        async def instant():
            operation = await keywords.start(owner, keyword_run["id"], selected["id"], "专属假货短语", keyword_run["revision"], str(uuid.uuid4()), "隔离审核员")
            await asyncio.gather(*list(jobs._tasks))
            return keywords.get_operation(owner, keyword_run["id"], operation["id"])
        operation = asyncio.run(instant())
        assert operation["status"] == "complete" and operation["deletion"]["deleted_records"] == 2, operation
        assert operation["summary"]["financial_counts"] == {"total": 6, "eligible": 4, "protected": 1, "pending": 1}
        assert {entry["financial"]["status"] for entry in operation["deletion"]["financial_protections"].values()} == {"passed", "unknown"}
        assert not operation["deletion"]["errors"]
        monkeypatch.setattr(flow, "archive_and_export", original_archive)
        assert len(model) == calls_before
        assert flow.get_run(owner, keyword_run["id"])["status"] == "awaiting_keywords"
        assert flow.result_page(owner, keyword_run["id"], "deleted")["total_items"] == 2
        with pytest.raises((FileNotFoundError, PermissionError)):
            keywords.get_operation(other, keyword_run["id"], operation["id"])
        with storage.get_session() as session:
            assert session.query(MonitoringResult).filter(MonitoringResult.owner_id == owner).count() == 8
            assert session.query(MonitoringResult).filter(MonitoringResult.owner_id == other).count() == 2
        flow.cancel(owner, keyword_run["id"])
        with storage.get_session() as session:
            session.get(Task, uuid.UUID(selected["id"])).task_name = "更名后的鞋子任务"
        # 新适配器模拟服务重启，使用同一用户隔离状态与稳定任务身份。
        storage = PostgresAdapter(url); storage.base_path = tmp_path; adapters.append(storage)
        assert keywords.get_operation(owner, keyword_run["id"], operation["id"])["deletion"]["deleted_records"] == 2
        assert flow.get_run(owner, run["id"])["deletion"]["deleted_records"] == 126
        assert flow.libraries(owner, selected["id"])["items"][0]["hit_count"] == 125
        next_run = asyncio.run(begin())
        if next_run["status"] == "awaiting_keywords":
            async def finish_next():
                await flow.continue_run(owner, next_run["id"], next_run["revision"], str(uuid.uuid4()))
                await asyncio.gather(*list(jobs._tasks))
                return flow.get_run(owner, next_run["id"])
            next_run = asyncio.run(finish_next())
        assert next_run["status"] == "complete", next_run
        assert flow.libraries(owner, selected["id"])["table_id"] == table
        assert reports.library_versions(owner, selected["id"])[0]["task_name"] == "更名后的鞋子任务"
        assert not flow.history(other)["items"]
        assert not data_tables.list_tables(other, "product_cleaning", "", "", None, None, 1, 100)["items"]
        # 完成后的待补全商品由用户明确选择删除；仍先归档，并保留其他任务/用户。
        pending_rows = flow.result_page(owner, next_run["id"], "pending")["items"]
        assert pending_rows
        # 旧批次完成后，后台状态/文案已更新，必须先按当前记录预览再固定待删版本。
        first_pending = pending_rows[0]["item_id"]
        with storage.get_session() as session:
            for record in session.query(MonitoringResult).filter(MonitoringResult.owner_id == owner,
                    MonitoringResult.task_id == selected["id"], MonitoringResult.item_id.in_([row["item_id"] for row in pending_rows])).all():
                record.product_info = {**record.product_info, "商品描述": "旧分析后补充的当前描述", "人工状态更新": "当前预览版本"}
            # PostgreSQL 每用户每商品唯一；新增商品使用独立 ID，验证不会纳入旧批次。
            session.add(MonitoringResult(owner_id=uuid.UUID(owner), task_id=uuid.UUID(selected["id"]), item_id="post-analysis-only",
                product_info={"商品ID": "post-analysis-only", "商品标题": "分析后新增商品，不属于本轮删除"}))
        chosen = {"task_key": selected["id"], "selected_ids": [], "all_matching": True,
                  "excluded_ids": [], "expected_revision": next_run["revision"]}
        checked = pending.preview(owner, next_run["id"], **chosen)
        assert checked["changed_products"] == len(pending_rows)
        assert all(row["description"] == "旧分析后补充的当前描述" for row in checked["items"])
        async def delete_pending():
            operation = await pending.start(owner, next_run["id"], **chosen, preview_token=checked["preview_token"],
                                             request_id=str(uuid.uuid4()), actor="隔离人工审核员")
            await asyncio.gather(*list(jobs._tasks))
            return pending.get_operation(owner, next_run["id"], operation["id"])
        manual = asyncio.run(delete_pending())
        assert manual["status"] == "complete", manual
        assert manual["deletion"]["deleted_records"] == checked["records"]
        archive = flow.read_payload(owner, manual["id"], "deletion-archive.json")
        assert all(ref["record"]["商品信息"].get("人工状态更新") == "当前预览版本" for ref in archive["raw_records"])
        assert flow.result_page(owner, next_run["id"], "pending")["total_items"] == 0
        # 同步仅追加，运行中的稳定任务保留开关；状态回写、并发追加均不能覆盖新词。
        from concurrent.futures import ThreadPoolExecutor
        from src import duplicate_review_tasks as task_words
        from src import product_cleaning_exclusions as exclusions
        with storage.get_session() as session:
            task = session.get(Task, uuid.UUID(selected["id"]))
            task.filters = {**(task.filters or {}), "is_running": True,
                            "exclude_keywords": ["原有词"], "exclude_keywords_enabled": False, "保留字段": 123}
        # 对上一轮已确认的词单独同步，不重新执行删除；重启后的稳定 ID 仍指向更名任务。
        jobs.patch(owner, operation["id"], sync_exclude_keywords=True, exclude_keyword_sync={"status": "applying"})
        assert exclusions.public_receipt(jobs.get_job(owner, operation["id"]))["status"] == "unknown"
        receipt = exclusions.synchronize(owner, keyword_run["id"], operation["id"], retry_id=str(uuid.uuid4()))
        assert receipt["status"] == "succeeded" and not receipt["enabled"] and receipt["running"]
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(task_words.append_preserving_switch, storage, owner, selected["id"], word) for word in ("并发甲", "并发乙")]
            futures.append(pool.submit(storage.save_task, {"task_name": "更名后的鞋子任务", "is_running": False, "process_pid": None}, owner))
            for future in futures:
                future.result()
        latest = storage.get_task_by_name("更名后的鞋子任务", owner)
        assert set(latest["exclude_keywords"]) == {"原有词", "专属假货短语", "并发甲", "并发乙"}
        assert latest["exclude_keywords_enabled"] is False and latest["保留字段"] == 123 and not latest["is_running"]
        assert not storage.get_task_by_name("鞋子任务", other).get("exclude_keywords")
        assert task_words.append_preserving_switch(storage, other, selected["id"], "越权词")["status"] == "conflict"
        assert flow.get_run(owner, next_run["id"])["summary"]["pending"] == 0
        with storage.get_session() as session:
            assert session.query(MonitoringResult).filter(MonitoringResult.owner_id == other).count() == 2
            assert session.query(MonitoringResult).filter(MonitoringResult.task_id == unselected["id"]).count() == 2
            assert session.query(MonitoringResult).filter(MonitoringResult.owner_id == owner,
                MonitoringResult.task_id == selected["id"], MonitoringResult.item_id == first_pending).count() == 0
            assert session.query(MonitoringResult).filter(MonitoringResult.owner_id == owner,
                MonitoringResult.task_id == selected["id"], MonitoringResult.item_id == "post-analysis-only").count() == 1
        with pytest.raises((FileNotFoundError, PermissionError)):
            pending.get_operation(other, next_run["id"], manual["id"])
        storage = PostgresAdapter(url); storage.base_path = tmp_path; adapters.append(storage)
        assert pending.get_operation(owner, next_run["id"], manual["id"])["deletion"] == manual["deletion"]
    finally:
        for adapter in adapters:
            adapter.engine.dispose()
        if started:
            command("pg_ctl", "-D", cluster, "-m", "fast", "-w", "stop")
