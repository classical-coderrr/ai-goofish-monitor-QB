"""独立模拟服务，供接口和浏览器验收；不读取仓库.env。"""

import asyncio
import json
import os
from pathlib import Path
import sys
import uuid
from contextlib import asynccontextmanager
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import dotenv
dotenv.load_dotenv = Mock(return_value=False)
dotenv.dotenv_values = Mock(return_value={})
os.environ.update({"STORAGE_BACKEND": "local", "WEB_USERNAME": "", "WEB_PASSWORD": ""})

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from src.prompt_workflow import WorkflowStore, WorkflowManager, default_definition
from src.web import auth
from src.web import prompt_workflow_api as api
from tests.test_prompt_workflow import FakeRuntime, valid_prompt

USER_A, USER_B = str(uuid.uuid4()), str(uuid.uuid4())
auth.is_multi_user_mode = lambda: True
api.is_multi_user_mode = lambda: True
auth.RBAC_CONFIG_FILE = str(Path.cwd() / "state" / "rbac.json")
legacy_rbac = auth._build_default_rbac_config()
legacy_rbac["page_permissions"].pop("prompt-workflow")
legacy_rbac["page_permissions"]["tasks"] = ["operator", "super_admin"]
validated_rbac = auth._validate_rbac_config(legacy_rbac)
assert set(validated_rbac["page_permissions"]["prompt-workflow"]) == set(legacy_rbac["page_permissions"]["tasks"])
assert all(set(validated_rbac["page_permissions"][key]) == set(value) for key, value in legacy_rbac["page_permissions"].items())
api._manager = WorkflowManager(WorkflowStore(Path.cwd() / "state" / "prompt_workflows"))

def fixture_access(request: Request):
    account = request.headers.get("X-Fixture-User", "a")
    if account == "none":
        raise HTTPException(401, "未登录")
    if account == "viewer":
        raise HTTPException(403, "需要任务权限")
    identity = USER_A if account == "a" else USER_B
    return {"scope": identity, "owner_id": identity}


class FixtureStorage:
    def list_prompt_templates(self, **kwargs):
        return [{"name": "base_prompt.txt", "is_default": True}]

    def get_prompt_template(self, name, **kwargs):
        return {"content": valid_prompt()} if name == "base_prompt.txt" else None

    def get_tasks(self, **kwargs):
        return json.loads((Path.cwd() / "config.json").read_text(encoding="utf-8"))


class FixtureRuntime(FakeRuntime):
    def __init__(self, owner):
        super().__init__(delay=0.7)

    async def generate(self, prompt, image_paths=None):
        # 让中文、HTML转义及可折叠详情一起参与真实浏览器验收。
        output = json.loads(await super().generate(prompt))
        # 模拟按本次需求生成产物，便于核对条件流转；不模拟品牌真伪判断。
        marker = prompt.find('{\n  "购买需求"')
        if marker >= 0:
            context, _ = json.JSONDecoder().raw_decode(prompt[marker:])
            answers = '；'.join(item.get('answer', '') for item in context.get('用户已确认答复', []))
            output['artifact'] += '\n【本次用户需求】' + context['购买需求'] + '\n【已确认回答】' + answers
            if '参考图解析' in prompt and image_paths:
                output['stage_data'] = {"observations": [
                    {"image_id": item["id"], "kind": "可见外观", "observation": "模拟识别到图片中的商品轮廓。", "evidence": "参考图像素内容由模拟模型接收。", "certainty": "observed"}
                    for item in context.get("用户参考图片", [])
                ]}
            if '需求解析' in prompt:
                requirements = []
                if context.get('购买需求'):
                    requirements.append({"id": "user-original", "name": "用户原话", "value": context["购买需求"], "importance": "required", "source": "user_text", "source_refs": [], "confirmation": "confirmed"})
                for observation in (context.get('直接上游产物') or [{}])[0].get('结构化阶段数据', {}).get('observations', []):
                    requirements.append({"id": "image-observation-" + observation["image_id"][:8], "name": observation["kind"], "value": observation["observation"], "importance": "required", "source": "image_observation", "source_refs": [observation["image_id"]], "confirmation": "confirmed"})
                output['stage_data'] = {**output.get('stage_data', {}), "requirements": requirements}
        output["summary"] += " <script>fixture</script>"
        return json.dumps(output, ensure_ascii=False)


api.storage = lambda: FixtureStorage()
import src.workflow_ai
src.workflow_ai.WorkflowAIRuntime = FixtureRuntime

original_apply = api.apply_to_task
def fixture_apply(record, target, **kwargs):
    kwargs.update(backend="local", config_path=Path.cwd() / "config.json")
    return original_apply(record, target, **kwargs)
api.apply_to_task = fixture_apply

# 仅替换调度刷新，避免导入抓取器、日志服务或连接真实用户数据。
import types
task_module = types.ModuleType("src.web.task_manager")
async def refresh_scheduler(): pass
task_module._refresh_local_scheduler = refresh_scheduler
sys.modules["src.web.task_manager"] = task_module

task = {"task_name": "模拟卫衣任务", "stable_task_id": str(uuid.uuid4()), "description": "原始需求", "ai_prompt_base_file": "prompts/base_prompt.txt", "ai_prompt_criteria_file": "requirement/fixture.txt", "is_running": False, "generating_ai_criteria": False}
(Path.cwd() / "config.json").write_text(json.dumps([task], ensure_ascii=False), encoding="utf-8")

@asynccontextmanager
async def lifespan(app):
    await api.startup_workflows()
    yield
    await api.shutdown_workflows()

app = FastAPI(lifespan=lifespan)
app.dependency_overrides[api.access] = fixture_access
app.include_router(api.router)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

@app.get("/")
async def page():
    # 使用生产页面模块和样式；所有API均连接隔离的模拟服务。
    return HTMLResponse('''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><link rel="stylesheet" href="/static/css/style.css"><link rel="stylesheet" href="/static/css/prompt_workflow.css"></head><body><header><h1>工作流页面验收</h1></header><div class="layout-container" style="display:flex;flex:1;min-height:0"><aside style="width:180px;padding:20px"><nav><ul><li>任务管理</li><li><a href="#prompt-workflow">提示词生成工作流</a></li></ul></nav></aside><main id="main-content" style="flex:1;overflow:auto;padding:24px;min-width:0"></main></div><script>var templates={};</script><script src="/static/js/modules/prompt_workflow.js"></script><script>document.getElementById('main-content').innerHTML=templates['prompt-workflow']();document.getElementById('prompt-workflow-section').classList.add('active');initializePromptWorkflowView();</script></body></html>''')

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
