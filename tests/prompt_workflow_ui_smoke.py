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
from PIL import Image
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
TEMP = ROOT / ".tmp" / "prompt-workflow" / "agent-prompt-templates" / "browser"


def main():
    TEMP.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TEMP) as fixture:
        screenshots = Path(fixture)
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
                upload_image = screenshots / "workflow-reference.png"
                Image.new("RGB", (640, 480), color=(196, 30, 58)).save(upload_image, format="PNG")
                browser = playwright.chromium.launch(channel="msedge", headless=True)
                context = browser.new_context(viewport={"width": 1550, "height": 1100}, reduced_motion="reduce")
                page = context.new_page()
                page.on('dialog', lambda dialog: dialog.accept())
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(url)
                expect(page.locator('#pw-presets button')).to_have_count(6)
                expect(page.locator('#pw-workflow-template')).to_contain_text('系统默认')
                page.locator('#pw-shared-panel > summary').click()
                page.locator('#pw-workflow-template-name').fill('Mardi 五阶段套装')
                page.locator('#pw-save-template-set').click()
                expect(page.locator('#pw-template-status')).to_contain_text('Mardi 五阶段套装 · v1')
                expect(page.locator('#pw-workflow-template option')).to_have_count(4)
                page.locator('#pw-shared-panel > summary').click()
                page.locator('#pw-description').fill('全新带红色吊牌的卫衣，必须有实拍证据')
                page.locator('#pw-save').click()
                expect(page.locator('#pw-save-status')).to_have_text('已保存')
                # 拖动节点并验证保存后刷新仍保留其位置。
                page.locator('[data-node="requirements"]').click()
                page.locator('#pw-edit-agent-prompt').click()
                expect(page.locator('#pw-agent-prompt-dialog')).to_be_visible()
                page.locator('#pw-agent-prompt-content').fill('CUSTOM STAGE: {{agent_name}}\nGOAL: {{instructions}}\nDATA: {{context_json}}\nRETURN: {{return_format}}')
                expect(page.locator('#pw-template-status')).to_contain_text('已自定义')
                page.locator('#pw-preview-panel > summary').click()
                expect(page.locator('#pw-agent-prompt-preview')).to_contain_text('统一澄清协议')
                expect(page.locator('#pw-agent-prompt-preview')).to_contain_text('complete|ask_user')
                expect(page.locator('#pw-system-rules')).to_contain_text('最多2轮')
                page.locator('#pw-agent-prompt-template-name').fill('需求阶段模板')
                page.locator('#pw-agent-prompt-save-template').click()
                expect(page.locator('#pw-agent-prompt-status')).to_contain_text('已保存个人模板')
                page.locator('#pw-agent-prompt-done').click()
                page.locator('#pw-save').click()
                expect(page.locator('#pw-save-status')).to_have_text('已保存')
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
                page.locator('[data-node="requirements"]').click()
                page.locator('#pw-edit-agent-prompt').click()
                expect(page.locator('#pw-agent-prompt-template')).to_contain_text('需求阶段模板')
                assert 'CUSTOM STAGE' in page.locator('#pw-agent-prompt-content').input_value()
                page.locator('#pw-agent-prompt-done').click()
                # 修改指令、添加和删除Agent，错误连接定位。
                page.locator('#pw-presets [data-preset="custom"]').click()
                page.locator('#pw-node-name').fill('自定义 <脚本>')
                page.locator('#pw-validate').click()
                expect(page.locator('#pw-problems')).to_contain_text('有效路径')
                expect(page.locator('.pw-node.invalid')).not_to_have_count(0)
                page.locator('#pw-delete-node').click()
                expect(page.locator('#pw-nodes [data-node]')).to_have_count(7)
                # 通过端口拖动建立并行分支，再删除新连线。
                source = page.locator('[data-node="input"] [data-port="out"]')
                target = page.locator('[data-node="rules"] [data-port="in"]')
                source.drag_to(target)
                expect(page.locator('#pw-edges [data-edge]')).to_have_count(7)
                page.locator('#pw-edges [data-edge="6"]').focus()
                page.keyboard.press('Enter')
                page.locator('#pw-delete-edge').click()
                expect(page.locator('#pw-edges [data-edge]')).to_have_count(6)
                # 逐次运行的真实状态、折叠展开、最终结果、任务应用。
                page.locator('#pw-image-files').set_input_files(str(upload_image))
                expect(page.locator('.pw-attachment-card')).to_have_count(1, timeout=10000)
                page.locator('.pw-attachment-card [data-remove-attachment]').click()
                expect(page.locator('.pw-attachment-card')).to_have_count(0)
                page.locator('#pw-description').fill('全新带红色吊牌的卫衣，必须有实拍证据')
                page.locator('#pw-start').click()
                expect(page.locator('#pw-run-status')).to_have_text('等待回答', timeout=20000)
                expect(page.locator('#pw-clarifications [data-answer-choice]')).to_have_count(2)
                page.locator('#pw-clarifications [data-answer-choice]').nth(0).select_option('unlimited')
                page.locator('#pw-clarifications [data-answer-choice]').nth(1).select_option('custom')
                page.locator('#pw-clarifications .pw-question-card').nth(1).locator('.pw-answer-text').fill('M码')
                expect(page.locator('#pw-submit-answers')).to_be_enabled()
                page.locator('#pw-submit-answers').click()
                expect(page.locator('#pw-run-status')).to_have_text('已完成', timeout=20000)
                assert 'CUSTOM STAGE:' in page.locator('[data-detail="requirements"] .pw-detail-input').text_content()
                assert '购买需求' in page.locator('[data-detail="requirements"] .pw-detail-input').text_content()
                assert 'CUSTOM STAGE:' in page.locator('[data-detail="requirements"] .pw-detail-template').text_content()
                expect(page.locator('#pw-run-details > details')).to_have_count(7)
                expect(page.locator('#pw-run-details [data-prompt-node]')).to_have_count(5)
                expect(page.locator('[data-detail="output"] [data-prompt-node]')).to_have_count(0)
                assert page.locator('#pw-run-details > details[open]').count() == 0
                page.locator('#pw-expand-all').click()
                expect(page.locator('#pw-run-details > details[open]')).to_have_count(7)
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
                page.screenshot(path=str(screenshots / 'desktop.png'), full_page=True)
                # 刷新后能回看历史，点击节点可展开对应记录。
                page.reload()
                expect(page.locator('#pw-history-items [data-run]')).to_have_count(1)
                page.locator('#pw-history-items [data-run]').click()
                expect(page.locator('#pw-run-status')).to_have_text('已完成')
                page.locator('[data-node="writer"]').click()
                expect(page.locator('[data-detail="writer"]')).to_have_attribute('open', '')
                # 按来源运行编辑再重跑：继承回答、全阶段执行，旧记录不被覆盖。
                page.locator('#pw-prepare-rerun').click()
                expect(page.locator('#pw-rerun-context')).to_be_visible()
                expect(page.locator('#pw-inherited-answers')).to_contain_text('M码')
                expect(page.locator('#pw-start')).to_have_text('重跑整条工作流')
                page.locator('[data-node="reviewer"]').click()
                page.locator('#pw-edit-agent-prompt').click()
                page.locator('#pw-agent-instructions').fill('审查需求覆盖，不添加红绳要求，不把红色吊牌作为正品证明。保留格式和权重检查。')
                page.locator('#pw-agent-prompt-done').click()
                page.locator('#pw-start').click()
                expect(page.locator('#pw-run-meta')).to_contain_text('来源运行')
                expect(page.locator('#pw-run-status')).to_have_text('已完成', timeout=20000)
                expect(page.locator('#pw-inherited-run')).to_be_visible()
                expect(page.locator('#pw-history-items [data-run]')).to_have_count(2)
                assert '已确认答复' in page.locator('[data-detail="reviewer"] .pw-detail-input').text_content()
                # 更新并删除套装不影响当前运行的模板快照；刷新保留展开状态。
                page.locator('#pw-shared-panel').evaluate('element => element.open = true')
                page.locator('#pw-update-template-set').click()
                expect(page.locator('#pw-template-status')).to_contain_text('v2')
                page.locator('#pw-delete-template-set').click()
                expect(page.locator('#pw-notice')).to_contain_text('模板已删除')
                page.locator('#pw-expand-all').click()
                page.locator('[data-detail="reviewer"] .pw-trace > details').nth(0).evaluate('element => element.open = true')
                page.wait_for_timeout(350)
                page.reload()
                expect(page.locator('#pw-run-details > details[open]')).to_have_count(7)
                expect(page.locator('[data-detail="reviewer"] .pw-trace > details').nth(0)).to_have_attribute('open', '')
                assert 'v1' in page.locator('[data-detail="reviewer"] .pw-detail-template').text_content()
                # 运行中的轮询保留详情和滚动位置；离开视图后继续后台刷新。
                page.locator('#pw-description').fill('全新卫衣，预算不限，尺码不限，红色吊牌必须有实拍证据')
                page.locator('#pw-start').click()
                expect(page.locator('#pw-cancel')).to_be_visible()
                page.locator('#pw-expand-all').click()
                page.locator('#main-content').evaluate('(element) => element.scrollTop = 500')
                before_scroll = page.locator('#main-content').evaluate('(element) => element.scrollTop')
                page.wait_for_timeout(1100)
                expect(page.locator('#pw-run-details > details[open]')).to_have_count(7)
                assert page.locator('#main-content').evaluate('(element) => element.scrollTop') == before_scroll, '轮询重置了滚动位置'
                requests = []
                page.on('request', lambda request: requests.append(request.url) if '/runs/' in request.url else None)
                page.evaluate("""() => {
                    window.deactivatePromptWorkflowView();
                    document.getElementById('main-content').innerHTML = '<section>其它功能</section>';
                }""")
                page.wait_for_timeout(1300)
                assert any('/runs/' in url for url in requests), requests
                page.evaluate("""async () => {
                    const main = document.getElementById('main-content');
                    main.innerHTML = templates['prompt-workflow']();
                    main.querySelector('.content-section').classList.add('active');
                    await initializePromptWorkflowView();
                }""")
                expect(page.locator('#pw-run-status')).to_have_text('已完成', timeout=20000)
                # 手机触控布局与页面横向溢出。
                mobile = context.new_page()
                mobile.set_viewport_size({"width": 390, "height": 844})
                mobile.goto(url)
                expect(mobile.locator('#pw-presets button')).to_have_count(6)
                mobile.locator('#pw-image-files').set_input_files(str(upload_image))
                expect(mobile.locator('.pw-attachment-card')).to_have_count(1, timeout=10000)
                mobile.locator('.pw-attachment-card [data-remove-attachment]').click()
                expect(mobile.locator('.pw-attachment-card')).to_have_count(0)
                mobile.locator('#pw-description').fill('Mardi卫衣全新，图片有红色吊牌')
                mobile.locator('#pw-start').click()
                expect(mobile.locator('#pw-run-status')).to_have_text('等待回答', timeout=20000)
                expect(mobile.locator('#pw-clarifications [data-answer-choice]')).to_have_count(2)
                assert mobile.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), '手机问题卡片横向溢出'
                mobile.locator('#pw-cancel').click()
                # 模拟宿主手机导航收起，生产壳层已有相同响应式行为。
                mobile.locator('aside').first.evaluate("element => element.style.display = 'none'")
                mobile.locator('#main-content').evaluate("element => element.style.padding = '12px'")
                mobile.locator('#pw-fit').click()
                assert mobile.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), '手机页面横向溢出'
                mobile.locator('#main-content').evaluate('(element) => element.scrollTop = 0')
                mobile.screenshot(path=str(screenshots / 'mobile.png'), full_page=True)
                # 可选留存仅用于当前任务的视觉检查，默认仍随隔离夹具清理。
                capture_dir = os.environ.get('WORKFLOW_SMOKE_SCREENSHOT_DIR')
                if capture_dir:
                    capture = Path(capture_dir).resolve()
                    capture.relative_to((ROOT / '.tmp' / 'prompt-workflow' / 'template-sets').resolve())
                    capture.mkdir(parents=True, exist_ok=True)
                    page.locator('#main-content').evaluate('(element) => element.scrollTop = 0')
                    page.screenshot(path=str(capture / 'desktop.png'))
                    mobile.locator('#main-content').evaluate('(element) => element.scrollTop = 0')
                    mobile.screenshot(path=str(capture / 'mobile.png'))
                assert not errors, errors
                browser.close()
            print('浏览器验收通过：套装保存/更新/删除、统一预览、阶段编辑、继承回答重跑、快照、刷新展开状态、拖动连线、应用、后台恢复和手机布局。')
        finally:
            process.terminate()
            process.communicate(timeout=10)


if __name__ == '__main__':
    main()
