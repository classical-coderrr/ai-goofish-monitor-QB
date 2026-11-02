"""审核继续按钮的就地反馈、更新失败恢复及重复请求保护。全部网络隔离。"""

import copy
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('mode', ['failed-refresh', 'success', 'continue-error', 'network-retry', 'server-error-retry', 'timeout', 'blocked-cleanup'])
def test_continue_feedback_is_visible_at_footer_and_retry_is_idempotent(tmp_path, mode):
    tasks = [{'key': 'shoe', 'name': '鞋子任务'}]
    version = {'algorithm': 'jieba-accurate-v1', 'package': '0.42.1', 'dictionary': 'fixed'}
    run = {'id': 'review-run', 'status': 'awaiting_keywords', 'revision': 1, 'tasks': tasks,
           'financial_protection_version': 1, 'has_snapshot': True, 'summary': {'keywords': 20},
           'keyword_refresh_needed': mode == 'failed-refresh', 'keyword_rules_legacy': mode == 'failed-refresh',
           'keyword_cleanup_blocked': mode == 'blocked-cleanup'}
    if mode == 'failed-refresh':
        run['keyword_refresh'] = {'id': 'old-refresh', 'status': 'failed', 'keyword_version': version,
                                  'message': '中文分词词典不可用，请检查依赖'}
    calls, errors, held = [], [], []
    refresh_polls = 0
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='msedge' if sys.platform == 'win32' else None, headless=True)
        page = browser.new_page(viewport={'width': 1300, 'height': 850})
        page.on('pageerror', lambda error: errors.append(str(error)))
        if mode == 'timeout':
            page.clock.install()

        def route(route):
            nonlocal refresh_polls
            path = urlsplit(route.request.url).path
            if path == '/':
                route.fulfill(content_type='text/html', body='<html><meta charset="utf-8"><main></main></html>'); return
            body = json.loads(route.request.post_data) if route.request.post_data else None
            if body is not None:
                calls.append((path, body))
            if path.endswith('/settings'):
                value = {'settings': {'all_tasks': True, 'rules': {}}, 'revision': 1, 'tasks': tasks,
                         'can_review': True, 'can_manage_tasks': True, 'financial_protection_version': 1,
                         'keyword_version': version}
            elif path.endswith('/runs'):
                value = {'items': [run], 'total_items': 1}
            elif path.endswith('/refresh-keywords'):
                assert mode == 'failed-refresh'
                run['keyword_refresh'] = {'id': 'retry-refresh', 'status': 'running', 'keyword_version': version, 'stage': '提取完整词语'}
                value = copy.deepcopy(run)
            elif path.endswith('/continue'):
                requests = [body for path, body in calls if path.endswith('/continue')]
                if mode == 'continue-error':
                    route.fulfill(status=409, content_type='application/json', body=json.dumps({'detail': '审核状态已变化，请刷新'}, ensure_ascii=False)); return
                if mode == 'timeout':
                    held.append(route); return
                run.update(status='complete', revision=3, stage='清理完成')
                if mode in ('network-retry', 'server-error-retry') and len(requests) == 1:
                    if mode == 'network-retry':
                        route.abort('failed')
                    else:
                        route.fulfill(status=503, content_type='application/json', body=json.dumps({'detail': '服务响应失败，后台可能已经处理'}, ensure_ascii=False))
                    return
                value = run
            elif path.endswith('/review-run'):
                if run.get('keyword_refresh', {}).get('status') == 'running':
                    refresh_polls += 1
                    if refresh_polls >= 2:
                        run.update(keyword_refresh_needed=False, keyword_rules_legacy=False, revision=2)
                        run['keyword_refresh'].update(status='complete')
                value = run
            elif path.endswith('/terms'):
                value = {'items': [{'id': str(i), 'word': '退换货', 'task_key': 'shoe', 'task': '鞋子任务',
                         'status': 'pending', 'example': f'第{i}件签收后7天退换货。完整原文用于核对商品内容。'} for i in range(20)], 'total_items': 20}
            elif path.endswith('/results') or path.endswith('/libraries') or path.endswith('/libraries/versions'):
                value = {'items': [], 'total_items': 0}
            else:
                route.fulfill(status=404); return
            route.fulfill(content_type='application/json', body=json.dumps(value, ensure_ascii=False))

        page.route('**/*', route)
        page.goto('https://continue-review.test/')
        for name in ('style.css', 'product_cleaning.css'):
            page.add_style_tag(path=str(ROOT / 'static/css' / name))
        for name in ('templates.js', 'product_cleaning_view.js'):
            page.add_script_tag(path=str(ROOT / 'static/js/modules' / name))
        page.evaluate("document.querySelector('main').innerHTML=templates['product-cleaning']();document.querySelector('section').classList.add('active');initializeProductCleaningView()")
        page.wait_for_selector('.pc-keyword-item')
        page.wait_for_function("!document.querySelector('#product-cleaning-section').hasAttribute('aria-busy')")
        footer = page.locator('.pc-review-footer')
        footer.scroll_into_view_if_needed()
        button = page.locator('[data-pc-continue]')
        if mode == 'failed-refresh':
            assert button.is_disabled()
            assert '词典不可用' in page.locator('[data-pc-continue-blocked]').inner_text()
            assert not calls
            page.click('[data-pc-review-refresh-keywords]')
            page.wait_for_function("!document.querySelector('[data-pc-continue]').disabled")
            assert len(calls) == 1 and calls[0][0].endswith('/refresh-keywords')
        elif mode == 'blocked-cleanup':
            assert button.is_disabled()
            assert '清理记录' in page.locator('[data-pc-continue-blocked]').inner_text()
            assert not calls
            browser.close(); return
        button.click()
        if mode == 'timeout':
            page.wait_for_function("document.querySelector('[data-pc-review-status]').textContent.includes('正在提交')")
            page.clock.fast_forward(30001)
            page.wait_for_function("document.querySelector('[data-pc-review-status]').textContent.includes('超时')")
            assert button.is_enabled()
            assert len(held) == 1
        elif mode == 'continue-error':
            page.wait_for_function("document.querySelector('[data-pc-review-status]').textContent.includes('审核状态已变化')")
            assert button.is_enabled()
        elif mode in ('network-retry', 'server-error-retry'):
            page.wait_for_function("!document.querySelector('#product-cleaning-section').hasAttribute('aria-busy')")
            assert page.locator('[data-pc-review-status]').inner_text()
            button.click()
            page.wait_for_function("document.querySelector('#pc-current').textContent.includes('已完成')")
            requests = [body for path, body in calls if path.endswith('/continue')]
            assert len(requests) == 2 and requests[0] == requests[1]
        else:
            page.wait_for_function("document.querySelector('#pc-current').textContent.includes('已完成')")
            assert '关键词审核已结束' in page.locator('[data-pc-review-status]').inner_text()
        assert page.locator('[data-pc-review-status]').is_visible()
        assert not errors, errors
        browser.close()
