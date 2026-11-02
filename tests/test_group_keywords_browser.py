"""分组提取与数据表中心的真实 Edge 离线交互验收。"""

import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
PARENT = "00b90d87-eea6-4b75-a9ca-a46e538842d0"


def load_page(page, mode):
    page.goto('https://tables.test/')
    for css in ('style.css', 'result_cleaning.css', 'duplicate_review.css', 'data_tables.css'):
        page.add_style_tag(path=str(ROOT / 'static/css' / css))
    for script in ('templates.js', 'dewu_comparison_view.js', 'result_cleaning_view.js', 'duplicate_review_view.js', 'data_tables_view.js'):
        page.add_script_tag(path=str(ROOT / 'static/js/modules' / script))
    page.evaluate("mode => {document.querySelector('main').innerHTML = templates[mode]();document.querySelector('section').classList.add('active')}", mode)
    page.evaluate('initializeDuplicateReviewView()' if mode == 'duplicate-review' else 'initializeDataTablesView()')


def test_group_selection_cross_page_permanent_state_and_single_export(tmp_path):
    groups, extracted, calls, errors, results = [], {}, [], [], {}
    parent = {'id': PARENT, 'kind': 'duplicates', 'status': 'complete', 'created_at': '2026-10-20T10:00:00+08:00',
              'options': {'tasks': [], 'threshold': 80, 'min_group_size': 2}, 'summary': {'total_documents': 24, 'group_count': 12, 'grouped_documents': 24}}
    records = [parent]
    for index in range(1, 13):
        group_id = format(index, '024x')
        groups.append({'id': group_id, 'number': index, 'size': 2, 'mode': 'title', 'min_similarity': 100, 'fake_count': 0,
                       'review_status': 'pending', 'review_versions': {}, 'representative': {'title': f'第{index}组共同文案'}, 'common_title': ['工厂直销'], 'common_description': []})
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='msedge' if sys.platform == 'win32' else None, headless=True)
        page = browser.new_page(viewport={'width': 1400, 'height': 1000})
        page.on('pageerror', lambda error: errors.append(str(error)))
        def route(route):
            request = route.request
            parsed = urlsplit(request.url)
            path, query = parsed.path, parse_qs(parsed.query)
            body = json.loads(request.post_data) if request.post_data else None
            calls.append((path, body))
            if request.url == 'https://tables.test/':
                route.fulfill(content_type='text/html', body='<html lang="zh-CN"><meta charset="utf-8"><body><main></main></body></html>'); return
            if path.endswith('/settings'):
                value = {'can_review': True, 'can_manage_tasks': True, 'result_tasks': [], 'tasks': []}
            elif path.endswith('/keywords/library'):
                value = {'items': []}
            elif path.endswith('/group-keywords/jobs'):
                selection = body['selection']
                chosen = [group for group in groups if group['id'] not in extracted and group['id'] not in selection['exclude_ids'] and (selection['all_filtered'] or group['id'] in selection['group_ids'])]
                job_id = body['request_id']
                value = {**parent, 'id': job_id, 'kind': 'group_keywords', 'parent': PARENT}
                records.insert(0, value)
                rows = [{'group_number': group['number'], 'member_count': 2, 'word': '工厂直销', 'hit_count': 2, 'coverage': 100, 'example': '<script>工厂直销</script>', 'example_link': '', 'message': '已提取'} for group in chosen]
                results[job_id] = {'items': rows, 'total_items': len(rows), 'groups': [{'keyword_count': 1} for group in chosen], 'parent': PARENT}
                for group in chosen:
                    extracted[group['id']] = {'status': 'extracted', 'job_id': job_id, 'keyword_count': 1, 'extracted_at': parent['created_at']}
            elif path.endswith('/groups'):
                number = int(query.get('page', ['1'])[0])
                value = {'items': [{**group, 'extraction': extracted.get(group['id'], {'status': 'unextracted'})} for group in groups[(number-1)*10:number*10]],
                         'total_items': 12, 'extractable_groups': 12-len(extracted), 'data_changed': False}
            elif path.endswith('/terms'):
                value = results[path.split('/')[-2]]
            elif path.endswith('/export'):
                value = {'id': 'file-one', 'filename': '分组共同关键词.xlsx', 'table_id': 'table-one'}
            elif path.endswith('/jobs'):
                value = {'items': records, 'total_items': len(records)}
            elif '/jobs/' in path:
                value = next(record for record in records if record['id'] == path.split('/')[-1])
            else:
                route.fulfill(status=404, body=''); return
            route.fulfill(content_type='application/json', body=json.dumps(value, ensure_ascii=False))
        page.route('**/*', route)
        load_page(page, 'duplicate-review')
        page.click('#duplicate-group-keywords-mode')
        page.wait_for_selector('[data-extract-group]')
        page.check(f'[data-extract-group="{groups[0]["id"]}"]')
        page.check(f'[data-extract-group="{groups[1]["id"]}"]')
        assert '2 组' in page.inner_text('#group-keywords-selection')
        page.click('#group-keywords-start')
        page.wait_for_selector('#group-keywords-rows tr')
        assert page.locator('#group-keywords-rows tr').count() == 2
        assert page.locator('#group-keywords-rows script').count() == 0
        assert page.locator(f'[data-extract-group="{groups[0]["id"]}"]').is_disabled()
        page.click('#group-keywords-export')
        page.wait_for_selector('#group-keywords-download a')
        page.click('#group-keywords-export')
        assert page.locator('#group-keywords-download a').count() == 1
        page.click('#group-keywords-all')
        page.uncheck(f'[data-extract-group="{groups[2]["id"]}"]')
        page.click('#duplicate-next')
        page.wait_for_selector(f'[data-extract-group="{groups[11]["id"]}"]')
        assert page.locator(f'[data-extract-group="{groups[11]["id"]}"]').is_checked()
        assert '9 组' in page.inner_text('#group-keywords-selection')
        page.click('#group-keywords-start')
        page.wait_for_function("document.querySelectorAll('#group-keywords-rows tr').length === 9")
        assert page.locator('#group-keywords-download a').count() == 0
        submissions = [body for path, body in calls if path.endswith('/group-keywords/jobs')]
        assert len(submissions[0]['selection']['group_ids']) == 2
        assert submissions[1]['selection']['all_filtered'] and submissions[1]['selection']['exclude_ids'] == [groups[2]['id']]
        assert not any(path.endswith('/review') or path.endswith('/keywords/apply') for path, _ in calls)
        page.screenshot(path=str(tmp_path / 'group-keywords-desktop.png'), full_page=True)
        page.set_viewport_size({'width': 390, 'height': 844})
        page.screenshot(path=str(tmp_path / 'group-keywords-mobile.png'), full_page=True)
        assert page.locator('body').evaluate('element => element.scrollWidth') <= 410
        assert not errors
        browser.close()


def test_table_center_categories_preview_pagination_and_safe_text(tmp_path):
    errors, calls = [], []
    module_map = {'cleaning': '数据清洗与导出', 'duplicates': '重复文案审核', 'keyword_library': '假货关键词库'}
    categories = {'approved': {'module': 'cleaning', 'label': '通过商品表'}, 'group_keywords': {'module': 'duplicates', 'label': '分组共同关键词表'}}
    rows = [{'id': str(i), 'filename': f'分组共同关键词_{i}.xlsx', 'module': 'duplicates', 'module_label': '重复文案审核', 'category': 'group_keywords', 'category_label': '分组共同关键词表',
             'batch_id': PARENT, 'group_count': 2, 'task_count': None, 'created_at': '2026-10-20T12:00:00+08:00', 'time_source': 'record', 'rows': 205, 'bytes': 12345, 'status': 'available' if i == 1 else 'missing'} for i in (1, 2)]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='msedge' if sys.platform == 'win32' else None, headless=True)
        page = browser.new_page(viewport={'width': 1400, 'height': 1000})
        page.on('pageerror', lambda error: errors.append(str(error)))
        def route(route):
            parsed = urlsplit(route.request.url)
            path, query = parsed.path, parse_qs(parsed.query)
            calls.append((path, query))
            if route.request.url == 'https://tables.test/':
                route.fulfill(content_type='text/html', body='<html lang="zh-CN"><meta charset="utf-8"><body><main></main></body></html>'); return
            if path.endswith('/preview'):
                number = int(query.get('page', ['1'])[0])
                value = {'table': rows[0], 'headers': ['组号', '共同关键词', '原文'], 'rows': [[i, '工厂直销', '=HYPERLINK("x")<script>bad()</script>'] for i in range((number-1)*100, min(number*100, 205))], 'total_items': 205}
            elif path.endswith('/download'):
                route.fulfill(headers={'Content-Disposition': 'attachment; filename="table.xlsx"'}, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', body=b'offline'); return
            else:
                value = {'items': rows, 'total_items': 2, 'modules': module_map, 'categories': categories}
            route.fulfill(content_type='application/json', body=json.dumps(value, ensure_ascii=False))
        page.route('**/*', route)
        load_page(page, 'data-tables')
        assert '文件缺失' in page.inner_text('#tables-list')
        assert page.locator('[data-table-preview="2"]').is_disabled()
        page.select_option('[name="module"]', 'duplicates')
        assert page.locator('[name="category"] option').count() == 2
        page.select_option('[name="category"]', 'group_keywords')
        page.fill('[name="start"]', '2026-10-01')
        page.click('#tables-filters button')
        page.wait_for_function("document.querySelector('#data-tables-section').getAttribute('aria-busy') === null")
        assert any(query.get('module') == ['duplicates'] and query.get('start') == ['2026-10-01'] for _, query in calls)
        page.click('[data-table-preview="1"]')
        page.wait_for_selector('#tables-preview-rows tr')
        assert page.locator('#tables-preview-rows tr').count() == 100
        assert page.locator('#tables-preview-rows script').count() == 0
        assert '=HYPERLINK' in page.inner_text('#tables-preview-rows')
        page.click('#tables-preview-next')
        page.wait_for_function("document.querySelector('#tables-preview-page').textContent.startsWith('2/')")
        page.click('#tables-preview-next')
        page.wait_for_function("document.querySelectorAll('#tables-preview-rows tr').length === 5")
        assert page.locator('#tables-preview-prev').is_enabled()
        assert page.locator('#tables-preview-next').is_disabled()
        page.screenshot(path=str(tmp_path / 'tables-desktop.png'), full_page=True)
        page.set_viewport_size({'width': 390, 'height': 844})
        page.screenshot(path=str(tmp_path / 'tables-mobile.png'), full_page=True)
        assert page.locator('body').evaluate('element => element.scrollWidth') <= 410
        with page.expect_download():
            page.click('#tables-download')
        page.click('#tables-back')
        assert page.input_value('[name="start"]') == '2026-10-01'
        assert not errors
        browser.close()
