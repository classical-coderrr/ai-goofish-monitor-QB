"""使用已有 Edge 离线检查清洗页面；所有请求由夹具拦截。"""

import copy
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("initially_configured", [True, False])
def test_cleaning_form_review_export_delivery(tmp_path, initially_configured):
    rule = {"tasks": [], "min_profit": "100" if initially_configured else None, "sales_days": 7, "min_sales": 10 if initially_configured else None}
    delivery = {"mode": "off", "schedule": {"kind": "daily", "times": ["09:00"], "weekdays": [0], "once_at": None},
                "wecom": {"enabled": False, "config_id": "", "has_webhook_url": False},
                "feishu": {"enabled": False, "app_id": "", "receive_id_type": "chat_id", "receive_id": "", "has_app_secret": False}}
    rows = [{"source": "测试_full_data.jsonl", "item_id": str(index), "fingerprint": "a" * 64, "task": "测试任务",
             "title": '<测试球鞋>', "description": '商品描述<script>bad()</script>', "article_no": "TEST-01", "size": "42", "price_cents": 20000,
             "net_price_cents": 30000, "profit_cents": 10000, "sales_days": 7, "sales": 10, "queried_at": "2026-10-19",
             "category": "pending", "threshold": "passed", "review_status": "pending", "reason": "", "reviewed_at": "", "reviewed_by": "",
             "link": "https://example.test/item", "image_link": "https://example.test/image.jpg"} for index in range(2)]
    calls, batches, errors = [], [], []
    if not initially_configured:
        for row in rows:
            row.update(category="unconfigured", threshold="unconfigured")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge" if sys.platform == "win32" else None, headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1200})
        page.on("pageerror", lambda error: errors.append(str(error)))

        def route_request(route):
            request = route.request
            calls.append((request.url, request.post_data))
            parsed = urlsplit(request.url)
            path = parsed.path
            if request.url == "https://cleaning.test/":
                route.fulfill(content_type="text/html", body='<html lang="zh-CN"><meta charset="utf-8"><body><main id="test-main"></main></body></html>')
                return
            if path.endswith('/settings'):
                value = {"rule": rule, "delivery": delivery, "can_review": True, "can_notify": True, "wecom_configs": []}
            elif path.endswith('/items'):
                category = parse_qs(parsed.query).get("category", ["pending"])[0]
                selected = rows if category == "all" else [row for row in rows if row["category"] == category]
                value = {"items": selected, "counts": {"pending": sum(row["category"] == 'pending' for row in rows),
                    "approved": 0, "rejected": sum(row["category"] == 'rejected' for row in rows),
                    "unconfigured": sum(row["category"] == 'unconfigured' for row in rows), "excluded_manual": 3},
                    "tasks": ["测试任务", "测试任务二", "其他任务"], "total_items": len(selected), "ready": rule["min_profit"] is not None and rule["min_sales"] is not None}
            elif path.endswith('/review'):
                payload = json.loads(request.post_data)
                assert payload["reason"] == ""
                for row in rows:
                    if row["item_id"] in [item["item_id"] for item in payload["items"]]:
                        row.update(category=payload["status"], review_status=payload["status"])
                value = {"saved": len(payload["items"]), "items": [{**item, "success": True} for item in payload["items"]]}
            elif path.endswith('/rule'):
                rule.update(json.loads(request.post_data))
                for row in rows:
                    if row["category"] == "unconfigured":
                        row.update(category="pending", threshold="passed")
                value = rule
            elif path.endswith('/delivery'):
                payload = json.loads(request.post_data)
                assert payload["schedule"]["times"] == ["10:00", "18:30"]
                assert payload["wecom"]["enabled"]
                delivery.update(payload)
                value = delivery
            elif path.endswith('/batches') and request.method == 'POST':
                payload = json.loads(request.post_data)
                value = {"id": payload["request_id"], "created_at": "2026-10-19T10:00:00+08:00", "status": "generated", "channels": {},
                         "files": [{"category": category, "rows": 0, "filename": "测试.xlsx"} for category in ("approved", "rejected")]}
                batches.append(value)
            elif path.endswith('/batches'):
                value = {"items": batches, "total_items": len(batches)}
            else:
                route.fulfill(status=404, body="")
                return
            route.fulfill(content_type="application/json", body=json.dumps(value, ensure_ascii=False))

        page.route('**/*', route_request)
        page.goto('https://cleaning.test/')
        for css in ('style.css', 'result_cleaning.css'):
            page.add_style_tag(path=str(ROOT / 'static/css' / css))
        for script in ('templates.js', 'dewu_comparison_view.js', 'result_cleaning_view.js'):
            page.add_script_tag(path=str(ROOT / 'static/js/modules' / script))
        page.evaluate("document.querySelector('main').innerHTML = templates['result-cleaning'](); document.querySelector('section').classList.add('active')")
        page.evaluate('initializeResultCleaningView()')
        page.wait_for_selector('.cleaning-select')
        assert page.locator('[data-category="all"]').get_attribute('class').endswith('is-active')
        assert page.locator('#cleaning-items tr').count() == 2
        if not initially_configured:
            assert '待设置门槛 2' in page.inner_text('#cleaning-counts')
            assert page.locator('#cleaning-export').is_disabled()
            assert page.locator('#cleaning-select-all').is_disabled()
            assert page.locator('#cleaning-review-tools').is_hidden()
            assert page.locator('[data-review]').count() == 0
            page.click('[data-category="pending"]')
            page.wait_for_function("document.querySelector('#cleaning-items').textContent.includes('可切换')")
            page.click('[data-category="all"]')
            page.wait_for_selector('.cleaning-select')
            page.fill('[name="min_profit"]', '100')
            page.fill('[name="min_sales"]', '10')
            page.click('#cleaning-rule button[type="submit"]')
            page.wait_for_function("document.querySelector('#cleaning-status').textContent.includes('规则已保存')")
            assert page.locator('#cleaning-export').is_enabled()
            assert page.locator('#cleaning-select-all').is_enabled()
        assert page.locator('[name="sales_days"]').get_attribute('multiple') is None
        assert page.locator('#cleaning-items script').count() == 0
        assert page.locator('#cleaning-reason').get_attribute('required') is None
        scope = page.locator('#cleaning-task-scope')
        scope.locator('[data-task-mode="selected"]').click()
        page.click('#cleaning-rule button[type="submit"]')
        page.wait_for_function("document.querySelector('#cleaning-status').textContent.includes('请至少勾选一个任务')")
        assert rule['tasks'] == []
        scope.locator('[data-task-select-all]').click()
        scope.locator('[data-task-clear]').click()
        scope.locator('[data-task-choice]').nth(0).check()
        scope.locator('[data-task-choice]').nth(1).check()
        page.click('#cleaning-reload')
        page.wait_for_function("!document.querySelector('#result-cleaning-section').hasAttribute('aria-busy')")
        assert scope.locator('[data-task-choice]:checked').count() == 2
        assert '未保存' in page.inner_text('#cleaning-rule-hint')
        page.click('#cleaning-rule button[type="submit"]')
        page.wait_for_function("document.querySelector('#cleaning-status').textContent.includes('规则已保存')")
        assert rule['tasks'] == ['测试任务', '测试任务二']
        page.check('#cleaning-select-all')
        page.click('[data-batch-review="rejected"]')
        page.wait_for_function("document.querySelector('#cleaning-status').textContent.includes('已保存 2 件')")
        page.click('[data-category="rejected"]')
        page.wait_for_selector('.cleaning-select')
        assert page.locator('#cleaning-items tr').count() == 2
        page.select_option('[name="sales_days"]', '30')
        page.fill('[name="min_sales"]', '50')
        page.click('#cleaning-rule button[type="submit"]')
        page.wait_for_function("document.querySelector('#cleaning-status').textContent.includes('规则已保存')")
        assert rule['sales_days'] == 30 and rule['min_sales'] == 50
        page.click('#cleaning-export')
        page.wait_for_selector('#cleaning-history a')
        assert page.locator('#cleaning-history a').count() == 2
        page.click('#cleaning-delivery-panel summary')
        page.select_option('[name="mode"]', 'scheduled')
        page.fill('[name="times"]', '10:00,18:30')
        page.check('[name="wecom_enabled"]')
        page.fill('[name="wecom_url"]', 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test')
        page.click('#cleaning-delivery button[type="submit"]')
        page.wait_for_function("document.querySelector('#cleaning-status').textContent.includes('发送设置已保存')")
        assert page.input_value('[name="wecom_url"]') == ''
        page.evaluate("document.querySelector('main').innerHTML = templates['result-cleaning'](); document.querySelector('section').classList.add('active')")
        page.evaluate('initializeResultCleaningView()')
        assert page.locator('#cleaning-task-scope [data-task-choice]:checked').count() == 2
        assert page.locator('#cleaning-task-scope [data-task-mode="selected"]').get_attribute('aria-pressed') == 'true'
        page.locator('h2').evaluate("element => element.scrollIntoView({block: 'start', behavior: 'instant'})")
        page.screenshot(path=str(tmp_path / 'cleaning-desktop.png'), full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        page.locator('h2').evaluate("element => element.scrollIntoView({block: 'start', behavior: 'instant'})")
        page.screenshot(path=str(tmp_path / 'cleaning-mobile.png'), full_page=True)
        assert page.locator('body').evaluate('(element) => element.scrollWidth') <= 410
        assert not errors
        browser.close()
