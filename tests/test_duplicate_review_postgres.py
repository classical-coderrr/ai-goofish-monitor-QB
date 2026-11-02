"""使用已有 PostgreSQL 二进制创建独立临时集群；从不读取部署 DSN。"""

import asyncio
import os
import socket
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from openpyxl import load_workbook

from src import duplicate_review as review
from src import duplicate_review_jobs as jobs
from src import duplicate_review_tasks as tasks
from src import duplicate_review_exports as exports
from src import dewu_comparison as comparison
from src import result_cleaning as cleaning
from src.storage.postgres_adapter import PostgresAdapter
from src.storage.models import User, MonitoringResult
from tests.test_product_organize_agent import model

ROOT = Path(__file__).resolve().parents[1]


def test_real_postgres_snapshot_review_library_append_and_owner_isolation(tmp_path, monkeypatch, model):
    binary = ROOT / ".tmp/dependencies/portable-pg/postgresql-17.11-3-windows-x64/bin"
    if sys.platform != "win32" or not (binary / "initdb.exe").is_file():
        pytest.skip("本机未缓存用于独立集群验收的 Windows PostgreSQL 二进制")
    cluster = tmp_path / "cluster"
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    flags = subprocess.CREATE_NO_WINDOW
    def command(name, *args):
        # Windows pg_ctl 的后代可能继承管道；使用普通文件避免等待管道 EOF 挂住验收。
        with (tmp_path / "commands.log").open("ab") as output:
            value = subprocess.run([str(binary / (name + ".exe")), *map(str, args)], stdout=output, stderr=output,
                                   env=environment, creationflags=flags, timeout=60)
        assert value.returncode == 0, f"{name} 执行失败，请查看隔离验收日志"
    command("initdb", "-D", cluster, "-U", "postgres", "-A", "trust", "--encoding=UTF8", "--no-locale")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    adapters = []
    started = False
    try:
        started = True
        command("pg_ctl", "-D", cluster, "-l", tmp_path / "postgres.log", "-o", f"-h 127.0.0.1 -p {port} -F", "-w", "start")
        url = f"postgresql+psycopg2://postgres@127.0.0.1:{port}/postgres"
        storage = PostgresAdapter(url)
        adapters.append(storage)
        storage.base_path = tmp_path
        storage.create_tables()
        monkeypatch.setenv("ENCRYPTION_MASTER_KEY", "duplicate-isolated-pg-cluster-test")
        for module in (cleaning, comparison):
            monkeypatch.setattr(module, "STORAGE_BACKEND", lambda: "postgres")
        for module in (jobs, tasks, cleaning, comparison):
            monkeypatch.setattr(module, "get_storage", lambda: storage)
        monkeypatch.setattr("src.storage.get_storage", lambda: storage)
        owner_a, owner_b = str(uuid.uuid4()), str(uuid.uuid4())
        with storage.get_session() as session:
            session.add_all([User(id=uuid.UUID(owner), username="隔离用户" + owner[:8], password_hash="isolated-no-login", role="operator") for owner in (owner_a, owner_b)])
        task = storage.save_task({"task_name": "隔离任务", "keyword": "鞋", "exclude_keywords": ["原词"], "custom": {"keep": True}}, owner_a)
        other_task = storage.save_task({"task_name": "隔离任务", "keyword": "鞋"}, owner_b)
        with storage.get_session() as session:
            for owner, task_id, count in ((owner_a, task["id"], 125), (owner_b, other_task["id"], 1)):
                for index in range(count):
                    session.add(MonitoringResult(owner_id=uuid.UUID(owner), task_id=uuid.UUID(task_id), item_id=str(index),
                        product_info={"商品ID": str(index), "商品标题": "共同标题工厂直销私人定制", "商品描述": "共同描述不支持鉴定",
                                      "商品链接": "https://example.test/item", "_result_cleaning_review": {"status": "approved"},
                                      comparison.STATE_KEY: {"status": "manual"}}))
        assert len(review.catalog(owner_a)) == 125 and len(review.catalog(owner_b)) == 1
        async def analyze():
            value = await jobs.start_job(owner_a, str(uuid.uuid4()), review.AnalysisOptions())
            await asyncio.gather(*list(jobs._tasks))
            return jobs.get_job(owner_a, value["id"])
        job = asyncio.run(analyze())
        assert job["status"] == "complete" and job["summary"]["grouped_documents"] == 125
        documents = review.catalog(owner_a)
        assert review.review_items(owner_a, "隔离审核人", documents[:3], "fake", "")["saved"] == 3
        assert all(row["review_reason"] == "" and row["review_status"] == "fake" for row in review.catalog(owner_a)[:3])
        # 两个独立连接同时合并不同扩展，确保商品写锁未丢失已存在的审核字段。
        ref = comparison.find_row(documents[0]["source"], documents[0]["item_id"], owner_a)
        def write(key):
            return comparison.mutate(ref, lambda info: info.update({key: True}) or True)
        with ThreadPoolExecutor(max_workers=2) as executor:
            assert all(executor.map(write, ["验收并发甲", "验收并发乙"]))
        updated = comparison.find_row(documents[0]["source"], documents[0]["item_id"], owner_a)["record"]["商品信息"]
        assert updated["验收并发甲"] and updated["验收并发乙"] and updated["_result_cleaning_review"]["status"] == "approved"
        assert updated[review.REVIEW_KEY]["reason"] == ""
        jobs.save_word(owner_a, "隔离审核人", "私人定制", "confirmed")
        value = tasks.preview(owner_a, ["私人定制"], [task["id"]])
        assert value["tasks"][0]["hit_count"] == 125
        assert tasks.apply(owner_a, value["id"])["results"][0]["status"] == "applied"
        latest = storage.get_task_by_name("隔离任务", owner_a)
        assert latest["exclude_keywords"] == ["原词", "私人定制"] and latest["custom"] == {"keep": True}
        assert storage.get_task_by_name("隔离任务", owner_b).get("exclude_keywords") is None
        output = exports.export(owner_a, job["id"], "groups")
        book = load_workbook(exports.download(owner_a, output["id"])[0])
        assert book.active.max_row == 126 and book.active["M2"].value is None
        book.close()
        from src import group_keywords as common, data_tables
        async def extract_groups():
            attempts = await asyncio.gather(*[jobs.start_job(owner_a, str(uuid.uuid4()), review.AnalysisOptions(), kind="group_keywords",
                                            parent=job["id"], selection=common.Selection(all_filtered=True)) for _ in range(2)], return_exceptions=True)
            assert sum(isinstance(value, dict) for value in attempts) == 1
            assert sum(isinstance(value, cleaning.CleaningConflict) for value in attempts) == 1
            value = next(value for value in attempts if isinstance(value, dict))
            await asyncio.gather(*list(jobs._tasks))
            assert jobs.get_job(owner_a, value["id"])["status"] == "complete"
            return value
        extracted = asyncio.run(extract_groups())
        shared_file = common.export(owner_a, extracted["id"])
        assert data_tables.preview(owner_a, shared_file["table_id"], 1)["rows"]
        assert {row["category"] for row in data_tables.list_tables(owner_a, "", "", "", None, None, 1, 20)["items"]} == {"group_keywords", "review_details"}
        # 重建适配器，验证新连接从加密存储读取，而非依赖进程内缓存。
        storage = PostgresAdapter(url)
        storage.base_path = tmp_path
        adapters.append(storage)
        assert jobs.library(owner_a)[0]["word"] == "私人定制"
        assert jobs.get_job(owner_a, job["id"])["status"] == "complete"
        assert jobs.library(owner_b) == []
        assert data_tables.list_tables(owner_b, "", "", "", None, None, 1, 20)["items"] == []
        with pytest.raises(FileNotFoundError):
            data_tables.preview(owner_b, shared_file["table_id"], 1)
        async def repeated_groups():
            with pytest.raises(cleaning.CleaningConflict):
                await jobs.start_job(owner_a, str(uuid.uuid4()), review.AnalysisOptions(), kind="group_keywords",
                                     parent=job["id"], selection=common.Selection(all_filtered=True))
        asyncio.run(repeated_groups())
        with pytest.raises(FileNotFoundError):
            jobs.get_job(owner_b, job["id"])
        with pytest.raises(FileNotFoundError):
            exports.download(owner_b, output["id"])
        # 新整理流程与旧永久提取锁独立，共用该隔离集群验证持久化及锁内合并。
        from src import product_organize as organize
        with storage.get_session() as session:
            for item, title in (("single-a", "独立球鞋可以提取原文"), ("single-b", "完全不同的奶粉")):
                session.add(MonitoringResult(owner_id=uuid.UUID(owner_a), task_id=uuid.UUID(task["id"]), item_id=item,
                    product_info={"商品ID": item, "商品标题": title, "商品描述": "", "商品链接": "https://example.test/" + item}))
        async def organize_batch():
            value = await jobs.start_job(owner_a, str(uuid.uuid4()), review.AnalysisOptions(), kind="organize")
            await asyncio.gather(*list(jobs._tasks))
            assert jobs.get_job(owner_a, value["id"])["status"] == "complete"
            return value
        organized = asyncio.run(organize_batch())
        assert organize.job_info(owner_a, organized["id"])["summary"]["single_count"] == 2
        singles = organize.single_page(owner_a, organized["id"], "all", 1, 20)["items"]
        def manual(row):
            return organize.save_single(owner_a, "隔离提词员", organized["id"], row["item_id"], "extracted", [row["title"]], row["text_fingerprint"], "")
        with ThreadPoolExecutor(max_workers=2) as executor:
            assert all(executor.map(manual, singles))
        organized_file = organize.export(owner_a, organized["id"])
        assert organize.export(owner_a, organized["id"])["id"] == organized_file["id"]
        storage = PostgresAdapter(url)
        storage.base_path = tmp_path
        adapters.append(storage)
        assert organize.job_info(owner_a, organized["id"])["summary"]["extracted"] == 2
        assert data_tables.list_tables(owner_a, "organize", "keyword_summary", "", None, None, 1, 20)["total_items"] == 1
        assert organize.history(owner_b, 1, 20)["total_items"] == 0
        with pytest.raises(FileNotFoundError):
            organize.load(owner_b, organized["id"])
        with pytest.raises(FileNotFoundError):
            data_tables.preview(owner_b, organized_file["table_id"], 1)
        with storage.get_session() as session:
            changed = session.query(MonitoringResult).filter(MonitoringResult.owner_id == uuid.UUID(owner_a), MonitoringResult.item_id == "single-a").one()
            changed.product_info = {**changed.product_info, "商品描述": "改变后要重新处理"}
        reanalyzed = asyncio.run(organize_batch())
        assert organize.job_info(owner_a, reanalyzed["id"])["summary"]["pending"] == 1
        assert organize.job_info(owner_a, reanalyzed["id"])["summary"]["extracted"] == 1
        assert exports.download(owner_a, organized_file["id"])[0].exists()
        from src import product_organize_deletion as deletion
        def delete_selected(kind, status='all'):
            selected = {'kind': kind, 'all_filtered': True, 'ids': [], 'exclude_ids': [], 'status': status,
                        'expected_version': organize.job_info(owner_a, reanalyzed['id'])['summary']['version']}
            prepared = deletion.preview(owner_a, '隔离删除员', reanalyzed['id'], str(uuid.uuid4()), selected)
            result = deletion.execute(owner_a, reanalyzed['id'], prepared['id'], '隔离删除员')
            assert not result['errors']
            assert deletion.execute(owner_a, reanalyzed['id'], prepared['id'], '隔离删除员') == result
            return result
        assert delete_selected('singles', 'pending')['deleted_records'] == 1
        assert delete_selected('groups')['deleted_records'] == 125
        assert len(review.catalog(owner_a)) == 1 and len(review.catalog(owner_b)) == 1
        storage = PostgresAdapter(url)
        storage.base_path = tmp_path
        adapters.append(storage)
        assert organize.job_info(owner_a, reanalyzed['id'])['summary']['deleted_documents'] == 126
        assert organize.group_page(owner_a, reanalyzed['id'], 1, 10)['total_items'] == 0
        with pytest.raises(FileNotFoundError):
            deletion.preview(owner_b, '无权限用户', reanalyzed['id'], str(uuid.uuid4()), {'kind': 'groups', 'all_filtered': True,
                'ids': [], 'exclude_ids': [], 'status': 'all', 'expected_version': 0})
        assert exports.download(owner_a, organized_file["id"])[0].exists()
        # Agent 同样使用既有加密行和文件索引；删除只影响当前用户和已归档来源。
        from src import product_organize_agent as agent, product_organize_agent_reports as agent_reports
        from src.web import auth
        from src.storage.models import UserGroup, UserGroupMember, GroupPermission
        group_id = uuid.uuid4()
        with storage.get_session() as session:
            session.add(UserGroup(id=group_id, code="agent_isolated_test", name="隔离 Agent 权限"))
            session.flush()
            session.add(UserGroupMember(user_id=uuid.UUID(owner_a), group_id=group_id))
            session.add_all([GroupPermission(group_id=group_id, category=category, enabled=True) for category in ("results", "tasks")])
        monkeypatch.setattr(auth, "is_multi_user_mode", lambda: True)
        monkeypatch.setattr(auth, "get_storage", lambda: storage)
        assert agent.allowed(owner_a)
        with storage.get_session() as session:
            session.get(User, uuid.UUID(owner_b)).is_active = False
        assert not agent.allowed(owner_b)
        with storage.get_session() as session:
            for item, title in (("agent-1", "工厂直销专业定制鞋"), ("agent-2", "工厂直销专业定制鞋"),
                                ("agent-3", "书包拉链防雨背负系统"), ("agent-4", "耐克篮球鞋独立个体")):
                session.add(MonitoringResult(owner_id=uuid.UUID(owner_a), task_id=uuid.UUID(task["id"]), item_id=item,
                    product_info={"商品ID": item, "商品标题": title, "商品描述": "", "商品链接": "https://example.test/" + item}))
        agent.save_settings(owner_a, agent.Settings(all_tasks=False, task_keys=[task["id"]], goals={task["id"]: "只要运动鞋"}), 0)
        async def agent_run():
            record = await agent.start(owner_a, str(uuid.uuid4()), "隔离 Agent 验收")
            await asyncio.gather(*list(jobs._tasks))
            return agent.get_run(owner_a, record["id"])
        automated = asyncio.run(agent_run())
        assert automated["status"] == "complete", automated
        assert automated["deletion"]["deleted_records"] == 3
        assert len(review.catalog(owner_a)) == 2 and len(review.catalog(owner_b)) == 1
        storage = PostgresAdapter(url)
        storage.base_path = tmp_path
        adapters.append(storage)
        assert agent.get_run(owner_a, automated["id"])["status"] == "complete"
        assert agent.state(owner_a)["cache"]
        assert agent_reports.load_archive(owner_a, automated["id"])["raw_records"]
        assert data_tables.list_tables(owner_a, "organize", "agent_summary", "", None, None, 1, 20)["total_items"] == 1
        assert agent.history(owner_b, 1, 20)["total_items"] == 0
        with pytest.raises(FileNotFoundError):
            agent.get_run(owner_b, automated["id"])
    finally:
        for adapter in adapters:
            adapter.engine.dispose()
        if started and (cluster / "postmaster.pid").exists():
            command("pg_ctl", "-D", cluster, "-w", "-m", "fast", "stop")
