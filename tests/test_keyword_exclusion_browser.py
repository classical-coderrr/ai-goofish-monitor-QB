"""使用真实编辑弹窗及交互代码，离线验收关键词开关、保存及窄屏布局。"""

from pathlib import Path
import sys

from playwright.sync_api import expect, sync_playwright
import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def page(tmp_path, monkeypatch):
    for key in ("TMP", "TEMP", "TMPDIR"):
        monkeypatch.setenv(key, str(tmp_path))
    html = (ROOT / "templates/index.html").read_text(encoding="utf-8")
    edit = html[html.index('<div id="edit-task-modal"'):html.index('<div id="ai-criteria-modal"')]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge" if sys.platform == "win32" else None, headless=True)
        try:
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))

            def respond(route):
                if route.request.url == "https://keywords.test/":
                    route.fulfill(content_type="text/html", body='<meta charset="utf-8"><main></main>' + edit)
                elif route.request.url == "https://keywords.test/api/prompts":
                    route.fulfill(content_type="application/json", body="[]")
                else:
                    route.abort()

            page.route("**/*", respond)
            page.goto("https://keywords.test/")
            page.add_style_tag(path=str(ROOT / "static/css/style.css"))
            page.add_script_tag(path=str(ROOT / "static/js/modules/app_interactions.js"))
            page.evaluate("""() => {
                window.Notification = {success() {}, error() {}, warning() {}, info() {}};
                window.refreshLoginStatusWidget = () => {};
                window.fetchAccounts = async () => [];
                window.fetchBayesProfiles = async () => [];
                window.buildBayesProfileList = () => [];
                window.renderBayesProfileOptions = () => {};
                window.setupRegionSelectors = async () => {};
                window.validateTaskFiltersForm = () => true;
                window.buildRegionValue = () => '';
                window.fetchTasks = async () => [];
                window.renderTasksInto = () => {};
                window.savedTasks = [];
                window.updateTask = async (id, data) => { savedTasks.push(data); return {task: data}; };
                window.testTask = {task_name: '离线验收', keyword: '耐克', max_pages: 1,
                    enabled: true, ai_prompt_criteria_file: '', exclude_keywords: ['原有关键词']};
                initAppInteractions(document.querySelector('main'));
            }""")
            yield page
            assert errors == []
        finally:
            browser.close()


@pytest.mark.parametrize("width,height", [(1366, 768), (900, 640), (390, 720)])
def test_edit_exclusion_switch_save_roundtrip_and_spacing(page, width, height):
    page.set_viewport_size({"width": width, "height": height})
    page.evaluate("openEditTaskModal(testTask, 0)")
    expect(page.locator("#edit-task-modal")).to_have_class("modal-overlay visible")
    fields = page.locator("#edit-exclude-keywords-fields")
    text = page.locator("#edit-exclude-keywords")
    switch = page.locator(".keyword-exclusion-group .switch")
    expect(fields).to_be_hidden()
    expect(text).to_have_value("原有关键词")
    switch.click()
    expect(fields).to_be_visible()
    expect(page.locator("#edit-exclude-keywords-enabled")).to_have_attribute("aria-expanded", "true")
    text.fill(" ,，\n ")
    page.locator("#save-edit-task-btn").click()
    assert page.evaluate("savedTasks.length") == 0
    assert "有效关键词" in text.evaluate("el => el.validationMessage")
    text.fill(" 维修，求购,维修\nＡＢＣ,abc\nred tag ")
    layout = page.evaluate("""() => {
        const modal = document.querySelector('#edit-task-modal');
        const body = modal.querySelector('.modal-body');
        const account = document.querySelector('#edit-bound-account').closest('.form-group');
        const group = modal.querySelector('.keyword-exclusion-group');
        const textarea = document.querySelector('#edit-exclude-keywords');
        const box = textarea.getBoundingClientRect();
        const footer = modal.querySelector('.modal-footer').getBoundingClientRect();
        const content = modal.querySelector('.modal-content').getBoundingClientRect();
        return {inOrder: account.nextElementSibling === group && group.nextElementSibling.textContent.includes('筛选条件'),
            margin: getComputedStyle(group).marginBottom, gap: getComputedStyle(group).gap,
            height: box.height, width: box.width, bodyWidth: body.clientWidth,
            canScroll: body.scrollHeight > body.clientHeight,
            footerTop: footer.top, footerBottom: footer.bottom,
            contentLeft: content.left, contentRight: content.right};
    }""")
    assert layout["inOrder"] is True
    assert layout["margin"] == "16px"
    assert layout["gap"] == "8px"
    assert 64 <= layout["height"] < 100
    assert layout["width"] <= layout["bodyWidth"]
    assert layout["canScroll"] is True
    assert 0 <= layout["footerTop"] < layout["footerBottom"] <= height
    assert 0 <= layout["contentLeft"] < layout["contentRight"] <= width
    switch.click()
    expect(fields).to_be_hidden()
    expect(text).to_have_value(" 维修，求购,维修\nＡＢＣ,abc\nred tag ")
    switch.click()
    page.locator("#save-edit-task-btn").click()
    page.wait_for_function("savedTasks.length === 1")
    saved = page.evaluate("savedTasks[0]")
    assert saved["exclude_keywords_enabled"] is True
    assert saved["exclude_keywords"] == ["维修", "求购", "ＡＢＣ", "red tag"]
    expect(page.locator("#edit-task-modal")).to_be_hidden()
    page.evaluate("openEditTaskModal(savedTasks[0], 0)")
    expect(fields).to_be_visible()
    expect(text).to_have_value("维修\n求购\nＡＢＣ\nred tag")
    switch.click()
    page.locator("#save-edit-task-btn").click()
    page.wait_for_function("savedTasks.length === 2")
    saved = page.evaluate("savedTasks[1]")
    assert saved["exclude_keywords_enabled"] is False
    assert saved["exclude_keywords"] == ["维修", "求购", "ＡＢＣ", "red tag"]
