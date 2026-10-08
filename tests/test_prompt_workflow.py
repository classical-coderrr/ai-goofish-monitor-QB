"""真实调度与文件行为验收，模型与用户业务数据均为模拟。"""

import asyncio
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

from src.prompt_workflow import (
    REQUIRED_FIELDS, WorkflowError, WorkflowManager, WorkflowStore, WorkflowStoreError,
    default_definition, graph_problems, normalize_definition, parse_agent_output, validate_final_prompt,
)
from src.workflow_application import WorkflowApplyConflict, apply_to_task, select_task, task_target

ROOT = Path(__file__).resolve().parents[1]
TEMP = ROOT / ".tmp" / "prompt-workflow" / "20261008" / "tests"


def valid_prompt():
    return """你是商品分析专家，请按购买需求核验证据。
### 评估维度权重分配表
| 维度 | 权重 | 说明 |
| --- | --- | --- |
| 核心质量 | 30% | 验证产品质量 |
| 用户实际需求与产品描述偏差 | 28% | 硬要求 |
| 证据可信度 | 22% | 实拍证据 |
| 基础保障 | 20% | 交易保障 |
### 权重应用规则
高权重维度FAIL时NOT_RECOMMENDED，证据不足时WARNING并要求补证。
### 输出格式
""" + json.dumps({**{key: "示例" for key in REQUIRED_FIELDS if key != "seller_type"}, "criteria_analysis": {"seller_type": {"status": "PASS"}}}, ensure_ascii=False)


def fixture_record():
    return {"id": str(uuid.uuid4()), "status": "completed", "result": valid_prompt(), "description": "全新卫衣，红色吊牌", "reference_name": "base_prompt.txt"}


def parallel_definition():
    definition = default_definition()
    definition["edges"] = [
        {"source": "input", "target": "requirements"}, {"source": "input", "target": "rules"},
        {"source": "requirements", "target": "writer"}, {"source": "rules", "target": "writer"},
        {"source": "writer", "target": "reviewer"}, {"source": "reviewer", "target": "output"},
    ]
    return definition


class FakeRuntime:
    model_info = {"provider": "fixture", "name": "模拟模型"}

    def __init__(self, delay=0.01, fail=None, invalid=False):
        self.calls, self.finished = [], []
        self.active, self.peak, self.cancelled = 0, 0, 0
        self.delay, self.fail, self.invalid, self.closed = delay, fail, invalid, False

    async def generate(self, prompt):
        name = prompt.split("“", 1)[1].split("”", 1)[0]
        self.calls.append((name, prompt))
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
            if name == self.fail:
                raise RuntimeError("fixture-secret-never-exposed")
            self.finished.append(name)
            return 'malformed fixture output' if self.invalid else json.dumps({"summary": "已完成 " + name, "artifact": valid_prompt()}, ensure_ascii=False)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.active -= 1

    async def close(self):
        self.closed = True


class GraphTests(unittest.TestCase):
    def test_default_and_parallel_graphs_are_valid(self):
        for definition in (default_definition(), parallel_definition()):
            self.assertEqual(graph_problems(normalize_definition(definition)), [])

    def test_cycles_duplicate_edges_and_disconnected_nodes_are_located(self):
        definition = default_definition()
        definition["edges"].append({"source": "writer", "target": "requirements"})
        self.assertTrue(any("循环" in issue["message"] and "writer" in issue["node_ids"] for issue in graph_problems(definition)))
        definition = default_definition()
        definition["edges"].append(copy.deepcopy(definition["edges"][0]))
        self.assertTrue(any("重复" in issue["message"] for issue in graph_problems(definition)))
        definition = default_definition()
        definition["edges"] = definition["edges"][1:]
        self.assertTrue(any("requirements" in issue["node_ids"] for issue in graph_problems(definition)))

    def test_limits_and_untrusted_node_ids(self):
        for change in ({"id": '<script>'}, {"position": {"x": float('nan'), "y": 0}}, {"instructions": ""}):
            definition = default_definition()
            definition["nodes"][1].update(change)
            with self.assertRaises(WorkflowError):
                normalize_definition(definition)

    def test_final_prompt_weight_and_schema_validation(self):
        self.assertEqual(validate_final_prompt(valid_prompt()), [])
        declared_total = valid_prompt().replace(
            "### 权重应用规则",
            "| 合计 | 100% | 校验项，不计入各维度合计。 |\n### 权重应用规则",
        )
        self.assertEqual(validate_final_prompt(declared_total), [])
        self.assertTrue(validate_final_prompt(declared_total.replace("| 合计 | 100%", "| 合计 | 99%")))
        self.assertTrue(validate_final_prompt(valid_prompt().replace("30%", "55%")))
        self.assertTrue(validate_final_prompt(valid_prompt().replace('"visual_summary":', '"unknown":')))
        self.assertTrue(validate_final_prompt(valid_prompt() + " {{CRITERIA_SECTION}}"))
        self.assertTrue(validate_final_prompt(valid_prompt().replace("30%", "30% - 35%")))

    def test_agent_output_duplicate_fields_and_empty_outputs(self):
        for text in ('{"summary":"a","summary":"b","artifact":"c"}', '{"summary":"a","artifact":""}', '{} {}'):
            with self.assertRaises(WorkflowError):
                parse_agent_output(text)

    def test_agent_multiline_markdown_artifact_is_preserved(self):
        output = parse_agent_output('{"summary":"规则完成","artifact":"第一条\n第二条\t补充"}')
        self.assertEqual(output["artifact"], "第一条\n第二条\t补充")
        with self.assertRaises(WorkflowError):
            parse_agent_output('{"summary":"规则完成","artifact":"控制字符\x01"}')


class ManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        TEMP.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=TEMP)
        self.store = WorkflowStore(Path(self.temp.name) / "state" / "prompt_workflows")
        self.manager = WorkflowManager(self.store)
        await self.manager.startup()

    async def asyncTearDown(self):
        await self.manager.shutdown()
        self.temp.cleanup()

    async def run_fixture(self, runtime, definition=None):
        record = await self.manager.start("owner-A", definition or default_definition(), "必须全新卫衣", "base_prompt.txt", "参考文本", lambda: runtime)
        identity = record["id"]
        task = self.manager.tasks.get(identity)
        if task:
            await task
        return self.store.read("owner-A", "runs", identity)

    async def test_four_real_calls_snapshot_and_complete_output(self):
        runtime = FakeRuntime()
        definition = default_definition()
        record = await self.manager.start("owner-A", definition, "必须全新卫衣", "base_prompt.txt", "参考文本", lambda: runtime)
        definition["nodes"][1]["instructions"] = "changed outside snapshot"
        task = self.manager.tasks[record["id"]]
        await task
        record = self.store.read("owner-A", "runs", record["id"])
        self.assertEqual(record["status"], "completed")
        self.assertEqual(len(runtime.calls), 4)
        self.assertEqual(runtime.peak, 1)
        self.assertEqual(record["result"], valid_prompt())
        self.assertNotIn("changed outside snapshot", runtime.calls[0][1])
        self.assertTrue(runtime.closed)
        self.assertGreater(record["revision"], 10)
        self.assertTrue(record["node_runs"]["writer"]["input"])

    async def test_parallel_branches_join_only_after_both_outputs(self):
        runtime = FakeRuntime()
        barrier, entrants = asyncio.Event(), []
        generate = runtime.generate
        async def synchronized_generate(prompt):
            if any(f'“{name}”Agent' in prompt for name in ("需求解析", "规则与权重设计")):
                entrants.append(prompt)
                if len(entrants) == 2:
                    barrier.set()
                await asyncio.wait_for(barrier.wait(), timeout=5)
            return await generate(prompt)
        runtime.generate = synchronized_generate
        record = await self.run_fixture(runtime, parallel_definition())
        self.assertEqual(record["status"], "completed")
        self.assertEqual(runtime.peak, 2)
        writer = next(prompt for name, prompt in runtime.calls if name == "提示词编写")
        self.assertIn('"节点": "需求解析"', writer)
        self.assertIn('"节点": "规则与权重设计"', writer)

    async def test_single_user_admission_and_owner_isolation(self):
        runtime = FakeRuntime(delay=5)
        record = await self.manager.start("owner-A", default_definition(), "需求", "base_prompt.txt", "参考", lambda: runtime)
        with self.assertRaises(WorkflowError):
            await self.manager.start("owner-A", default_definition(), "需求", "base_prompt.txt", "参考", lambda: FakeRuntime())
        with self.assertRaises(FileNotFoundError):
            self.store.read("owner-B", "runs", record["id"])
        await self.manager.cancel("owner-A", record["id"])
        self.assertEqual(self.store.read("owner-A", "runs", record["id"])["status"], "cancelled")

    async def test_cancellation_retains_completed_nodes(self):
        runtime = FakeRuntime(delay=0.02)
        record = await self.manager.start("owner-A", default_definition(), "需求", "base_prompt.txt", "参考", lambda: runtime)
        while self.manager.records[record["id"]]["node_runs"]["requirements"]["status"] != "completed":
            await asyncio.sleep(0.005)
        runtime.delay = 5
        await asyncio.sleep(0.03)
        await self.manager.cancel("owner-A", record["id"])
        saved = self.store.read("owner-A", "runs", record["id"])
        self.assertEqual(saved["status"], "cancelled")
        self.assertEqual(saved["node_runs"]["requirements"]["status"], "completed")
        self.assertTrue(saved["node_runs"]["requirements"]["artifact"])
        self.assertTrue(runtime.closed)

    async def test_failure_cancels_peer_and_never_exposes_exception_secrets(self):
        runtime = FakeRuntime(fail="需求解析")
        saved = await self.run_fixture(runtime, parallel_definition())
        self.assertEqual(saved["status"], "failed")
        self.assertNotIn("fixture-secret", json.dumps(saved))
        self.assertFalse(any(name == "提示词编写" for name, _ in runtime.calls))

    async def test_invalid_output_retained_and_cannot_produce_result(self):
        saved = await self.run_fixture(FakeRuntime(invalid=True))
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["node_runs"]["requirements"]["raw_output"], "malformed fixture output")
        self.assertEqual(saved["result"], "")

    async def test_timeout_and_failed_validation_stop_run(self):
        with patch("src.prompt_workflow.NODE_TIMEOUT", 0.01):
            saved = await self.run_fixture(FakeRuntime(delay=1))
        self.assertEqual(saved["status"], "failed")
        self.assertIn("15分钟", saved["error"])
        runtime = FakeRuntime()
        async def invalid_prompt(_):
            return json.dumps({"summary": "fixture", "artifact": valid_prompt().replace("30%", "31%")})
        runtime.generate = invalid_prompt
        saved = await self.run_fixture(runtime)
        self.assertEqual(saved["node_runs"]["output"]["status"], "failed")
        self.assertEqual(saved["result"], "")

    async def test_restart_recovers_history_and_preserves_completed_results(self):
        record = {"id": str(uuid.uuid4()), "status": "running", "revision": 1, "node_runs": {"a": {"status": "completed", "artifact": "done"}, "b": {"status": "running"}}, "events": []}
        self.store.write("owner-A", "runs", record)
        self.store.recover()
        saved = self.store.read("owner-A", "runs", record["id"])
        self.assertEqual(saved["status"], "interrupted")
        self.assertEqual(saved["node_runs"]["a"]["artifact"], "done")
        self.assertEqual(saved["node_runs"]["b"]["status"], "cancelled")

    async def test_service_shutdown_interruption_and_exclusive_startup(self):
        another = WorkflowManager(self.store)
        with self.assertRaises(Exception):
            await another.startup()
        runtime = FakeRuntime(delay=5)
        record = await self.manager.start("owner-A", default_definition(), "需求", "base_prompt.txt", "参考", lambda: runtime)
        await self.manager.shutdown()
        saved = self.store.read("owner-A", "runs", record["id"])
        self.assertEqual(saved["status"], "interrupted")
        self.assertTrue(runtime.closed)

    async def test_atomic_write_failure_preserves_previous_record(self):
        record = {"id": str(uuid.uuid4()), "name": "原始"}
        self.store.write("owner-A", "definitions", record)
        with patch("src.prompt_workflow.os.replace", side_effect=OSError("fixture disk failure")):
            with self.assertRaises(WorkflowStoreError):
                self.store.write("owner-A", "definitions", {**record, "name": "新的"})
        self.assertEqual(self.store.read("owner-A", "definitions", record["id"])["name"], "原始")
        self.assertFalse(list(Path(self.temp.name).rglob("*.pending")))

    async def test_invalid_record_ids_and_link_paths_are_rejected(self):
        with self.assertRaises(WorkflowError):
            self.store.read("owner-A", "runs", "../other")
        path = self.store._path("owner-A", "runs", str(uuid.uuid4()))
        path.parent.mkdir(parents=True)
        try:
            path.symlink_to(Path(self.temp.name) / "other.json")
        except OSError:
            self.skipTest("当前Windows账号无符号链接创建权限")
        with self.assertRaises(ValueError):
            self.store.read("owner-A", "runs", path.stem)


class ApplicationTests(unittest.TestCase):
    def setUp(self):
        TEMP.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=TEMP)
        self.root = Path(self.temp.name)
        self.task = {"task_name": "卫衣", "stable_task_id": str(uuid.uuid4()), "description": "旧需求", "ai_prompt_base_file": "prompts/base_prompt.txt", "ai_prompt_criteria_file": "criteria/original.txt", "enabled": True, "is_running": False, "generating_ai_criteria": False}
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps([self.task], ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def resolve(self, filename, **kwargs):
        path = self.root / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def test_apply_after_reorder_updates_only_matching_stable_task(self):
        tasks = [{**self.task, "task_name": "其他", "stable_task_id": str(uuid.uuid4())}, self.task]
        self.config.write_text(json.dumps(tasks), encoding="utf-8")
        result = apply_to_task(fixture_record(), task_target(self.task), owner_id=None, storage=None, backend="local", config_path=self.config, path_resolver=self.resolve)
        saved = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(saved[0]["description"], "旧需求")
        self.assertEqual(saved[1]["description"], "全新卫衣，红色吊牌")
        self.assertEqual((self.root / result["ai_prompt_criteria_file"]).read_text(encoding="utf-8"), valid_prompt())

    def test_legacy_name_and_conflict_checks(self):
        legacy = {key: value for key, value in self.task.items() if key != "stable_task_id"}
        self.assertEqual(select_task([legacy], task_target(legacy)), legacy)
        for change in ({"is_running": True}, {"generating_ai_criteria": True}, {"description": "modified"}):
            with self.assertRaises(WorkflowApplyConflict):
                select_task([{**self.task, **change}], task_target(self.task))
        with self.assertRaises(WorkflowApplyConflict):
            select_task([], task_target(self.task))

    def test_failed_criteria_write_preserves_task(self):
        with patch("src.workflow_application.os.replace", side_effect=OSError("fixture disk")):
            with self.assertRaises(RuntimeError):
                apply_to_task(fixture_record(), task_target(self.task), owner_id=None, storage=None, backend="local", config_path=self.config, path_resolver=self.resolve)
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8")), [self.task])

    def test_postgres_application_locks_owner_row_and_updates_without_model(self):
        from contextlib import contextmanager
        from types import SimpleNamespace
        row = SimpleNamespace(**self.task, id=uuid.UUID(self.task["stable_task_id"]))
        class Query:
            def __init__(self): self.filters, self.locked = [], False
            def filter(self, condition): self.filters.append(str(condition)); return self
            def with_for_update(self): self.locked = True; return self
            def all(self): return [row]
        query = Query()
        session = SimpleNamespace(query=lambda _: query, flush=lambda: None)
        class Storage:
            @contextmanager
            def get_session(self): yield session
            def _to_dict(self, item): return {**item.__dict__, "id": str(item.id)}
        result = apply_to_task(fixture_record(), task_target(self.task), owner_id=str(uuid.uuid4()), storage=Storage(), backend="postgres", path_resolver=self.resolve)
        self.assertTrue(query.locked)
        self.assertTrue(any("owner_id" in expression for expression in query.filters))
        self.assertEqual(row.ai_prompt_criteria_file, result["ai_prompt_criteria_file"])


if __name__ == "__main__":
    unittest.main()
