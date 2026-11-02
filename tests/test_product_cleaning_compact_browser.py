"""紧凑榜单的宽度边界、完整原文、分页及任务定向确认，全部使用合成数据。"""

import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def test_compact_grid_sentence_paging_task_and_responsive_layout(tmp_path):
    tasks = [{"key": "shoe", "name": "运动鞋任务"}, {"key": "bag", "name": "背包任务<script>"}]
    run = {"id": "compact-run", "status": "awaiting_keywords", "revision": 1, "has_snapshot": True,
           "financial_protection_version": 1, "tasks": tasks, "summary": {"keywords": 31}}
    terms = [{"task_key": "shoe" if i % 2 == 0 else "bag", "word": "原厂", "status": "pending", "id": str(i),
              "example": f"无关句子。原厂运动鞋售价99.5元，支持鉴定和当面交易；原厂现货{i}！后文不展示。",
              "hit_count": 100 - i, "coverage": 50, "group_count": 2} for i in range(31)]
    calls, errors = [], []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge" if sys.platform == "win32" else None, headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.on('pageerror', lambda error: errors.append(str(error)))
        def route(route):
            req = route.request
            parsed = urlsplit(req.url); path = parsed.path; query = parse_qs(parsed.query)
            if path == '/':
                route.fulfill(content_type='text/html', body='<html lang="zh-CN"><meta charset="utf-8"><main></main></html>'); return
            if path.endswith('/settings'):
                value = {"settings": {"all_tasks": True, "rules": {}}, "tasks": tasks, "revision": 1,
                         "can_review": True, "can_manage_tasks": True, "financial_protection_version": 1}
            elif path.endswith('/runs'):
                value = {"items": [run], "total_items": 1}
            elif path.endswith('/terms'):
                number = int(query.get('page', ['1'])[0]); key = query.get('task_key', [''])[0]
                rows = [row for row in terms if not key or row['task_key'] == key]
                value = {"items": rows[(number-1)*30:number*30], "total_items": len(rows)}
            elif path.endswith('/keyword-cleanups'):
                calls.append(json.loads(req.post_data))
                run.update(keyword_cleanup_busy=True)
                value = {"id": "compact-cleanup", "status": "queued"}
            elif path.endswith('/libraries'):
                value = {"items": [], "total_items": 0}
            else:
                value = run
            route.fulfill(content_type='application/json', body=json.dumps(value, ensure_ascii=False))
        page.route('**/*', route)
        page.goto('https://compact.test/')
        for css in ('style.css', 'product_cleaning.css'):
            page.add_style_tag(path=str(ROOT / 'static/css' / css))
        for script in ('templates.js', 'product_cleaning_view.js'):
            page.add_script_tag(path=str(ROOT / 'static/js/modules' / script))
        page.evaluate("document.querySelector('main').innerHTML=templates['product-cleaning']();document.querySelector('section').classList.add('active'); initializeProductCleaningView()")
        page.wait_for_selector('.pc-keyword-item')
        page.wait_for_function("document.querySelector('section').getAttribute('aria-busy') === null")
        assert page.locator('.pc-keyword-item').count() == 30
        assert page.locator('.pc-keyword-sentence').first.inner_text() == '原厂运动鞋售价99.5元，支持鉴定和当面交易；原厂现货0！'
        assert page.locator('.pc-keyword-sentence').first.locator('mark').count() == 2
        assert page.locator('.pc-keyword-task').nth(1).inner_text() == tasks[1]['name']
        assert page.locator('[data-pc-terms] script, [data-pc-terms] img, [data-pc-terms] a').count() == 0
        container = page.locator('.pc-keyword-container'); grid = page.locator('.pc-keyword-grid')
        for width, columns in [(899, 1), (900, 2), (1000, 2)]:
            container.evaluate('(element, width) => element.style.width = `${width}px`', width)
            assert grid.evaluate("element => getComputedStyle(element).gridTemplateColumns.split(' ').length") == columns
        container.evaluate("element => element.style.width = ''")
        page.evaluate("document.querySelector('main').scrollTop = document.querySelector('#pc-keywords').offsetTop")
        page.screenshot(path=str(tmp_path / 'compact-desktop.png'), animations='disabled')
        page.set_viewport_size({"width": 390, "height": 844})
        assert grid.evaluate("element => getComputedStyle(element).gridTemplateColumns.split(' ').length") == 1
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert page.locator('.pc-keyword-heading button').first.evaluate("element => element.getBoundingClientRect().right <= innerWidth")
        page.evaluate("document.querySelector('main').scrollTop = document.querySelector('#pc-keywords').offsetTop")
        page.screenshot(path=str(tmp_path / 'compact-mobile.png'), animations='disabled')
        page.click('[data-pc-page="terms"][data-direction="1"]')
        page.wait_for_function("document.querySelectorAll('.pc-keyword-item').length === 1")
        assert '现货30！' in page.locator('.pc-keyword-sentence').inner_text()
        page.select_option('[data-pc-term-task]', 'bag')
        page.wait_for_function("document.querySelectorAll('.pc-keyword-item').length === 15")
        assert all(name == tasks[1]['name'] for name in page.locator('.pc-keyword-task').all_text_contents())
        page.locator('[data-pc-instant]').first.click()
        page.wait_for_function("document.querySelector('[data-pc-continue]').disabled")
        assert len(calls) == 1 and calls[0]['task_key'] == 'bag' and calls[0]['word'] == '原厂'
        assert calls[0]['sync_exclude_keywords'] is True
        assert page.locator('[data-pc-instant]').first.is_disabled()
        assert not errors, errors
        browser.close()
