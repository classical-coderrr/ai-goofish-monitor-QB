"""隔离配置读取，验证两种现有供应方式的工作流适配。"""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class WorkflowRuntimeTests(unittest.TestCase):
    def test_fixed_openai_parameters_and_codex_dispatch(self):
        parent = ROOT / ".tmp" / "prompt-workflow" / "20261008" / "runtime"
        parent.mkdir(parents=True, exist_ok=True)
        source = '''
import asyncio
import dotenv
from unittest.mock import Mock, AsyncMock, patch
from types import SimpleNamespace
dotenv.load_dotenv = Mock(return_value=False)
dotenv.dotenv_values = Mock(return_value={})
from src.workflow_ai import WorkflowAIRuntime
async def verify():
    create = AsyncMock(return_value={"choices":[{"message":{"content":"阶段结果"},"finish_reason":"stop"}]})
    client = Mock()
    client.with_options.return_value = client
    client.chat.completions.create = create
    http = SimpleNamespace(aclose=AsyncMock())
    params = {"model":"用户默认模型", "temperature":0.5,"max_tokens":1000}
    with patch('src.workflow_ai._resolve_criteria_ai_runtime', return_value=(client, "用户默认模型", http, None)) as resolver, patch('src.workflow_ai.config.get_ai_request_params', return_value=params) as builder:
        runtime = WorkflowAIRuntime('owner-id')
        assert await runtime.generate('first') == '阶段结果'
        assert await runtime.generate('second') == '阶段结果'
        resolver.assert_called_once_with('owner-id')
        builder.assert_called_once()
        assert all(call.kwargs['model']=='用户默认模型' and call.kwargs['max_tokens']==1000 for call in create.call_args_list)
        await runtime.close()
        http.aclose.assert_awaited_once()
    codex = SimpleNamespace(model_name='固定Codex模型', generate_text_with_timeout=AsyncMock(return_value='Codex产物'))
    with patch('src.workflow_ai._resolve_criteria_ai_runtime', return_value=(None, '', None, codex)):
        runtime = WorkflowAIRuntime('owner-id')
        assert runtime.model_info['name']=='固定Codex模型'
        assert await runtime.generate('codex input')=='Codex产物'
        codex.generate_text_with_timeout.assert_awaited_once_with('codex input', timeout_seconds=900)
        await runtime.close()
asyncio.run(verify())
'''
        with tempfile.TemporaryDirectory(dir=parent) as directory:
            environment = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}
            result = subprocess.run([sys.executable, "-B", "-c", source], cwd=directory, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
