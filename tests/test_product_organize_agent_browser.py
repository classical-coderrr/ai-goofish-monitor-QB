"""真实 Edge 中操作 Agent 设置及结果，所有网络请求均为隔离替身。"""

import copy
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("can_review", [True, False])
def test_agent_settings_daily_scope_history_decisions_and_permissions(tmp_path, can_review):
    settings = {"enabled": False, "all_tasks": True, "task_keys": [], "threshold": 80, "daily_time": "",
                "instructions": "按商品本体判断，不确定时保留。", "goals": {}}
    tasks = [{"key": "one", "name": "鞋子任务", "suggested_goal": "只要运动鞋"},
             {"key": "two", "name": "衣服任务<script>", "suggested_goal": "只要衣服"}]
    initial = "3238f752-d35a-46d2-99cc-f1cd7cb52eb2"
    runs, calls, errors, revision, polls = [], [], [], 0, 0
    def finished(run_id):
        return {"id": run_id, "status": "complete", "stage": "处理完成", "created_at": "2026-10-21T09:00:00+08:00",
                "processed": 8, "total": 8, "summary": {"keyword_groups": 2, "keywords": 18, "related": 1, "irrelevant": 2, "uncertain": 3, "cached": 1},
                "deletion": {"deleted_records": 4, "already_absent_records": 0, "errors": []}, "export_id": "export-one"}
    if not can_review:
        runs = [finished(initial)]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='msedge' if sys.platform == 'win32' else None, headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1080})
        page.on('pageerror', lambda error: errors.append(str(error)))
        def route(route):
            nonlocal revision, settings, polls
            req = route.request
            path, query = urlsplit(req.url).path, parse_qs(urlsplit(req.url).query)
            body = json.loads(req.post_data) if req.post_data else None
            calls.append((path, body))
            if req.url == 'https://agent.test/':
                route.fulfill(content_type='text/html', body='<html lang="zh-CN"><meta charset="utf-8"><body><main></main></body></html>'); return
            if path.endswith('/settings'):
                if body:
                    assert body['expected_revision'] == revision
                    settings, revision = copy.deepcopy(body['settings']), revision + 1
                value = {"settings": settings, "revision": revision, "tasks": tasks, "can_review": can_review}
            elif path.endswith('/runs'):
                if body:
                    row = {**finished(body['request_id']), 'status': 'queued', 'stage': '等待处理'}
                    runs.insert(0, row); polls = 0; value = row
                else:
                    value = {'items': runs, 'total_items': len(runs)}
            elif path.endswith('/decisions'):
                number = int(query.get('page', ['1'])[0])
                value = {'items': [{'item_id': str(i), 'task': '鞋子任务', 'title': '<script>商品文案</script>', 'conclusion': 'uncertain', 'reason': '<img>无法确认商品本体', 'evidence': [{'field': 'title', 'quote': '<script>商品文案</script>'}], 'cached': False} for i in range((number - 1) * 100, min(101, number * 100))], 'total_items': 101}
            elif path.endswith('/cancel'):
                runs[0]['status'] = 'cancelled'; value = runs[0]
            elif path.endswith('/export'):
                value = {'id': 'export-one'}
            elif '/runs/' in path:
                row = next(row for row in runs if row['id'] == path.split('/')[-1])
                if row['status'] == 'queued':
                    polls += 1
                    if polls > 1:
                        row.update(finished(row['id']))
                value = row
            else:
                route.fulfill(status=404, body=''); return
            route.fulfill(content_type='application/json', body=json.dumps(value, ensure_ascii=False))
        page.route('**/*', route)
        page.goto('https://agent.test/')
        for css in ('style.css', 'result_cleaning.css', 'product_organize.css'):
            page.add_style_tag(path=str(ROOT/'static/css'/css))
        for script in ('templates.js', 'dewu_comparison_view.js', 'result_cleaning_view.js', 'product_organize_agent_view.js', 'product_organize_view.js'):
            page.add_script_tag(path=str(ROOT/'static/js/modules'/script))
        page.evaluate("document.querySelector('main').innerHTML=templates['duplicate-review']();document.querySelector('section').classList.add('active');document.querySelector('#organize-agent-panel').open=true")
        page.evaluate("initializeOrganizeAgentView(document.querySelector('section'), async id => {document.querySelector('main').dataset.shown=id})")
        assert page.locator('[data-agent-goal]').count() == 2
        assert page.locator('[data-agent-goals] script').count() == 0
        assert page.locator('#organize-groups-panel, #organize-singles-panel').count() == 2
        if can_review:
            scope = page.locator('#organize-agent-task-scope')
            scope.locator('[data-task-mode="selected"]').click()
            scope.locator('[data-task-choice]').nth(0).check()
            assert page.locator('[data-agent-goal]').count() == 1
            page.locator('[data-agent-goal]').fill('只要运动鞋，不要鞋盒和配件')
            page.locator('[name="daily_time"]').fill('03:20')
            page.locator('[name="enabled"]').check()
            page.locator('[data-agent-form] [type="submit"]').click()
            page.wait_for_function("document.querySelector('[data-agent-status]').textContent.includes('设置已保存')")
            assert settings['task_keys'] == ['one'] and settings['all_tasks'] is False
            assert settings['enabled'] and settings['daily_time'] == '03:20'
            assert settings['goals']['one'] == '只要运动鞋，不要鞋盒和配件'
            page.click('[data-agent-start]')
            page.wait_for_function("document.querySelector('[data-agent-current]').textContent.includes('已完成')")
            assert '实际删除 4 条' in page.inner_text('[data-agent-current]')
            assert '提词 2 组 / 18 条' in page.inner_text('[data-agent-current]')
            assert len([call for call in calls if call[0].endswith('/runs') and call[1]]) == 1
            assert page.locator('[data-agent-current] a').first.get_attribute('href').endswith('/exports/export-one/download')
            page.click('[data-agent-remaining]')
            assert page.locator('main').get_attribute('data-shown') == runs[0]['id']
            page.click('[data-agent-disable]')
            page.wait_for_function("document.querySelector('[data-agent-status]').textContent.includes('每日处理已关闭')")
            assert settings['enabled'] is False
        else:
            assert page.locator('[data-agent-start]').is_disabled()
            assert page.locator('[data-agent-goal]').first.is_disabled()
            assert page.locator('[data-agent-current] a').first.is_visible()
            assert not any(body for path, body in calls)
        page.locator('summary').filter(has_text='查看本轮单条判断').click()
        page.wait_for_function("document.querySelectorAll('[data-agent-decisions] tr').length===100")
        assert page.locator('[data-agent-decisions] script, [data-agent-decisions] img').count() == 0
        page.click('[data-agent-decisions-next]')
        page.wait_for_function("document.querySelectorAll('[data-agent-decisions] tr').length===1")
        page.click('[data-agent-export]')
        page.wait_for_function("document.querySelector('[data-agent-status]').textContent.includes('不会再次执行删除')")
        page.set_viewport_size({'width': 390, 'height': 844})
        page.evaluate("document.querySelectorAll('details').forEach(element=>element.open=false);document.querySelector('#organize-agent-panel').open=true;window.scrollTo(0,0)")
        page.screenshot(path=str(tmp_path/'agent-mobile.png'), full_page=True)
        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
        assert not errors, errors
        browser.close()
