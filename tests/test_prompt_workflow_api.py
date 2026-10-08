"""隔离子进程中的权限、运行与任务应用接口验收。"""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest

import httpx

ROOT = Path(__file__).resolve().parents[1]
TEMP = ROOT / ".tmp" / "prompt-workflow" / "20261008" / "api"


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
        start = self.client.post("/api/prompt-workflows/runs", json={"definition": definition, "description": "全新卫衣，红色吊牌", "reference_name": "base_prompt.txt"})
        self.assertEqual(start.status_code, 202, start.text)
        run_id = start.json()["id"]
        self.assertEqual(self.client.get("/api/prompt-workflows/runs/" + run_id, headers={"X-Fixture-User": "b"}).status_code, 404)
        for _ in range(100):
            response = self.client.get("/api/prompt-workflows/runs/" + run_id)
            self.assertEqual(response.status_code, 200, response.text)
            run = response.json()
            if run["status"] not in {"queued", "running"}: break
            time.sleep(0.02)
        self.assertEqual(run["status"], "completed", {"error": run.get("error"), "events": run.get("events")})
        unchanged = self.client.get(f"/api/prompt-workflows/runs/{run_id}?after_revision={run['revision']}")
        self.assertTrue(unchanged.json()["unchanged"])
        target = self.client.get("/api/prompt-workflows/targets").json()["items"][0]
        applied = self.client.post(f"/api/prompt-workflows/runs/{run_id}/apply", json=target)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertTrue(applied.json()["applied"])
        self.assertEqual(self.client.post(f"/api/prompt-workflows/runs/{run_id}/apply", json=target).status_code, 409)
        stored = json.loads((Path(self.temp.name) / "config.json").read_text(encoding="utf-8"))[0]
        self.assertTrue(stored["ai_prompt_criteria_file"].startswith("criteria/workflow_"))
        self.assertEqual(stored["description"], "全新卫衣，红色吊牌")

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
