"""使用本机现有 Edge 的离线浏览器验收；拦截所有网络请求。"""

import json
import sys
from urllib.parse import parse_qs, urlsplit
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def test_results_and_manual_forms_in_browser(tmp_path):
    data = {"items": [{"任务名称": "测试任务", "搜索关键字": "球鞋", "AI标准": "测试标准", "商品信息": {
        "商品标题": "测试球鞋 42码", "当前售价": "¥200", "商品鞋码": "42", "商品ID": "1",
        "商品链接": "https://example.test/?id=1", "商品图片列表": []},
        "dewu_comparison": {"status": "complete", "source": "测试_full_data.jsonl", "item_id": "1", "size": "42",
                            "profit_cents": 8163, "net_price_cents": 28163, "sales": {"7": 0, "30": 2, "60": None}, "queried_at": "2026-10-17"}}],
        "tasks": [], "total_items": 1}
    requests = []
    automatic = {"enabled": True, "fail_save": False, "can_manage": True}

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge" if sys.platform == "win32" else None, headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def route_request(route):
            url = route.request.url
            requests.append((url, route.request.post_data))
            if "/api/results/files" in url:
                value = {"files": ["测试_full_data.jsonl"]}
            elif "/api/results/" in url:
                value = data
            elif "/api/dewu-comparison/settings" in url:
                if automatic["fail_save"]:
                    route.fulfill(status=500, content_type="application/json", body=json.dumps({"detail": "保存开关失败"}, ensure_ascii=False))
                    return
                automatic["enabled"] = json.loads(route.request.post_data)["auto_calculate"]
                value = {"auto_calculate": automatic["enabled"]}
            elif "/api/dewu-comparison/status" in url:
                value = {"can_manage": automatic["can_manage"], "active": False, "paused": False, "blocked_reason": "凭证失效", "auto_calculate": automatic["enabled"]}
            elif "/api/dewu-comparison?" in url:
                value = {"can_manage": True, "runtime": {}, "counts": {"queued": 0, "running": 0, "manual": 1, "complete": 0, "partial": 0}, "total_items": 1,
                         "items": [{"source": "测试_full_data.jsonl", "item_id": "1", "title": "待核对球鞋", "price": "¥200", "reason": "多个规格", "article_no": "ABC-123", "size": "42", "recognition": {}, "candidates": [{"sku_id": 100, "size": "42", "color": "黑", "net_price_cents": 28163}]}]}
            elif "/api/dewu-comparison/" in url:
                value = {"status": "queued", "queued_count": 125}
            elif url == "https://dewu.test/":
                route.fulfill(content_type="text/html", body='<html><meta charset="utf-8"><body><main id="test-main"></main></body></html>')
                return
            else:
                route.fulfill(status=404, body="")
                return
            route.fulfill(content_type="application/json", body=json.dumps(value, ensure_ascii=False))

        page.route("**/*", route_request)
        page.goto("https://dewu.test/")
        for style in ("style.css", "dewu_comparison.css"):
            page.add_style_tag(path=str(ROOT / "static/css" / style))
        for script in ("app_state.js", "templates.js", "dewu_comparison_view.js", "shoe_size.js", "api.js", "render.js", "results_view.js"):
            page.add_script_tag(path=str(ROOT / "static/js/modules" / script))
        page.evaluate("document.querySelector('main').innerHTML = templates.results(); document.querySelector('section').classList.add('active'); Notification.warning = message => { window.testWarning = message; };")
        page.evaluate("initializeResultsView()")
        page.wait_for_selector('.dewu-refresh-item')
        page.click('#toggle-dewu-filter')
        assert page.locator('#dewu-auto-calculate').is_checked()
        page.locator('.switch:has(#dewu-auto-calculate)').click()
        page.wait_for_function("!document.getElementById('dewu-auto-calculate').disabled && document.getElementById('dewu-results-status').textContent.includes('已关闭')")
        assert not automatic["enabled"]
        assert '凭证失效' in page.inner_text('#dewu-results-status')
        assert page.evaluate('dewuFilterState.minimum') is None
        automatic["fail_save"] = True
        page.locator('.switch:has(#dewu-auto-calculate)').click()
        page.wait_for_function("!document.getElementById('dewu-auto-calculate').disabled && document.getElementById('dewu-results-status').textContent.includes('保存开关失败')")
        assert not page.locator('#dewu-auto-calculate').is_checked()
        automatic["fail_save"] = False
        assert page.input_value('#dewu-min-sales-7') == ''
        assert page.locator('#dewu-min-sales-30').is_disabled()
        page.fill('#dewu-min-profit', '81.63')
        page.check('[name="dewu-days"][value="30"]')
        assert page.locator('#dewu-min-sales-30').is_enabled()
        page.fill('#dewu-min-sales-7', '-1')
        page.click('#dewu-filter-panel button[type="submit"]')
        assert page.evaluate("dewuFilterState.minimum") is None
        assert not page.locator('#dewu-min-sales-7').evaluate('(input) => input.checkValidity()')
        page.fill('#dewu-min-sales-7', '1.5')
        page.click('#dewu-filter-panel button[type="submit"]')
        assert page.evaluate("dewuFilterState.minimum") is None
        assert not page.locator('#dewu-min-sales-7').evaluate('(input) => input.checkValidity()')
        page.fill('#dewu-min-sales-7', '0')
        page.fill('#dewu-min-sales-30', '2')
        page.click('#dewu-filter-panel button[type="submit"]')
        page.wait_for_function("dewuFilterState.minimum === '81.63' && document.querySelector('.dewu-card-details')?.textContent.includes('30 天销量：2')")
        assert any('min_profit=81.63' in url for url, _ in requests)
        assert any('min_sales_7=0' in url and 'min_sales_30=2' in url for url, _ in requests)
        assert '7 天销量 ≥0；30 天销量 ≥2' in page.inner_text('#dewu-results-status')
        page.screenshot(path=str(tmp_path / "results-desktop.png"), full_page=True, animations="disabled")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.screenshot(path=str(tmp_path / "results-mobile.png"), full_page=True, animations="disabled")
        page.click('#refresh-dewu-range')
        page.wait_for_function("document.getElementById('dewu-results-status').textContent.includes('125')")
        submitted_range = [json.loads(body) for url, body in requests if url.endswith('/refresh')][-1]
        assert submitted_range['min_sales_7'] == 0
        assert submitted_range['min_sales_30'] == 2
        # 页面重新进入时恢复已应用条件，普通刷新不会重新请求得物。
        page.evaluate("resultsRefreshInterval?.stop(); document.querySelector('main').innerHTML = templates.results(); document.querySelector('section').classList.add('active'); initializeResultsView()")
        page.wait_for_selector('.dewu-refresh-item')
        page.click('#toggle-dewu-filter')
        assert not page.locator('#dewu-auto-calculate').is_checked()
        assert page.input_value('#dewu-min-sales-7') == '0'
        assert page.input_value('#dewu-min-sales-30') == '2'
        page.uncheck('[name="dewu-days"][value="30"]')
        assert page.locator('#dewu-min-sales-30').is_disabled()
        assert page.input_value('#dewu-min-sales-30') == ''
        page.click('#dewu-filter-panel button[type="submit"]')
        page.wait_for_function("dewuFilterState.days.length === 1 && document.querySelector('.dewu-card-details')?.textContent.includes('7 天销量：0') && !document.querySelector('.dewu-card-details')?.textContent.includes('30 天销量')")
        last_result_url = [url for url, _ in requests if '/api/results/' in url and '/files' not in url][-1]
        assert parse_qs(urlsplit(last_result_url).query)['min_sales_7'] == ['0']
        assert 'min_sales_30' not in parse_qs(urlsplit(last_result_url).query)
        # 未应用的周期草稿不能让取消后的界面与实际展示不一致。
        page.check('[name="dewu-days"][value="60"]')
        page.fill('#dewu-min-sales-60', '100')
        page.click('#cancel-dewu-filter')
        assert page.evaluate("dewuFilterState.minimum") is None
        assert page.evaluate("Object.values(dewuFilterState.salesMinimums).every(value => value === null)")
        assert page.input_value('#dewu-min-sales-7') == ''
        assert page.locator('[name="dewu-days"][value="7"]').is_checked()
        assert not page.locator('[name="dewu-days"][value="60"]').is_checked()
        assert page.locator('#dewu-min-sales-60').is_disabled()
        assert sum(url.endswith('/refresh') for url, _ in requests) == 1
        assert not automatic["enabled"]
        page.evaluate("document.querySelector('main').innerHTML = templates['manual-processing'](); document.querySelector('section').classList.add('active'); initializeManualProcessingView()")
        page.wait_for_selector('.dewu-manual-card')
        page.select_option('select[name="sku_id"]', '100')
        page.click('.dewu-manual-card button[type="submit"]')
        page.wait_for_function("document.querySelector('.dewu-form-status').textContent.includes('已加入')")
        submitted = [json.loads(body) for url, body in requests if url.endswith('/correct')]
        assert submitted[-1]['sku_id'] == 100
        page.fill('input[name="article_no"]', 'NEW-123')
        assert page.input_value('select[name="sku_id"]') == ''
        assert page.locator('select[name="sku_id"] option[value="100"]').evaluate('(option) => option.disabled'), errors
        page.screenshot(path=str(tmp_path / "manual-mobile.png"), full_page=True, animations="disabled")
        automatic["can_manage"] = False
        page.evaluate("resultsRefreshInterval?.stop(); document.querySelector('main').innerHTML = templates.results(); document.querySelector('section').classList.add('active'); initializeResultsView()")
        page.wait_for_function("document.getElementById('dewu-results-status').textContent.includes('已关闭')")
        page.click('#toggle-dewu-filter')
        assert page.locator('#dewu-auto-calculate').is_disabled()
        settings_count = sum('/settings' in url for url, _ in requests)
        switch_box = page.locator('.switch:has(#dewu-auto-calculate)').bounding_box()
        page.mouse.click(switch_box['x'] + switch_box['width'] / 2, switch_box['y'] + switch_box['height'] / 2)
        assert not page.locator('#dewu-auto-calculate').is_checked()
        assert sum('/settings' in url for url, _ in requests) == settings_count
        assert not errors
        browser.close()
