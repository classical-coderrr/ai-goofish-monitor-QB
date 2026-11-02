"""旧词榜自动更新及人工审核关口，浏览器请求全部为合成替身。"""

import copy
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("mode", ["success", "failed", "readonly", "completed", "zero", "cancel", "version-changed"])
def test_old_keyword_board_updates_once_and_never_continues_automatically(tmp_path, mode):
    tasks = [{"key": "shoe", "name": "运动鞋任务"}]
    run = {"id": "old-keywords", "status": "complete" if mode == "completed" else "awaiting_keywords", "revision": 1,
           "has_snapshot": True, "financial_protection_version": 1, "tasks": tasks,
           "keyword_refresh_needed": mode != "completed", "keyword_rules_legacy": True,
           "summary": {"keywords": 1}}
    calls, errors = [], []
    version = {"algorithm": "jieba-accurate-v1", "package": "0.42.1", "dictionary": "new-dictionary"}
    if mode == 'version-changed':
        run['keyword_refresh'] = {"id": "previous-update", "status": "complete", "keyword_version": {**version, "dictionary": "old-dictionary"}}
    polls = 0
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge" if sys.platform == "win32" else None, headless=True)
        page = browser.new_page(viewport={"width": 1400, "height": 1000})
        page.on('pageerror', lambda error: errors.append(str(error)))
        def route(route):
            nonlocal polls
            request = route.request; path = urlsplit(request.url).path
            if path == '/':
                route.fulfill(content_type='text/html', body='<html><meta charset="utf-8"><main></main></html>'); return
            if request.post_data:
                calls.append((path, json.loads(request.post_data)))
            if path.endswith('/settings'):
                value = {"settings": {"all_tasks": True, "rules": {}}, "revision": 1, "tasks": tasks,
                         "can_review": mode != 'readonly', "can_manage_tasks": mode != 'readonly', "financial_protection_version": 1, "keyword_version": version}
            elif path.endswith('/runs'):
                value = {"items": [run], "total_items": 1}
            elif path.endswith('/refresh-keywords'):
                assert mode not in ('readonly', 'completed')
                run['keyword_refresh'] = {"id": "refresh-one", "status": "running", "stage": "提取完整词语", "processed": 1, "total": 2, "keyword_version": version}
                value = copy.deepcopy(run)
            elif path.endswith('/cancel'):
                run['keyword_refresh'].update(status='cancelled', message='更新已取消，旧词榜保留')
                value = run
            elif path.endswith('/old-keywords'):
                if run.get('keyword_refresh') and run['keyword_refresh']['status'] == 'running' and mode != 'cancel':
                    polls += 1
                    if polls >= 2:
                        if mode == 'failed':
                            run['keyword_refresh'].update(status='failed', message='隔离更新失败')
                        else:
                            run.update(keyword_refresh_needed=False, keyword_rules_legacy=False, revision=2, working_snapshot='working-keywords-new.json')
                            run['keyword_refresh'].update(status='complete')
                            run['summary']['keywords'] = 0 if mode == 'zero' else 1
                value = run
            elif path.endswith('/terms'):
                updated = not run['keyword_rules_legacy']
                rows = [] if updated and mode == 'zero' else [{"id": "word", "task_key": "shoe", "word": '退换货' if updated else '天退换货',
                    "example": '签收后7天退换货。', "status": 'pending'}]
                value = {"items": rows, "total_items": len(rows)}
            elif path.endswith('/libraries') or path.endswith('/libraries/versions') or path.endswith('/results'):
                value = {"items": [], "total_items": 0}
            else:
                route.fulfill(status=404); return
            route.fulfill(content_type='application/json', body=json.dumps(value, ensure_ascii=False))
        page.route('**/*', route)
        page.goto('https://refresh.test/')
        for css in ('style.css', 'product_cleaning.css'):
            page.add_style_tag(path=str(ROOT / 'static/css' / css))
        for script in ('templates.js', 'product_cleaning_view.js'):
            page.add_script_tag(path=str(ROOT / 'static/js/modules' / script))
        page.evaluate("document.querySelector('main').innerHTML=templates['product-cleaning']();document.querySelector('section').classList.add('active');initializeProductCleaningView()")
        page.wait_for_selector('.pc-keyword-item')
        if mode in ('readonly', 'completed'):
            assert page.locator('[data-pc-keyword-version]').is_visible()
            assert page.locator('[data-pc-refresh-keywords]').is_hidden()
            assert not calls
        else:
            assert page.locator('[data-pc-continue]').is_disabled()
            assert page.locator('[data-pc-instant]').is_disabled()
            assert page.locator('[data-pc-cancel-keywords]').is_visible()
            page.locator('.pc-keyword-sentence').hover()
            if mode == 'cancel':
                page.click('[data-pc-cancel-keywords]')
                page.wait_for_function("document.querySelector('[data-pc-keyword-refresh-text]').textContent.includes('已取消')")
            elif mode == 'failed':
                page.wait_for_function("document.querySelector('[data-pc-keyword-refresh-text]').textContent.includes('更新失败')")
                assert page.locator('[data-pc-refresh-keywords]').is_visible()
                assert '天退换货' in page.locator('.pc-keyword-heading strong').inner_text()
                # 普通刷新和重新读取历史不会自动反复启动失败任务。
                page.click('[data-pc-refresh]')
            else:
                page.wait_for_function("!document.querySelector('[data-pc-continue]').disabled")
                assert run['status'] == 'awaiting_keywords'
                assert page.locator('[data-pc-keyword-version]').is_hidden()
                if mode == 'zero':
                    assert page.locator('.pc-keyword-item').count() == 0
                else:
                    assert page.locator('.pc-keyword-heading strong').inner_text() == '退换货'
            assert len([body for path, body in calls if path.endswith('/refresh-keywords')]) == 1
            assert not [path for path, body in calls if path.endswith('/continue') or path.endswith('/keyword-cleanups')]
        assert not errors, errors
        browser.close()
