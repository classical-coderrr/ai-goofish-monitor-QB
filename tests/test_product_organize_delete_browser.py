"""离线验证删除确认、跨页全选、取消个别项及只读权限。"""

import json
import sys
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import sync_playwright
from tests.test_product_organize_browser import ROOT


@pytest.mark.parametrize('can_review', [True, False])
def test_delete_selection_all_pages_confirmation_cancel_and_permissions(tmp_path, can_review):
    job_id = 'f22ca031-c60d-4c7a-8b7d-d5665804221b'
    groups = [{'id': format(i, '024x'), 'number': i+1, 'size': 2, 'mode': 'title', 'min_similarity': 100,
               'representative': {'title': f'重复文案{i}'}, 'keywords': [], 'keyword_count': 0} for i in range(13)]
    singles = [{'item_id': f'single-{i}', 'title': f'单条原文{i}', 'description': '', 'tasks': ['任务一'], 'link': '', 'image_link': '', 'text_fingerprint': 'a'*64,
                'processing': {'status': 'pending', 'words': [], 'revision': '', 'updated_at': '', 'updated_by': ''}, 'stale': False} for i in range(23)]
    calls, errors, previews, version = [], [], {}, 0
    blocked = False
    fail_next = False
    def stats():
        return {'total_documents': len(groups)*2+len(singles), 'group_count': len(groups), 'grouped_documents': len(groups)*2,
                'single_count': len(singles), 'keyword_count': 0, 'pending': len(singles), 'extracted': 0, 'skipped': 0,
                'version': version, 'requires_reanalysis': blocked, 'delete_active': False}
    def job():
        return {'id': job_id, 'kind': 'organize', 'status': 'complete', 'options': {'tasks': [], 'threshold': 80}, 'summary': stats(), 'created_at': '2026-10-21T10:00:00+08:00'}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='msedge' if sys.platform == 'win32' else None, headless=True)
        page = browser.new_page(viewport={'width': 1440, 'height': 1080})
        page.on('pageerror', lambda error: errors.append(str(error)))
        def route(route):
            nonlocal version, blocked, fail_next, groups, singles
            req = route.request
            parsed = urlsplit(req.url)
            path, query = parsed.path, parse_qs(parsed.query)
            body = json.loads(req.post_data) if req.post_data else None
            calls.append((path, body))
            if req.url == 'https://delete.test/':
                route.fulfill(content_type='text/html', body='<html lang="zh-CN"><meta charset="utf-8"><body><main></main></body></html>'); return
            if path.endswith('/settings'):
                value = {'result_tasks': ['任务一'], 'can_review': can_review}
            elif path.endswith('/organize/jobs'):
                value = {'items': [job()], 'total_items': 1}
            elif path.endswith('/groups'):
                number = int(query.get('page', ['1'])[0])
                value = {'items': groups[(number-1)*10:number*10], 'total_items': len(groups), 'version': version}
            elif path.endswith('/singles'):
                number = int(query.get('page', ['1'])[0])
                value = {'items': singles[(number-1)*20:number*20], 'total_items': len(singles), 'summary': stats()}
            elif path.endswith('/delete-preview'):
                selection = body['selection']
                assert selection['expected_version'] == version
                rows = groups if selection['kind'] == 'groups' else singles
                key = 'id' if selection['kind'] == 'groups' else 'item_id'
                chosen = [row[key] for row in rows if (selection['all_filtered'] or row[key] in selection['ids']) and row[key] not in selection['exclude_ids']]
                previews[body['request_id']] = (selection['kind'], chosen)
                count = len(chosen) * (2 if selection['kind'] == 'groups' else 1)
                value = {'id': body['request_id'], 'unit_count': len(chosen), 'product_count': count, 'record_count': count, 'tasks': ['任务一']}
            elif path.endswith('/delete'):
                kind, chosen = previews[body['preview_id']]
                version += 1
                if fail_next:
                    fail_next = False; blocked = True
                    value = {'deleted_products': 0, 'deleted_records': 0, 'errors': [{'error': '隔离模拟原文变化'}], 'requires_reanalysis': True}
                else:
                    if kind == 'groups':
                        groups = [row for row in groups if row['id'] not in chosen]
                    else:
                        singles = [row for row in singles if row['item_id'] not in chosen]
                    count = len(chosen)*(2 if kind == 'groups' else 1)
                    value = {'deleted_products': count, 'deleted_records': count, 'errors': [], 'requires_reanalysis': False}
            elif path.endswith('/export'):
                value = {'id': f'file-v{version}', 'filename': f'关键词整理_v{version}.xlsx'}
            elif path.endswith('/jobs/'+job_id):
                value = job()
            else:
                route.fulfill(status=404, content_type='application/json', body='{}'); return
            route.fulfill(content_type='application/json', body=json.dumps(value, ensure_ascii=False))
        page.route('**/*', route)
        page.goto('https://delete.test/')
        for css in ('style.css', 'result_cleaning.css', 'duplicate_review.css', 'product_organize.css'):
            page.add_style_tag(path=str(ROOT/'static/css'/css))
        for script in ('templates.js', 'dewu_comparison_view.js', 'result_cleaning_view.js', 'duplicate_review_view.js', 'product_organize_view.js'):
            page.add_script_tag(path=str(ROOT/'static/js/modules'/script))
        page.evaluate("document.querySelector('main').innerHTML=templates['duplicate-review']();document.querySelector('section').classList.add('active')")
        page.evaluate('initializeProductOrganizeView()')
        if not can_review:
            assert page.locator('[data-delete-tools="groups"]').is_hidden()
            assert page.locator('[data-delete-select="groups"]').first.is_disabled()
            page.click('#organize-singles-tab')
            assert page.locator('[data-delete-tools="singles"]').is_hidden()
            assert page.locator('[data-delete-select="singles"]').first.is_disabled()
            assert not any(path.endswith('/delete') for path, _ in calls)
            browser.close(); return
        page.click('#organize-export')
        page.wait_for_selector('#organize-download a')
        page.locator('[data-delete-select="groups"]').nth(0).check()
        page.locator('[data-delete-select="groups"]').nth(1).check()
        assert '2 组' in page.inner_text('[data-delete-count="groups"]')
        page.once('dialog', lambda dialog: dialog.dismiss())
        page.click('[data-delete-submit="groups"]')
        page.wait_for_function("document.querySelector('#organize-status').textContent.includes('已取消删除')")
        assert len(groups) == 13 and not any(path.endswith('/delete') for path, _ in calls)
        dialogs = []
        def accept(dialog):
            dialogs.append(dialog.message); dialog.accept()
        page.on('dialog', accept)
        page.click('[data-delete-submit="groups"]')
        page.wait_for_function("document.querySelector('#organize-groups-page').textContent.includes('11 组')")
        assert '4 件商品' in dialogs[-1] and '结果查看' in dialogs[-1] and '任务一' in dialogs[-1]
        assert page.locator('#organize-download a').count() == 0
        page.click('[data-delete-all="groups"]')
        excluded = page.locator('[data-delete-select="groups"]').first.get_attribute('value')
        page.locator('[data-delete-select="groups"]').first.uncheck()
        page.click('#organize-groups-next')
        page.wait_for_function("document.querySelector('#organize-groups-page').textContent.includes('第 2 页')")
        assert page.locator('[data-delete-select="groups"]').first.is_checked()
        assert '10 组' in page.inner_text('[data-delete-count="groups"]')
        page.click('[data-delete-submit="groups"]')
        page.wait_for_function("document.querySelector('#organize-groups-page').textContent.includes('第 1 页 · 共 1 组')")
        assert groups[0]['id'] == excluded
        payload = [body['selection'] for path, body in calls if path.endswith('/delete-preview')][-1]
        assert payload['all_filtered'] and payload['exclude_ids'] == [excluded]
        page.click('#organize-singles-tab')
        page.locator('[data-delete-select="singles"]').first.check()
        page.click('#organize-singles-next')
        page.wait_for_function("document.querySelector('#organize-singles-page').textContent.includes('第 2 页')")
        page.locator('[data-delete-select="singles"]').first.check()
        assert '2 件' in page.inner_text('[data-delete-count="singles"]')
        page.click('[data-delete-submit="singles"]')
        page.wait_for_function("document.querySelector('#organize-singles-page').textContent.includes('共 21 件')")
        page.click('[data-delete-all="singles"]')
        page.select_option('#organize-single-filter', 'all')
        page.wait_for_function("document.querySelector('[data-delete-count=singles]').textContent.includes('0 件')")
        page.click('[data-delete-all="singles"]')
        excluded_single = page.locator('[data-delete-select="singles"]').first.get_attribute('value')
        page.locator('[data-delete-select="singles"]').first.uncheck()
        page.click('[data-delete-submit="singles"]')
        page.wait_for_function("document.querySelector('#organize-singles-page').textContent.includes('共 1 件')")
        assert singles[0]['item_id'] == excluded_single
        page.click('[data-delete-all="singles"]')
        page.click('[data-delete-clear="singles"]')
        assert page.locator('[data-delete-submit="singles"]').is_disabled()
        page.locator('[data-delete-select="singles"]').first.check()
        fail_next = True
        page.click('[data-delete-submit="singles"]')
        page.wait_for_selector('#organize-delete-warning', state='visible')
        assert page.locator('#organize-export').is_disabled()
        assert len(singles) == 1
        page.locator('h2').evaluate("element=>element.scrollIntoView({block:'start',behavior:'instant'})")
        page.screenshot(path=str(tmp_path/'delete-desktop.png'), full_page=True)
        page.set_viewport_size({'width': 390, 'height': 844})
        page.locator('h2').evaluate("element=>element.scrollIntoView({block:'start',behavior:'instant'})")
        page.screenshot(path=str(tmp_path/'delete-mobile.png'), full_page=True)
        assert page.locator('body').evaluate('element=>element.scrollWidth') <= 410
        assert not errors
        browser.close()
