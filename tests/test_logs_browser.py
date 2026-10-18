"""本机浏览器离线验收日志恢复；全部网络请求由合成响应替代。"""

import json
import os
from pathlib import Path
import shutil
import sys
import uuid
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright
import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def browser_tmp(monkeypatch):
    base = ROOT / '.tmp/development/log-view-resume-20261018'
    folder = base / uuid.uuid4().hex
    folder.mkdir(parents=True)
    for key in ('TMP', 'TEMP', 'TMPDIR'):
        monkeypatch.setenv(key, str(folder))
    try:
        yield folder
    finally:
        assert folder.resolve().is_relative_to(base.resolve())
        for current, dirs, files in os.walk(folder, followlinks=False):
            assert all(not (Path(current) / name).is_symlink() and not (Path(current) / name).is_junction()
                       for name in dirs + files)
        shutil.rmtree(folder)


def test_log_resume_and_bounded_dom_in_browser(browser_tmp):
    requests = []
    sequence = 0
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='msedge' if sys.platform == 'win32' else None, headless=True)
        try:
            page = browser.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))

            def respond(route):
                nonlocal sequence
                url = route.request.url
                if url == 'https://logs.test/':
                    route.fulfill(content_type='text/html', body='<html><meta charset="utf-8"><body><main></main></body></html>')
                elif url.startswith('https://logs.test/api/logs?'):
                    params = parse_qs(urlsplit(url).query)
                    requests.append(params)
                    limit = int(params.get('limit', ['100'])[0])
                    lines = [f'[INFO] 合成商品{number}' for number in range(sequence + 1, sequence + limit + 1)]
                    sequence += limit
                    route.fulfill(content_type='application/json', body=json.dumps({
                        'new_content': '\n'.join(lines), 'next_cursor': str(sequence), 'new_pos': sequence,
                        'has_more': False,
                    }, ensure_ascii=False))
                else:
                    route.abort()

            page.route('**/*', respond)
            page.goto('https://logs.test/')
            for script in ('app_state.js', 'templates.js', 'api.js', 'logs_view.js'):
                page.add_script_tag(path=str(ROOT / 'static/js/modules' / script))
            page.evaluate('''() => {
                window.Notification = {info() {}, error() {}, success() {}};
                window.fetchTasks = async () => [];
                window.testHidden = false;
                window.testNow = 0;
                Date.now = () => window.testNow;
                Object.defineProperty(document, 'hidden', {get: () => window.testHidden});
                window.setInterval = callback => { window.logTick = callback; return 1; };
                window.clearInterval = () => { window.logTick = null; };
                document.querySelector('main').innerHTML = templates.logs();
            }''')
            page.evaluate('initializeLogsView()')
            assert page.locator('.log-line').count() == 100
            page.evaluate('''() => {
                window.testHidden = true;
                document.dispatchEvent(new Event('visibilitychange'));
                window.testNow += 3600000;
            }''')
            assert page.evaluate('window.logTick') is None
            assert len(requests) == 1
            page.evaluate('''() => {
                window.testHidden = false;
                document.dispatchEvent(new Event('visibilitychange'));
            }''')
            page.wait_for_function("document.querySelector('.log-line')?.textContent === '[INFO] 合成商品101'")
            assert requests[-1]['tail'] == ['true']
            assert 'cursor' not in requests[-1]
            for _ in range(100):
                page.evaluate('window.logTick()')
                assert page.locator('.log-line').count() == 100
            page.evaluate('deactivateLogsView()')
            assert page.locator('.log-line').count() == 0
            assert page.evaluate('window.logTick') is None
            assert not errors
        finally:
            browser.close()
