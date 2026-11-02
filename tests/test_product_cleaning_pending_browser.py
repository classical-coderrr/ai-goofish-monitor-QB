"""待处理结果的删除入口，使用合成网络响应验证浏览器交互。"""

import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("mode", ["single", "selected", "all", "same-revision", "readonly", "old-backend", "preview-stale", "confirmation-stale"])
def test_pending_results_delete_controls_preview_scope_and_receipt(tmp_path, mode):
    tasks = [{"key": "shoe", "name": "鞋子任务"}, {"key": "other", "name": "其他任务"}]
    pending_rows = [{"item_id": str(i), "selection_id": f"shoe-{i}", "task_key": "shoe", "task": "鞋子任务",
                     "title": "<script>待处理商品" + str(i), "description": "待补全<img>", "reason": "missing",
                     "message": "比较数据缺失", "link": "https://example.test/shoe"} for i in range(31)]
    can_review = mode != "readonly"
    version = 1 if mode == "old-backend" else 2
    operation, submitted, polls, previews = None, [], 0, 0
    revision, errors = 2, []
    deleted = []
    def run():
        return {"id": "completed-run", "status": "complete", "revision": revision, "tasks": tasks,
                "has_snapshot": False, "has_outcomes": True, "pending_deletion_version": version, "financial_protection_version": 1,
                "summary": {"products": 32, "retained": 1, "pending": len(pending_rows)},
                "export": {"table_id": "historical-table"}, "deletion": {"deleted_records": len(deleted)},
                "result_cleanup": operation, "result_cleanup_history": [operation] if operation else [],
                "keyword_cleanup_busy": bool(operation and operation["status"] == "running")}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge" if sys.platform == "win32" else None, headless=True)
        page = browser.new_page(viewport={"width": 960 if mode == "all" else 1100, "height": 900})
        page.on("pageerror", lambda error: errors.append(str(error)))
        def route(route):
            nonlocal operation, revision, polls, previews
            parsed = urlsplit(route.request.url)
            path, query = parsed.path, parse_qs(parsed.query)
            body = route.request.post_data_json if route.request.post_data else None
            if path == "/":
                route.fulfill(content_type="text/html", body='<html lang="zh-CN"><meta charset="utf-8"><body><main></main></body></html>'); return
            if path.endswith("/settings"):
                value = {"tasks": tasks, "settings": {"all_tasks": True, "rules": {}}, "revision": 0,
                         "can_review": can_review, "financial_protection_version": 1, "pending_deletion_version": version}
            elif path.endswith("/runs"):
                value = {"items": [run()], "total_items": 1}
            elif path.endswith("/results"):
                category = query["category"][0]
                rows = pending_rows if category == "pending" else deleted if category == "deleted" else [{"item_id": "keep", "title": "保留商品", "task": "鞋子任务"}]
                offset = (int(query["page"][0]) - 1) * 30
                value = {"items": rows[offset:offset + 30], "total_items": len(rows)}
            elif path.endswith("/pending-deletions/preview"):
                previews += 1
                assert body["expected_revision"] == revision
                ids = {row["selection_id"] for row in pending_rows} - set(body["excluded_ids"]) if body["all_matching"] else set(body["selected_ids"])
                selected = [{**row, "changed_since_analysis": True, "current_versions": [{"source": "original-source", "title": "当前标题<script>", "description": "当前描述<img>"}]} for row in pending_rows if row["selection_id"] in ids]
                offset = (int(query.get("page", ["1"])[0]) - 1) * 30
                value = {"preview_version": 2, "preview_token": "verified", "products": len(ids), "records": len(ids) + 1,
                         "present_records": len(ids) + 1, "absent_records": 0, "changed_products": len(ids), "tasks": ["鞋子任务"],
                         "items": selected[offset:offset + 30], "total_items": len(selected)}
                if mode == "preview-stale" and previews > 1:
                    value["preview_token"] = "updated-record"
            elif path.endswith("/pending-deletions"):
                assert body["preview_token"] == "verified" and body["request_id"]
                if mode == "confirmation-stale":
                    route.fulfill(status=409, content_type="application/json", body=json.dumps({"detail": "所选记录在预览后又有变化，请重新核对当前记录，未开始删除"}, ensure_ascii=False)); return
                submitted.append(body)
                operation = {"id": "manual-op", "status": "running", "stage": "正在保存原始归档", "total": 31, "processed": 0, "working_published": False}
                revision += 1; value = operation
            elif "/pending-deletions/" in path:
                polls += 1
                if polls >= 2 and operation["status"] == "running":
                    intent = submitted[-1]
                    ids = {row["selection_id"] for row in pending_rows} - set(intent["excluded_ids"]) if intent["all_matching"] else set(intent["selected_ids"])
                    deleted.extend(row for row in pending_rows if row["selection_id"] in ids)
                    pending_rows[:] = [row for row in pending_rows if row["selection_id"] not in ids]
                    operation.update(status="complete", stage="待处理商品删除完成", processed=len(deleted), total=len(deleted), working_published=True,
                                     export={"table_id": "manual-archive"}, deletion={"deleted_records": len(deleted), "already_absent_records": 1, "errors": []})
                    if mode != "same-revision":
                        revision += 1
                value = operation
            elif path.endswith("/libraries/versions"):
                value = {"items": []}
            elif path.endswith("/libraries"):
                value = {"items": [], "total_items": 0}
            elif path.endswith("/completed-run"):
                value = run()
            else:
                raise AssertionError(path)
            route.fulfill(content_type="application/json", body=json.dumps(value, ensure_ascii=False))
        page.route("**/*", route)
        page.goto("https://pending.test/")
        for css in ("style.css", "product_cleaning.css"):
            page.add_style_tag(path=str(ROOT / "static/css" / css))
        for script in ("templates.js", "product_cleaning_view.js"):
            page.add_script_tag(path=str(ROOT / "static/js/modules" / script))
        page.evaluate("document.querySelector('main').innerHTML=templates['product-cleaning']();document.querySelector('section').classList.add('active')")
        page.evaluate("initializeProductCleaningView()")
        assert page.locator("[data-pc-result-one]").count() == 0
        page.click("[data-pc-open-pending]")
        page.wait_for_function("document.querySelector('[data-pc-results]').textContent.includes('待处理商品')")
        assert page.locator("[data-pc-results] script, [data-pc-results] img").count() == 0
        if mode in {"readonly", "old-backend"}:
            assert page.locator("[data-pc-pending-toolbar]").is_hidden()
            assert page.locator("[data-pc-result-one]").count() == 0
            assert page.locator('[data-pc-pending-version-notice]').is_visible() is (mode == "old-backend")
            browser.close(); return
        page.select_option("[data-pc-result-task]", "shoe")
        page.wait_for_function("!document.querySelector('#product-cleaning-section').hasAttribute('aria-busy')")
        if mode in {"preview-stale", "confirmation-stale"}:
            if mode == "preview-stale":
                page.click('[data-pc-result-all]')
                page.click('[data-pc-result-delete]')
                page.wait_for_selector('#pc-pending-preview:not([hidden])')
                page.click('[data-pc-page="pendingPreview"][data-direction="1"]')
                page.wait_for_function("document.querySelector('[data-pc-result-message]').textContent.includes('核对期间有变化')")
            else:
                page.locator('[data-pc-result-one]').first.click()
                page.wait_for_selector('#pc-pending-preview:not([hidden])')
                page.once('dialog', lambda dialog: dialog.accept())
                page.click('[data-pc-pending-confirm]')
                page.wait_for_function("document.querySelector('[data-pc-result-message]').textContent.includes('预览后又有变化')")
            assert not submitted and len(pending_rows) == 31
            assert page.locator('#pc-pending-preview').is_hidden()
            assert not errors
            browser.close(); return
        if mode in {"single", "same-revision"}:
            page.locator("[data-pc-result-one]").first.click()
            page.wait_for_selector('#pc-pending-preview:not([hidden])')
            assert not submitted
            assert "自分析后已更新 1 件" in page.inner_text('[data-pc-pending-preview-summary]')
            page.locator('[data-pc-pending-preview-rows] details').first.click()
            assert '当前描述<img>' in page.inner_text('[data-pc-pending-preview-rows]')
            assert page.locator('[data-pc-pending-preview-rows] img, [data-pc-pending-preview-rows] script').count() == 0
            page.once("dialog", lambda dialog: dialog.dismiss())
            page.click('[data-pc-pending-confirm]')
            page.wait_for_function("!document.querySelector('#product-cleaning-section').hasAttribute('aria-busy')")
            assert not submitted
            page.once("dialog", lambda dialog: ("1 件" in dialog.message and "2 条" in dialog.message) and dialog.accept())
            page.click('[data-pc-pending-confirm]')
        else:
            if mode == "selected":
                page.check("[data-pc-result-page]")
            else:
                page.click("[data-pc-result-all]")
                assert "31 件（跨分页）" in page.inner_text("[data-pc-result-selection]")
                page.click('[data-pc-page="results"][data-direction="1"]')
                page.wait_for_function("document.querySelector('[data-pc-page-label=results]').textContent.includes('第 2 页')")
                page.locator("[data-pc-result-check]").last.uncheck()
            assert "30 件" in page.inner_text("[data-pc-result-selection]")
            page.click("[data-pc-result-delete]")
            page.wait_for_selector('#pc-pending-preview:not([hidden])')
            if mode == "selected":
                page.locator('[data-pc-pending-preview-rows] details').first.click()
                page.screenshot(path=str(tmp_path / "current-record-preview.png"), full_page=True)
            page.once("dialog", lambda dialog: dialog.accept())
            page.click('[data-pc-pending-confirm]')
        page.wait_for_selector("[data-pc-pending-history]")
        page.wait_for_function("document.querySelector('[data-pc-pending-history]').textContent.includes('删除完成')", timeout=15000)
        page.wait_for_function("!document.querySelector('#product-cleaning-section').hasAttribute('aria-busy')")
        assert page.locator('[data-pc-result-delete]').is_disabled()
        assert page.locator('[data-pc-result-one]').first.is_enabled()
        assert page.locator('[data-pc-result-all]').is_enabled()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        assert len(submitted) == 1 and submitted[0]["task_key"] == "shoe"
        if mode == "all":
            assert submitted[0]["all_matching"] and submitted[0]["excluded_ids"] == ["shoe-30"] and not submitted[0]["selected_ids"]
        else:
            assert len(submitted[0]["selected_ids"]) == (1 if mode in {"single", "same-revision"} else 30)
        assert len(pending_rows) == (30 if mode in {"single", "same-revision"} else 1)
        # 判断当前列表，而非仅检查模拟后端数据确实减少。
        visible_ids = page.locator('[data-pc-results] td:first-child small').all_text_contents()
        assert visible_ids == [row["item_id"] for row in pending_rows[:30]]
        assert page.locator('a[href="/api/data-tables/historical-table/download"]').count() == 1
        page.locator('[data-pc-pending-history] summary').click()
        assert page.locator('a[href="/api/data-tables/manual-archive/download"]').is_visible()
        if mode == "same-revision":
            # 重新进入页面仍读取剩余商品，归档表与回执继续可查。
            page.evaluate("document.querySelector('main').innerHTML=templates['product-cleaning']();document.querySelector('section').classList.add('active')")
            page.evaluate("initializeProductCleaningView()")
            page.click("[data-pc-open-pending]")
            page.wait_for_function("!document.querySelector('#product-cleaning-section').hasAttribute('aria-busy')")
            assert page.locator('[data-pc-results] td:first-child small').all_text_contents() == [row["item_id"] for row in pending_rows]
            assert page.locator('[data-pc-pending-history]').count() == 1
        page.screenshot(path=str(tmp_path / f"pending-{mode}.png"), full_page=True)
        assert not errors
        browser.close()
