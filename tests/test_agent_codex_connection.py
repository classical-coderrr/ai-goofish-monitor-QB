"""Agent Codex 错误必须准确显示、脱敏并有限重试，不触发业务删除。"""

import asyncio
import json

import pytest

from src.codex_provider import CodexProviderError, _summarize_cli_stderr
from src import product_organize_agent_ai as ai


def test_cli_error_after_banner_is_not_hidden_and_credentials_are_redacted():
    banner = "\n".join(f"启动信息 {index}" for index in range(25))
    raw = banner + '\nError: stream disconnected before completion\n{"access_token":"private-token", "api_key":"secret-key", "client_secret":"private-client"}\nAuthorization: Bearer another-secret\nProxy-Authorization: Basic dGVzdC1zZWNyZXQ='
    summary = _summarize_cli_stderr(raw.encode('utf-8'))
    assert 'stream disconnected' in summary and '启动信息' not in summary
    assert all(secret not in summary for secret in ('private-token', 'secret-key', 'private-client', 'another-secret', 'dGVzdC1zZWNyZXQ='))


@pytest.mark.parametrize('message,retry', [
    ('Codex CLI 退出码为 1。\nError: stream disconnected before completion', True),
    ('Error: error sending request for url', True), ('Error: HTTP 503', True),
    ('Error: HTTP 401 Unauthorized', False), ('Error: HTTP 403 forbidden', False),
    ('Error: invalid_json_schema', False), ('Error: model_not_found', False),
    ('无法启动 Codex CLI', False), ('Error: unknown failure', False),
])
def test_temporary_classification_keeps_configuration_errors_separate(message, retry):
    assert ai.temporary_cli_failure(CodexProviderError(message)) is retry


@pytest.mark.parametrize('retryable', [True, False])
def test_actual_agent_codex_path_retries_once_or_surfaces_safe_reason(retryable):
    entry = {'id': 'one', 'target': '运动鞋', 'title': '书包', 'description': ''}
    class Codex:
        calls = 0
        async def generate_text_with_timeout(self, prompt, **kwargs):
            self.calls += 1
            if self.calls == 1 or not retryable:
                raise CodexProviderError('Error: stream disconnected' if retryable else 'Error: model_not_found')
            return json.dumps({'results': [{'id': 'one', 'conclusion': 'irrelevant', 'reason': '实际出售书包', 'evidence': [{'field': 'title', 'quote': '书包'}]}]}, ensure_ascii=False)
    codex = Codex()
    context = {'codex': codex, 'client': None, 'model': 'configured-model'}
    if retryable:
        rows = asyncio.run(ai.classify(context, [entry], '工作说明', lambda: None))
        assert rows[0]['conclusion'] == 'irrelevant' and codex.calls == 2
    else:
        with pytest.raises(ai.ConfigurationError, match='model_not_found') as captured:
            asyncio.run(ai.classify(context, [entry], '工作说明', lambda: None))
        assert '检查登录' not in str(captured.value) and codex.calls == 1


def test_second_cli_transport_error_stops_and_retains_error_detail():
    class Codex:
        calls = 0
        async def generate_text_with_timeout(self, *args, **kwargs):
            self.calls += 1
            raise CodexProviderError('Error: HTTP 503 temporary unavailable')
    codex = Codex()
    with pytest.raises(ai.CallFailure, match='503'):
        asyncio.run(ai.classify({'codex': codex}, [], '工作说明', lambda: None))
    assert codex.calls == 2
