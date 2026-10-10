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
    agent_response_schema, apparel_requirement_gaps, build_agent_input, default_definition, graph_problems, normalize_definition, parse_agent_output, validate_final_prompt,
)
from src.workflow_application import WorkflowApplyConflict, apply_to_task, select_task, task_target

ROOT = Path(__file__).resolve().parents[1]
TEMP = ROOT / ".tmp" / "prompt-workflow" / "agent-prompt-templates" / "unit"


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
    # Keep this fixture as a saved legacy four-stage graph. Vision is optional unless images are attached.
    definition["nodes"] = [node for node in definition["nodes"] if node["id"] != "vision"]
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

    def test_full_agent_prompt_template_variables_and_legacy_definition(self):
        definition = default_definition()
        node = definition["nodes"][1]
        node["prompt_template"] = "Agent={{agent_name}}\n目标={{instructions}}\n上下文={{context_json}}\n返回={{return_format}}"
        normalized = normalize_definition(definition)
        self.assertEqual(normalized["nodes"][1]["prompt_stage"], "requirements")
        self.assertEqual(normalized["nodes"][1]["prompt_template_id"], "builtin:requirements")
        record = {
            "description": "Mardi 全新，红色吊牌",
            "reference_text": "参考模板正文",
            "weight_rules": "测试权重规则",
            "node_runs": {"input": {"name": "购买需求", "artifact": "Mardi 全新，红色吊牌"}},
        }
        prompt = build_agent_input(normalized["nodes"][1], record, ["input"])
        self.assertIn("Agent=需求解析", prompt)
        self.assertIn("目标=合并用户原话", prompt)
        self.assertIn("参考模板正文", prompt)
        self.assertIn('"action":"complete|ask_user"', prompt)

        legacy_node = {key: value for key, value in normalized["nodes"][1].items() if key not in {"prompt_template", "prompt_template_id", "prompt_stage"}}
        legacy_prompt = build_agent_input(legacy_node, record, ["input"])
        self.assertIn("【执行指令】", legacy_prompt)
        self.assertIn("购买需求", legacy_prompt)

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
        self.assertEqual(output["action"], "complete")
        asked = parse_agent_output(json.dumps({
            "action": "ask_user", "summary": "需要预算信息", "artifact": "当前需求解析草稿", "issues": [],
            "questions": [{"field_key": "budget", "question": "预算是多少？", "reason": "影响价格筛选。", "options": [], "allow_unlimited": True, "allow_unknown": True}],
        }, ensure_ascii=False))
        self.assertEqual(asked["action"], "ask_user")
        self.assertTrue(asked["questions"][0]["allow_unlimited"])
        with self.assertRaises(WorkflowError):
            parse_agent_output('{"summary":"规则完成","artifact":"控制字符\x01"}')

    def test_known_extra_braces_recover_without_dropping_protocol_fields(self):
        expected = {"action": "complete", "summary": "完成", "artifact": '完整提示词\n示例：{"reason":"待核验"}', "questions": [], "issues": [{"field_key": "budget", "kind": "unknown", "message": "未确定预算"}], "stage_data": {}}
        valid = json.dumps(expected, ensure_ascii=False)
        head = json.dumps({key: expected[key] for key in ("action", "summary", "artifact")}, ensure_ascii=False)
        tail = json.dumps({key: expected[key] for key in ("questions", "issues", "stage_data")}, ensure_ascii=False)
        # 复现真实编写阶段：artifact后提前结束外层对象，后面还有协议字段。
        malformed = head + "," + tail[1:]
        for raw in (valid + "}", malformed):
            repairs = []
            self.assertEqual(parse_agent_output(raw, stage="writer", repairs=repairs), expected)
            self.assertEqual(len(repairs), 1)
        for raw in (valid + "{}", valid + "}}", valid + " extra", head + ',"summary":"覆盖原值"}', valid[:-1]):
            with self.assertRaises(WorkflowError):
                parse_agent_output(raw, stage="writer")

    def test_structured_artifact_recovery_preserves_data_and_refuses_conflicts(self):
        requirements = [{"id": "size", "name": "尺码", "value": "均码", "importance": "required", "source": "user_text", "source_refs": [], "confirmation": "confirmed"}]
        output = {"action": "complete", "summary": "已提取需求", "artifact": {"requirements": requirements}, "questions": [], "issues": [], "stage_data": {"requirements": requirements}}
        repairs = []
        result = parse_agent_output(json.dumps(output, ensure_ascii=False) + "}", stage="requirements", repairs=repairs)
        self.assertEqual(json.loads(result["artifact"]), output["artifact"])
        self.assertEqual(result["stage_data"], output["stage_data"])
        self.assertEqual(len(repairs), 2)
        with self.assertRaisesRegex(WorkflowError, "artifact必须"):
            parse_agent_output(json.dumps(output, ensure_ascii=False), stage="writer")
        output["stage_data"]["requirements"] = [{**requirements[0], "value": "M码"}]
        with self.assertRaisesRegex(WorkflowError, "不一致"):
            parse_agent_output(json.dumps(output, ensure_ascii=False), stage="requirements")

    def test_output_errors_identify_field_or_json_location(self):
        for raw, expected in (("not json", "JSON格式错误"), ('{"summary":"a","artifact":null}', "artifact必须"), ('{"summary":"","artifact":"a"}', "summary必须"), ('{"summary":"a","artifact":"b","summary":"c"}', "重复字段")):
            with self.subTest(raw=raw), self.assertRaisesRegex(WorkflowError, expected):
                parse_agent_output(raw)

    def test_stage_schema_has_strict_objects_and_distinct_stage_data(self):
        def check(schema):
            if schema.get("type") == "object":
                self.assertFalse(schema["additionalProperties"])
                self.assertEqual(set(schema["required"]), set(schema["properties"]))
                for child in schema["properties"].values():
                    check(child)
            if schema.get("type") == "array":
                check(schema["items"])
        for stage in ("vision", "requirements", "rules", "writer", "reviewer", "custom"):
            schema = agent_response_schema(stage)
            check(schema)
            self.assertEqual(schema["properties"]["artifact"]["type"], "string")
        self.assertIn("requirements", agent_response_schema("requirements")["properties"]["stage_data"]["properties"])
        self.assertIn("observations", agent_response_schema("vision")["properties"]["stage_data"]["properties"])
        self.assertEqual(agent_response_schema("writer")["properties"]["stage_data"]["properties"], {})

    def test_apparel_gap_detection_asks_only_missing_filter_fields(self):
        description = "mardi卫衣全新，图片必须带红色吊牌"
        self.assertEqual([item["field_key"] for item in apparel_requirement_gaps(description)], ["budget", "size"])
        answers = [{"field_key": "budget", "answer_type": "unlimited"}, {"field_key": "size", "answer_type": "unknown"}]
        self.assertEqual(apparel_requirement_gaps(description, answers), [])
        complete = "Mardi卫衣，全新，预算150-230元，M码，图片要有红色吊牌"
        self.assertEqual(apparel_requirement_gaps(complete), [])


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
        record = await self.manager.start("owner-A", definition or default_definition(), "必须全新卫衣，预算不限，尺码不限", "base_prompt.txt", "参考文本", lambda: runtime)
        identity = record["id"]
        task = self.manager.tasks.get(identity)
        if task:
            await task
        return self.store.read("owner-A", "runs", identity)

    async def test_four_real_calls_snapshot_and_complete_output(self):
        runtime = FakeRuntime()
        definition = default_definition()
        record = await self.manager.start("owner-A", definition, "必须全新卫衣，预算不限，尺码不限", "base_prompt.txt", "参考文本", lambda: runtime)
        definition["nodes"][1]["instructions"] = "changed outside snapshot"
        task = self.manager.tasks[record["id"]]
        await task
        record = self.store.read("owner-A", "runs", record["id"])
        self.assertEqual(record["status"], "completed")
        self.assertEqual(len(runtime.calls), 4)
        self.assertEqual(record["node_runs"]["vision"]["status"], "skipped")
        self.assertEqual(runtime.peak, 1)
        self.assertEqual(record["result"], valid_prompt())
        self.assertNotIn("changed outside snapshot", runtime.calls[0][1])
        self.assertTrue(runtime.closed)
        self.assertGreater(record["revision"], 10)
        self.assertTrue(record["node_runs"]["writer"]["input"])

    async def test_no_reference_run_recovers_known_model_format_errors_and_records_raw(self):
        class FormatRuntime(FakeRuntime):
            async def generate_stage(inner, prompt, stage, image_paths=None, on_event=None):
                await on_event("已启用阶段JSON结构约束", {"output_mode": "json_schema", "response_schema": agent_response_schema(stage)})
                text = await inner.generate(prompt)
                if stage == "requirements":
                    output = json.loads(text)
                    requirements = [{"id": "product", "name": "商品", "value": "Mardi卫衣", "importance": "required", "source": "user_text", "source_refs": [], "confirmation": "confirmed"}]
                    output["artifact"] = {"requirements": requirements}
                    output["stage_data"] = {"requirements": requirements}
                    return json.dumps(output, ensure_ascii=False) + "}"
                if stage == "writer":
                    output = {"action": "complete", **json.loads(text), "questions": [], "issues": [], "stage_data": {}}
                    head = json.dumps({key: output[key] for key in ("action", "summary", "artifact")}, ensure_ascii=False)
                    tail = json.dumps({key: output[key] for key in ("questions", "issues", "stage_data")}, ensure_ascii=False)
                    return head + "," + tail[1:]
                return text
        runtime = FormatRuntime()
        record = await self.manager.start("owner-A", default_definition(), "我想买mardi卫衣全新的,均码,然后价格在200-240.要有吊牌", None, "", lambda: runtime)
        await self.manager.tasks[record["id"]]
        saved = self.store.read("owner-A", "runs", record["id"])
        self.assertEqual(saved["status"], "completed", saved.get("error"))
        self.assertIsNone(saved["reference_name"])
        self.assertEqual(len(runtime.calls), 4)
        self.assertEqual(saved["result"], valid_prompt())
        self.assertEqual(len(saved["node_runs"]["requirements"]["output_repairs"]), 2)
        self.assertEqual(len(saved["node_runs"]["writer"]["output_repairs"]), 1)
        self.assertTrue(saved["node_runs"]["requirements"]["raw_output"].endswith("}}}"))
        self.assertEqual(saved["node_runs"]["writer"]["output_mode"], "json_schema")
        self.assertTrue(any("格式已自动修正" in event["message"] for event in saved["events"]))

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

    async def test_clarification_waits_durably_then_restarts_all_agents_with_answers(self):
        first_runtime = FakeRuntime()
        description = "mardi卫衣全新，图片里要有红色吊牌"
        record = await self.manager.start("owner-A", default_definition(), description, "base_prompt.txt", "参考模板", lambda: first_runtime)
        identity = record["id"]
        await self.manager.tasks[identity]
        waiting = self.store.read("owner-A", "runs", identity)
        self.assertEqual(waiting["status"], "awaiting_input")
        self.assertEqual([item["field_key"] for item in waiting["pending_questions"]], ["budget", "size"])
        self.assertTrue(first_runtime.closed)
        self.assertNotIn(identity, self.manager.tasks)
        with self.assertRaises(WorkflowError):
            await self.manager.start("owner-A", default_definition(), description, "base_prompt.txt", "参考模板", lambda: FakeRuntime())

        answers = [
            {"question_id": item["id"], "answer_type": "text", "value": "150-230元"} if item["field_key"] == "budget"
            else {"question_id": item["id"], "answer_type": "text", "value": "M码"}
            for item in waiting["pending_questions"]
        ]
        resumed_runtime = FakeRuntime()
        resumed = await self.manager.answer("owner-A", identity, {"batch_id": waiting["pending_questions"][0]["batch_id"], "revision": waiting["revision"], "answers": answers}, lambda: resumed_runtime)
        await self.manager.tasks[identity]
        saved = self.store.read("owner-A", "runs", identity)
        self.assertIn(resumed["status"], {"queued", "running"})
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(saved["clarification_rounds"], 1)
        self.assertEqual(len(saved["attempts"]), 1)
        self.assertTrue(all("150-230元" in prompt and "M码" in prompt for _, prompt in resumed_runtime.calls))
        self.assertEqual(saved["result_kind"], "ready")
        self.assertTrue(saved["can_apply"])

    async def test_parallel_agent_questions_merge_by_field_key_and_limit_to_three(self):
        rules_asked = [False]

        class ParallelQuestionRuntime(FakeRuntime):
            async def generate(self, prompt):
                name = prompt.split("“", 1)[1].split("”", 1)[0]
                if name == "规则与权重设计" and not rules_asked[0]:
                    rules_asked[0] = True
                    return json.dumps({
                        "action": "ask_user", "summary": "需要核对规则", "artifact": "", "issues": [],
                        "questions": [
                            {"field_key": "price_range", "question": "预算是多少？", "reason": "用于价格筛选。", "options": [], "allow_unlimited": True, "allow_unknown": True},
                            {"field_key": "evidence", "question": "需要哪些凭证？", "reason": "用于证据判断。", "options": [], "allow_unknown": True},
                        ],
                    }, ensure_ascii=False)
                return await super().generate(prompt)

        description = "Mardi卫衣全新，图片有红色吊牌"
        record = await self.manager.start("owner-A", parallel_definition(), description, "base_prompt.txt", "参考", lambda: ParallelQuestionRuntime())
        await self.manager.tasks[record["id"]]
        waiting = self.store.read("owner-A", "runs", record["id"])
        fields = [item["field_key"] for item in waiting["pending_questions"]]
        self.assertEqual(fields, ["budget", "size", "evidence"])
        self.assertEqual(len(fields), len(set(fields)))
        self.assertEqual(waiting["node_runs"]["rules"]["status"], "awaiting_input")

    async def test_waiting_run_survives_service_restart_and_answer_revision_is_checked(self):
        record = await self.manager.start("owner-A", default_definition(), "Mardi卫衣，全新，吊牌清晰", "base_prompt.txt", "参考", lambda: FakeRuntime())
        await self.manager.tasks[record["id"]]
        waiting = self.store.read("owner-A", "runs", record["id"])
        self.assertEqual(waiting["status"], "awaiting_input")
        await self.manager.shutdown()
        recovered = WorkflowManager(self.store)
        await recovered.startup()
        self.manager = recovered
        with self.assertRaises(WorkflowError):
            await recovered.start("owner-A", default_definition(), "其他", "base_prompt.txt", "参考", lambda: FakeRuntime())
        payload = {"batch_id": waiting["pending_questions"][0]["batch_id"], "revision": waiting["revision"] - 1, "answers": [{"question_id": item["id"], "answer_type": "unknown", "value": ""} for item in waiting["pending_questions"]]}
        with self.assertRaises(WorkflowError):
            await recovered.answer("owner-A", record["id"], payload, lambda: FakeRuntime())
        self.assertEqual(self.store.read("owner-A", "runs", record["id"])["status"], "awaiting_input")

    async def test_answer_rejects_changed_model_configuration_without_losing_wait(self):
        record = await self.manager.start("owner-A", default_definition(), "Mardi卫衣全新，图片有红色吊牌", "base_prompt.txt", "参考", lambda: FakeRuntime())
        await self.manager.tasks[record["id"]]
        waiting = self.store.read("owner-A", "runs", record["id"])
        changed = FakeRuntime()
        changed.model_info = {"provider": "fixture-other", "name": "另一个模型"}
        payload = {"batch_id": waiting["pending_questions"][0]["batch_id"], "revision": waiting["revision"], "answers": [{"question_id": item["id"], "answer_type": "unknown", "value": ""} for item in waiting["pending_questions"]]}
        with self.assertRaises(WorkflowError):
            await self.manager.answer("owner-A", record["id"], payload, lambda: changed)
        self.assertTrue(changed.closed)
        self.assertEqual(self.store.read("owner-A", "runs", record["id"])["status"], "awaiting_input")
        await self.manager.cancel("owner-A", record["id"])

    async def test_clarification_has_two_round_limit_and_stops_instead_of_looping(self):
        generation = [0]

        class AskingRuntime(FakeRuntime):
            async def generate(self, prompt):
                name = prompt.split("“", 1)[1].split("”", 1)[0]
                if name == "需求解析":
                    generation[0] += 1
                    question = {"field_key": f"extra_{generation[0]}", "question": "还需确认一项条件吗？", "reason": "用于核对筛选边界。", "options": [], "allow_unknown": True}
                    return json.dumps({"action": "ask_user", "summary": "需要进一步澄清", "artifact": "", "questions": [question], "issues": []}, ensure_ascii=False)
                return await super().generate(prompt)

        record = await self.manager.start("owner-A", default_definition(), "我要买一件商品", "base_prompt.txt", "参考", lambda: AskingRuntime())
        for round_number in (1, 2):
            await self.manager.tasks[record["id"]]
            waiting = self.store.read("owner-A", "runs", record["id"])
            self.assertEqual(waiting["status"], "awaiting_input")
            question = waiting["pending_questions"][0]
            resumed = await self.manager.answer("owner-A", record["id"], {
                "batch_id": question["batch_id"], "revision": waiting["revision"],
                "answers": [{"question_id": question["id"], "answer_type": "unknown", "value": ""}],
            }, lambda: AskingRuntime())
            self.assertEqual(resumed["clarification_rounds"], round_number)
            record = resumed
        await self.manager.tasks[record["id"]]
        failed = self.store.read("owner-A", "runs", record["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertIn("最多两轮", failed["error"])
        self.assertEqual(generation[0], 3)

    async def test_cancel_waiting_run_releases_user_slot(self):
        record = await self.manager.start("owner-A", default_definition(), "Mardi卫衣，全新", "base_prompt.txt", "参考", lambda: FakeRuntime())
        await self.manager.tasks[record["id"]]
        await self.manager.cancel("owner-A", record["id"])
        saved = self.store.read("owner-A", "runs", record["id"])
        self.assertEqual(saved["status"], "cancelled")
        self.assertEqual(saved["pending_questions"], [])
        next_run = await self.manager.start("owner-A", default_definition(), "一件商品", "base_prompt.txt", "参考", lambda: FakeRuntime())
        await self.manager.cancel("owner-A", next_run["id"])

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

    def test_optional_reference_preserves_existing_task_template_and_unconfirmed_images(self):
        record = fixture_record()
        record["reference_name"] = None
        record["requirements"] = [{"id": "image-color", "name": "颜色", "value": "红色", "importance": "required", "source": "image_observation", "source_refs": ["image-id"], "confirmation": "suggested"}]
        apply_to_task(record, task_target(self.task), owner_id=None, storage=None, backend="local", config_path=self.config, path_resolver=self.resolve)
        saved = json.loads(self.config.read_text(encoding="utf-8"))[0]
        self.assertEqual(saved["ai_prompt_base_file"], "prompts/base_prompt.txt")
        self.assertEqual(saved["description"], "全新卫衣，红色吊牌")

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

    def test_unresolved_conflict_blocks_apply_but_unknown_answer_is_recorded_as_non_filter(self):
        conflict = fixture_record()
        conflict.update(can_apply=False, unresolved_issues=[{"field_key": "condition", "kind": "conflict", "message": "成色要求仍矛盾。"}])
        with self.assertRaises(WorkflowError):
            apply_to_task(conflict, task_target(self.task), owner_id=None, storage=None, backend="local", config_path=self.config, path_resolver=self.resolve)
        draft = fixture_record()
        draft.update(result_kind="draft", can_apply=True, answers=[{"field_key": "size", "question": "需要什么尺码？", "answer_type": "unknown", "answer": "暂不确定"}])
        apply_to_task(draft, task_target(self.task), owner_id=None, storage=None, backend="local", config_path=self.config, path_resolver=self.resolve)
        saved = json.loads(self.config.read_text(encoding="utf-8"))[0]
        self.assertIn("暂不确定（不作为筛选限制）", saved["description"])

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
