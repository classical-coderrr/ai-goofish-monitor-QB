"""货号识别开启网页搜索时，不改变其他 Codex 调用的默认隔离。"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.codex_provider import CodexProvider


@pytest.mark.parametrize("allow_search,expected", [
    (False, 'web_search="disabled"'),
    (True, 'web_search="live"'),
])
def test_web_search_is_scoped_to_explicit_call(tmp_path, monkeypatch, allow_search, expected):
    captured = {}

    class FakeProcess:
        returncode = 0

        async def communicate(self, content):
            captured["prompt"] = content.decode("utf-8")
            Path(captured["output_path"]).write_text('{"status":"not_found"}', encoding="utf-8")
            return b"", b""

    async def fake_subprocess(*args, **kwargs):
        captured["args"] = args
        captured["output_path"] = args[args.index("--output-last-message") + 1]
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subprocess)
    provider = CodexProvider(model_name="gpt-6-luna")
    provider.executable = "codex"
    provider.launch_command = ["codex"]
    images = SimpleNamespace(directory=tmp_path, local_paths=[], requested_count=0, failed_count=0)
    raw = asyncio.run(provider.analyze(
        "核对商品货号", images, attempt=1, structured_output=False,
        allow_web_search=allow_search,
    ))
    assert raw == '{"status":"not_found"}'
    assert expected in captured["args"]
    assert "features.shell_tool=false" in captured["args"]
    assert ("只允许使用内置网页搜索" in captured["prompt"]) is allow_search
