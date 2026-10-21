"""排除关键词离线验收；使用合成商品与配置，不访问真实账号或数据库。"""

import ast
import asyncio
import copy
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Dict, List, Optional, Union
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import BackgroundTasks, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from src import task as local_task
from src.image_prefilter import PrefilterItemRejected, PrefilterRiskControl, prefilter_page
from src.keyword_exclusion import KeywordExclusionTaskSettings, matching_excluded_keywords
from src.web.models import Task, TaskGenerateRequestWithReference, TaskUpdate
from tests.test_keyword_filter import scraper_namespace


ROOT = Path(__file__).resolve().parents[1]
SETTINGS = {"exclude_keywords_enabled": True, "exclude_keywords": ["维修", "求购", "a.b", "red tag"]}


def isolated_task_manager():
    """执行真实路由及配置合并函数，隔离服务初始化、输出流替换和外部 I/O。"""
    source = ROOT / "src/web/task_manager.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    names = {"update_task_api", "duplicate_task", "_normalize_task_dict", "_normalize_update_data",
             "_make_unique_task_name", "_sanitize_task_name", "_normalize_bayes_profile_value",
             "_normalize_price_sort_order_value"}
    nodes = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
    assert {node.name for node in nodes} == names
    for node in nodes:
        node.decorator_list = []
    module = ModuleType("isolated_keyword_task_api")
    module.__dict__.update(Dict=Dict, Any=Any, List=List, Optional=Optional, Union=Union,
                           Task=Task, TaskUpdate=TaskUpdate, BackgroundTasks=BackgroundTasks,
                           Request=Request, JSONResponse=JSONResponse, HTTPException=HTTPException,
                           KeywordExclusionTaskSettings=KeywordExclusionTaskSettings,
                           _get_owner_id=Mock(), get_storage=Mock(), _refresh_local_scheduler=AsyncMock(),
                           _maybe_copy_criteria_file=AsyncMock(), build_virtual_prompt_path=lambda value: value)
    bool_fields = next(node.value for node in tree.body if isinstance(node, ast.Assign)
                       and any(isinstance(target, ast.Name) and target.id == "BOOL_FIELDS" for target in node.targets))
    module.BOOL_FIELDS = ast.literal_eval(bool_fields)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), module.__dict__)
    return module


task_manager = isolated_task_manager()


def task_payload(**changes):
    return dict(task_name="离线验收", keyword="耐克", description="合成需求", enabled=True,
                max_pages=1, personal_only=False, ai_prompt_base_file="prompts/base_prompt.txt",
                ai_prompt_criteria_file="criteria/fixture.txt", **changes)


@pytest.mark.parametrize("item,detail,expected", [
    ({"商品标题": "耐克维修件"}, {}, ["维修"]),
    ({"商品标题": "耐克鞋"}, {"desc": "求购同款，仅供维修"}, ["维修", "求购"]),
    ({"商品描述": "ＲＥＤ ＴＡＧ"}, {}, ["red tag"]),
    ({}, {"title": "A.B 耐克"}, ["a.b"]),
    ({"商品标题": "axb，redtag"}, {}, []),
    ({"商品标题": "red"}, {"desc": " tag"}, []),
    ({"商品标题": "耐克", "卖家昵称": "维修"}, {"sellerDO": {"nick": "求购"}}, []),
    ({}, {"cpvLabels": [{"valueName": "维修"}]}, []),
    ({"商品标题": None}, {"desc": ["维修"]}, []),
    (None, None, []),
])
def test_literal_title_and_description_matching(item, detail, expected):
    assert matching_excluded_keywords(SETTINGS, item, detail) == expected


def test_disabled_and_changed_rules_allow_previously_excluded_item():
    item = {"商品标题": "耐克维修件"}
    assert matching_excluded_keywords(SETTINGS, item) == ["维修"]
    assert matching_excluded_keywords({**SETTINGS, "exclude_keywords_enabled": False}, item) == []
    assert matching_excluded_keywords({**SETTINGS, "exclude_keywords": ["求购"]}, item) == []
    assert matching_excluded_keywords({}, item) == []


@pytest.mark.parametrize("model", [Task, local_task.Task])
def test_full_task_defaults_cleaning_and_copy(model):
    legacy = model(**task_payload())
    assert legacy.exclude_keywords_enabled is False
    assert legacy.exclude_keywords == []
    configured = model(**task_payload(exclude_keywords_enabled=True,
                                     exclude_keywords=[" 维修 ", "", "ＡＢＣ", "abc", "red tag"]))
    assert configured.exclude_keywords == ["维修", "ＡＢＣ", "red tag"]
    assert model(**configured.model_dump()).exclude_keywords == configured.exclude_keywords
    request = TaskGenerateRequestWithReference(**configured.model_dump())
    assert request.exclude_keywords == configured.exclude_keywords


@pytest.mark.parametrize("changes", [
    {"exclude_keywords_enabled": True},
    {"exclude_keywords_enabled": True, "exclude_keywords": [" ", "　"]},
    {"exclude_keywords_enabled": "true"},
    {"exclude_keywords": "维修"},
    {"exclude_keywords": [123]},
    {"exclude_keywords": None},
])
def test_invalid_configuration_is_rejected(changes):
    with pytest.raises(ValidationError):
        Task(**task_payload(**changes))


@pytest.mark.parametrize("model", [TaskUpdate, local_task.TaskUpdate])
def test_partial_update_does_not_add_defaults(model):
    assert model(keyword="鞋").model_dump(exclude_unset=True) == {"keyword": "鞋"}
    assert model(exclude_keywords_enabled=False).model_dump(exclude_unset=True) == {
        "exclude_keywords_enabled": False}
    assert model(exclude_keywords_enabled=True).model_dump(exclude_unset=True) == {
        "exclude_keywords_enabled": True}


@pytest.mark.parametrize("changes,expected_enabled,expected_words", [
    ({"keyword": "鞋"}, True, ["维修"]),
    ({"exclude_keywords_enabled": False}, False, ["维修"]),
    ({"exclude_keywords": [" 求购 ", "求购"]}, True, ["求购"]),
    ({"exclude_keywords_enabled": False, "exclude_keywords": []}, False, []),
])
def test_update_api_merges_and_preserves_settings(changes, expected_enabled, expected_words):
    storage = Mock()
    storage.get_tasks.return_value = [task_payload(exclude_keywords_enabled=True, exclude_keywords=["维修"])]
    storage.save_task.side_effect = lambda data, owner_id: data
    with patch.object(task_manager, "_get_owner_id", return_value="owner-a"), \
            patch.object(task_manager, "get_storage", return_value=storage), \
            patch.object(task_manager, "_refresh_local_scheduler", new=AsyncMock()):
        response = asyncio.run(task_manager.update_task_api(0, TaskUpdate(**changes), Mock(), Mock()))
    assert response["task"]["exclude_keywords_enabled"] is expected_enabled
    assert response["task"]["exclude_keywords"] == expected_words
    assert storage.save_task.call_args.kwargs == {"owner_id": "owner-a"}


def test_update_api_can_enable_existing_words_and_rejects_empty_merged_state():
    storage = Mock()
    storage.get_tasks.return_value = [task_payload(exclude_keywords=["维修"])]
    storage.save_task.side_effect = lambda data, owner_id: data
    with patch.object(task_manager, "_get_owner_id", return_value="owner-a"), \
            patch.object(task_manager, "get_storage", return_value=storage), \
            patch.object(task_manager, "_refresh_local_scheduler", new=AsyncMock()):
        result = asyncio.run(task_manager.update_task_api(
            0, TaskUpdate(exclude_keywords_enabled=True), Mock(), Mock()))
        assert result["task"]["exclude_keywords"] == ["维修"]
        storage.get_tasks.return_value = [task_payload(exclude_keywords_enabled=True, exclude_keywords=["维修"])]
        storage.save_task.reset_mock()
        with pytest.raises(HTTPException, match="有效关键词") as error:
            asyncio.run(task_manager.update_task_api(0, TaskUpdate(exclude_keywords=[]), Mock(), Mock()))
        assert error.value.status_code == 422
        storage.save_task.assert_not_called()


def test_duplicate_api_preserves_exclusion_settings():
    storage = Mock()
    storage.get_tasks.return_value = [task_payload(**SETTINGS)]
    storage.save_task.side_effect = lambda data, owner_id: data
    with patch.object(task_manager, "_get_owner_id", return_value="owner-a"), \
            patch.object(task_manager, "get_storage", return_value=storage), \
            patch.object(task_manager, "_maybe_copy_criteria_file", new=AsyncMock(return_value="criteria/copy.txt")), \
            patch.object(task_manager, "_refresh_local_scheduler", new=AsyncMock()):
        result = asyncio.run(task_manager.duplicate_task(0, Mock()))
    assert result["task"]["task_name"] != "离线验收"
    assert result["task"]["exclude_keywords_enabled"] is True
    assert result["task"]["exclude_keywords"] == SETTINGS["exclude_keywords"]


def test_local_configuration_roundtrip(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    config.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(local_task, "CONFIG_FILE", str(config))
    asyncio.run(local_task.add_task(local_task.Task(**task_payload(**SETTINGS))))
    task = asyncio.run(local_task.get_task(0))
    assert task.exclude_keywords == SETTINGS["exclude_keywords"]
    task.exclude_keywords_enabled = False
    asyncio.run(local_task.update_task(0, task))
    saved = asyncio.run(local_task.get_task(0))
    assert saved.exclude_keywords_enabled is False
    assert saved.exclude_keywords == SETTINGS["exclude_keywords"]
    assert not config.read_bytes().startswith(b"\xef\xbb\xbf")


def test_postgres_extension_fields_roundtrip_without_schema_change():
    tree = ast.parse((ROOT / "src/storage/postgres_adapter.py").read_text(encoding="utf-8"))
    adapter = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "PostgresAdapter")
    methods = [node for node in adapter.body if isinstance(node, ast.FunctionDef)
               and node.name in {"_split_task_payload", "_merge_task_filters"}]
    namespace = {"Dict": Dict, "Any": Any, "Task": SimpleNamespace(__table__=SimpleNamespace(
        columns=[SimpleNamespace(name=key) for key in ("task_name", "owner_id", "filters")]))}
    exec(compile(ast.Module(body=methods, type_ignores=[]), "postgres-fields", "exec"), namespace)
    split = namespace["_split_task_payload"](None, {"task_name": "离线验收", "owner_id": "owner-a", **SETTINGS})
    assert split["filters"] == SETTINGS
    assert namespace["_merge_task_filters"](None, split)["exclude_keywords"] == SETTINGS["exclude_keywords"]


def test_image_collection_checks_required_keywords_then_exclusion_before_recognition():
    tree, namespace = scraper_namespace()
    collect = next(node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)
                   and node.name == "collect_prefilter_images")
    events = []
    positive = namespace["_passes_product_keyword_rule"]
    exclusion = namespace["_passes_keyword_exclusion"]

    def positive_gate(*args):
        events.append((args[1]["商品ID"], "关键词"))
        return positive(*args)

    def exclusion_gate(*args):
        events.append((args[1]["商品ID"], "排除词"))
        return exclusion(*args)

    async def safe_get(data, *keys, default=None):
        for key in keys:
            if not isinstance(data, dict) or key not in data:
                return default
            data = data[key]
        return data

    pages = []

    async def new_page():
        page = SimpleNamespace(close=AsyncMock(), is_closed=lambda: False)
        pages.append(page)
        return page

    async def detail_response(page, url, pattern):
        return SimpleNamespace(ok=True), {"ret": ["SUCCESS"], "data": {"itemDO": {
            "desc": "维修过" if url.endswith("excluded") else "完好", "imageInfos": []}}}

    namespace.update(keyword="耐克", task_name="离线验收", exclusion_settings=SETTINGS,
                     _passes_product_keyword_rule=positive_gate, _passes_keyword_exclusion=exclusion_gate,
                     random_sleep=AsyncMock(), context=SimpleNamespace(new_page=new_page), safe_get=safe_get,
                     load_detail_response=detail_response, DETAIL_API_URL_PATTERN="detail",
                     PrefilterRiskControl=PrefilterRiskControl, PrefilterItemRejected=PrefilterItemRejected,
                     current_account_name=None, state_file_path=None)
    factory = ast.parse("def factory():\n    cookie_fingerprint = None\n    return None\n").body[0]
    factory.body[1:] = [copy.deepcopy(collect), ast.Return(value=ast.Name(id="collect_prefilter_images", ctx=ast.Load()))]
    exec(compile(ast.fix_missing_locations(ast.Module(body=[factory], type_ignores=[])), "collect", "exec"), namespace)
    items = [{"商品ID": key, "商品标题": title, "商品链接": "https://fixture/" + key}
             for key, title in (("unrelated", "其他品牌"), ("excluded", "耐克鞋"), ("good", "耐克鞋"))]
    recognize = AsyncMock(return_value={"status": "PASS"})
    reject = AsyncMock()
    accepted = asyncio.run(prefilter_page(items, collect=namespace["factory"](), recognize=recognize,
                                         is_duplicate=AsyncMock(return_value=False), reject=reject, progress=Mock()))
    assert events == [("unrelated", "关键词"), ("excluded", "关键词"), ("excluded", "排除词"),
                      ("good", "关键词"), ("good", "排除词")]
    assert [entry["item"]["商品ID"] for entry in accepted] == ["good"]
    recognize.assert_awaited_once_with(items[-1])
    reject.assert_not_awaited()
    for page in pages:
        page.close.assert_awaited_once()


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("ai_enabled", [True, False])
def test_normal_path_excludes_before_analysis_save_dedup_and_notification(enabled, ai_enabled):
    tree, namespace = scraper_namespace()
    guards = [node for node in ast.walk(tree) if isinstance(node, ast.If)
              and isinstance(node.test, ast.UnaryOp) and isinstance(node.test.operand, ast.Call)
              and isinstance(node.test.operand.func, ast.Name)
              and node.test.operand.func.id in {"_passes_product_keyword_rule", "_passes_keyword_exclusion"}
              and any(isinstance(arg, ast.Name) and arg.id == "item_data" for arg in node.test.operand.args)]
    guards.sort(key=lambda node: node.lineno)
    assert [node.test.operand.func.id for node in guards] == ["_passes_product_keyword_rule", "_passes_keyword_exclusion"]
    for name in ("fetch_user_profile", "build_bayes_precalc", "get_ai_analysis", "save_to_jsonl", "send_all_notifications"):
        assert any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                   and node.func.id == name and node.lineno > guards[-1].lineno for node in ast.walk(tree))
    function = ast.parse("async def run():\n    for item_data, item_do in pairs:\n        pass\n        if ai_enabled:\n            await analyze(item_data)\n        await save(item_data)\n        await dedup(item_data)\n        await notify(item_data)\n").body[0]
    function.body[0].body[:1] = copy.deepcopy(guards)
    namespace.update(keyword="耐克", task_name="离线验收", exclusion_settings={**SETTINGS, "exclude_keywords_enabled": enabled},
                     pairs=[({"商品ID": "excluded", "商品标题": "耐克鞋"}, {"desc": "维修件"}),
                            ({"商品ID": "good", "商品标题": "耐克鞋"}, {})],
                     ai_enabled=ai_enabled, analyze=AsyncMock(), save=AsyncMock(), dedup=AsyncMock(), notify=AsyncMock(),
                     current_account_name=None, state_file_path=None, random_sleep=AsyncMock())
    exec(compile(ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[])), "normal-gates", "exec"), namespace)
    asyncio.run(namespace["run"]())
    expected = [namespace["pairs"][1][0]] if enabled else [pair[0] for pair in namespace["pairs"]]
    for name in ("save", "dedup", "notify"):
        assert [call.args[0] for call in namespace[name].await_args_list] == expected
    assert namespace["analyze"].await_count == (len(expected) if ai_enabled else 0)
