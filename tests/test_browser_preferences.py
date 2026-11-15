"""合成用户配置验收窗口偏好、权限与真实子进程启动注入。"""

import ast
import asyncio
import __future__
from copy import deepcopy
import json
import logging
import os
from pathlib import Path
import sys
import threading

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from src import browser_preferences as prefs
from src import config
from src.storage.postgres_adapter import ApiConfigRevisionConflict
from src.web import settings_manager as api


class Store:
    def __init__(self):
        self.records = {owner: {'id': 'config-' + owner, 'config_revision': 2, 'api_key': '不可回显的合成密钥',
            'extra_config': {'PROXY_URL': '合成代理', 'AI_PROVIDER': 'codex', 'OTHER': 7}}
            for owner in ('a', 'b')}
        self.writes = []
        self.lock = threading.RLock()

    def get_default_api_config_with_revision(self, owner):
        return deepcopy(self.records.get(owner))

    def update_default_api_config_fields(self, owner, revision, identity, updates):
        with self.lock:
            previous = self.records.get(owner) or {}
            if revision != previous.get('config_revision', 0) or identity != previous.get('id', ''):
                raise ApiConfigRevisionConflict(previous.get('config_revision', 0))
            record = deepcopy(previous) or {'id': 'config-' + owner, 'extra_config': {}}
            record['config_revision'] = revision + 1
            record['extra_config'].update(updates['extra_config'])
            self.records[owner] = record
            self.writes.append((owner, deepcopy(updates)))
            return deepcopy(record)


@pytest.fixture
def store(monkeypatch):
    storage = Store()
    monkeypatch.setattr(prefs, 'get_storage', lambda: storage)
    monkeypatch.setattr(prefs, 'STORAGE_BACKEND', lambda: 'postgres')
    monkeypatch.setattr(api, 'STORAGE_BACKEND', lambda: 'postgres')
    monkeypatch.setattr(prefs, 'RUNNING_IN_DOCKER', lambda: False)
    monkeypatch.setenv('RUN_HEADLESS', 'false')
    monkeypatch.delenv('GOOFISH_RUN_HEADLESS', raising=False)
    return storage


def client(owner='a', allowed=True):
    app = FastAPI()
    app.include_router(api.router)
    user = {'user_id': owner, 'role': 'operator', 'permission_categories': ['notify'] if allowed else []}
    app.dependency_overrides[api.require_auth] = lambda: user
    return TestClient(app)


def test_user_isolation_and_safe_field_patch(store, monkeypatch):
    monkeypatch.setattr(api, 'has_category', lambda user, category: category in user.get('permission_categories', []))
    monkeypatch.setattr(api, 'check_permission', lambda *_: False)
    with client('a') as a, client('b') as b:
        settings = a.get('/api/settings/browser').json()
        assert settings == {'hide_window': False, 'can_show_window': True, 'scope': 'user',
                            'config_id': 'config-a', 'config_revision': 2}
        saved = a.put('/api/settings/browser', json={'hide_window': True, 'config_id': settings['config_id'],
                                                  'config_revision': settings['config_revision']})
        assert saved.status_code == 200
        assert saved.json()['hide_window'] is True
        assert saved.json()['config_revision'] == 3
        assert b.get('/api/settings/browser').json()['hide_window'] is False
        assert '不可回显的合成密钥' not in saved.text
        assert store.records['a']['api_key'] == '不可回显的合成密钥'
        assert store.records['a']['extra_config']['OTHER'] == 7
        assert store.writes == [('a', {'extra_config': {'XIANYU_RUN_HEADLESS': True}})]
        assert prefs.read_browser_settings('a')['hide_window'] is True


def test_explicit_false_and_no_existing_config(store):
    store.records['a']['extra_config'][prefs.KEY] = False
    store.records.pop('b')
    assert prefs.read_browser_settings('a')['hide_window'] is False
    assert prefs.read_browser_settings('b')['config_id'] == ''
    assert prefs.save_browser_settings('b', True, '', 0)['hide_window'] is True


@pytest.mark.parametrize('payload,status', [
    ({'hide_window': True}, 428),
    ({'hide_window': 'true'}, 422),
    ({'hide_window': True, 'config_revision': True, 'config_id': 'config-a'}, 422),
    ({'hide_window': True, 'config_revision': 2, 'config_id': 'config-b'}, 409),
    ({'hide_window': True, 'config_revision': 1, 'config_id': 'config-a'}, 409),
    ({'hide_window': True, 'owner_id': 'b'}, 422),
])
def test_bad_or_stale_requests_never_write_other_data(store, monkeypatch, payload, status):
    monkeypatch.setattr(api, 'has_category', lambda *_: True)
    with client() as session:
        assert session.put('/api/settings/browser', json=payload).status_code == status
    assert not store.writes


def test_permissions_and_database_failure(store, monkeypatch):
    monkeypatch.setattr(api, 'has_category', lambda user, _: bool(user.get('permission_categories')))
    monkeypatch.setattr(api, 'check_permission', lambda *_: False)
    with client(allowed=False) as session:
        assert session.get('/api/settings/browser').status_code == 403
        assert session.put('/api/settings/browser', json={'hide_window': True}).status_code == 403
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[api.require_auth] = lambda: None
    with TestClient(app) as session:
        assert session.get('/api/settings/browser').status_code == 401
    def fail(*_):
        raise OSError('合成数据库故障')
    monkeypatch.setattr(store, 'get_default_api_config_with_revision', fail)
    with client() as session:
        assert session.get('/api/settings/browser').status_code == 500
    env = {prefs.RUNTIME_KEY: '其他账号的旧值'}
    with pytest.raises(RuntimeError, match='读取浏览器窗口设置失败'):
        prefs.apply_browser_environment(env, 'a')
    assert prefs.RUNTIME_KEY not in env


def test_save_failure_reports_error_and_preserves_preferences(store, monkeypatch):
    def fail(*_):
        raise OSError('合成写入失败')
    monkeypatch.setattr(store, 'update_default_api_config_fields', fail)
    monkeypatch.setattr(api, 'has_category', lambda *_: True)
    with client() as session:
        result = session.put('/api/settings/browser', json={'hide_window': True,
                              'config_id': 'config-a', 'config_revision': 2})
        assert result.status_code == 500
        assert session.get('/api/settings/browser').json()['hide_window'] is False
    assert not store.writes


def test_docker_and_local_persistence(store, monkeypatch):
    monkeypatch.setattr(prefs, 'RUNNING_IN_DOCKER', lambda: True)
    assert prefs.read_browser_settings('a')['hide_window'] is True
    assert prefs.read_browser_settings('a')['can_show_window'] is False
    with pytest.raises(ValueError):
        prefs.save_browser_settings('a', False, 'config-a', 2)
    monkeypatch.setattr(prefs, 'RUNNING_IN_DOCKER', lambda: False)
    monkeypatch.setattr(prefs, 'STORAGE_BACKEND', lambda: 'local')
    writes = []
    def save(values, keys):
        writes.append((values, keys))
        monkeypatch.setenv('RUN_HEADLESS', str(values['RUN_HEADLESS']).lower())
    monkeypatch.setattr(prefs, 'save_env_settings', save)
    monkeypatch.setattr(prefs, 'reload_config', lambda: None)
    assert prefs.save_browser_settings('', True)['hide_window'] is True
    assert writes == [({'RUN_HEADLESS': True}, ['RUN_HEADLESS'])]


def test_local_api_saves_default_without_version(store, monkeypatch):
    monkeypatch.setattr(prefs, 'STORAGE_BACKEND', lambda: 'local')
    monkeypatch.setattr(api, 'STORAGE_BACKEND', lambda: 'local')
    monkeypatch.setattr(api, 'has_category', lambda *_: True)
    writes = []
    def save(values, keys):
        writes.append((values, keys))
        monkeypatch.setenv('RUN_HEADLESS', str(values['RUN_HEADLESS']).lower())
    monkeypatch.setattr(prefs, 'save_env_settings', save)
    monkeypatch.setattr(prefs, 'reload_config', lambda: None)
    with client() as session:
        initial = session.get('/api/settings/browser').json()
        assert initial['scope'] == 'local'
        assert initial['config_id'] is None
        assert initial['config_revision'] is None
        assert session.put('/api/settings/browser', json={'hide_window': True}).status_code == 200
        assert session.get('/api/settings/browser').json()['hide_window'] is True
    assert writes == [({'RUN_HEADLESS': True}, ['RUN_HEADLESS'])]
    assert not store.writes


def test_invalid_stored_preference_does_not_fall_back(store):
    store.records['a']['extra_config'][prefs.KEY] = 'false'
    with pytest.raises(RuntimeError, match='读取浏览器窗口设置失败'):
        prefs.apply_browser_environment({}, 'a')


def test_runtime_override_wins_and_parent_is_unchanged(store, monkeypatch):
    parent = dict(os.environ)
    store.records['a']['extra_config'][prefs.KEY] = True
    store.records['b']['extra_config'][prefs.KEY] = False
    a, b = dict(parent), dict(parent)
    a[prefs.RUNTIME_KEY] = 'false'
    prefs.apply_browser_environment(a, 'a')
    prefs.apply_browser_environment(b, 'b')
    assert (a[prefs.RUNTIME_KEY], b[prefs.RUNTIME_KEY]) == ('true', 'false')
    assert dict(os.environ) == parent
    monkeypatch.setenv('GOOFISH_RUN_HEADLESS', 'false')
    monkeypatch.setenv('RUN_HEADLESS', 'true')
    assert config.RUN_HEADLESS() is False
    monkeypatch.setenv('GOOFISH_RUN_HEADLESS', 'true')
    monkeypatch.setenv('RUN_HEADLESS', 'false')
    assert config.RUN_HEADLESS() is True


def test_portable_environment_retains_task_preference(monkeypatch, tmp_path):
    from src.portable import app_paths
    from src.runtime_paths import RuntimePaths
    paths = RuntimePaths.create(program_root=tmp_path / 'app', data_root=tmp_path / 'data', cache_root=tmp_path / 'cache')
    monkeypatch.setattr(app_paths, 'get_portable_runtime_paths', lambda: paths)
    monkeypatch.setattr(app_paths, '_frozen_portable_environment', lambda: {})
    parent = {prefs.RUNTIME_KEY: 'false', 'GOOFISH_OWNER_ID': '合成用户'}
    child = app_paths.portable_worker_environment(parent)
    assert child[prefs.RUNTIME_KEY] == 'false'
    assert child['GOOFISH_OWNER_ID'] == '合成用户'
    assert child['TEMP'] == str(paths.cache_path('workers'))
    assert parent == {prefs.RUNTIME_KEY: 'false', 'GOOFISH_OWNER_ID': '合成用户'}


@pytest.mark.parametrize('scheduled', [False, True])
@pytest.mark.parametrize('read_failure', [False, True])
def test_both_actual_launch_functions_inject_current_owner_in_real_child(store, monkeypatch, scheduled, read_failure):
    from unittest.mock import AsyncMock
    from src.dify_mardi import integration
    monkeypatch.setattr(integration, 'prepare', AsyncMock(return_value=None))
    source = Path('src/web/scheduler.py' if scheduled else 'src/web/task_manager.py')
    name = 'run_single_task' if scheduled else 'start_task_process'
    function = next(node for node in ast.parse(source.read_text(encoding='utf-8')).body
                    if isinstance(node, ast.AsyncFunctionDef) and node.name == name)
    store.records['a']['extra_config'][prefs.KEY] = True
    store.records['b']['extra_config'][prefs.KEY] = False
    monitors, receivers, outputs, builds = [], {}, [], []
    if read_failure:
        def fail(*_):
            raise OSError('合成读取失败')
        monkeypatch.setattr(store, 'get_default_api_config_with_revision', fail)
    async def status(*args, **kwargs):
        pass
    async def build(*args):
        builds.append(args)
        return '.tmp/development/browser-window-20261019/unused-synthetic-config.json'
    def receive(process, _task):
        receivers[process] = asyncio.create_task(process.communicate())
    async def drain(process):
        stdout, stderr = await receivers.pop(process)
        assert not stderr
        outputs.append(json.loads(stdout.decode('utf-8')))
    code = "import os,json;print(json.dumps([os.getenv('GOOFISH_OWNER_ID'),os.getenv('GOOFISH_RUN_HEADLESS')]))"
    namespace = {'asyncio': asyncio, 'os': os, 'sys': sys, 'HTTPException': HTTPException,
        'serialize_start': lambda callback: callback,
        'logger': logging.getLogger('synthetic.launch'), '_portable_runtime_paths': None,
        '_make_process_key': lambda task_id, *_: task_id, '_build_runtime_task_config': build,
        '_apply_owner_ai_env_overrides': lambda *_: None,
        'get_storage': lambda: type('Tasks', (), {'get_task_by_name': lambda *_args, **_kwargs: {}})(),
        'portable_worker_command': lambda *_: [sys.executable, '-B', '-c', code],
        'portable_worker_environment': lambda env: dict(env),
        'start_output_receiver': receive, 'drain_output': drain, 'track_monitor': monitors.append,
        'update_task_running_status': status}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), 'exec',
                 flags=__future__.annotations.compiler_flag), namespace)
    async def scenario():
        processes = {}
        for owner in ('a', 'b'):
            args = [owner, '窗口合成任务', processes]
            if scheduled:
                args.append(status)
            if read_failure and not scheduled:
                with pytest.raises(HTTPException, match='读取浏览器窗口设置失败'):
                    await namespace[name](*args, owner_id=owner)
            else:
                await namespace[name](*args, owner_id=owner)
        await asyncio.gather(*monitors)
        assert not processes
    asyncio.run(scenario())
    assert sorted(outputs) == ([] if read_failure else [['a', 'true'], ['b', 'false']])
    assert len(builds) == (0 if read_failure else 2)
