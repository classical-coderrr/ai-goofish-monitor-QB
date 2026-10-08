"""用现有Playwright和系统Edge验收生产工作流页面，无真实模型请求。"""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

import httpx
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
TEMP = ROOT / ".tmp" / "prompt-workflow" / "20261008" / "browser"


def main():
    TEMP.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TEMP) as fixture:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        process = subprocess.Popen([sys.executable, "-B", str(ROOT / "tests" / "prompt_workflow_fixture.py"), str(port)], cwd=fixture, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        url = f"http://127.0.0.1:{port}"
        try:
            with httpx.Client(timeout=2) as client:
                for _ in range(100):
                    try:
                        if client.get(url).status_code == 200: break
                    except httpx.TransportError:
                        pass
                    if process.poll() is not None:
                        raise RuntimeError(process.stderr.read().decode("utf-8"))
                    time.sleep(0.1)
                else: raise RuntimeError("模拟服务启动超时")
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge", headless=True)
                context = browser.new_context(viewport={"width": 1550, "height": 1100}, reduced_motion="reduce")
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(url)
                expect(page.locator('#pw-presets button')).to_have_count(5)
                page.locator('#pw-description').fill('全新带红色吊牌的卫衣，必须有实拍证据')
                page.locator('#pw-save').click()
                expect(page.locator('#pw-save-status')).to_have_text('已保存')
                # 拖动节点并验证保存后刷新仍保留其位置。
                node = page.locator('[data-node="requirements"]')
                before = node.get_attribute('transform')
                box = node.bounding_box()
                page.mouse.move(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
                page.mouse.down()
                page.mouse.move(box['x'] + box['width'] / 2 + 20, box['y'] + box['height'] / 2 + 30, steps=6)
                page.mouse.up()
                after = node.get_attribute('transform')
                assert before != after, (before, after)
                page.locator('#pw-save').click()
                expect(page.locator('#pw-save-status')).to_have_text('已保存')
                page.reload()
                expect(page.locator('[data-node="requirements"]')).to_have_attribute('transform', after)
                # 修改指令、添加和删除Agent，错误连接定位。
                page.locator('#pw-presets [data-preset="custom"]').click()
                page.locator('#pw-node-name').fill('自定义 <脚本>')
                page.locator('#pw-validate').click()
                expect(page.locator('#pw-problems')).to_contain_text('有效路径')
                expect(page.locator('.pw-node.invalid')).not_to_have_count(0)
                page.locator('#pw-delete-node').click()
                expect(page.locator('#pw-nodes [data-node]')).to_have_count(6)
                # 通过端口拖动建立并行分支，再删除新连线。
                source = page.locator('[data-node="input"] [data-port="out"]')
                target = page.locator('[data-node="rules"] [data-port="in"]')
                source.drag_to(target)
                expect(page.locator('#pw-edges [data-edge]')).to_have_count(6)
                page.locator('#pw-edges [data-edge="5"]').focus()
                page.keyboard.press('Enter')
                page.locator('#pw-delete-edge').click()
                expect(page.locator('#pw-edges [data-edge]')).to_have_count(5)
                # 逐次运行的真实状态、折叠展开、最终结果、任务应用。
                page.locator('#pw-description').fill('全新带红色吊牌的卫衣，必须有实拍证据')
                page.locator('#pw-start').click()
                expect(page.locator('#pw-run-status')).to_have_text('已完成', timeout=20000)
                expect(page.locator('#pw-run-details > details')).to_have_count(6)
                assert page.locator('#pw-run-details > details[open]').count() == 0
                page.locator('#pw-expand-all').click()
                expect(page.locator('#pw-run-details > details[open]')).to_have_count(6)
                expect(page.locator('#pw-run-details')).to_contain_text('<script>fixture</script>')
                assert page.locator('#pw-run-details script').count() == 0
                page.locator('#pw-collapse-all').click()
                expect(page.locator('#pw-run-details > details[open]')).to_have_count(0)
                page.locator('#pw-result').scroll_into_view_if_needed()
                expect(page.locator('#pw-result')).not_to_have_value('')
                page.locator('#pw-target').select_option('0')
                page.locator('#pw-apply').click()
                expect(page.locator('#pw-notice')).to_contain_text('已应用到')
                page.locator('#main-content').evaluate('(element) => element.scrollTop = 0')
                page.screenshot(path=str(TEMP / 'desktop.png'), full_page=True)
                # 刷新后能回看历史，点击节点可展开对应记录。
                page.reload()
                expect(page.locator('#pw-history-items [data-run]')).to_have_count(1)
                page.locator('#pw-history-items [data-run]').click()
                expect(page.locator('#pw-run-status')).to_have_text('已完成')
                page.locator('[data-node="writer"]').click()
                expect(page.locator('[data-detail="writer"]')).to_have_attribute('open', '')
                # 运行中的轮询保留详情和滚动位置；离开视图后停止拉取。
                page.locator('#pw-start').click()
                expect(page.locator('#pw-cancel')).to_be_visible()
                page.locator('#pw-expand-all').click()
                page.locator('#main-content').evaluate('(element) => element.scrollTop = 500')
                before_scroll = page.locator('#main-content').evaluate('(element) => element.scrollTop')
                page.wait_for_timeout(1100)
                expect(page.locator('#pw-run-details > details[open]')).to_have_count(6)
                assert page.locator('#main-content').evaluate('(element) => element.scrollTop') == before_scroll, '轮询重置了滚动位置'
                if page.locator('#pw-cancel').is_visible(): page.locator('#pw-cancel').click()
                page.wait_for_function("!['queued','running'].includes(document.getElementById('pw-run-status').textContent)")
                page.evaluate('stopPromptWorkflowView()')
                requests = []
                page.on('request', lambda request: requests.append(request.url) if '/runs/' in request.url else None)
                page.wait_for_timeout(1300)
                assert not requests, requests
                # 手机触控布局与页面横向溢出。
                mobile = context.new_page()
                mobile.set_viewport_size({"width": 390, "height": 844})
                mobile.goto(url)
                expect(mobile.locator('#pw-presets button')).to_have_count(5)
                # 模拟宿主手机导航收起，生产壳层已有相同响应式行为。
                mobile.locator('aside').first.evaluate("element => element.style.display = 'none'")
                mobile.locator('#main-content').evaluate("element => element.style.padding = '12px'")
                mobile.locator('#pw-fit').click()
                assert mobile.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), '手机页面横向溢出'
                mobile.locator('#main-content').evaluate('(element) => element.scrollTop = 0')
                mobile.screenshot(path=str(TEMP / 'mobile.png'), full_page=True)
                assert not errors, errors
                browser.close()
            print('浏览器验收通过：拖动、连线、保存、校验、运行、折叠、应用、历史、轮询停止及手机布局。')
        finally:
            process.terminate()
            process.communicate(timeout=10)


if __name__ == '__main__':
    main()
