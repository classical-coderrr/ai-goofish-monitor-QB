"""无真实账号和外网请求的监控浏览器控制验收。"""

import ast
import __future__
import asyncio
import copy
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import APIRouter, HTTPException, Request
from src import monitor_browser_control as control
from src.web import monitor_browsers as viewers


ROOT = Path(__file__).resolve().parents[1]


def snapshot(account="账号甲"):
    return {
        "status": "snapshot", "account_key": account,
        "storage_state": {"cookies": [{"name": "合成Cookie", "value": account,
                                      "domain": ".goofish.com", "path": "/"}], "origins": []},
        "context_options": {"viewport": {"width": 980, "height": 720}},
        "launch_options": {"channel": "chrome"}, "init_script": "window.synthetic = true",
        "url": "https://www.goofish.com/search?q=local",
    }


def fake_browser():
    page = SimpleNamespace(is_closed=Mock(return_value=False), goto=AsyncMock(),
                           bring_to_front=AsyncMock(), on=Mock())
    context = SimpleNamespace(pages=[page], add_init_script=AsyncMock(),
                              new_page=AsyncMock(return_value=page), on=Mock())
    browser = SimpleNamespace(contexts=[context], is_connected=Mock(return_value=True),
                              new_context=AsyncMock(return_value=context), on=Mock())

    async def close():
        browser.is_connected.return_value = False
        context.pages.clear()
    browser.close = AsyncMock(side_effect=close)
    return browser, context, page


class ChannelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hub = control.BrowserControlHub()
        self.available = patch.object(control, "desktop_available", return_value=True)
        self.available.start()
        self.clients = []

    async def asyncTearDown(self):
        for client in self.clients:
            await client.close()
        await self.hub.close()
        self.available.stop()

    async def connect(self, owner="用户甲", name="任务", callback=None):
        environment = {}
        run = await self.hub.prepare(environment, owner, name)
        control.bind_browser_control(run, SimpleNamespace(returncode=None))
        with patch.dict(os.environ, environment):
            client = control.MonitorBrowserClient(callback or AsyncMock(return_value=snapshot())).start()
            self.clients.append(client)
            await asyncio.wait_for(run.ready.wait(), 2)
        return run, client

    async def test_authenticated_snapshot_is_current_and_accounts_are_isolated(self):
        latest = snapshot()
        callback = AsyncMock(side_effect=lambda: copy.deepcopy(latest))
        a, _ = await self.connect(callback=callback)
        b, _ = await self.connect(owner="用户乙", callback=AsyncMock(return_value=snapshot("账号乙")))
        self.assertNotEqual(a.token, b.token)
        self.assertEqual((await a.request())["account_key"], "账号甲")
        latest.update(snapshot("切换后的账号"))
        self.assertEqual((await a.request())["account_key"], "切换后的账号")
        self.assertEqual((await b.request())["account_key"], "账号乙")

    async def test_rejects_wrong_token_without_session_response(self):
        run, _ = await self.connect()
        port = self.hub.server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            await control._write(writer, {"run_id": run.run_id, "token": "错误令牌"})
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
            self.assertEqual((await run.request())["status"], "snapshot")
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_disconnect_does_not_stop_collector(self):
        run, client = await self.connect()
        self.hub.release(run)
        await asyncio.wait_for(client.task, 2)
        self.assertIsNone(run.process.returncode)

    async def test_process_exit_and_unready_status(self):
        run, _ = await self.connect()
        run.process.returncode = 0
        self.assertEqual((await run.request())["status"], "exited")
        environment = {}
        waiting = await self.hub.prepare(environment, "用户甲", "启动中的任务")
        self.assertEqual((await waiting.request())["status"], "not_ready")

    async def test_snapshot_failure_does_not_echo_session_or_end_client(self):
        secret = "不可回显的合成会话"
        callback = AsyncMock(side_effect=[RuntimeError(secret), snapshot()])
        run, _ = await self.connect(callback=callback)
        with self.assertLogs(control.logger, level="WARNING") as logs:
            result = await run.request()
        self.assertEqual(result["status"], "not_ready")
        self.assertNotIn(secret, str(result) + str(logs.output))
        self.assertEqual((await run.request())["status"], "snapshot")

    async def test_unsupported_clears_inherited_credentials(self):
        environment = {key: "旧任务" for key in (control.ENV_RUN, control.ENV_TOKEN, control.ENV_PORT)}
        with patch.object(control, "desktop_available", return_value=False):
            self.assertIsNone(await self.hub.prepare(environment, "用户", "任务"))
        self.assertFalse(environment)

    async def test_actual_child_process_channel_and_release(self):
        environment = os.environ.copy()
        run = await self.hub.prepare(environment, "用户甲", "真实合成子进程")
        code = (
            "import asyncio; from src.monitor_browser_control import MonitorBrowserClient\n"
            "async def state(): return {'status':'snapshot','account_key':'合成账号'}\n"
            "async def main():\n"
            " client=MonitorBrowserClient(state).start()\n"
            " try: await asyncio.Event().wait()\n"
            " finally: await client.close()\n"
            "asyncio.run(main())\n"
        )
        child = await asyncio.create_subprocess_exec(sys.executable, "-B", "-c", code,
                                                    env=environment, cwd=ROOT,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        control.bind_browser_control(run, child)
        try:
            result = await run.request()
            self.assertEqual(result["account_key"], "合成账号")
        finally:
            child.terminate()
            stdout, stderr = await child.communicate()
            self.hub.release(run)
        self.assertNotIn(run.token.encode(), stdout + stderr)


class ViewerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.manager = viewers.MonitorBrowserWindows()
        self.browser, self.context, self.page = fake_browser()
        self.launch = AsyncMock(side_effect=lambda **_: fake_browser()[0])
        self.manager.playwright = SimpleNamespace(chromium=SimpleNamespace(launch=self.launch), stop=AsyncMock())
        self.run = SimpleNamespace(owner_id="用户甲", run_id="本次运行", request=AsyncMock(return_value=snapshot()))
        self.process = SimpleNamespace(_browser_control_run=self.run, returncode=None)
        self.focus_patch = patch.object(viewers, "focus_browser_page", new=AsyncMock())
        self.focus = self.focus_patch.start()

    async def asyncTearDown(self):
        await self.manager.close()
        self.focus_patch.stop()

    async def test_repeated_and_concurrent_open_focus_without_navigation(self):
        self.launch.side_effect = None
        self.launch.return_value = self.browser
        results = await asyncio.gather(*(self.manager.open_process("用户甲", "任务", self.process) for _ in range(3)))
        self.assertEqual([entry["status"] for entry in results], ["opened", "focused", "focused"])
        self.launch.assert_awaited_once_with(headless=False, channel="chrome")
        self.page.goto.assert_awaited_once()
        self.assertEqual(self.focus.await_count, 2)
        self.assertNotIn("cookies", str(results))
        self.browser.new_context.assert_awaited_once_with(storage_state=snapshot()["storage_state"],
                                                        **snapshot()["context_options"])

    async def test_closed_viewer_can_reopen_and_account_switch_uses_new_window(self):
        await self.manager.open_process("用户甲", "任务", self.process)
        first = next(iter(self.manager.windows.values()))
        await first.close()
        await self.manager.open_process("用户甲", "任务", self.process)
        self.run.request.return_value = snapshot("账号乙")
        await self.manager.open_process("用户甲", "任务", self.process)
        self.assertEqual(self.launch.await_count, 3)

    async def test_completion_keeps_viewer_until_app_shutdown(self):
        await self.manager.open_process("用户甲", "任务", self.process)
        browser = next(iter(self.manager.windows.values()))
        self.process.returncode = 0
        self.assertTrue(browser.is_connected())
        await self.manager.close()
        self.assertFalse(browser.is_connected())

    async def test_other_owner_cannot_open_or_receive_snapshot(self):
        result = await self.manager.open_process("用户乙", "任务", self.process)
        self.assertEqual(result["status"], "failed")
        self.run.request.assert_not_awaited()

    async def test_verification_focus_does_not_create_viewer(self):
        self.run.request.return_value = {"status": "focused", "message": "已显示验证窗口"}
        result = await self.manager.open_process("用户甲", "任务", self.process)
        self.assertEqual(result["status"], "focused")
        self.launch.assert_not_awaited()

    async def test_launch_failure_and_legacy_task_are_reported(self):
        self.launch.side_effect = OSError("不可回显的合成Cookie")
        result = await self.manager.open_process("用户甲", "任务", self.process)
        self.assertEqual(result["status"], "failed")
        self.assertNotIn("合成Cookie", str(result))
        result = await self.manager.open_process("用户甲", "旧任务", SimpleNamespace())
        self.assertEqual(result["status"], "not_ready")


class ApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        source = ROOT / "src/web/task_manager.py"
        names = {"_running_browser_tasks", "get_task_browser_windows", "open_task_browser_windows"}
        nodes = [node for node in ast.parse(source.read_text(encoding="utf-8")).body
                 if isinstance(node, ast.AsyncFunctionDef) and node.name in names]
        self.process = SimpleNamespace(returncode=None)
        self.registry = {"用户甲:任务": self.process, "用户乙:任务": SimpleNamespace(returncode=None)}
        self.modules = patch.dict(sys.modules, {"src.web.main": SimpleNamespace(fetcher_processes=self.registry)})
        self.modules.start()
        self.namespace = {"router": APIRouter(), "Request": Request, "HTTPException": HTTPException,
                          "logger": Mock(),
                          "asyncio": asyncio, "_get_owner_id": lambda _: "用户甲",
                          "is_multi_user_mode": lambda: True,
                          "get_storage": lambda: SimpleNamespace(get_tasks=lambda **_: [{"task_name": "任务"}]),
                          "_make_process_key": lambda index, name, owner: f"{owner}:{name}"}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), self.namespace)

    def tearDown(self):
        self.modules.stop()

    async def test_capabilities_and_bulk_open_are_owner_scoped(self):
        open_one = AsyncMock(return_value={"task_name": "任务", "status": "opened"})
        with patch.object(control, "desktop_available", return_value=True), \
             patch.object(viewers.browser_windows, "open_process", open_one):
            status = await self.namespace["get_task_browser_windows"](None)
            self.assertEqual(status["running_count"], 1)
            result = await self.namespace["open_task_browser_windows"](None)
        open_one.assert_awaited_once_with("用户甲", "任务", self.process)
        self.assertEqual(result["succeeded"], 1)
        self.assertNotIn("storage_state", str(result))

    async def test_empty_unauthenticated_and_unsupported(self):
        self.registry.clear()
        with patch.object(control, "desktop_available", return_value=True):
            self.assertIn("没有", (await self.namespace["open_task_browser_windows"](None))["message"])
        with patch.object(control, "desktop_available", return_value=False):
            with self.assertRaises(HTTPException) as error:
                await self.namespace["open_task_browser_windows"](None)
            self.assertEqual(error.exception.status_code, 409)
        self.namespace["_get_owner_id"] = lambda _: None
        with self.assertRaises(HTTPException) as error:
            await self.namespace["get_task_browser_windows"](None)
        self.assertEqual(error.exception.status_code, 401)


class ScraperSnapshotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tree = ast.parse((ROOT / "src/scraper.py").read_text(encoding="utf-8"))
        self.fetch = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "fetch_xianyu")
        callback = next(node for node in ast.walk(self.fetch) if isinstance(node, ast.AsyncFunctionDef) and node.name == "_browser_snapshot")
        self.page = SimpleNamespace(is_closed=lambda: False, url="https://www.goofish.com/search?q=local")
        self.context = SimpleNamespace(pages=[self.page], storage_state=AsyncMock(return_value={"cookies": []}))
        self.client = SimpleNamespace(verification_pending=False, verification_page=None)
        self.namespace = {"window_control": self.client, "context": self.context, "headless_mode": True,
                          "focus_browser_page": AsyncMock(), "goofish_url": control.goofish_url,
                          "selected_account_data": {"id": "账号甲"}, "desktop_context_retry_used": False,
                          "context_kwargs": {"is_mobile": True}, "init_script": "mobile-script",
                          "launch_kwargs": {}, "_clean_kwargs": lambda value: value,
                          "_default_desktop_context_options": lambda: {"is_mobile": False}}
        exec(compile(ast.Module(body=[callback], type_ignores=[]), "snapshot", "exec"), self.namespace)

    async def test_desktop_rebuild_and_account_switch_return_latest_context(self):
        replacement = SimpleNamespace(pages=[self.page], storage_state=AsyncMock(return_value={"cookies": ["新会话"]}))
        self.namespace.update(context=replacement, desktop_context_retry_used=True, selected_account_data={"id": "账号乙"})
        result = await self.namespace["_browser_snapshot"]()
        self.assertEqual(result["account_key"], "账号乙")
        self.assertEqual(result["storage_state"], {"cookies": ["新会话"]})
        self.assertEqual(result["context_options"], {"is_mobile": False})
        self.assertEqual(result["init_script"], "")
        self.context.storage_state.assert_not_awaited()

    async def test_verification_pending_and_existing_page_never_navigate(self):
        self.client.verification_pending = True
        self.assertEqual((await self.namespace["_browser_snapshot"]())["status"], "not_ready")
        self.client.verification_page = self.page
        self.assertEqual((await self.namespace["_browser_snapshot"]())["status"], "focused")
        self.namespace["focus_browser_page"].assert_awaited_once_with(self.page)
        self.context.storage_state.assert_not_awaited()

    async def test_explicit_headed_option_still_provides_independent_snapshot(self):
        self.namespace["headless_mode"] = False
        result = await self.namespace["_browser_snapshot"]()
        self.assertEqual(result["status"], "snapshot")
        self.namespace["focus_browser_page"].assert_not_awaited()

    def test_default_launch_is_genuinely_headless(self):
        assignments = {node.targets[0].id: ast.unparse(node.value) for node in ast.walk(self.fetch)
                       if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)}
        self.assertEqual(assignments["headless_mode"], "RUN_HEADLESS()")
        self.assertEqual(assignments["hidden_headed_mode"], "False")
        self.assertNotIn("--window-position", ast.unparse(self.fetch))


class ActualLaunchTests(unittest.IsolatedAsyncioTestCase):
    async def test_manual_and_scheduled_launch_register_and_release_real_children(self):
        from src import browser_preferences
        from src.dify_mardi import integration
        for scheduled in (False, True):
            with self.subTest(scheduled=scheduled):
                source = ROOT / ("src/web/scheduler.py" if scheduled else "src/web/task_manager.py")
                name = "run_single_task" if scheduled else "start_task_process"
                node = next(node for node in ast.parse(source.read_text(encoding="utf-8")).body
                            if isinstance(node, ast.AsyncFunctionDef) and node.name == name)
                node.decorator_list = []
                monitors, receivers, processes = [], {}, {}
                code = (
                    "import asyncio,os; from src.monitor_browser_control import MonitorBrowserClient\n"
                    "async def main():\n"
                    " done=asyncio.Event()\n"
                    " async def state():\n"
                    "  done.set(); return {'status':'snapshot','account_key':os.environ['GOOFISH_OWNER_ID']}\n"
                    " client=MonitorBrowserClient(state).start()\n"
                    " try:\n"
                    "  await done.wait(); await asyncio.sleep(.2)\n"
                    " finally: await client.close()\n"
                    "asyncio.run(main())\n"
                )

                def receive(process, _):
                    receivers[process] = asyncio.create_task(process.communicate())

                async def drain(process):
                    stdout, stderr = await receivers.pop(process)
                    self.assertEqual(stdout + stderr, b"")

                namespace = {"asyncio": asyncio, "os": os, "sys": sys, "HTTPException": HTTPException,
                             "_portable_runtime_paths": None, "logger": Mock(),
                             "_make_process_key": lambda *args: "合成任务", "_build_runtime_task_config": AsyncMock(return_value=""),
                             "_apply_owner_ai_env_overrides": lambda *_: None,
                             "get_storage": lambda: SimpleNamespace(get_task_by_name=lambda *args, **kw: {}),
                             "portable_worker_command": lambda *args: [sys.executable, "-B", "-c", code],
                             "portable_worker_environment": lambda env: dict(env),
                             "start_output_receiver": receive, "drain_output": drain,
                             "track_monitor": monitors.append, "update_task_running_status": AsyncMock()}
                exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec",
                             flags=__future__.annotations.compiler_flag), namespace)
                with patch.object(integration, "prepare", AsyncMock(return_value=None)), \
                     patch.object(control, "desktop_available", return_value=True), \
                     patch.object(browser_preferences, "apply_browser_environment", lambda *_: None):
                    args = [1, "任务", processes]
                    if scheduled:
                        args.append(namespace["update_task_running_status"])
                    await namespace[name](*args, owner_id="合成用户")
                    process = processes["合成任务"]
                    try:
                        self.assertEqual((await process._browser_control_run.request())["account_key"], "合成用户")
                        await asyncio.wait_for(process.wait(), 3)
                        self.assertEqual(process.returncode, 0)
                    finally:
                        if process.returncode is None:
                            process.terminate()
                        await asyncio.gather(*monitors)
                    self.assertFalse(processes)
                    self.assertFalse(control.hub.runs)
        await control.hub.close()

    def test_portable_worker_keeps_control_identity(self):
        from src.portable import app_paths
        from src.runtime_paths import RuntimePaths
        root = ROOT / ".tmp/development/task-browser-20261115/portable"
        paths = RuntimePaths.create(program_root=root / "app", data_root=root / "data", cache_root=root / "cache")
        environment = {control.ENV_PORT: "12345", control.ENV_TOKEN: "合成令牌", control.ENV_RUN: "合成运行"}
        with patch.object(app_paths, "get_portable_runtime_paths", return_value=paths), \
             patch.object(app_paths, "_frozen_portable_environment", return_value={}):
            child = app_paths.portable_worker_environment(environment)
        self.assertTrue(all(child[key] == value for key, value in environment.items()))
        self.assertEqual(len(environment), 3)


if __name__ == "__main__":
    unittest.main()
