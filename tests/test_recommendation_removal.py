"""定时任务和模型管理移除后的服务入口与历史任务兼容性。"""

from uuid import uuid4
from pathlib import Path
import subprocess
import sys

from src.portable.seeds import copy_defaults_to_first_admin
from src.storage.interface import StorageInterface
from src.storage.local_adapter import LocalStorageAdapter
from src.storage.postgres_adapter import PostgresAdapter
from src.web.models import TaskGenerateRequest, TaskUpdate
from tests.test_upstream_call_sites import load_functions


def test_openapi_removes_monitor_schedules_and_model_management():
    # 服务入口会配置 Windows 标准输出，放在子进程内避免影响 pytest 捕获。
    subprocess.run([
        sys.executable, "-X", "utf8", "-B", "-c",
        "from src.web.main import app; paths=app.openapi()['paths']; "
        "assert not any('bayes' in path.lower() or path.startswith('/api/scheduled-jobs') for path in paths); "
        "assert {'/api/tasks', '/api/tasks/start/{task_id}', '/api/results/files', '/api/settings/ai', '/api/criteria/{filename}'} <= set(paths); "
        "assert set(paths['/api/prompts']) == set(paths['/api/prompts/{filename}']) == {'get'}",
    ], cwd=Path(__file__).resolve().parents[1], check=True, capture_output=True, text=True, timeout=30)


def test_legacy_task_parameter_is_ignored_without_mutating_original():
    legacy = {"task_name": "历史任务", "keyword": "卫衣", "bayes_profile": "旧模型", "cron": "0 8 * * *"}
    namespace = load_functions("src/web/task_manager.py", {
        "_normalize_task_dict", "_normalize_price_sort_order_value",
    }, {"Dict": dict, "Any": object})
    normalized = namespace["_normalize_task_dict"](legacy, 0)
    assert not {"bayes_profile", "cron"} & normalized.keys()
    assert legacy["bayes_profile"] == "旧模型"
    assert legacy["cron"] == "0 8 * * *"
    assert not {"bayes_profile", "cron"} & TaskGenerateRequest(**legacy, description="保留的购买需求").model_dump().keys()
    assert not {"bayes_profile", "cron"} & TaskUpdate(bayes_profile="旧模型", cron="0 8 * * *").model_dump().keys()


def test_storage_has_no_training_or_model_crud():
    for adapter in (StorageInterface, LocalStorageAdapter, PostgresAdapter):
        for method in ("get_bayes_profile", "save_bayes_profile", "list_bayes_profiles",
                       "get_bayes_samples", "add_bayes_sample", "save_feedback", "delete_feedback"):
            assert not hasattr(adapter, method)


def test_first_admin_copies_prompt_without_querying_retired_tables():
    statements = []

    class Connection:
        def execute(self, statement, parameters=None):
            statements.append(statement)
            return self

        def first(self):
            return ("base_prompt.txt", "保留的 AI 模板", True)

    copy_defaults_to_first_admin(Connection(), uuid4())
    assert len(statements) == 2
    assert "prompt_templates" in str(statements[0])
    assert statements[1].table.name == "prompt_templates"
