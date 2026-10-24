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


@pytest.mark.parametrize("tier,expected_overrides", [
    ("", []),
    ("default", ['service_tier="default"']),
    ("fast", ['service_tier="fast"', "features.fast_mode=true"]),
])
def test_model_and_speed_are_scoped_to_one_codex_call(tmp_path, monkeypatch, tier, expected_overrides):
    captured = {}

    class FakeProcess:
        returncode = 0

        async def communicate(self, _content):
            Path(captured["output_path"]).write_text('{"ok":true}', encoding="utf-8")
            return b"", b""

    async def fake_subprocess(*args, **_kwargs):
        captured["args"] = args
        captured["output_path"] = args[args.index("--output-last-message") + 1]
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subprocess)
    provider = CodexProvider(model_name="gpt-6.1-sol", service_tier=tier)
    provider.executable = "codex"
    provider.launch_command = ["codex"]
    images = SimpleNamespace(directory=tmp_path, local_paths=[], requested_count=0, failed_count=0)
    asyncio.run(provider.analyze("测试", images, attempt=1, structured_output=False))

    args = captured["args"]
    assert args[args.index("--model") + 1] == "gpt-6.1-sol"
    assert "--ignore-user-config" in args
    for override in expected_overrides:
        assert override in args
    if not tier:
        assert not any(arg.startswith("service_tier=") for arg in args)


def test_explicit_blank_user_settings_do_not_inherit_global_model_or_speed(monkeypatch):
    monkeypatch.setenv("CODEX_MODEL_NAME", "global-model")
    monkeypatch.setenv("CODEX_SERVICE_TIER", "fast")
    monkeypatch.setenv("GOOFISH_CODEX_MODEL_NAME", "")
    monkeypatch.setenv("GOOFISH_CODEX_SERVICE_TIER", "")
    provider = CodexProvider()
    assert provider.model_name == ""
    assert provider.service_tier == ""
    assert CodexProvider(model_name="", service_tier="").service_tier == ""


def test_unsupported_speed_is_rejected_before_launch():
    with pytest.raises(ValueError, match="CODEX_SERVICE_TIER"):
        CodexProvider(service_tier="ultrafast")


@pytest.mark.parametrize("module_name", ["src.web.task_manager", "src.web.scheduler"])
def test_worker_receives_only_owners_model_and_speed(module_name):
    import ast
    from typing import Dict, Optional

    source = Path(*module_name.split(".")).with_suffix(".py").read_text(encoding="utf-8")
    function = next(node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)
                    and node.name == "_apply_owner_ai_env_overrides")
    namespace = {"Dict": Dict, "Optional": Optional, "is_multi_user_mode": lambda: True,
                 "logger": SimpleNamespace(info=lambda *args, **kwargs: None),
                 "get_storage": lambda: SimpleNamespace(
        get_default_api_config=lambda _owner: {"extra_config": {
            "AI_PROVIDER": "codex", "CODEX_MODEL_NAME": "gpt-6-luna", "CODEX_SERVICE_TIER": "default",
        }},
    )}
    exec(compile(ast.Module(body=[function], type_ignores=[]), module_name, "exec"), namespace)
    child_env = {"CODEX_MODEL_NAME": "global-model", "CODEX_SERVICE_TIER": "fast"}
    namespace["_apply_owner_ai_env_overrides"](child_env, "owner-1")
    assert child_env["GOOFISH_CODEX_MODEL_NAME"] == "gpt-6-luna"
    assert child_env["GOOFISH_CODEX_SERVICE_TIER"] == "default"
