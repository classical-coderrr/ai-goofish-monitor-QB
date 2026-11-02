"""统一清理页面真实浏览器验收，网络与商品数据全部使用合成替身。"""

import copy
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("can_review,entry", [(True, "row"), (True, "double-click"), (False, "row"), (True, "old-backend"),
    (True, "no-sync"), (True, "review-only"), (True, "sync-retry")])
def test_unified_workflow_scope_review_preview_results_and_library(tmp_path, can_review, entry):
    tasks = [{"key": "shoe", "name": "鞋子任务", "suggested_goal": "只要运动鞋"},
             {"key": "bag", "name": "背包<script>任务", "suggested_goal": "只要书包"}]
    config = {"all_tasks": True, "task_keys": [], "threshold": 80, "instructions": "按商品本体判断。", "rules": {}}
    revision, run_revision, library_revision = 0, 1, 1
    calls, errors, runs, words = [], [], [], []
    operation, operation_polls = None, 0
    financial_counts = {"total": 31, "eligible": 27, "protected": 2, "pending": 2}
    can_manage_tasks = can_review and entry != "review-only"
    term = {"id": "term1", "task_key": "shoe", "word": "原厂", "hit_count": 31, "coverage": 80.5,
            "financial_counts": financial_counts,
            "group_count": 2, "example": "<img src=x onerror=alert(1)>原厂运动鞋", "status": "pending",
            "annotation": {"reason": "原文频繁出现原厂，但需人工判断<script>"}}
    def row(status="awaiting_keywords"):
        return {"id": "run-one", "status": status, "stage": "等待关键词审核", "revision": run_revision,
                "financial_protection_version": 1 if entry != "old-backend" else None,
                "processed": 40, "total": 40, "created_at": "2026-10-22T09:00:00+08:00", "tasks": tasks,
                "summary": {"duplicate_groups": 2, "keywords": 1, "retained": 4, "pending": 2},
                "deletion": {"deleted_records": 27 if operation else 9}, "export": {"table_id": "table-run"},
                "keyword_cleanup": operation, "keyword_cleanup_busy": bool(operation and not operation.get("working_published"))}
    if not can_review:
        runs = [row("complete")]
        words = [{"word": "原厂", "status": "enabled", "hit_count": 31, "example": "<script>原厂"}]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge" if sys.platform == "win32" else None, headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.on("pageerror", lambda error: errors.append(str(error)))
        def route(route):
            nonlocal config, revision, run_revision, library_revision, operation, operation_polls
            req = route.request
            parsed = urlsplit(req.url)
            path, query = parsed.path, parse_qs(parsed.query)
            body = json.loads(req.post_data) if req.post_data else None
            calls.append((path, body, query))
            if req.url == "https://cleaning.test/":
                route.fulfill(content_type="text/html", body='<html lang="zh-CN"><meta charset="utf-8"><body><main></main></body></html>'); return
            if path.endswith("/settings"):
                if body:
                    assert body["expected_revision"] == revision
                    config, revision = copy.deepcopy(body["settings"]), revision + 1
                value = {"settings": config, "revision": revision, "tasks": tasks, "can_review": can_review, "can_manage_tasks": can_manage_tasks,
                         "financial_protection_version": 1 if entry != "old-backend" else None}
            elif path.endswith("/runs"):
                if body:
                    runs.insert(0, row()); value = runs[0]
                else:
                    value = {"items": runs, "total_items": len(runs)}
            elif path.endswith("/preview"):
                number = int(query.get("page", ["1"])[0])
                value = {"items": [{"item_id": str(i), "title": "原厂运动鞋<script>", "description": "原厂<img src=x>运动鞋",
                                    "financial": {"status": "passed" if i <= 2 else "unknown" if i <= 4 else "failed", "message": "隔离财务依据<script>"},
                                    "link": "javascript:alert(1)" if i == 1 else "https://example.com/item"} for i in range((number - 1) * 30 + 1, min(number * 30, 31) + 1)],
                         "total_items": 31, "hit_ids": [str(i) for i in range(1, 32)], "duplicate_ids": ["1"], "preview_token": "verified-preview", "financial_counts": financial_counts}
            elif path.endswith("/terms"):
                if body:
                    assert body["expected_revision"] == run_revision
                    if body["action"] == "confirm":
                        assert body["preview_token"] == "verified-preview"
                        assert body["excluded_ids"] == ["2"]
                        term["status"] = "confirmed"
                        words[:] = [{"word": body["word"], "status": "enabled", "hit_count": 31}]
                    elif body["action"] == "ignore":
                        term["status"] = "ignored"
                    run_revision += 1; runs[0]["revision"] = run_revision; value = runs[0]
                else:
                    status = query.get("status", ["pending"])[0]
                    items = [term] if status in ("all", term["status"]) else []
                    value = {"items": items, "total_items": len(items)}
            elif path.endswith("/keyword-cleanups"):
                assert body["expected_revision"] == run_revision and body["word"] == "原厂"
                assert "excluded_ids" not in body
                assert body["sync_exclude_keywords"] is (can_manage_tasks and entry != "no-sync")
                term["status"] = "confirmed"
                words[:] = [{"word": "原厂", "status": "enabled", "hit_count": 31}]
                operation = {"id": "operation-one", "word": "原厂", "status": "running", "stage": "正在归档", "working_published": False,
                             "summary": {"financial_counts": financial_counts}, "total": 31, "library_saved": True,
                             "sync_exclude_keywords": body["sync_exclude_keywords"],
                             "exclude_keyword_sync": {"status": "failed" if entry == "sync-retry" else "succeeded",
                                 "message": "隔离同步失败" if entry == "sync-retry" else "已追加，排除关键词仍未启用"}}
                run_revision += 1
                value = operation
            elif path.endswith("/sync-exclusions"):
                assert operation["status"] == "complete" and body["request_id"]
                operation["exclude_keyword_sync"] = {"status": "succeeded", "message": "已追加，排除关键词仍未启用"}
                value = operation["exclude_keyword_sync"]
            elif "/keyword-cleanups/" in path:
                operation_polls += 1
                if operation_polls >= 2:
                    operation.update(status="complete", stage="关键词清理完成", working_published=True,
                                     deletion={"deleted_records": 27, "already_absent_records": 0, "errors": []})
                value = operation
            elif path.endswith("/continue"):
                assert body["expected_revision"] == run_revision
                runs[0] = row("complete"); value = runs[0]
            elif path.endswith("/results"):
                value = {"items": [{"item_id": "keep-one", "title": "<script>运动鞋", "description": "原文<img>", "task": "鞋子任务",
                                    "link": "https://example.com/shoe", "reason": "无效文案<script>", "profit_cents": 1200, "sales": {"7": 12, "30": None}}], "total_items": 1}
            elif path.endswith("/libraries/versions"):
                value = {"items": [{"version": 1, "table_id": "table-library-old", "created_at": "2026-10-22"}] if words else []}
            elif path.endswith("/libraries"):
                if body:
                    assert body["expected_revision"] == library_revision
                    words[0]["status"] = "paused" if body["action"] == "pause" else "enabled"
                    library_revision += 1
                value = {"items": words, "total_items": len(words), "revision": library_revision, "table_id": "table-library" if words else None}
            elif "/runs/" in path:
                value = row(runs[0]["status"])
            else:
                route.fulfill(status=404, content_type="application/json", body='{"detail":"Not Found"}'); return
            route.fulfill(content_type="application/json", body=json.dumps(value, ensure_ascii=False))
        page.route("**/*", route)
        page.goto("https://cleaning.test/")
        for css in ("style.css", "product_cleaning.css"):
            page.add_style_tag(path=str(ROOT / "static/css" / css))
        for script in ("templates.js", "product_cleaning_view.js"):
            page.add_script_tag(path=str(ROOT / "static/js/modules" / script))
        page.evaluate("document.querySelector('main').innerHTML=templates['product-cleaning']();document.querySelector('section').classList.add('active')")
        page.evaluate("initializeProductCleaningView()")
        assert '连续 2～4 个汉字' in page.inner_text('#pc-keywords')
        assert page.locator("[data-pc-rule]").count() == 2
        assert page.locator("[data-pc-task-rules] script").count() == 0
        assert page.locator('[name="daily_time"], [name="enabled"]').count() == 0
        if entry == "old-backend":
            assert page.locator("[data-pc-start]").is_disabled()
            assert page.locator("#pc-version-notice").is_visible()
            page.evaluate("document.querySelector('[data-pc-start]').click()")
            assert not any(path.endswith('/runs') and body for path, body, _ in calls)
            browser.close()
            return
        if can_review:
            page.check('[name="scope"][value="selected"]')
            assert page.locator("[data-pc-rule]").count() == 0
            page.click("[data-pc-start]")
            page.wait_for_function("document.querySelector('#pc-status').textContent.includes('至少勾选')")
            assert not any(path.endswith("/runs") and body for path, body, _ in calls)
            page.check('[data-pc-task="shoe"]')
            assert page.locator("[data-pc-rule]").count() == 1
            page.locator("[data-pc-profit]").fill("12.50")
            page.click("[data-pc-start]")
            page.wait_for_function("document.querySelector('#pc-status').textContent.includes('至少一个销量周期')")
            page.locator('[data-pc-sales="7"]').fill("2")
            page.locator('[data-pc-sales="30"]').fill("5")
            page.click("[data-pc-start]")
            page.wait_for_selector("[data-pc-instant]")
            choices = page.locator('[data-pc-sync-exclusions]')
            assert choices.count() == 1
            assert choices.first.is_checked() is can_manage_tasks
            assert choices.first.is_disabled() is (not can_manage_tasks)
            if can_manage_tasks:
                choices.first.uncheck()
                assert not choices.first.is_checked()
                if entry != "no-sync":
                    choices.first.check()
                    assert choices.first.is_checked()
            assert config["all_tasks"] is False and config["task_keys"] == ["shoe"]
            assert config["rules"]["shoe"]["sales_minimums"] == {"7": 2, "30": 5}
            assert "80.50%" not in page.inner_text("[data-pc-terms]")
            assert "可清理" not in page.inner_text("[data-pc-terms]")
            assert page.locator("[data-pc-instant]").inner_text() == "确认假货词并清理商品"
            assert page.locator('[data-pc-terms] button').count() == 1
            assert page.locator('[data-pc-preview], [data-pc-ignore], [data-pc-restore], [data-pc-example-toggle]').count() == 0
            assert page.locator('.pc-keyword-task').inner_text() == '鞋子任务'
            assert page.locator('.pc-keyword-sentence').inner_text() == term['example']
            assert page.locator("[data-pc-terms] img, [data-pc-terms] script").count() == 0
            page.evaluate("document.querySelector('main').scrollTop=0")
            page.screenshot(path=str(tmp_path / "cleaning-review.png"), full_page=True)
            if entry == "double-click":
                page.evaluate("const button = document.querySelector('[data-pc-instant]'); button.click(); button.click();")
            else:
                page.click("[data-pc-instant]")
            page.wait_for_selector("[data-pc-cleanup-status]")
            assert page.locator("[data-pc-continue]").is_disabled()
            page.wait_for_function("document.querySelector('[data-pc-cleanup-status]').textContent.includes('实际删除 27 条')")
            if entry == "sync-retry":
                page.click('[data-pc-sync-retry]')
                page.wait_for_function("document.querySelector('[data-pc-sync-status]').textContent.includes('仍未启用')")
                assert len([body for path, body, _ in calls if path.endswith('/sync-exclusions')]) == 1
            assert page.locator("#pc-preview").count() == 0
            assert not [body for path, body, _ in calls if path.endswith('/preview')]
            assert len([body for path, body, _ in calls if path.endswith("/keyword-cleanups") and body]) == 1
            assert not [body for path, body, _ in calls if path.endswith("/terms") and body]
            page.click("[data-pc-continue]")
            page.wait_for_selector("#pc-results", state="visible")
            assert page.locator("[data-pc-continue]").is_hidden()
            assert "实际删除 27 条记录" in page.inner_text("#pc-current")
            assert page.locator('#pc-current a[href="/api/data-tables/table-run/download"]').count() == 1
            page.click('#pc-library > summary')
            page.click('[data-pc-library-action="pause"]')
            page.wait_for_selector('[data-pc-library-action="enable"]')
            page.click('[data-pc-library-action="enable"]')
            page.wait_for_selector('[data-pc-library-action="pause"]')
            assert words[0]["status"] == "enabled"
            page.screenshot(path=str(tmp_path / "cleaning-desktop.png"), full_page=True)
        else:
            assert page.locator("[data-pc-start]").is_hidden()
            assert page.locator("[data-pc-target]").first.is_disabled()
            assert page.locator("[data-pc-library-action]").count() == 0
            assert page.locator("#pc-results").is_visible()
            assert not any(body for _, body, _ in calls)
        page.click('[data-pc-category="pending"]')
        assert page.locator('#pc-keywords th').count() == 0
        assert page.locator(".pc-agent-note").count() == 0
        assert "原文频繁出现原厂，但需人工判断" not in page.inner_text("#product-cleaning-section")
        assert "Agent 提示" not in page.inner_text("#product-cleaning-section")
        page.wait_for_function("document.querySelector('[data-pc-category=\"pending\"]').getAttribute('aria-selected')==='true'")
        assert page.locator("[data-pc-results] script, [data-pc-results] img").count() == 0
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path=str(tmp_path / "cleaning-mobile.png"), full_page=True)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert not errors, errors
        browser.close()


def test_unified_navigation_preserves_legacy_templates():
    navigation = (ROOT / "static/js/modules/navigation.js").read_text(encoding="utf-8")
    templates = (ROOT / "static/js/modules/templates.js").read_text(encoding="utf-8")
    shell = (ROOT / "templates/index.html").read_text(encoding="utf-8")
    assert "['result-cleaning', 'duplicate-review'].includes(rawSectionId)" in navigation
    assert "initializeProductCleaningView()" in navigation
    assert 'href="#product-cleaning"' in templates
    assert 'href="#duplicate-review"' not in templates
    assert shell.index("product_organize_view.js") < shell.index("product_cleaning_view.js") < shell.index("navigation.js")
