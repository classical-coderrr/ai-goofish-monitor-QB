"""在现有 Edge 中验证审核、提词、预览及窄屏布局，全部请求为隔离夹具。"""

import copy
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("review_allowed", [True, False])
def test_duplicate_review_group_exceptions_keywords_apply_and_viewer(tmp_path, review_allowed):
    job_id, keyword_id = "5916a012-41b6-440c-8e2f-a424f10b410a", "2e855432-5398-4077-aa0b-95c34ad12fb8"
    group_id = "a" * 24
    rows = [{"item_id": str(index), "title": f"工厂直销私人定制鞋{index}<script>bad()</script>", "description": "私人定制现货，<img onerror=bad()>", "tasks": ["任务一"],
             "seller": "卖家", "review_status": "pending", "review_reason": "", "review_stale": False, "reviewed_at": "", "reviewed_by": "",
             "link": "https://example.test/item", "image_link": "", "similarity": 90,
             "title_diff": [{"kind": "equal", "text": "工厂直销"}, {"kind": "replace", "before": "旧标题", "text": "私人定制"}],
             "description_diff": [{"kind": "equal", "text": "私人定制现货"}]} for index in range(1, 4)]
    job = {"id": job_id, "kind": "duplicates", "options": {"tasks": [], "threshold": 80, "min_group_size": 2}, "status": "complete", "created_at": "2026-10-20T10:00:00+08:00", "summary": {"total_documents": 3, "group_count": 1, "grouped_documents": 3, "empty_documents": 0}}
    keyword_job = {**job, "id": keyword_id, "kind": "keywords", "parent": job_id}
    calls, errors, library = [], [], []
    records = [job] if not review_allowed else []
    group = {"id": group_id, "number": 1, "size": 3, "members": ["1", "2", "3"], "representative_id": "1", "mode": "title", "min_similarity": 90, "common_title": ["工厂直销私人定制"], "common_description": [], "review_versions": {str(index): "version" for index in range(1, 4)}}

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge" if sys.platform == "win32" else None, headless=True)
        page = browser.new_page(viewport={"width": 1400, "height": 1000})
        page.on("pageerror", lambda error: errors.append(str(error)))
        def route_request(route):
            request = route.request
            path = urlsplit(request.url).path
            body = json.loads(request.post_data) if request.post_data else None
            calls.append((path, body))
            if request.url == "https://duplicates.test/":
                route.fulfill(content_type="text/html", body='<html lang="zh-CN"><meta charset="utf-8"><body><main></main></body></html>')
                return
            if path.endswith("/settings"):
                value = {"can_review": review_allowed, "can_manage_tasks": review_allowed, "tasks": [{"key": "task-one", "name": "任务一", "running": False}], "result_tasks": ["任务一", "任务二", "历史任务<script>bad()</script>"]}
            elif path.endswith("/keywords/jobs"):
                records.append(keyword_job)
                value = keyword_job
            elif path.endswith("/jobs") and body:
                assert body["options"]["threshold"] == 80 and body["options"]["min_group_size"] == 2
                value = job if not records else {**job, "id": "8d294b35-e60e-4efc-95d0-d86501f1e409"}
                value["options"] = copy.deepcopy(body["options"])
                records.append(value)
            elif path.endswith("/jobs"):
                value = {"items": records, "total_items": len(records)}
            elif path.endswith("/jobs/" + job_id):
                value = job
            elif path.endswith("/jobs/" + keyword_id):
                value = keyword_job
            elif path.endswith("/jobs/8d294b35-e60e-4efc-95d0-d86501f1e409"):
                value = records[-1]
            elif path.endswith("/groups"):
                fake_count = sum(row["review_status"] == "fake" for row in rows)
                value = {"items": [{**group, "fake_count": fake_count, "review_status": "pending", "representative": rows[0]}], "total_items": 1, "data_changed": False}
            elif path.endswith("/groups/" + group_id):
                value = {"group": group, "items": rows, "total_items": 3}
            elif path.endswith("/review"):
                assert body.get("reason") == ""
                selection = body["selections"][0]
                assert selection["all_members"] and selection["exclude_ids"] == ["3"]
                assert selection["review_versions"] == group["review_versions"]
                for row in rows[:2]:
                    row["review_status"] = "fake"
                value = {"saved": 2, "items": [{"item_id": row["item_id"], "success": True} for row in rows[:2]]}
            elif path.endswith("/terms"):
                value = {"items": [{"word": "私人定制", "fake_count": 2, "fake_group_count": 1, "unmarked_count": 1, "examples": rows[:2]}], "total_items": 1, "data_changed": False}
            elif path.endswith("/keywords/library") and body:
                library.append({**body, "updated_at": "2026-10-20", "updated_by": "测试员"})
                value = library[-1]
            elif path.endswith("/keywords/library"):
                value = {"items": library}
            elif path.endswith("/keywords/matches"):
                value = {"items": [{**row, "matched_words": body["words"]} for row in rows], "total_items": 3, "unmarked_count": 1}
            elif path.endswith("/keywords/task-preview"):
                assert body == {"words": ["私人定制"], "task_keys": ["task-one"]}
                value = {"id": "preview-one", "tasks": [{"name": "任务一", "hit_count": 3, "unmarked_count": 1, "existing_words": ["旧词"], "added_words": ["私人定制"], "examples": [], "running": False}]}
            elif path.endswith("/keywords/apply"):
                assert body == {"preview_id": "preview-one"}
                value = {"results": [{"name": "任务一", "status": "applied", "message": "已追加并启用排除词"}]}
            elif path.endswith("/exports"):
                value = {"id": "export-one", "filename": "审核.xlsx"}
            elif path.endswith("/download"):
                route.fulfill(headers={"Content-Disposition": 'attachment; filename="review.xlsx"'}, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", body=b"offline-test")
                return
            else:
                route.fulfill(status=404, body="")
                return
            route.fulfill(content_type="application/json", body=json.dumps(value, ensure_ascii=False))

        page.route("**/*", route_request)
        page.goto("https://duplicates.test/")
        for css in ("style.css", "result_cleaning.css", "duplicate_review.css"):
            page.add_style_tag(path=str(ROOT / "static/css" / css))
        for script in ("templates.js", "dewu_comparison_view.js", "result_cleaning_view.js", "duplicate_review_view.js"):
            page.add_script_tag(path=str(ROOT / "static/js/modules" / script))
        page.evaluate("document.querySelector('main').innerHTML = templates['duplicate-review'](); document.querySelector('section').classList.add('active')")
        page.evaluate("initializeDuplicateReviewView()")
        assert page.input_value('[name="threshold"]') == "80"
        assert page.get_attribute("#duplicate-reason", "required") is None
        if not review_allowed:
            assert page.locator("#duplicate-analyze").is_enabled()
            assert page.locator("#duplicate-add-word").is_hidden()
            assert page.locator("#duplicate-review-tools").is_hidden()
            assert page.locator("#duplicate-task-tools").is_hidden()
            assert page.locator("[data-select-group]").is_disabled()
            assert page.locator("#duplicate-export").is_enabled()
            browser.close()
            return
        scope = page.locator('#duplicate-task-scope')
        scope.locator('[data-task-mode="selected"]').click()
        page.click('#duplicate-analyze')
        page.wait_for_function("document.querySelector('#duplicate-status').textContent.includes('请至少勾选一个任务')")
        assert not any(path.endswith('/jobs') and body for path, body in calls)
        scope.locator('[data-task-select-all]').click()
        scope.locator('[data-task-choice]').nth(2).uncheck()
        scope.locator('[data-task-search]').fill('任务二')
        assert scope.locator('.cleaning-task-choice:visible').count() == 1
        assert scope.locator('[data-task-choice]:checked').count() == 2
        assert scope.locator('script').count() == 0
        scope.locator('[data-task-search]').fill('')
        page.click("#duplicate-analyze")
        page.wait_for_selector(".duplicate-group")
        assert job['options']['tasks'] == ['任务一', '任务二']
        assert '本次分析范围：任务一、任务二' in page.inner_text('#duplicate-summary')
        assert scope.locator('[data-task-mode="selected"]').get_attribute('aria-pressed') == 'true'
        assert scope.locator('[data-task-choice]:checked').count() == 2
        assert "3 件" in page.inner_text(".duplicate-group")
        page.check("[data-select-group]")
        page.click("[data-expand]")
        page.wait_for_selector('[data-select-item="3"]')
        assert page.locator(".duplicate-members script, .duplicate-members img").count() == 0
        assert page.locator(".duplicate-diff ins").count() == 3
        page.uncheck('[data-select-item="3"]')
        assert "2 件" in page.inner_text("#duplicate-selection-count")
        page.click('[data-duplicate-review="fake"]')
        page.wait_for_function("document.querySelector('#duplicate-outcomes').textContent.includes('已保存 2 件')")
        page.click("#duplicate-mine")
        page.wait_for_selector("[data-candidate-confirm]")
        assert "未标注命中 1 件" in page.inner_text("#duplicate-candidates")
        page.click("#duplicate-candidates summary")
        assert page.locator("#duplicate-candidates mark").count() > 0
        page.click("[data-candidate-confirm]")
        page.wait_for_selector("[data-library-select]")
        assert library[0]["word"] == "私人定制" and library[0]["source_job"] == keyword_id
        page.check("[data-library-select]")
        page.click("#duplicate-match")
        page.wait_for_function("document.querySelector('#duplicate-matches').textContent.includes('命中 3 件')")
        page.select_option("#duplicate-target-tasks", "task-one")
        page.click("#duplicate-task-preview")
        page.wait_for_selector("#duplicate-apply", state="visible")
        assert not any(path.endswith("/keywords/apply") for path, _ in calls)
        page.click("#duplicate-apply")
        page.wait_for_function("document.querySelector('#duplicate-task-preview-result').textContent.includes('已追加并启用')")
        page.click("[data-expand]")
        page.wait_for_selector(".duplicate-members ins")
        page.locator('h2').evaluate("element => element.scrollIntoView({block: 'start', behavior: 'instant'})")
        page.screenshot(path=str(tmp_path / "duplicates-desktop.png"), full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        page.locator('h2').evaluate("element => element.scrollIntoView({block: 'start', behavior: 'instant'})")
        page.screenshot(path=str(tmp_path / "duplicates-mobile.png"), full_page=True)
        assert page.locator("body").evaluate("element => element.scrollWidth") <= 410
        with page.expect_download():
            page.click("#duplicate-export")
        page.click("#duplicate-analyze")
        page.wait_for_function("document.querySelector('#duplicate-history').value === '8d294b35-e60e-4efc-95d0-d86501f1e409'")
        page.wait_for_function("document.querySelector('#duplicate-candidates').textContent === ''")
        assert "重新提取" in page.inner_text("#duplicate-keyword-hint")
        # 重新进入页面按历史分析恢复范围，切回全部后提交空列表。
        page.evaluate("document.querySelector('main').innerHTML = templates['duplicate-review'](); document.querySelector('section').classList.add('active')")
        page.evaluate('initializeDuplicateReviewView()')
        assert page.locator('#duplicate-task-scope [data-task-choice]:checked').count() == 2
        page.click('#duplicate-task-scope [data-task-mode="all"]')
        page.click('#duplicate-analyze')
        page.wait_for_function("document.querySelector('#duplicate-summary').textContent.startsWith('本次分析范围：全部任务')")
        assert [body for path, body in calls if path.endswith('/jobs') and body][-1]['options']['tasks'] == []
        assert not errors
        browser.close()
