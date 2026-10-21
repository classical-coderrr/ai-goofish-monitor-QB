"""离线浏览器验收通知按钮；不连接业务服务或实际账号。"""

import os
from pathlib import Path
import shutil
import sys
import uuid

import pytest
from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]
BUTTON = '#xianyu-browser-window-button'


def test_browser_window_assets_share_updated_cache_version():
    from html.parser import HTMLParser
    from urllib.parse import urlsplit, parse_qs
    urls = []
    class Assets(HTMLParser):
        def handle_starttag(self, tag, attrs):
            attributes = dict(attrs)
            if tag in ('script', 'link'):
                urls.append(attributes.get('src', attributes.get('href', '')))
    Assets().feed((ROOT / 'templates/index.html').read_text(encoding='utf-8'))
    expected = {'/static/css/style.css', '/static/js/modules/render.js',
                '/static/js/modules/notifications_view.js', '/static/js/modules/settings_view.js'}
    selected = {urlsplit(url).path: parse_qs(urlsplit(url).query).get('v') for url in urls
                if urlsplit(url).path in expected}
    assert set(selected) == expected
    assert selected.pop('/static/css/style.css') == ['20261019-keyword-exclusion-1']
    assert all(version == ['20261019-browser-window-2'] for version in selected.values())


@pytest.fixture
def page(monkeypatch):
    base = ROOT / '.tmp/development/browser-window-20261019'
    folder = base / uuid.uuid4().hex
    folder.mkdir(parents=True)
    for key in ('TMP', 'TEMP', 'TMPDIR'):
        monkeypatch.setenv(key, str(folder))
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel='msedge' if sys.platform == 'win32' else None, headless=True)
            try:
                page = browser.new_page(viewport={'width': 1600, 'height': 900})
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.route('**/*', lambda route: route.fulfill(content_type='text/html', body='<meta charset="utf-8"><main></main>')
                           if route.request.url == 'https://browser.test/' else route.abort())
                page.goto('https://browser.test/')
                page.add_style_tag(path=str(ROOT / 'static/css/style.css'))
                for name in ('app_state.js', 'templates.js', 'render.js', 'notifications_view.js'):
                    page.add_script_tag(path=str(ROOT / 'static/js/modules' / name))
                page.evaluate('''() => {
                    window.messages = [];
                    window.Notification = {success: text => messages.push(text), error: text => messages.push(text)};
                    window.fetchNotificationSettings = async () => ({});
                    window.fetchMyNotificationConfigs = async () => ({configs: []});
                    window.fetchNotificationTaskContext = async () => ({taskItems: []});
                    window.calls = [];
                    window.pending = [];
                    window.fetch = (url, options) => {
                        calls.push({url, method: options.method, body: options.body && JSON.parse(options.body)});
                        return new Promise(resolve => pending.push(resolve));
                    };
                    window.reply = (hidden = false, status = 200, canShow = true) => pending.shift()({
                        ok: status === 200, status, json: async () => ({hide_window: hidden,
                            can_show_window: canShow, config_id: '合成配置', config_revision: 3,
                            detail: '合成保存失败'})
                    });
                    window.mount = async mode => {
                        document.querySelector('main').innerHTML = templates.notifications();
                        document.getElementById('notifications-section').classList.add('active');
                        const root = document.getElementById('notification-settings-container');
                        if (mode === 'server') await renderServerNotificationView(root);
                        else await initializeLocalNotificationsView(root);
                    };
                    window.submits = 0;
                    document.addEventListener('submit', event => {event.preventDefault(); submits++;});
                }''')
                yield page
                assert not errors
            finally:
                browser.close()
    finally:
        assert folder.resolve().is_relative_to(base.resolve())
        for current, dirs, files in os.walk(folder, followlinks=False):
            assert all(not (Path(current) / name).is_symlink() and not (Path(current) / name).is_junction()
                       for name in dirs + files)
        shutil.rmtree(folder)


@pytest.mark.parametrize('mode', ['local', 'server'])
def test_existing_notification_row_preserves_channel_and_draft(page, mode):
    page.evaluate('mount', mode)
    button = page.locator(BUTTON)
    assert button.is_disabled()
    assert page.locator('.notification-tabs ' + BUTTON).count() == 1
    assert abs(button.bounding_box()['y'] - page.locator('.notification-tab').first.bounding_box()['y']) < 2
    assert button.get_attribute('type') == 'button'
    page.evaluate('reply()')
    page.wait_for_function("document.querySelector('#xianyu-browser-window-button').disabled === false")
    page.locator('.notification-tab').nth(1).click()
    field = page.locator('.notification-channel-card.active input:not([type="checkbox"])').first
    if mode == 'server':
        page.locator('.notification-channel-card.active .add-channel-config-btn').click()
        field = page.locator('.notification-channel-card.active input:not([type="checkbox"])').first
    field.fill('尚未保存的通知草稿')
    active = page.locator('.notification-tab.active').get_attribute('data-tab')
    button.click()
    assert button.is_disabled()
    page.evaluate("document.querySelector('#xianyu-browser-window-button').click()")
    assert len(page.evaluate('calls')) == 2
    page.evaluate('reply(true)')
    page.wait_for_function("document.querySelector('#xianyu-browser-window-button').textContent === '闲鱼窗口：隐藏'")
    assert page.locator('.notification-tab.active').get_attribute('data-tab') == active
    assert field.input_value() == '尚未保存的通知草稿'
    assert page.evaluate('submits') == 0
    assert page.evaluate('calls[1].body') == {'hide_window': True, 'config_id': '合成配置', 'config_revision': 3}
    page.evaluate('initializeBrowserWindowControl(document.querySelector(".notification-tabs"))')
    assert page.locator(BUTTON).count() == 1
    assert len(page.evaluate('calls')) == 2


def test_save_error_conflict_retry_and_docker(page):
    page.evaluate('mount("local")')
    page.evaluate('reply()')
    button = page.locator(BUTTON)
    page.wait_for_function("document.querySelector('#xianyu-browser-window-button').disabled === false")
    button.click()
    page.evaluate('reply(false, 500)')
    page.wait_for_function("document.querySelector('#xianyu-browser-window-button').disabled === false")
    assert button.inner_text() == '闲鱼窗口：显示'
    assert page.evaluate('messages.at(-1)') == '合成保存失败'
    button.click()
    page.evaluate('reply(false, 409)')
    page.wait_for_function('calls.length === 4')
    assert button.is_disabled()
    page.evaluate('reply(true)')
    page.wait_for_function("document.querySelector('#xianyu-browser-window-button').disabled === false")
    assert button.inner_text() == '闲鱼窗口：隐藏'
    assert '重试' in page.evaluate('messages.at(-1)')
    page.evaluate('mount("local")')
    page.evaluate('reply(false, 500)')
    page.wait_for_function("document.querySelector('#xianyu-browser-window-button').disabled === false")
    assert button.inner_text() == '闲鱼窗口：重试'
    button.click()
    assert page.evaluate('calls.at(-1).method') == 'GET'
    page.evaluate('reply(true, 200, false)')
    page.wait_for_function("document.querySelector('#xianyu-browser-window-button').textContent === '闲鱼窗口：隐藏'")
    assert button.is_disabled()
    assert 'Docker' in button.get_attribute('title')


def test_late_reads_and_saves_do_not_modify_replacement_view(page):
    page.evaluate('mount("local")')
    page.evaluate('mount("server")')
    page.evaluate('reply(true)')
    assert page.locator(BUTTON).inner_text() == '闲鱼窗口：加载中'
    page.evaluate('reply()')
    page.wait_for_function("document.querySelector('#xianyu-browser-window-button').disabled === false")
    page.locator(BUTTON).click()
    page.evaluate('mount("local")')
    page.evaluate('reply(true)')
    assert page.evaluate('messages') == []
    assert page.locator(BUTTON).inner_text() == '闲鱼窗口：加载中'
    page.evaluate('reply()')
    page.wait_for_function("document.querySelector('#xianyu-browser-window-button').disabled === false")
    for _ in range(3):
        page.evaluate('mount("local")')
        page.evaluate('reply()')
        page.wait_for_function("document.querySelector('#xianyu-browser-window-button').disabled === false")
    assert page.locator(BUTTON).count() == 1
    before = len(page.evaluate('calls'))
    page.locator(BUTTON).click()
    assert len(page.evaluate('calls')) == before + 1
    page.evaluate('reply(true)')
    page.wait_for_function('messages.length === 1')


@pytest.mark.parametrize('width', [1280, 900, 480])
def test_narrow_row_keeps_window_button_visible_without_horizontal_scroll(page, width):
    page.set_viewport_size({'width': width, 'height': 900})
    page.evaluate('mount("server")')
    page.evaluate('reply()')
    page.wait_for_function("document.querySelector('#xianyu-browser-window-button').disabled === false")
    for end in (False, True):
        visible = page.evaluate('''end => {
            const row = document.querySelector('.notification-tabs');
            row.scrollLeft = end ? row.scrollWidth : 0;
            const button = row.querySelector('#xianyu-browser-window-button');
            const bounds = row.getBoundingClientRect();
            const rect = button.getBoundingClientRect();
            return rect.left >= bounds.left && rect.right <= bounds.right + 1
                && document.elementFromPoint((rect.left + rect.right) / 2, (rect.top + rect.bottom) / 2) === button;
        }''', end)
        assert visible, '窗口按钮不能被挤出渠道按钮行的可视范围'
