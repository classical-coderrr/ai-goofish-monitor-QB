"""Separate page prefilter: synthetic images, no user data, network or real models."""

import ast
import copy
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any, Dict, Optional
import unittest
from unittest import mock

from pydantic import ValidationError

from src.image_prefilter import (
    PrefilterRiskControl, _parse_prefilter_json, prefilter_analysis,
    prefilter_page, prefilter_result, recognize_product_images, validate_prefilter_result,
)
from src.visual_filters import VisualFilterSettings, enforce_reported_vetoes, is_analysis_recommended
from src.web.models import Task, TaskGenerateRequestWithReference, TaskUpdate
from tests import test_upstream_call_sites as call_sites


ROOT = Path(__file__).resolve().parents[1]
CONFIG = {"image_prefilter_enabled": True, "image_prefilter_requirement": "图片中清楚展示红色吊牌",
          "ai_recommendation_enabled": True}
PAYLOAD = {"status": "PASS", "evidence": "附件1显示红色吊牌", "image_indices": [1]}


class PrefilterValidationTests(unittest.TestCase):
    def test_explicit_evidence_and_actual_attachment_are_required(self):
        for count, expected in ((0, "UNKNOWN"), (1, "PASS")):
            result = validate_prefilter_result(PAYLOAD, "红色吊牌", {"attached_count": count})
            self.assertEqual(result["status"], expected)

    def test_tag_on_last_of_nine_images_can_pass(self):
        payload = {**PAYLOAD, "image_indices": [9]}
        self.assertEqual(validate_prefilter_result(payload, "红色吊牌", {"attached_count": 9})["status"], "PASS")

    def test_malformed_evidence_and_nonexistent_indices_cannot_pass(self):
        for patch in (
            {"image_indices": []}, {"image_indices": [0]}, {"image_indices": [2]},
            {"image_indices": [True]}, {"image_indices": [1.0]}, {"image_indices": [1, 1]},
            {"status": "WARNING"}, {"status": {}}, {"evidence": " "},
        ):
            with self.subTest(patch=patch):
                result = validate_prefilter_result({**PAYLOAD, **patch}, "红色吊牌", {"attached_count": 1})
                self.assertEqual(result["status"], "UNKNOWN")

    def test_duplicate_keys_and_multiple_json_objects_are_rejected(self):
        for text in ('{"status":"FAIL","status":"PASS"}', '{} {}'):
            with self.assertRaises(ValueError):
                _parse_prefilter_json(text)

    def test_candidate_is_never_presented_as_ai_recommendation(self):
        analysis = prefilter_analysis(prefilter_result("红色吊牌", "PASS", "已看到", [1]), candidate=True)
        self.assertEqual(analysis["analysis_stage"], "CANDIDATE_ONLY")
        self.assertFalse(is_analysis_recommended(analysis))

    def test_regression_reported_veto_cannot_be_recommended(self):
        for text in ("仅上身试穿，触发一票否决", "穿过1次，不符合全新要求"):
            analysis = call_sites.valid_analysis()
            analysis.update(recommendation_level="CONDITIONAL_BUY", veto_flags=[text])
            analysis["criteria_analysis"]["用户实际需求与产品描述偏差"] = {"status": "FAIL"}
            result = enforce_reported_vetoes(analysis)
            self.assertFalse(is_analysis_recommended(result))
            self.assertEqual(result["recommendation_level"], "NOT_RECOMMENDED")
            self.assertTrue(result["ai_original_decision"]["is_recommended"])


class PrefilterPageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.items = [{"商品ID": str(index), "商品链接": f"https://fixture.invalid/{index}"} for index in range(30)]

    async def collect(self, item):
        self.events.append(("collect", item["商品ID"]))
        item["商品图片列表"] = ["https://img.alicdn.com/fixture.jpg"]
        return {"data": {"itemDO": {"id": item["商品ID"]}}}

    async def recognize(self, item):
        self.events.append(("recognize", item["商品ID"]))
        status = "PASS" if int(item["商品ID"]) < 7 else "FAIL" if int(item["商品ID"]) < 20 else "UNKNOWN"
        return prefilter_result("红色吊牌", status, "合成图片事实", [1])

    async def reject(self, entry):
        self.events.append(("reject", entry["item"]["商品ID"]))

    async def run_page(self, **overrides):
        args = dict(collect=self.collect, recognize=self.recognize, reject=self.reject,
                    is_duplicate=mock.AsyncMock(return_value=False), progress=mock.Mock())
        args.update(overrides)
        return await prefilter_page(self.items, **args)

    async def test_collects_and_checks_each_product_before_the_next(self):
        accepted = await self.run_page()
        expected_events = []
        for index in range(30):
            item_id = str(index)
            expected_events.extend([("collect", item_id), ("recognize", item_id)])
            if index >= 7:
                expected_events.append(("reject", item_id))
        self.assertEqual(self.events, expected_events)
        self.assertEqual(sum(kind == "recognize" for kind, _ in self.events), 30)
        self.assertEqual(sum(kind == "reject" for kind, _ in self.events), 23)
        self.assertEqual(len(accepted), 7)
        # The recommendation phase receives only survivors after the entire first pass.
        recommender = mock.AsyncMock()
        for entry in accepted:
            await recommender(entry)
        self.assertEqual(recommender.await_count, 7)
        self.assertTrue(all(entry["image_prefilter"]["status"] == "PASS" for entry in accepted))

    async def test_disabled_recommendation_still_returns_candidates_without_calling_it(self):
        settings = VisualFilterSettings(**{**CONFIG, "ai_recommendation_enabled": False})
        accepted = await self.run_page()
        self.assertTrue(settings.image_prefilter_enabled)
        self.assertFalse(settings.ai_recommendation_enabled)
        self.assertTrue(all(prefilter_analysis(entry["image_prefilter"], candidate=True)["analysis_stage"] == "CANDIDATE_ONLY"
                            for entry in accepted))

    async def test_marketplace_risk_stops_page_before_recognition(self):
        async def collect(_item):
            raise PrefilterRiskControl("FAIL_SYS_USER_VALIDATE")
        recognize = mock.AsyncMock()
        with self.assertRaises(PrefilterRiskControl):
            await self.run_page(collect=collect, recognize=recognize)
        recognize.assert_not_awaited()

    async def test_collection_failure_never_enters_recommendation(self):
        async def collect(item):
            if item["商品ID"] == "0":
                raise RuntimeError("fixture failure")
            return await self.collect(item)
        with self.assertLogs("src.image_prefilter", level="WARNING"):
            accepted = await self.run_page(collect=collect)
        self.assertNotIn("0", [entry["item"]["商品ID"] for entry in accepted])
        self.assertNotIn(("recognize", "0"), self.events)

    async def test_dedup_and_debug_limit_precede_image_calls(self):
        accepted = await self.run_page(is_duplicate=mock.AsyncMock(side_effect=lambda item: item["商品ID"] == "0"), limit=3)
        self.assertEqual([entry["item"]["商品ID"] for entry in accepted], ["1", "2", "3"])
        self.assertEqual(sum(kind == "collect" for kind, _ in self.events), 3)


class PrefilterRecognitionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.prepared = SimpleNamespace(local_paths=["fixture.jpg"], requested_count=2, failed_count=1, cleanup=mock.Mock())
        self.processor = SimpleNamespace(prepare_images=mock.AsyncMock(return_value=self.prepared))
        self.processor_factory = mock.Mock(return_value=self.processor)
        self.create = mock.AsyncMock(return_value=call_sites.response(json.dumps(PAYLOAD, ensure_ascii=False)))
        self.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=self.create)))
        self.client.with_options = mock.Mock(return_value=self.client)
        self.transport = SimpleNamespace(aclose=mock.AsyncMock())
        self.resolve = mock.Mock(return_value=(self.client, "fixture", self.transport, None))
        self.item = {"商品图片列表": ["https://img.alicdn.com/fixture.jpg"], "商品标题": "不应进入图片请求的文字"}
        patcher = mock.patch.dict(sys.modules, {
            "src.config": SimpleNamespace(get_ai_request_params=lambda **kwargs: kwargs),
            "src.codex_provider": SimpleNamespace(CodexImageProcessor=self.processor_factory),
            "src.prompt_utils": SimpleNamespace(_resolve_criteria_ai_runtime=self.resolve),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(Path, "read_bytes", return_value=b"synthetic-image")
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_small_image_only_request_has_no_seller_or_recommendation_prompt(self):
        result = await recognize_product_images(self.item, CONFIG, owner_id="owner-a")
        self.assertEqual(result["status"], "PASS")
        self.processor_factory.assert_called_once_with(max_images=9)
        self.resolve.assert_called_once_with("owner-a")
        content = self.create.call_args.kwargs["messages"][0]["content"]
        self.assertNotIn("不应进入图片请求的文字", content[0]["text"])
        self.assertNotIn("criteria_analysis", content[0]["text"])
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.prepared.cleanup.assert_called_once()
        self.transport.aclose.assert_awaited_once()

    async def test_http_images_from_the_target_listing_reach_the_resolver(self):
        urls = [f"http://img.alicdn.com/fixture-{index}.heic" for index in range(1, 6)]
        self.item.update({
            "商品链接": "https://www.goofish.com/item?id=1011668159657",
            "商品图片列表": urls,
        })

        result = await recognize_product_images(self.item, CONFIG)

        self.assertEqual(result["status"], "PASS")
        self.processor.prepare_images.assert_awaited_once_with(urls)

    async def test_downloads_all_fail_skip_model(self):
        self.prepared.local_paths = []
        result = await recognize_product_images(self.item, CONFIG)
        self.assertEqual(result["status"], "UNKNOWN")
        self.create.assert_not_awaited()
        self.prepared.cleanup.assert_called_once()

    async def test_no_images_skip_model_and_runtime_initialization(self):
        result = await recognize_product_images({}, CONFIG)
        self.assertEqual(result["status"], "UNKNOWN")
        self.resolve.assert_not_called()

    async def test_codex_recognizer_uses_same_small_prompt(self):
        codex = SimpleNamespace(prepare_images=self.processor.prepare_images,
                                analyze=mock.AsyncMock(return_value=json.dumps(PAYLOAD, ensure_ascii=False)))
        self.resolve.return_value = (None, "fixture", None, codex)
        self.assertEqual((await recognize_product_images(self.item, CONFIG))["status"], "PASS")
        self.create.assert_not_awaited()
        self.assertFalse(codex.analyze.call_args.kwargs["structured_output"])
        self.prepared.cleanup.assert_called_once()

    async def test_malformed_output_cannot_pass_and_cleans_resources(self):
        self.create.return_value = call_sites.response('{"status":"FAIL","status":"PASS"}')
        with self.assertLogs("src.image_prefilter", level="WARNING"):
            result = await recognize_product_images(self.item, CONFIG)
        self.assertEqual(result["status"], "UNKNOWN")
        self.prepared.cleanup.assert_called_once()
        self.transport.aclose.assert_awaited_once()


class PrefilterTaskTests(unittest.TestCase):
    def test_create_update_copy_and_legacy_defaults(self):
        payload = dict(task_name="fixture", keyword="卫衣", description="合成需求", **CONFIG)
        request = TaskGenerateRequestWithReference(**payload)
        self.assertTrue(request.image_prefilter_enabled)
        task = Task(**payload, enabled=True, max_pages=1, personal_only=True,
                    ai_prompt_base_file="prompts/base_prompt.txt", ai_prompt_criteria_file="criteria/fixture.txt")
        self.assertEqual(Task(**task.model_dump()).image_prefilter_requirement, CONFIG["image_prefilter_requirement"])
        self.assertNotIn("image_prefilter_enabled", TaskUpdate(keyword="new").model_dump(exclude_unset=True))
        self.assertEqual(TaskUpdate(image_prefilter_enabled=False).model_dump(exclude_unset=True), {"image_prefilter_enabled": False})
        self.assertFalse(VisualFilterSettings().image_prefilter_enabled)
        self.assertTrue(VisualFilterSettings().ai_recommendation_enabled)

    def test_invalid_configuration_is_rejected(self):
        for patch in ({"image_prefilter_enabled": "true"}, {"ai_recommendation_enabled": None},
                      {"image_prefilter_requirement": " "}, {"image_prefilter_requirement": "a" * 301}):
            with self.subTest(patch=patch), self.assertRaises(ValidationError):
                VisualFilterSettings(**patch)

    def test_postgres_filters_roundtrip_preserves_owner_and_both_switches(self):
        source = ROOT / "src/storage/postgres_adapter.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "PostgresAdapter")
        nodes = [node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name in {"_split_task_payload", "_merge_task_filters"}]
        namespace = {"Dict": Dict, "Any": Any, "Task": SimpleNamespace(__table__=SimpleNamespace(
            columns=[SimpleNamespace(name=name) for name in ("task_name", "owner_id", "filters")]))}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), namespace)
        split = namespace["_split_task_payload"](None, {"task_name": "fixture", "owner_id": "owner-a", **CONFIG})
        merged = namespace["_merge_task_filters"](None, split)
        self.assertEqual(merged["owner_id"], "owner-a")
        self.assertTrue(merged["image_prefilter_enabled"])
        self.assertTrue(merged["ai_recommendation_enabled"])

    def test_recommendation_readers_exclude_candidate_and_rejected_records(self):
        for path in ("src/scraper.py", "src/web/result_manager.py"):
            namespace = call_sites.load_functions(path, {"_is_ai_recommended"}, {"Optional": Optional, "Dict": Dict, "Any": Any})
            for candidate in (False, True):
                analysis = prefilter_analysis(prefilter_result("红色吊牌", "PASS" if candidate else "FAIL"), candidate=candidate)
                self.assertFalse(namespace["_is_ai_recommended"](analysis))

    def test_actual_scraper_switch_does_not_disable_image_prefilter(self):
        tree = ast.parse((ROOT / "src/scraper.py").read_text(encoding="utf-8"))
        assignment = next(node for node in ast.walk(tree) if isinstance(node, ast.Assign)
                          and any(isinstance(target, ast.Name) and target.id == "recommendation_enabled" for target in node.targets))
        for enabled, skip in ((True, False), (False, False), (True, True)):
            namespace = {"visual_settings": {**CONFIG, "ai_recommendation_enabled": enabled}, "SKIP_AI_ANALYSIS": lambda: skip}
            exec(compile(ast.Module(body=[assignment], type_ignores=[]), "scraper-switch", "exec"), namespace)
            self.assertEqual(namespace["recommendation_enabled"], enabled and not skip)
            self.assertTrue(namespace["visual_settings"]["image_prefilter_enabled"])


class PrefilterScraperCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_scraper_reuses_collected_detail_without_another_page_request(self):
        source = ROOT / "src/scraper.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        branch = next(node for node in ast.walk(tree) if isinstance(node, ast.If)
                      and ast.unparse(node.test) == "cached_entry is None"
                      and any(isinstance(parent, ast.Try) and node in parent.body for parent in ast.walk(tree)))
        parent = next(node for node in ast.walk(tree) if isinstance(node, ast.Try) and branch in node.body)
        reuse = copy.deepcopy(parent.body[1])
        reuse.body = [reuse.body[0]]  # execute the real cached-detail selection only
        reuse.orelse = []
        function = ast.AsyncFunctionDef(
            name="execute", args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]),
            body=[copy.deepcopy(branch), reuse, ast.Return(value=ast.Name(id="detail_json", ctx=ast.Load()))],
            decorator_list=[],
        )
        module = ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[]))
        detail = {"data": {"itemDO": {"fixture": True}}}
        context = SimpleNamespace(new_page=mock.AsyncMock())
        namespace = {"cached_entry": {"detail_json": detail}, "context": context}
        exec(compile(module, str(source), "exec"), namespace)
        self.assertIs(await namespace["execute"](), detail)
        context.new_page.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
