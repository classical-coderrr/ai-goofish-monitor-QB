"""简化页面的真实 Edge 离线验收，覆盖新旧模板共存及人工提词。"""

import copy
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("can_review", [True, False])
def test_organize_scope_auto_terms_manual_selection_export_and_history(tmp_path, can_review):
    initial = "fe96a355-e146-4b6c-89f4-2fe497e66f65"
    marks = {"single": {"status": "pending", "words": [], "revision": "", "updated_at": "", "updated_by": ""},
             "blank": {"status": "pending", "words": [], "revision": "", "updated_at": "", "updated_by": ""}}
    originals = {"single": {"item_id": "single", "title": "<script>单独球鞋</script>", "description": "可选原文短语", "tasks": ["任务一"], "link": "https://items.test/single", "image_link": "", "text_fingerprint": "a"*64},
                 "blank": {"item_id": "blank", "title": "", "description": "", "tasks": ["任务二"], "link": "", "image_link": "", "text_fingerprint": "b"*64}}
    jobs, calls, errors, version = [], [], [], 0
    active_next = False
    available = True
    def stats():
        return {"total_documents": 5, "group_count": 1, "grouped_documents": 3, "keyword_count": 21, "single_count": 2,
                "pending": sum(row['status'] == 'pending' for row in marks.values()), "extracted": sum(row['status'] == 'extracted' for row in marks.values()),
                "skipped": sum(row['status'] == 'skipped' for row in marks.values()), "version": version}
    jobs.append({"id": initial, "kind": "organize", "options": {"tasks": [], "threshold": 80, "min_group_size": 2}, "status": "complete", "created_at": "2026-10-21T09:00:00+08:00"})
    terms = [{"word": f"共同关键词{i}", "hit_count": 2, "coverage": 66.67, "example": f"<img>共同关键词{i}原文", "example_link": "https://items.test/example"} for i in range(21)]
    group = {"id": 'c'*24, "number": 1, "size": 3, "mode": "combined", "min_similarity": 84, "representative": {"title": "共同标题"}, "keywords": terms[:20], "keyword_count": 21}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='msedge' if sys.platform == 'win32' else None, headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1080})
        page.on('pageerror', lambda error: errors.append(str(error)))
        def route(route):
            nonlocal version, active_next
            req = route.request
            parsed = urlsplit(req.url)
            path, query = unquote(parsed.path), parse_qs(parsed.query)
            body = json.loads(req.post_data) if req.post_data else None
            calls.append((path, body))
            if req.url == 'https://organize.test/':
                route.fulfill(content_type='text/html', body='<html lang="zh-CN"><meta charset="utf-8"><body><main></main></body></html>'); return
            if not available:
                route.fulfill(status=404, content_type='application/json', body=json.dumps({'detail': 'Not Found'})); return
            if path.endswith('/settings'):
                value = {"result_tasks": ["任务一", "任务二", "历史任务<script>"], "can_review": can_review, 'can_manage_tasks': False, 'tasks': []}
            elif path.endswith('/duplicates/jobs'):
                value = {'items': [], 'total_items': 0}
            elif path.endswith('/keywords/library'):
                value = {'items': []}
            elif path.endswith('/organize/jobs'):
                if body:
                    value = {**jobs[0], "id": body['request_id'], "options": body['options'], "status": 'queued' if active_next else 'complete'}
                    active_next = False
                    jobs.insert(0, value)
                else:
                    value = {'items': jobs, 'total_items': len(jobs)}
            elif path.endswith('/cancel'):
                next(row for row in jobs if row['id'] == path.split('/')[-2])['status'] = 'cancelled'
                value = {'status': 'cancelled'}
            elif path.endswith('/groups'):
                value = {'items': [group], 'total_items': 1}
            elif path.endswith('/terms') and body:
                item = path.split('/')[-2]
                assert body['expected_revision'] == marks[item]['revision']
                version += 1
                marks[item] = {'status': body['status'], 'words': body['words'], 'revision': f'r{version}', 'updated_at': '2026-10-21', 'updated_by': '提词员'}
                value = {'processing': marks[item]}
            elif path.endswith('/terms'):
                number = int(query.get('page', ['1'])[0])
                value = {'items': terms[(number-1)*20:number*20], 'total_items': 21}
            elif path.endswith('/items'):
                value = {'items': [{**originals['single'], 'item_id': str(i), 'similarity': 84} for i in range(3)], 'total_items': 3}
            elif path.endswith('/singles'):
                status = query.get('status', ['all'])[0]
                rows = [{**row, 'processing': copy.deepcopy(marks[item]), 'stale': False} for item, row in originals.items() if status == 'all' or marks[item]['status'] == status]
                value = {'items': rows, 'total_items': len(rows), 'summary': stats()}
            elif path.endswith('/export'):
                value = {'id': f'file-v{version}', 'filename': f'关键词整理_v{version}.xlsx', 'version': version}
            elif '/organize/jobs/' in path:
                value = {**next(row for row in jobs if row['id'] == path.split('/')[-1]), 'summary': stats(), 'stage': '整批分析', 'total': 5, 'processed': 2}
            elif path.endswith('/download'):
                route.fulfill(headers={'Content-Disposition': 'attachment; filename="keywords.xlsx"'}, body=b'offline-test'); return
            else:
                route.fulfill(status=404, body=''); return
            route.fulfill(content_type='application/json', body=json.dumps(value, ensure_ascii=False))
        page.route('**/*', route)
        page.goto('https://organize.test/')
        for css in ('style.css', 'result_cleaning.css', 'duplicate_review.css', 'product_organize.css'):
            page.add_style_tag(path=str(ROOT/'static/css'/css))
        for script in ('templates.js', 'dewu_comparison_view.js', 'result_cleaning_view.js', 'duplicate_review_view.js', 'product_organize_view.js'):
            page.add_script_tag(path=str(ROOT/'static/js/modules'/script))
        def initialize():
            page.evaluate("document.querySelector('main').innerHTML=templates['duplicate-review']();document.querySelector('section').classList.add('active')")
            page.evaluate('initializeProductOrganizeView()')
        initialize()
        assert page.locator('h2').inner_text() == '商品分组与提词'
        assert page.locator('#duplicate-review-mode, #duplicate-add-word, #duplicate-apply').count() == 0
        page.click('#organize-history-panel > summary')
        assert '早期审核' in page.inner_text('#organize-history-panel')
        page.click('#organize-history-panel > summary')
        assert page.locator('.organize-terms tbody tr').count() == 20
        assert '66.67%' in page.inner_text('.organize-terms')
        assert page.locator('.organize-terms img').count() == 0
        page.click('[data-more-terms]')
        page.wait_for_function("document.querySelectorAll('.organize-terms tbody tr').length===21")
        page.click('[data-open-items]')
        page.wait_for_selector('[data-member-list] .duplicate-member')
        assert page.locator('[data-member-list] script').count() == 0
        page.click('#organize-reanalyze')
        scope = page.locator('#organize-task-scope')
        scope.locator('[data-task-mode="selected"]').click()
        page.click('#organize-start')
        page.wait_for_function("document.querySelector('#organize-status').textContent.includes('请至少勾选一个任务')")
        assert not any(path.endswith('/organize/jobs') and body for path, body in calls)
        scope.locator('[data-task-choice]').nth(0).check()
        scope.locator('[data-task-choice]').nth(1).check()
        page.fill('[name="threshold"]', '90')
        page.click('#organize-start')
        page.wait_for_function("document.querySelector('#organize-scope').textContent.includes('相似度 90%')")
        submitted = [body for path, body in calls if path.endswith('/organize/jobs') and body][-1]
        assert submitted['options'] == {'tasks': ['任务一', '任务二'], 'threshold': 90}
        page.click('#organize-singles-tab')
        assert page.locator('[data-single]').count() == 2
        assert page.locator('#organize-singles script').count() == 0
        if not can_review:
            assert page.locator('[data-word-input]').first.is_disabled()
            assert page.locator('[data-save-single]').first.is_disabled()
            assert page.locator('#organize-export').is_enabled()
        else:
            card = page.locator('[data-single="single"]')
            card.locator('[data-original]').first.evaluate("element => {const text=element.firstChild;const range=document.createRange();const offset=text.textContent.indexOf('单独球鞋');range.setStart(text,offset);range.setEnd(text,offset+4);const selection=window.getSelection();selection.removeAllRanges();selection.addRange(range);element.dispatchEvent(new MouseEvent('mouseup',{bubbles:true}));}")
            assert card.locator('[data-word-input]').input_value() == '单独球鞋'
            card.locator('[data-add-word]').click()
            card.locator('[data-word-input]').fill('可选原文')
            card.locator('[data-word-input]').press('Enter')
            assert card.locator('.organize-word').count() == 2
            card.locator('[data-remove-word="0"]').click()
            card.locator('[data-save-single="extracted"]').click()
            page.wait_for_function("document.querySelectorAll('[data-single]').length===1")
            assert marks['single']['words'] == ['可选原文']
            page.click('[data-save-single="skipped"]')
            page.wait_for_function("document.querySelectorAll('[data-single]').length===0")
            assert marks['blank']['status'] == 'skipped'
            page.select_option('#organize-single-filter', 'all')
            page.wait_for_selector('[data-single="single"]')
            assert '可选原文' in page.inner_text('[data-single="single"] [data-draft-words]')
        page.click('#organize-export')
        page.wait_for_selector('#organize-download a')
        first_link = page.get_attribute('#organize-download a', 'href')
        page.click('#organize-export')
        assert page.get_attribute('#organize-download a', 'href') == first_link
        assert page.locator('#organize-download a').count() == 1
        if can_review:
            card = page.locator('[data-single="single"]')
            card.locator('[data-word-input]').fill('单独球鞋')
            card.locator('[data-add-word]').click()
            card.locator('[data-save-single="extracted"]').click()
            page.wait_for_function("document.querySelectorAll('#organize-download a').length===0")
            page.click('#organize-export')
            page.wait_for_selector('#organize-download a')
            assert page.get_attribute('#organize-download a', 'href') != first_link
            initialize()
            page.click('#organize-singles-tab')
            page.select_option('#organize-single-filter', 'all')
            page.wait_for_selector('[data-single="single"]')
            assert page.locator('[data-single="single"] .organize-word').count() == 2
        active_next = True
        page.click('#organize-reanalyze')
        page.click('#organize-start')
        page.wait_for_selector('#organize-cancel', state='visible')
        page.click('#organize-cancel')
        page.wait_for_selector('#organize-cancel', state='hidden')
        assert jobs[0]['status'] == 'cancelled' and page.locator('#organize-result').is_visible()
        page.click('#organize-options-panel > summary')
        page.locator('h2').evaluate("element=>element.scrollIntoView({block:'start',behavior:'instant'})")
        page.screenshot(path=str(tmp_path/'organize-desktop.png'), full_page=True)
        page.set_viewport_size({'width': 390, 'height': 844})
        page.locator('h2').evaluate("element=>element.scrollIntoView({block:'start',behavior:'instant'})")
        page.screenshot(path=str(tmp_path/'organize-mobile.png'), full_page=True)
        assert page.locator('body').evaluate('element=>element.scrollWidth') <= 410
        # 同一套正式资源中仍能进入旧模板，旧词库与审核入口未被新模板覆盖。
        page.evaluate("document.querySelector('main').innerHTML=templates['duplicate-review-legacy']();document.querySelector('section').classList.add('active')")
        page.evaluate('initializeDuplicateReviewView()')
        assert page.locator('h2').inner_text() == '重复文案审核'
        assert page.locator('#duplicate-analyze').is_enabled()
        available = False
        initialize()
        assert '采集结束后重启服务' in page.inner_text('#organize-status')
        assert not errors
        browser.close()
