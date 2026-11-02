"""真实主内容滚动容器及长文案轮询验收；全部请求使用合成数据。"""

import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("polling,width,repetitions", [(False, 1440, 160), (True, 1440, 160), (True, 960, 1500)])
def test_long_keyword_examples_do_not_capture_page_scrolling(tmp_path, polling, width, repetitions):
    tasks = [{"key": "shoe", "name": "鞋子任务", "suggested_goal": "运动鞋"}]
    run = {"id": "scroll-run", "status": "awaiting_keywords", "stage": "等待关键词审核", "revision": 1,
           "financial_protection_version": 1,
           "created_at": "2026-10-22T20:00:00+08:00", "processed": 100, "total": 100,
           "tasks": tasks, "summary": {"keywords": 30}}
    if polling:
        run.update(keyword_cleanup_busy=True, keyword_cleanup={"id": "scroll-operation", "word": "原厂", "status": "running", "working_published": False})
    terms = [{"id": str(index), "task_key": "shoe", "word": "原厂", "hit_count": 3, "coverage": 3,
              "group_count": 1, "status": "pending", "example": "原厂运动鞋，查看完整商品原文。" * repetitions} for index in range(30)]
    terms[0]["example"] = "前文😀" * 300 + "原厂<script>运动鞋" + "后文完整商品说明。" * repetitions
    errors = []
    hold_terms, pending_terms = False, []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge" if sys.platform == "win32" else None, headless=True)
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.on("pageerror", lambda error: errors.append(str(error)))
        def route(route):
            path = urlsplit(route.request.url).path
            if path == "/":
                route.fulfill(content_type="text/html", body='<html lang="zh-CN"><meta charset="utf-8"><body><header>模拟应用栏</header><div class="container"><aside>侧边栏</aside><main id="main-content"></main></div></body></html>')
                return
            if path.endswith("/settings"):
                value = {"settings": {"all_tasks": True, "task_keys": [], "threshold": 80, "instructions": "运动鞋", "rules": {}}, "tasks": tasks, "can_review": True, "revision": 1, "financial_protection_version": 1}
            elif path.endswith("/runs"):
                value = {"items": [run], "total_items": 1}
            elif path.endswith("/terms"):
                if hold_terms:
                    pending_terms.append(route)
                    return
                value = {"items": terms, "total_items": len(terms)}
            elif path.endswith("/libraries") or path.endswith("/libraries/versions"):
                value = {"items": [], "total_items": 0}
            else:
                value = run
            route.fulfill(content_type="application/json", body=json.dumps(value, ensure_ascii=False))
        page.route("**/*", route)
        page.goto("https://cleaning-scroll.test/")
        for css in ("style.css", "product_cleaning.css"):
            page.add_style_tag(path=str(ROOT / "static/css" / css))
        for script in ("templates.js", "product_cleaning_view.js"):
            page.add_script_tag(path=str(ROOT / "static/js/modules" / script))
        page.evaluate("document.querySelector('main').innerHTML=templates['product-cleaning']();document.querySelector('section').classList.add('active')")
        session = page.context.new_cdp_session(page)
        session.send("Performance.enable")
        page.evaluate("initializeProductCleaningView()")
        metrics = {row["name"]: row["value"] for row in session.send("Performance.getMetrics")["metrics"]}
        # 一次渲染 30 项，不应逐项强制布局。
        assert metrics["LayoutCount"] < len(terms), metrics
        page.wait_for_selector(".pc-keyword-item")
        first = page.locator(".pc-keyword-sentence").first
        expected = "前文😀" * 300 + "原厂<script>运动鞋后文完整商品说明。"
        assert first.inner_text() == expected
        assert first.locator("mark").inner_text() == "原厂"
        assert first.locator("script").count() == 0
        first.scroll_into_view_if_needed()
        first.hover()
        assert page.locator("#pc-keywords .pc-table-scroll").count() == 0
        assert page.locator('.pc-keyword-grid').evaluate("element => element.scrollWidth <= element.clientWidth")
        assert first.evaluate("element => getComputedStyle(element).overflowY === 'visible' && element.scrollHeight <= element.clientHeight + 1")
        before = page.locator("main").evaluate("element => element.scrollTop")
        page.mouse.wheel(1, 350)
        page.wait_for_function("before => document.querySelector('main').scrollTop > before + 100", arg=before, timeout=2500)
        assert page.locator("[data-pc-example-toggle]").count() == 0
        # 刷新和轮询期间继续正常阅读完整句子，保留批次明细及滚动位置。
        page.locator(".pc-breakdown > summary").click()
        first.scroll_into_view_if_needed()
        run["revision"] += 1
        hold_terms = True
        with page.expect_request(lambda request: urlsplit(request.url).path.endswith("/terms")):
            page.evaluate("document.querySelector('[data-pc-refresh]').click()")
        first.hover()
        before_loading_scroll = page.locator("main").evaluate("element => element.scrollTop")
        page.mouse.wheel(0, 350)
        page.wait_for_function("before => document.querySelector('main').scrollTop > before + 100", arg=before_loading_scroll)
        before_refresh = page.locator("main").evaluate("element => element.scrollTop")
        assert pending_terms
        hold_terms = False
        for request in pending_terms:
            request.fulfill(content_type="application/json", body=json.dumps({"items": terms, "total_items": len(terms)}, ensure_ascii=False))
        pending_terms.clear()
        page.wait_for_function("document.querySelector('section').getAttribute('aria-busy') === null")
        assert page.locator(".pc-breakdown").get_attribute("open") is not None
        assert first.inner_text() == expected
        assert abs(page.locator("main").evaluate("element => element.scrollTop") - before_refresh) < 3
        if polling:
            with page.expect_response(lambda response: urlsplit(response.url).path.endswith("/runs/scroll-run")):
                pass
            page.wait_for_function("document.querySelector('section').getAttribute('aria-busy') === null")
            assert page.locator(".pc-breakdown").get_attribute("open") is not None
        first.hover()
        before = page.locator("main").evaluate("element => element.scrollTop")
        page.mouse.wheel(0, 350)
        page.wait_for_function("before => document.querySelector('main').scrollTop > before + 100", arg=before)
        assert first.inner_text() == expected
        assert not errors
        browser.close()
