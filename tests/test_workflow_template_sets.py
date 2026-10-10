"""整套模板、统一输入预览和有来源的重跑；仅使用隔离数据和模拟模型。"""

import copy
import json
from pathlib import Path
import shutil
import unittest
import uuid
from unittest.mock import patch

from src.prompt_workflow import (
    WorkflowError, WorkflowManager, WorkflowStore, WorkflowStoreError,
    apply_workflow_template, build_agent_input, build_agent_input_parts,
    default_definition, default_workflow_template, effective_answers,
    normalize_definition, normalize_workflow_template,
)
from tests.test_prompt_workflow import FakeRuntime

TEMP = Path(__file__).resolve().parents[1] / ".tmp" / "prompt-workflow" / "template-sets" / "unit"


class TemplateSetTests(unittest.TestCase):
    def test_new_defaults_and_old_reference_mode(self):
        current = normalize_definition(default_definition())
        self.assertEqual(current["reference_mode"], "writer_only")
        self.assertFalse(current["template_customized"])
        self.assertNotIn("恰好有两个字符串字段", current["nodes"][1]["prompt_template"])
        old = {key: current[key] for key in ("name", "nodes", "edges")}
        self.assertEqual(normalize_definition(old)["reference_mode"], "all_agents")
        current["nodes"][1]["instructions"] += " 自定义规则"
        self.assertTrue(normalize_definition(current)["template_customized"])

    def test_loading_suite_preserves_canvas_and_custom_agents(self):
        definition = default_definition()
        definition["nodes"][1].update(name="自定义名称", position={"x": 18, "y": 72})
        custom = {"id": "custom", "type": "agent", "name": "我的节点", "instructions": "原指令", "prompt_stage": "custom", "position": {"x": 600, "y": 900}}
        definition["nodes"].append(custom)
        bundle = default_workflow_template()
        bundle["stages"]["requirements"]["instructions"] = "新的提取规则"
        changed, missing = apply_workflow_template(definition, bundle)
        self.assertEqual(missing, [])
        self.assertEqual(changed["edges"], definition["edges"])
        self.assertEqual(changed["nodes"][1]["name"], "自定义名称")
        self.assertEqual(changed["nodes"][1]["position"], {"x": 18, "y": 72})
        self.assertEqual(changed["nodes"][-1]["instructions"], "原指令")
        self.assertFalse(changed["template_customized"])
        definition["nodes"] = [node for node in definition["nodes"] if node["id"] != "rules"]
        _, missing = apply_workflow_template(definition, bundle)
        self.assertEqual(missing, ["rules"])

    def test_preview_and_execution_use_identical_known_inputs(self):
        definition = default_definition()
        manager = WorkflowManager(WorkflowStore(TEMP))
        record = {"description": "Mardi卫衣，全新，150-230元，M码，图片必须有红色吊牌", "definition": definition,
                  "reference_text": "范例额外要求红绳", "answers": [], "node_runs": manager._fresh_node_runs(definition)}
        record["node_runs"]["input"].update(status="completed", artifact=record["description"])
        node = definition["nodes"][1]
        preview = build_agent_input_parts(node, record, ["input"], preview=True)
        self.assertTrue(preview["complete"])
        self.assertEqual(preview["expanded"], build_agent_input(node, record, ["input"]))
        self.assertNotIn("范例额外要求红绳", preview["expanded"])
        self.assertIn('"action":"complete|ask_user"', preview["expanded"])
        self.assertIn("最多2轮", preview["system_rules"])
        writer = definition["nodes"][3]
        preview = build_agent_input_parts(writer, record, ["rules"], preview=True)
        self.assertFalse(preview["complete"])
        self.assertEqual(preview["missing_upstream"], ["rules"])
        self.assertIn("待生成", preview["expanded"])
        self.assertIn("范例额外要求红绳", preview["expanded"])
        record["definition"]["reference_mode"] = "all_agents"
        self.assertIn("范例额外要求红绳", build_agent_input(node, record, ["input"]))

    def test_custom_body_still_shows_context_and_system_protocol(self):
        node = default_definition()["nodes"][1]
        node["prompt_template"] = "自定义业务说明"
        record = {"description": "Mardi卫衣", "reference_text": "输出参考", "node_runs": {}, "answers": []}
        parts = build_agent_input_parts(node, record, [])
        self.assertIn("Mardi卫衣", parts["expanded"])
        self.assertIn("【运行返回格式】", parts["expanded"])
        self.assertEqual(parts["template"], "自定义业务说明")

    def test_bad_suite_fields_are_rejected(self):
        bundle = default_workflow_template()
        for key, value in (("stages", {}), ("shared_rules", ""), ("reference_name", "../secret.txt")):
            with self.assertRaises(WorkflowError):
                normalize_workflow_template({**bundle, key: value})


class TemplateRerunTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        TEMP.mkdir(parents=True, exist_ok=True)
        self.temp = TEMP / uuid.uuid4().hex
        # 普通夹具目录继承仓库权限，不使用 Windows 的仅创建者临时目录模式。
        self.temp.mkdir(mode=0o777)
        self.store = WorkflowStore(self.temp / "state" / "prompt_workflows")
        self.manager = WorkflowManager(self.store)
        await self.manager.startup()

    async def asyncTearDown(self):
        await self.manager.shutdown()
        target = self.temp.resolve()
        if target.parent != TEMP.resolve() or self.temp.is_symlink() or getattr(self.temp, "is_junction", lambda: False)():
            raise RuntimeError("拒绝清理越界或重解析的测试夹具")
        shutil.rmtree(target)

    async def source_run(self, clarify=False):
        description = "Mardi卫衣全新，图片必须有红色吊牌" + ("" if clarify else "，预算150-230元，M码")
        run = await self.manager.start("a", default_definition(), description, "base_prompt.txt", "仅供编写参考", FakeRuntime)
        await self.manager.tasks[run["id"]]
        run = self.store.read("a", "runs", run["id"])
        if clarify:
            payload = {"batch_id": run["pending_questions"][0]["batch_id"], "revision": run["revision"], "answers": [
                {"question_id": question["id"], "answer_type": "text", "value": "150-230元" if question["field_key"] == "budget" else "M码"}
                for question in run["pending_questions"]]}
            await self.manager.answer("a", run["id"], payload, FakeRuntime)
            await self.manager.tasks[run["id"]]
            run = self.store.read("a", "runs", run["id"])
        return run

    async def test_rerun_inherits_answers_without_overwriting_source(self):
        source = await self.source_run(clarify=True)
        before = copy.deepcopy(source)
        definition = copy.deepcopy(source["definition"])
        definition["nodes"][2]["instructions"] += " 新规则"
        runtime = FakeRuntime()
        request_id = str(uuid.uuid4())
        payload = {"revision": source["revision"], "request_id": request_id, "definition": definition}
        run = await self.manager.rerun("a", source["id"], payload, source["reference_name"], source["reference_text"], lambda: runtime)
        await self.manager.tasks[run["id"]]
        result = self.store.read("a", "runs", run["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["source_run_id"], source["id"])
        self.assertEqual(result["answers"], [])
        self.assertEqual(result["clarification_rounds"], 0)
        self.assertEqual(len(runtime.calls), 4)
        self.assertEqual(len(effective_answers(result)), 2)
        self.assertTrue(all("150-230元" in prompt and "M码" in prompt for _, prompt in runtime.calls))
        self.assertTrue(all(answer["source_run_id"] == source["id"] for answer in result["inherited_answers"]))
        self.assertEqual(self.store.read("a", "runs", source["id"]), before)
        self.assertIn("新规则", result["node_runs"]["rules"]["template_snapshot"]["instructions"])
        with self.assertRaisesRegex(WorkflowError, "已提交"):
            await self.manager.rerun("a", source["id"], payload, source["reference_name"], source["reference_text"], FakeRuntime)

    async def test_rerun_rejects_changed_model_and_failed_save_without_calls(self):
        source = await self.source_run()
        payload = {"revision": source["revision"], "request_id": str(uuid.uuid4()), "definition": source["definition"]}
        runtime = FakeRuntime()
        runtime.configuration_identity = "deleted-or-changed-config"
        with self.assertRaisesRegex(WorkflowError, "模型配置"):
            await self.manager.rerun("a", source["id"], payload, source["reference_name"], source["reference_text"], lambda: runtime)
        self.assertTrue(runtime.closed)
        self.assertEqual(runtime.calls, [])
        runtime = FakeRuntime()
        with patch.object(self.store, "write", side_effect=WorkflowStoreError("模拟磁盘失败")):
            with self.assertRaises(WorkflowStoreError):
                await self.manager.rerun("a", source["id"], payload, source["reference_name"], source["reference_text"], lambda: runtime)
        self.assertTrue(runtime.closed)
        self.assertEqual(runtime.calls, [])
        self.assertEqual(len(self.store.list("a", "runs")), 1)

    async def test_inherited_unknown_is_not_reasked_and_remains_an_applicable_draft(self):
        source = await self.source_run(clarify=True)
        source['answers'][1].update(answer_type='unknown', answer='暂不确定')
        self.store.write('a', 'runs', source)
        runtime = FakeRuntime()
        payload = {'revision': source['revision'], 'request_id': str(uuid.uuid4()), 'definition': source['definition']}
        run = await self.manager.rerun('a', source['id'], payload, source['reference_name'], source['reference_text'], lambda: runtime)
        await self.manager.tasks[run['id']]
        result = self.store.read('a', 'runs', run['id'])
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['result_kind'], 'draft')
        self.assertTrue(result['can_apply'])
        self.assertEqual(result['pending_questions'], [])
        self.assertTrue(any(issue['kind'] == 'unknown' for issue in result['unresolved_issues']))
        self.assertEqual(len(runtime.calls), 4)

    async def test_template_failed_replace_keeps_old_version(self):
        template = {**default_workflow_template(), 'id': str(uuid.uuid4()), 'version': 1, 'created_at': 'fixture'}
        self.store.write('a', 'workflow_templates', template)
        with patch('src.prompt_workflow.os.replace', side_effect=OSError('模拟模板写入失败')):
            with self.assertRaises(WorkflowStoreError):
                self.store.mutate('a', 'workflow_templates', template['id'], lambda previous: {**previous, 'version': 2})
        self.assertEqual(self.store.read('a', 'workflow_templates', template['id'])['version'], 1)

    async def test_rerun_is_owner_scoped_and_waiting_locks_remain(self):
        source = await self.source_run()
        payload = {"revision": source["revision"], "request_id": str(uuid.uuid4()), "definition": source["definition"]}
        with self.assertRaises(FileNotFoundError):
            await self.manager.rerun("b", source["id"], payload, "base_prompt.txt", "参考", FakeRuntime)
        pending = await self.manager.start("a", default_definition(), "Mardi卫衣", "base_prompt.txt", "参考", FakeRuntime)
        await self.manager.tasks[pending["id"]]
        with self.assertRaisesRegex(WorkflowError, "已有工作流"):
            await self.manager.rerun("a", source["id"], payload, "base_prompt.txt", "参考", FakeRuntime)
        await self.manager.cancel("a", pending["id"])


if __name__ == "__main__":
    unittest.main()
