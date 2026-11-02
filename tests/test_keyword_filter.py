"""关键词准入离线验证；不加载真实配置，不访问平台或数据库。"""

import ast
import copy
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from src.image_prefilter import PrefilterItemRejected, PrefilterRiskControl, prefilter_page
from src.keyword_filter import missing_product_keywords


ROOT = Path(__file__).resolve().parents[1]


class KeywordRuleTests(unittest.TestCase):
    def test_unrelated_products_from_the_nike_run_are_rejected(self):
        for item_id, title, description, labels in (
            ("1090906132463", "【全新正品】YONEX AD-ACCEL网球鞋，蓝色，45码",
             "专业网球鞋，动力垫科技，轻便透气，四季都能穿。", [{"propertyName": "品牌", "valueName": "YONEX/尤尼克斯"}]),
            ("1090548188630", "Partical Fever网球裙", "全新，M码，适合网球、羽毛球、日常运动。", []),
        ):
            with self.subTest(item_id=item_id):
                self.assertEqual(missing_product_keywords("耐克", {"商品标题": title},
                    {"title": title, "desc": description, "cpvLabels": labels}), ["耐克"])

    def test_full_description_and_structured_attributes_rescue_truncated_listing(self):
        for detail in (
            {"desc": "前文" * 300 + "耐克运动鞋，吊牌在。"},
            {"title": "耐克运动鞋"},
            {"cpvLabels": [{"propertyName": "品牌", "valueName": "Nike/耐克"}]},
            {"itemLabelExtList": [{"propertyText": "品牌", "valueText": "Nike/耐克"}]},
            {"itemLabelExtList": [{"propertyText": "品牌", "text": "Nike/耐克"}]},
        ):
            with self.subTest(detail=detail):
                self.assertEqual(missing_product_keywords("耐克", {"商品标题": "运动鞋..."}, detail), [])

    def test_case_fullwidth_and_layout_whitespace(self):
        for keyword, title in (("耐克", "全新耐 克运动鞋"),
                               ("ＮＩＫＥ", "nIKe运动鞋"), ("nike", "NI K E 运动鞋")):
            with self.subTest(keyword=keyword, title=title):
                self.assertEqual(missing_product_keywords(keyword, {"商品标题": title}, {}), [])

    def test_user_keyword_is_not_expanded_into_synonyms(self):
        for keyword, title in (("耐克", "全新NIKE运动鞋"), ("Nike", "耐克运动鞋"),
                               ("苹果", "全新 Apple 手机"), ("阿迪达斯", "adidas 运动鞋")):
            with self.subTest(keyword=keyword, title=title):
                self.assertEqual(missing_product_keywords(keyword, {"商品标题": title}, {}), [keyword])

    def test_all_space_separated_terms_are_required_across_product_fields(self):
        item = {"商品标题": "mardi 小雏菊"}
        self.assertEqual(missing_product_keywords("mardi 卫衣", item, {"desc": "短袖"}), ["卫衣"])
        self.assertEqual(missing_product_keywords("mardi 卫衣", item, {"desc": "卫衣，闲置"}), [])
        self.assertEqual(missing_product_keywords("耐克 红色", {"商品标题": "耐克"},
                         {"cpvLabels": [{"valueName": "红色"}]}), [])

    def test_mixed_chinese_english_query_does_not_require_adjacent_terms(self):
        for title in ("mardi腊肠狗卫衣 L码", "Mardi Mercredi小雏菊刺绣卫衣",
                      "卫衣，MARDI MERCREDI，全新带吊牌"):
            with self.subTest(title=title):
                self.assertEqual(missing_product_keywords("mardi卫衣", {"商品标题": title}, {}), [])
                self.assertEqual(missing_product_keywords("卫衣mardi", {"商品标题": title}, {}), [])
        self.assertEqual(missing_product_keywords("ＭＡＲＤＩ卫衣", {"商品标题": "卫衣"},
                         {"cpvLabels": [{"valueName": "Mardi Mercredi"}]}), [])

    def test_mixed_query_still_requires_every_term_without_splitting_a_single_script(self):
        self.assertEqual(missing_product_keywords("mardi卫衣", {"商品标题": "Mardi短袖"}, {}), ["卫衣"])
        self.assertEqual(missing_product_keywords("mardi卫衣", {"商品标题": "其他品牌卫衣"}, {}), ["mardi"])
        self.assertEqual(missing_product_keywords("mardi卫衣", {}, {}), ["mardi", "卫衣"])
        self.assertEqual(missing_product_keywords("耐克", {"商品标题": "耐磨克服困难"}, {}), ["耐克"])
        self.assertEqual(missing_product_keywords("AJ1鞋", {"商品标题": "AJ2运动鞋"}, {}), ["AJ1"])
        self.assertEqual(missing_product_keywords("a.b卫衣", {"商品标题": "axb卫衣"}, {}), ["a.b"])

    def test_metadata_seller_ai_and_links_do_not_count_as_product_evidence(self):
        item = {"商品标题": "YONEX网球鞋", "任务名称": "耐克", "搜索关键字": "耐克",
                "卖家昵称": "耐克鞋店", "商品链接": "https://fixture.invalid/耐克",
                "ai_analysis": {"reason": "耐克"}, "商品标签": ["耐克"]}
        detail = {"keyword": "耐克", "sellerDO": {"nick": "耐克"},
                  "cpvLabels": [{"propertyName": "耐克", "valueName": "YONEX"}]}
        self.assertEqual(missing_product_keywords("耐克", item, detail), ["耐克"])

    def test_empty_invalid_and_missing_content_fail_closed(self):
        for keyword in (None, "", " \t ", 123):
            with self.subTest(keyword=keyword):
                self.assertTrue(missing_product_keywords(keyword, {"商品标题": "耐克"}, {}))
        for item, detail in ((None, None), ({}, {}), ({"商品标题": ["耐克"]}, {"desc": 123}),
                             ({}, {"cpvLabels": "耐克", "itemLabelExtList": [None, "耐克"]})):
            with self.subTest(item=item, detail=detail):
                self.assertEqual(missing_product_keywords("耐克", item, detail), ["耐克"])

    def test_literals_are_not_regex_and_separate_fields_are_not_concatenated(self):
        self.assertEqual(missing_product_keywords("a.b", {"商品标题": "axb"}, {}), ["a.b"])
        self.assertEqual(missing_product_keywords("a.b", {"商品标题": "A.B"}, {}), [])
        self.assertEqual(missing_product_keywords("nike", {"商品标题": "ni"}, {"desc": "ke"}), ["nike"])


def scraper_namespace():
    tree = ast.parse((ROOT / "src/scraper.py").read_text(encoding="utf-8"))
    gate = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                and node.name == "_passes_product_keyword_rule")
    from src.keyword_exclusion import matching_excluded_keywords
    from src.parsers import attach_product_description
    exclusion_gate = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                          and node.name == "_passes_keyword_exclusion")

    async def monitor_page(context, hidden_mode, task):
        # 主分支统一通过采集窗口工厂建页；守卫测试只使用合成页面。
        return await context.new_page()

    namespace = {"missing_product_keywords": missing_product_keywords, "log_time": Mock(),
                 "matching_excluded_keywords": matching_excluded_keywords, "exclusion_settings": {},
                 "attach_product_description": attach_product_description,
                 "_new_monitor_page": monitor_page, "hidden_headed_mode": False}
    exec(compile(ast.Module(body=[exclusion_gate], type_ignores=[]), "<scraper exclusion gate>", "exec"), namespace)
    exec(compile(ast.Module(body=[gate], type_ignores=[]), "<scraper keyword gate>", "exec"), namespace)
    return tree, namespace


class ScraperKeywordGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_image_path_rejects_before_model_and_candidate_checkpoint(self):
        tree, namespace = scraper_namespace()
        collect = next(node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)
                       and node.name == "collect_prefilter_images")
        pages = []

        async def new_page():
            page = SimpleNamespace(goto=AsyncMock(), close=AsyncMock(), is_closed=lambda: False)
            pages.append(page)
            return page

        async def safe_get(data, *keys, default=None):
            for key in keys:
                if not isinstance(data, dict) or key not in data:
                    return default
                data = data[key]
            return data

        details = [
            {"ret": ["SUCCESS::调用成功"], "data": {"itemDO": {"desc": "YONEX 网球鞋"}}},
            {"ret": ["SUCCESS::调用成功"], "data": {"itemDO": {"desc": "完整正文：耐克运动鞋", "imageInfos": [{"url": "https://img.alicdn.com/fixture.jpg"}]}}},
        ]

        load_detail = AsyncMock(side_effect=lambda *args: (SimpleNamespace(ok=True), details.pop(0)))

        namespace.update(keyword="耐克", task_name="关键词验证", random_sleep=AsyncMock(),
                         context=SimpleNamespace(new_page=new_page), safe_get=safe_get,
                         DETAIL_API_URL_PATTERN="detail-api", load_detail_response=load_detail,
                         PrefilterRiskControl=PrefilterRiskControl,
                         PrefilterItemRejected=PrefilterItemRejected, current_account_name=None,
                         state_file_path=None)
        factory = ast.parse("def factory():\n    cookie_fingerprint = None\n    return None\n").body[0]
        factory.body[1:] = [copy.deepcopy(collect), ast.Return(value=ast.Name(id="collect_prefilter_images", ctx=ast.Load()))]
        module = ast.fix_missing_locations(ast.Module(body=[factory], type_ignores=[]))
        exec(compile(module, "<actual scraper collection>", "exec"), namespace)
        items = [{"商品ID": "bad", "商品标题": "YONEX", "商品链接": "https://fixture.invalid/bad"},
                 {"商品ID": "good", "商品标题": "运动鞋...", "商品链接": "https://fixture.invalid/good"}]
        recognize = AsyncMock(return_value={"status": "PASS"})
        reject = AsyncMock()
        accepted = await prefilter_page(items, collect=namespace['factory'](), recognize=recognize,
                                       is_duplicate=AsyncMock(return_value=False), reject=reject,
                                       progress=Mock())
        self.assertEqual([entry['item']['商品ID'] for entry in accepted], ['good'])
        recognize.assert_awaited_once_with(items[1])
        reject.assert_not_awaited()
        self.assertNotIn("商品图片列表", items[0])
        namespace['log_time'].assert_any_call("关键词校验未通过，跳过商品 #bad：缺少关键词 耐克。", task_name="关键词验证")
        for page in pages:
            page.close.assert_awaited_once()

    async def test_normal_path_cannot_reach_ai_or_save_when_keyword_is_missing(self):
        tree, namespace = scraper_namespace()
        guard = next(node for node in ast.walk(tree) if isinstance(node, ast.If)
                     and isinstance(node.test, ast.UnaryOp) and isinstance(node.test.operand, ast.Call)
                     and isinstance(node.test.operand.func, ast.Name)
                     and node.test.operand.func.id == "_passes_product_keyword_rule"
                     and any(isinstance(arg, ast.Name) and arg.id == 'item_data' for arg in node.test.operand.args))
        for ai_enabled in (True, False):
            with self.subTest(ai_enabled=ai_enabled):
                function = ast.parse("async def run():\n    for item_data, item_do in pairs:\n        pass\n        if ai_enabled:\n            await analyze(item_data)\n        await save(item_data)\n        await notify(item_data)\n").body[0]
                function.body[0].body[0] = copy.deepcopy(guard)
                namespace.update(keyword='耐克', task_name='关键词验证', ai_enabled=ai_enabled,
                                 pairs=[({'商品ID': 'bad', '商品标题': 'YONEX'}, {'desc': '网球鞋'}),
                                        ({'商品ID': 'good', '商品标题': '运动鞋'}, {'desc': '耐克'})],
                                 analyze=AsyncMock(), save=AsyncMock(), notify=AsyncMock(),
                                 current_account_name=None, state_file_path=None, random_sleep=AsyncMock())
                exec(compile(ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[])), "<actual scraper gate>", 'exec'), namespace)
                await namespace['run']()
                expected = namespace['pairs'][1][0]
                namespace['save'].assert_awaited_once_with(expected)
                namespace['notify'].assert_awaited_once_with(expected)
                namespace['random_sleep'].assert_awaited_once_with(15, 30)
                if ai_enabled:
                    namespace['analyze'].assert_awaited_once_with(expected)
                else:
                    namespace['analyze'].assert_not_awaited()
        # 普通路径的实际守卫必须先于卖家采集、贝叶斯、AI、保存和通知。
        for name in ('fetch_user_profile', 'build_bayes_precalc', 'get_ai_analysis', 'save_to_jsonl', 'send_all_notifications'):
            later_calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                           and isinstance(node.func, ast.Name) and node.func.id == name and node.lineno > guard.lineno]
            self.assertTrue(later_calls, name)


if __name__ == '__main__':
    unittest.main()
