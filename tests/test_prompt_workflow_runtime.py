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
import json
from pathlib import Path
import httpx
from openai import BadRequestError
from unittest.mock import Mock, AsyncMock, patch
from types import SimpleNamespace
dotenv.load_dotenv = Mock(return_value=False)
dotenv.dotenv_values = Mock(return_value={})
from src.workflow_ai import WorkflowAIRuntime
from src.prompt_workflow import agent_response_schema
async def verify():
    create = AsyncMock(return_value={"choices":[{"message":{"content":"阶段结果"},"finish_reason":"stop"}]})
    client = Mock()
    client.with_options.return_value = client
    client.chat.completions.create = create
    http = SimpleNamespace(aclose=AsyncMock())
    params = {"model":"用户默认模型", "temperature":0.5,"max_tokens":1000}
    with patch('src.workflow_ai._resolve_criteria_ai_runtime', return_value=(client, "用户默认模型", http, None)) as resolver, patch('src.workflow_ai.config.get_ai_request_params', return_value=params) as builder, patch('src.workflow_ai.config.ENABLE_RESPONSE_FORMAT', return_value=True), patch('src.workflow_ai.config.AI_PARAMETER_FALLBACK_ENABLED', return_value=False):
        runtime = WorkflowAIRuntime('owner-id')
        assert await runtime.generate('first') == '阶段结果'
        assert await runtime.generate('second') == '阶段结果'
        resolver.assert_called_once_with('owner-id')
        builder.assert_called_once()
        assert all(call.kwargs['model']=='用户默认模型' and call.kwargs['max_tokens']==1000 for call in create.call_args_list)
        event = AsyncMock()
        assert await runtime.generate_stage('stage input', 'requirements', on_event=event) == '阶段结果'
        sent = create.call_args.kwargs['response_format']
        assert sent['type'] == 'json_schema' and sent['json_schema']['strict'] is True
        assert sent['json_schema']['schema'] == agent_response_schema('requirements')
        assert event.call_args.args[1]['output_mode'] == 'json_schema'

        error = BadRequestError('fixture', response=httpx.Response(400, request=httpx.Request('POST', 'https://fixture.invalid')), body={'code':'unsupported_parameter','param':'response_format'})
        response = {"choices":[{"message":{"content":"兼容结果"},"finish_reason":"stop"}]}
        create.reset_mock()
        create.side_effect = [error, response]
        with patch('src.workflow_ai.config.AI_PARAMETER_FALLBACK_ENABLED', return_value=True):
            assert await runtime.generate_stage('fallback input', 'writer', on_event=event) == '兼容结果'
        assert create.await_count == 2
        assert 'response_format' in create.call_args_list[0].kwargs
        assert 'response_format' not in create.call_args_list[1].kwargs
        assert event.call_args.args[1]['output_mode'] == 'text_fallback'
        for error in (error, RuntimeError('network failure')):
            create.reset_mock(); create.side_effect = error
            try:
                await runtime.generate_stage('no retry', 'writer')
            except Exception:
                pass
            else:
                raise AssertionError('failed call accepted')
            assert create.await_count == 1
        await runtime.close()
        http.aclose.assert_awaited_once()
    codex = SimpleNamespace(model_name='固定Codex模型', generate_text_with_timeout=AsyncMock(return_value='Codex产物'), generate_text_with_images_with_timeout=AsyncMock(return_value='视觉产物'))
    with patch('src.workflow_ai._resolve_criteria_ai_runtime', return_value=(None, '', None, codex)):
        runtime = WorkflowAIRuntime('owner-id')
        assert runtime.model_info['name']=='固定Codex模型'
        assert await runtime.generate('codex input')=='Codex产物'
        codex.generate_text_with_timeout.assert_awaited_once_with('codex input', timeout_seconds=900)
        await runtime.generate_stage('structured codex', 'writer')
        codex.generate_text_with_timeout.assert_awaited_with('structured codex', timeout_seconds=900, response_schema=agent_response_schema('writer'))
        await runtime.generate_stage('vision codex', 'vision', image_paths=['fixture.png'])
        codex.generate_text_with_images_with_timeout.assert_awaited_once_with('vision codex', ['fixture.png'], timeout_seconds=900, response_schema=agent_response_schema('vision'))
        await runtime.close()

    # 验证专用Schema真正进入CLI参数，旧自由文本入口仍不携带Schema。
    from src.codex_provider import CodexProvider
    provider = CodexProvider(model_name='固定Codex模型')
    provider.executable = 'fake-codex'; provider.launch_command = ['fake-codex']
    prepared = SimpleNamespace(directory=Path.cwd(), local_paths=[], requested_count=0, cleanup=Mock())
    async def launch(*args, **kwargs):
        if '--output-schema' in args:
            schema = json.loads(Path(args[args.index('--output-schema')+1]).read_text(encoding='utf-8'))
            assert schema == agent_response_schema('writer')
        Path(args[args.index('--output-last-message')+1]).write_text('stage output', encoding='utf-8')
        return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b'', b'')))
    with patch.object(provider, 'prepare_images', AsyncMock(return_value=prepared)), patch('src.codex_provider.asyncio.create_subprocess_exec', side_effect=launch) as launch_mock:
        assert await provider.generate_text_with_timeout('input', response_schema=agent_response_schema('writer')) == 'stage output'
        assert '--output-schema' in launch_mock.call_args.args
        assert await provider.generate_text_with_timeout('legacy input') == 'stage output'
        assert '--output-schema' not in launch_mock.call_args.args
    assert prepared.cleanup.call_count == 2
asyncio.run(verify())
'''
        with tempfile.TemporaryDirectory(dir=parent) as directory:
            environment = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}
            result = subprocess.run([sys.executable, "-B", "-c", source], cwd=directory, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
