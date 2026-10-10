"""隔离子进程中的权限、运行与任务应用接口验收。"""

import json
import copy
import io
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

import httpx
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
TEMP = ROOT / ".tmp" / "prompt-workflow" / "agent-prompt-templates" / "api"


class WorkflowAPITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        TEMP.mkdir(parents=True, exist_ok=True)
        cls.temp = tempfile.TemporaryDirectory(dir=TEMP)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = sock.getsockname()[1]
        cls.process = subprocess.Popen([sys.executable, "-B", str(ROOT / "tests" / "prompt_workflow_fixture.py"), str(cls.port)], cwd=cls.temp.name, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        cls.client = httpx.Client(base_url=f"http://127.0.0.1:{cls.port}", timeout=10)
        for _ in range(100):
            try:
                if cls.client.get("/").status_code == 200:
                    return
            except httpx.TransportError:
                pass
            if cls.process.poll() is not None:
                raise RuntimeError(cls.process.stderr.read().decode("utf-8"))
            time.sleep(0.1)
        raise RuntimeError("模拟服务启动超时")

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        cls.process.terminate()
        cls.process.communicate(timeout=10)
        cls.temp.cleanup()

    def test_agent_prompt_templates_are_stage_scoped_and_user_isolated(self):
        presets = self.client.get("/api/prompt-workflows/presets").json()
        self.assertTrue(presets["default_definition"]["nodes"][1]["prompt_template"])
        self.assertTrue(presets["presets"][0]["prompt_template"])
        saved = self.client.post("/api/prompt-workflows/agent-prompt-templates", json={
            "stage": "writer", "name": "我的编写模板",
            "content": "你是 {{agent_name}}，需求为 {{context_json}}，返回 {{return_format}}。",
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        identity = saved.json()["id"]
        owner_templates = self.client.get("/api/prompt-workflows/presets").json()["agent_prompt_templates"]
        self.assertTrue(any(item["id"] == identity and item["stage"] == "writer" for item in owner_templates))
        other_templates = self.client.get("/api/prompt-workflows/presets", headers={"X-Fixture-User": "b"}).json()["agent_prompt_templates"]
        self.assertFalse(any(item["id"] == identity for item in other_templates))
        invalid = self.client.post("/api/prompt-workflows/agent-prompt-templates", json={"stage": "output", "name": "bad", "content": "prompt"})
        self.assertEqual(invalid.status_code, 422)
        invalid_type = self.client.post("/api/prompt-workflows/agent-prompt-templates", json={"stage": [], "name": "bad", "content": "prompt"})
        self.assertEqual(invalid_type.status_code, 422)

    def wait_for_terminal(self, identity):
        for _ in range(220):
            response = self.client.get('/api/prompt-workflows/runs/' + identity)
            if response.status_code != 200:
                root = Path(self.temp.name) / "state" / "prompt_workflows"
                try:
                    paths = [(str(item.relative_to(root)), item.is_symlink(), item.is_dir()) for item in root.rglob("*")]
                except OSError:
                    paths = []
                self.fail(f"读取运行记录失败 {identity}: {response.status_code} {response.text}; 路径清单={paths}")
            run = response.json()
            if run['status'] not in {'queued', 'running'}:
                return run
            time.sleep(0.03)
        self.fail('模拟运行未结束')

    def test_template_versions_preview_and_snapshot_survive_deletion(self):
        presets = self.client.get('/api/prompt-workflows/presets').json()
        payload = copy.deepcopy(presets['workflow_templates'][0])
        payload['name'] = 'Mardi <script>套装</script>'
        payload['stages']['requirements']['instructions'] += ' 保留用户原话中的红色吊牌要求。'
        created = self.client.post('/api/prompt-workflows/workflow-templates', json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        bundle = created.json()
        identity = bundle['id']
        route = '/api/prompt-workflows/workflow-templates/' + identity
        self.assertEqual(self.client.get(route, headers={'X-Fixture-User': 'b'}).status_code, 404)
        self.assertEqual(self.client.get(route, headers={'X-Fixture-User': 'viewer'}).status_code, 403)
        loaded = self.client.post(route + '/load', json={'definition': presets['default_definition']})
        self.assertEqual(loaded.status_code, 200, loaded.text)
        definition = loaded.json()['definition']
        self.assertEqual(definition['reference_mode'], 'writer_only')
        self.assertEqual(definition['template_snapshot']['id'], identity)
        body = {'definition': definition, 'description': 'Mardi卫衣，全新，150-230元，M码，展示图必须有红色吊牌', 'reference_name': 'base_prompt.txt'}
        preview = self.client.post('/api/prompt-workflows/preview', json={**body, 'node_id': 'writer'})
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertFalse(preview.json()['complete'])
        self.assertIn('待生成', preview.json()['expanded'])
        self.assertIn('评估维度权重分配表', preview.json()['context']['参考模板'])
        first = self.client.post('/api/prompt-workflows/preview', json={**body, 'node_id': 'requirements'}).json()
        self.assertTrue(first['complete'])
        self.assertNotIn('评估维度权重分配表', first['context']['参考模板'])
        self.assertIn('"action":"complete|ask_user"', first['expanded'])
        started = self.client.post('/api/prompt-workflows/runs', json=body)
        self.assertEqual(started.status_code, 202, started.text)
        run = self.wait_for_terminal(started.json()['id'])
        self.assertEqual(run['status'], 'completed', run.get('error'))
        self.assertEqual(run['node_runs']['requirements']['input'], first['expanded'])
        exact = self.client.post('/api/prompt-workflows/preview', json={'run_id': run['id'], 'node_id': 'writer'})
        self.assertEqual(exact.status_code, 200, exact.text)
        self.assertTrue(exact.json()['complete'])
        self.assertEqual(exact.json()['expanded'], run['node_runs']['writer']['input'])
        self.assertEqual(self.client.post('/api/prompt-workflows/preview', json={'run_id': run['id'], 'node_id': 'writer'}, headers={'X-Fixture-User': 'b'}).status_code, 404)
        updated = self.client.put(route, json={**bundle, 'name': '新版本'})
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()['version'], 2)
        self.assertEqual(self.client.put(route, json=bundle).status_code, 409)
        self.assertEqual(self.client.delete(route + '?version=1').status_code, 409)
        self.assertEqual(self.client.delete(route + '?version=2').status_code, 200)
        self.assertEqual(self.client.get(route).status_code, 404)
        frozen = self.client.get('/api/prompt-workflows/runs/' + run['id']).json()
        self.assertEqual(frozen['template_snapshot']['version'], 1)
        self.assertEqual(frozen['template_snapshot']['name'], payload['name'])
        self.assertEqual(frozen['node_runs']['requirements']['template_snapshot']['instructions'], payload['stages']['requirements']['instructions'])

    def test_rerun_api_creates_new_record_and_rejects_stale_or_duplicate_requests(self):
        definition = self.client.get('/api/prompt-workflows/presets').json()['default_definition']
        start = self.client.post('/api/prompt-workflows/runs', json={'definition': definition, 'description': 'Mardi卫衣，全新，预算不限，尺码不限，图片必须有红色吊牌', 'reference_name': 'base_prompt.txt'})
        self.assertEqual(start.status_code, 202, start.text)
        source = self.wait_for_terminal(start.json()['id'])
        self.assertEqual(source['status'], 'completed', source.get('error'))
        route = '/api/prompt-workflows/runs/' + source['id'] + '/rerun'
        definition['nodes'][3]['instructions'] += ' 保留吊牌证据条件。'
        body = {'definition': definition, 'revision': source['revision'], 'request_id': str(uuid.uuid4())}
        self.assertEqual(self.client.post(route, json=body, headers={'X-Fixture-User': 'b'}).status_code, 404)
        self.assertEqual(self.client.post(route, json={**body, 'revision': source['revision'] - 1}).status_code, 409)
        created = self.client.post(route, json=body)
        self.assertEqual(created.status_code, 202, created.text)
        self.assertEqual(created.json()['source_run_id'], source['id'])
        self.assertEqual(self.client.post(route, json=body).status_code, 409)
        rerun = self.wait_for_terminal(created.json()['id'])
        self.assertEqual(rerun['status'], 'completed', rerun.get('error'))
        self.assertEqual(self.client.post(route, json=body).status_code, 409)
        self.assertEqual(self.client.get('/api/prompt-workflows/runs/' + source['id']).json(), source)
        self.assertTrue(all(rerun['node_runs'][stage]['status'] == 'completed' for stage in ('requirements', 'rules', 'writer', 'reviewer')))

    def test_complete_api_flow_and_task_application(self):
        presets = self.client.get("/api/prompt-workflows/presets").json()
        definition = presets["default_definition"]
        saved = self.client.post("/api/prompt-workflows/definitions", json=definition)
        self.assertEqual(saved.status_code, 200, saved.text)
        identity = saved.json()["id"]
        self.assertEqual(self.client.get("/api/prompt-workflows/definitions/" + identity, headers={"X-Fixture-User": "b"}).status_code, 404)
        self.assertEqual(self.client.get("/api/prompt-workflows/presets", headers={"X-Fixture-User": "viewer"}).status_code, 403)
        self.assertEqual(self.client.get("/api/prompt-workflows/presets", headers={"X-Fixture-User": "none"}).status_code, 401)
        self.assertEqual(self.client.get("/api/prompt-workflows/runs/../bad").status_code, 404)
        start = self.client.post("/api/prompt-workflows/runs", json={"definition": definition, "description": "全新卫衣，红色吊牌，预算不限，尺码不限", "reference_name": "base_prompt.txt"})
        self.assertEqual(start.status_code, 202, start.text)
        run_id = start.json()["id"]
        self.assertEqual(self.client.get("/api/prompt-workflows/runs/" + run_id, headers={"X-Fixture-User": "b"}).status_code, 404)
        for _ in range(100):
            response = self.client.get("/api/prompt-workflows/runs/" + run_id)
            self.assertEqual(response.status_code, 200, response.text)
            run = response.json()
            if run["status"] not in {"queued", "running"}: break
            time.sleep(0.02)
        self.assertEqual(run["status"], "completed", {"error": run.get("error"), "raw": run.get("node_runs", {}).get("vision", {}).get("raw_output"), "events": run.get("events")})
        unchanged = self.client.get(f"/api/prompt-workflows/runs/{run_id}?after_revision={run['revision']}")
        self.assertTrue(unchanged.json()["unchanged"])
        target = self.client.get("/api/prompt-workflows/targets").json()["items"][0]
        applied = self.client.post(f"/api/prompt-workflows/runs/{run_id}/apply", json=target)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertTrue(applied.json()["applied"])
        self.assertEqual(self.client.post(f"/api/prompt-workflows/runs/{run_id}/apply", json=target).status_code, 409)
        stored = json.loads((Path(self.temp.name) / "config.json").read_text(encoding="utf-8"))[0]
        self.assertTrue(stored["ai_prompt_criteria_file"].startswith("criteria/workflow_"))
        self.assertEqual(stored["description"], "全新卫衣，红色吊牌，预算不限，尺码不限")

    def test_private_image_upload_is_processed_sent_to_vision_and_retained_in_history(self):
        source = io.BytesIO()
        Image.new("RGB", (2400, 1200), color=(210, 20, 40)).save(source, format="PNG")
        image_bytes = source.getvalue()
        uploaded = self.client.post("/api/prompt-workflows/attachments", files={"files": ("mardi.png", image_bytes, "image/png")})
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        attachment = uploaded.json()["items"][0]
        self.assertEqual(attachment["original_size"], [2400, 1200])
        self.assertEqual(attachment["model_size"], [2048, 1024])
        self.assertEqual(self.client.get(f"/api/prompt-workflows/attachments/{attachment['id']}/original").content, image_bytes)
        self.assertEqual(self.client.get(f"/api/prompt-workflows/attachments/{attachment['id']}/model", headers={"X-Fixture-User": "b"}).status_code, 404)

        definition = self.client.get("/api/prompt-workflows/presets").json()["default_definition"]
        started = self.client.post("/api/prompt-workflows/runs", json={
            "definition": definition, "description": "Mardi卫衣全新，预算不限，尺码不限",
            "reference_name": None, "attachment_ids": [attachment["id"]], "image_hint": "只观察商品版型和图案。",
        })
        self.assertEqual(started.status_code, 202, started.text)
        run = self.wait_for_terminal(started.json()["id"])
        self.assertEqual(run["status"], "completed", {"error": run.get("error"), "raw": run.get("node_runs", {}).get("vision", {}).get("raw_output"), "events": run.get("events")})
        self.assertEqual(run["node_runs"]["vision"]["attachment_ids"], [attachment["id"]])
        observations = run["node_runs"]["vision"]["stage_data"]["observations"]
        self.assertEqual(observations[0]["image_id"], attachment["id"])
        image_requirement = next(item for item in run["requirements"] if item["source"] == "image_observation")
        self.assertEqual(image_requirement["source_refs"], [attachment["id"]])
        self.assertEqual((image_requirement["importance"], image_requirement["confirmation"]), ("preference", "suggested"))
        self.assertEqual(run["node_runs"]["requirements"]["attachment_ids"], [])
        image_only_start = self.client.post("/api/prompt-workflows/runs", json={
            "definition": definition, "description": "", "reference_name": None,
            "attachment_ids": [attachment["id"]], "image_hint": "这是一件 Mardi 卫衣，只参考商品本身。",
        })
        self.assertEqual(image_only_start.status_code, 202, image_only_start.text)
        image_only = self.wait_for_terminal(image_only_start.json()["id"])
        self.assertEqual(image_only["status"], "completed", image_only.get("error"))
        self.assertEqual(image_only["description"], "")
        self.assertTrue(image_only["node_runs"]["vision"]["stage_data"]["observations"])
        prior_requirements = copy.deepcopy(run["requirements"])
        revised = copy.deepcopy(prior_requirements)
        revised[0]["value"] += "；必须在展示图里能看到醒目的细节"
        rerun_response = self.client.post(f"/api/prompt-workflows/runs/{run['id']}/rerun", json={
            "definition": definition, "revision": run["revision"], "request_id": str(uuid.uuid4()),
            "attachment_ids": [attachment["id"]], "requirement_overrides": revised,
        })
        self.assertEqual(rerun_response.status_code, 202, rerun_response.text)
        rerun = self.wait_for_terminal(rerun_response.json()["id"])
        self.assertEqual(rerun["status"], "completed", rerun.get("error"))
        self.assertEqual(rerun["source_run_id"], run["id"])
        self.assertEqual(rerun["requirements"][0]["source"], "manual")
        self.assertEqual(self.client.get(f"/api/prompt-workflows/runs/{run['id']}").json()["requirements"], prior_requirements)
        blocked = self.client.delete(f"/api/prompt-workflows/attachments/{attachment['id']}")
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertEqual(self.client.get(f"/api/prompt-workflows/attachments/{attachment['id']}/model").status_code, 200)

        spoofed = self.client.post("/api/prompt-workflows/attachments", files={"files": ("fake.jpg", image_bytes, "image/jpeg")})
        self.assertEqual(spoofed.status_code, 422)

    def test_clarification_answer_api_is_user_scoped_and_resumes_same_run(self):
        definition = self.client.get("/api/prompt-workflows/presets").json()["default_definition"]
        started = self.client.post("/api/prompt-workflows/runs", json={"definition": definition, "description": "mardi卫衣全新，图片里要有红色吊牌", "reference_name": "base_prompt.txt"})
        self.assertEqual(started.status_code, 202, started.text)
        run_id = started.json()["id"]
        for _ in range(100):
            response = self.client.get(f"/api/prompt-workflows/runs/{run_id}")
            if response.status_code != 200:
                root = Path(self.temp.name) / "state" / "prompt_workflows"
                paths = [(str(item.relative_to(root)), item.is_symlink(), item.is_dir()) for item in root.rglob("*")]
                self.fail(f"读取澄清运行失败 {run_id}: {response.status_code} {response.text}; 路径清单={paths}")
            run = response.json()
            if run["status"] == "awaiting_input":
                break
            time.sleep(0.02)
        self.assertEqual(run["status"], "awaiting_input", run.get("error"))
        questions = run["pending_questions"]
        self.assertEqual([item["field_key"] for item in questions], ["budget", "size"])
        body = {"batch_id": questions[0]["batch_id"], "revision": run["revision"], "answers": [
            {"question_id": item["id"], "answer_type": "text", "value": "150-230元" if item["field_key"] == "budget" else "M码"}
            for item in questions
        ]}
        self.assertEqual(self.client.post(f"/api/prompt-workflows/runs/{run_id}/answers", json=body, headers={"X-Fixture-User": "b"}).status_code, 404)
        stale = {**body, "revision": body["revision"] - 1}
        self.assertEqual(self.client.post(f"/api/prompt-workflows/runs/{run_id}/answers", json=stale).status_code, 409)
        resumed = self.client.post(f"/api/prompt-workflows/runs/{run_id}/answers", json=body)
        self.assertEqual(resumed.status_code, 202, resumed.text)
        self.assertEqual(resumed.json()["clarification_rounds"], 1)
        self.assertEqual(self.client.post(f"/api/prompt-workflows/runs/{run_id}/answers", json=body).status_code, 409)
        for _ in range(100):
            run = self.client.get(f"/api/prompt-workflows/runs/{run_id}").json()
            if run["status"] not in {"queued", "running"}:
                break
            time.sleep(0.02)
        self.assertEqual(run["status"], "completed", {"error": run.get("error"), "events": run.get("events")})
        self.assertEqual(len(run["attempts"]), 1)

    def test_invalid_graph_rejected_and_cancellation(self):
        definition = self.client.get("/api/prompt-workflows/presets").json()["default_definition"]
        definition["edges"].append({"source": "writer", "target": "rules"})
        validation = self.client.post("/api/prompt-workflows/validate", json=definition)
        self.assertFalse(validation.json()["valid"])
        failed = self.client.post("/api/prompt-workflows/runs", json={"definition": definition, "description": "需求", "reference_name": "base_prompt.txt"})
        self.assertEqual(failed.status_code, 422)
        self.assertTrue(failed.json()["detail"]["problems"])
        definition["edges"].pop()
        started = self.client.post("/api/prompt-workflows/runs", json={"definition": definition, "description": "需求", "reference_name": "base_prompt.txt"})
        self.assertEqual(started.status_code, 202, started.text)
        result = self.client.post(f"/api/prompt-workflows/runs/{started.json()['id']}/cancel")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
