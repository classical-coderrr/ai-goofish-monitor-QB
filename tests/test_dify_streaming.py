"""持续采集的队列、会话边界和归档验收；不抓取、不调用真实模型。"""

import asyncio
import copy
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from src.dify_mardi.common import Store, TASK_ID, digest
from src.dify_mardi.catalog import contract
from src.dify_mardi.engine import Engine
from src.dify_mardi.graphs import item_graph, export_graph
from src.dify_mardi.stream_state import KEY, fingerprint, matches_view, preserve, stamp
from src.dify_mardi.streaming import StreamManager, normalize


@pytest.fixture
def workspace():
    path = Path(__file__).resolve().parents[1] / ".tmp/dify-stream/20261106/tests" / uuid.uuid4().hex
    path.mkdir(parents=True)
    return path


class Catalog:
    def __init__(self):
        self.values = {}

    def get(self, app, refresh=False):
        return copy.deepcopy(self.values[app])


class Rows:
    def __init__(self):
        self.tasks, self.items = {}, {}
        self.fail_write = False

    def task(self, key):
        if key not in self.tasks:
            raise PermissionError("任务不属于用户")
        return self.tasks[key]

    def rows(self, run):
        return [copy.deepcopy(item) for item in self.items.get(run["id"], []) if item["state"] in {"queued", "processing", "collecting"}][:10]

    def patch(self, run, item, outcome=None, batch_id=None):
        row = next(x for x in self.items[run["id"]] if x["result_id"] == item["result_id"])
        if outcome and self.fail_write:
            raise OSError("写入中断")
        if item["fingerprint"] != row["fingerprint"]:
            row.update(state="review", archived=False)
            return False
        row.update(state=outcome["decision"] if outcome else "processing", batch_id=batch_id,
                   archived=bool(outcome and outcome["decision"] in {"pass", "exclude"} and not outcome.get("error")))
        return True


def build(workspace, monkeypatch):
    import src.dify_mardi.streaming as module
    monkeypatch.setattr(module, "check_model", lambda model: None)
    from src.dify_mardi.source import Source
    source_factory = lambda *args: SimpleNamespace(model=lambda: {"provider":"codex", "model":"fixture", "service_tier":""}, engine=SimpleNamespace(dispose=lambda: None))
    source_factory.date = Source.date
    monkeypatch.setattr(module, "Source", source_factory)
    settings = {"owner_id": str(uuid.uuid4()), "task_id": TASK_ID, "token": "t" * 48, "state_root": str(workspace)}
    engine = Engine(settings, SimpleNamespace())
    source, catalog = Rows(), Catalog()
    calls = []
    async def call(arguments, url=None):
        calls.append((dict(arguments), url))
        number = int(arguments["item_id"])
        return {"decision": ("pass", "exclude", "review")[number % 3], "reason": "测试依据", "error": ""}
    engine.call_mcp = call
    manager = StreamManager(engine, source, catalog)
    return manager, calls


def start(manager, amount, task_id=None):
    task_id = task_id or str(uuid.uuid4())
    workflow = str(uuid.uuid4())
    manager.source.tasks[task_id] = {"task_name": "任务" + task_id[:5], "filters": {"workflow_binding": {"enabled": True, "workflow_id": workflow}}}
    manager.catalog.values[workflow] = {"id": workflow, "name": "画布", "version": "v1", "structure": "fixed", "defaults": {"condition_prompt": "Dify默认标准"}, "mcp_url": "local://" + workflow}
    run = manager.start(task_id, str(uuid.uuid4()))
    manager.source.items[run["id"]] = [{"item_id":str(i), "result_id":str(uuid.uuid4()), "fingerprint":"original", "ready": True,
        "title": "测试商品" + str(i), "description":"描述", "price":10, "link":"", "images":[], "crawled_at":"2026-11-06T00:00:00+00:00",
        "state":"queued", "archived":False} for i in range(amount)]
    return run


async def drain(manager, run_id, limit=150):
    for _ in range(limit):
        run = manager.run(run_id)
        if run["status"] in {"completed", "export_failed"}:
            return run
        if run["status"] == "exporting":
            await manager.exports[run_id]
        else:
            await manager.step(run)
    raise AssertionError("队列没有收尾")


@pytest.mark.parametrize("amount", [0, 1, 9, 10, 11, 37])
def test_single_item_immediate_and_one_final_excel(workspace, monkeypatch, amount):
    async def scenario():
        manager, calls = build(workspace, monkeypatch)
        run = start(manager, amount)
        await manager.step(run)
        assert len(calls) == min(amount, 1)
        assert not list((manager.store.root / "exports").glob("*.xlsx"))
        manager.close_run(run["id"])
        result = await drain(manager, run["id"])
        assert result["status"] == "completed"
        assert len(calls) == amount and len({args["item_id"] for args, _ in calls}) == amount
        assert len(list((manager.store.root / "exports").glob("*.xlsx"))) == 1
        batch = manager.engine.batch(run["id"])
        assert len(batch["items"]) == len(batch["results"]) == amount
        report = manager.report(result)
        c = report["counts"]
        assert c["total"] == c["processed"] == c["pass"] + c["exclude"] + c["review"] == amount
        assert all(x["archived"] == (x["state"] in {"pass", "exclude"}) for x in manager.source.items[run["id"]])
        path = manager.store.path("exports", result["export_id"], ".data.xlsx")
        book = load_workbook(path)
        assert book.active.max_row == amount + 1
        book.close()
        assert manager.close_run(run["id"])["status"] == "completed"
        await manager.shutdown()
    asyncio.run(scenario())


def test_two_tasks_freeze_and_no_cross_round(workspace, monkeypatch):
    async def scenario():
        manager, calls = build(workspace, monkeypatch)
        a, b = start(manager, 3), start(manager, 3)
        for _ in range(3):
            await manager.step(manager.run(a["id"]))
            await manager.step(manager.run(b["id"]))
        assert [url for _, url in calls] == ["local://" + run["workflow_id"] for run in [a,b,a,b,a,b]]
        manager.catalog.values[a["workflow_id"]]["defaults"]["condition_prompt"] = "之后修改"
        assert all(args["condition_prompt"] == "Dify默认标准" for args, _ in calls)
        assert manager.start(a["task_id"], str(uuid.uuid4()))["id"] == a["id"]
        manager.close_run(a["id"])
        manager.close_run(b["id"])
        for run in (a,b):
            await drain(manager, run["id"])
        c = manager.start(a["task_id"], str(uuid.uuid4()))
        assert c["id"] != a["id"] and c["inputs"]["condition_prompt"] == "之后修改"
        other = Store(workspace, str(uuid.uuid4()))
        with pytest.raises(FileNotFoundError):
            other.get("sessions", a["id"])
        with pytest.raises(PermissionError):
            manager.start(str(uuid.uuid4()), str(uuid.uuid4()))
        await manager.shutdown()
    asyncio.run(scenario())


def test_outcome_saved_before_archive_and_resume_does_not_call_again(workspace, monkeypatch):
    async def scenario():
        manager, calls = build(workspace, monkeypatch)
        run = start(manager, 1)
        manager.source.fail_write = True
        with pytest.raises(OSError):
            await manager.step(run)
        child = manager.store.get("batches", manager.run(run["id"])["children"][0])
        assert child["results"] and not manager.source.items[run["id"]][0]["archived"]
        manager.source.fail_write = False
        await manager.step(manager.run(run["id"]))
        assert len(calls) == 1 and manager.source.items[run["id"]][0]["archived"]
        manager.close_run(run["id"])
        await drain(manager, run["id"])
        await manager.shutdown()
    asyncio.run(scenario())


def test_interrupted_invocation_and_incomplete_capture_are_review(workspace, monkeypatch):
    async def scenario():
        manager, calls = build(workspace, monkeypatch)
        run = start(manager, 2)
        items = manager.source.items[run["id"]]
        items[1].update(ready=False, state="collecting")
        batch = manager.make_batch(run, copy.deepcopy(items))
        manager.store.update("batches", batch["id"], lambda row: row.update(inflight="0"))
        manager.close_run(run["id"])
        await drain(manager, run["id"])
        assert not calls and all(not x["archived"] for x in items)
        assert manager.report(manager.run(run["id"]))["counts"]["review"] == 2
        await manager.shutdown()
    asyncio.run(scenario())


def test_structure_change_pause_and_export_retry(workspace, monkeypatch):
    async def scenario():
        manager, calls = build(workspace, monkeypatch)
        run = start(manager, 1)
        manager.catalog.values[run["workflow_id"]]["structure"] = "changed"
        await manager.step(run)
        assert manager.run(run["id"])["status"] == "paused" and not calls
        with pytest.raises(ValueError):
            manager.resume(run["id"])
        manager.close_run(run["id"])
        # 用户决定结束剩余筛选，不能把未分析商品判为通过。
        manager.store.update("sessions", run["id"], lambda row: row.update(status="paused"))
        manager.end_as_review(run["id"])
        original = manager.engine.ensure_excel
        manager.engine.ensure_excel = lambda _: None
        await drain(manager, run["id"])
        assert manager.run(run["id"])["status"] == "export_failed"
        manager.engine.ensure_excel = original
        await manager.export_run(run["id"])
        assert manager.run(run["id"])["status"] == "completed" and not calls
        await manager.shutdown()
    asyncio.run(scenario())


def test_marker_transaction_scope_and_views(workspace, monkeypatch):
    settings = {"owner_id": str(uuid.uuid4()), "state_root": str(workspace)}
    store = Store(workspace, settings["owner_id"])
    run_id, task_id = str(uuid.uuid4()), str(uuid.uuid4())
    store.put("sessions", {"id":run_id, "task_id":task_id, "status":"collecting"})
    monkeypatch.setenv("GOOFISH_WORKFLOW_SESSION_ID", run_id)
    monkeypatch.setattr("src.dify_mardi.stream_state.load_settings", lambda: settings)
    info = stamp({"商品描述":"全新"}, settings["owner_id"], task_id, False)
    assert info[KEY]["status"] == "collecting" and not info[KEY]["ready"]
    assert stamp(info, settings["owner_id"], task_id, True)[KEY]["status"] == "queued"
    store.update("sessions", run_id, lambda value: value.update(status="paused", closed_at=""))
    assert stamp(info, settings["owner_id"], task_id, True)[KEY]["ready"]
    store.update("sessions", run_id, lambda value: value.update(closed_at="2026-11-06T10:00:00+00:00"))
    with pytest.raises(PermissionError):
        stamp(info, settings["owner_id"], task_id, True)
    with pytest.raises(PermissionError):
        stamp(info, str(uuid.uuid4()), task_id, True)
    with pytest.raises(PermissionError):
        stamp(info, settings["owner_id"], str(uuid.uuid4()), True)
    info[KEY].update(archived=True, status="pass")
    assert matches_view({"商品信息":info}, "archived", True)
    assert not matches_view({"商品信息":info}, "active", True)
    assert matches_view({"商品信息":info}, "all", True)
    assert not matches_view({"商品信息":{}}, "active", True)
    assert matches_view({"商品信息":{}}, "active", False)
    changed = preserve(info, {"商品描述":"穿过"})
    assert not changed[KEY]["archived"] and changed[KEY]["status"] == "review"


def test_dify_contract_freezes_defaults_but_detects_execution_changes():
    graph = item_graph()
    defaults, structure = contract(graph)
    assert defaults["condition_prompt"]
    graph["nodes"][0]["data"]["variables"][-1]["default"] = "另一个参考版本"
    assert contract(graph)[1] == structure
    graph["nodes"][1]["data"]["url"] += "changed"
    assert contract(graph)[1] != structure
    with pytest.raises(ValueError):
        contract(export_graph())
    export_inputs = next(node for node in export_graph()["nodes"] if node["id"] == "start")["data"]["variables"]
    operation = next(value for value in export_inputs if value["variable"] == "operation")
    assert not operation["required"]  # 旧 MCP 调用只传 batch_id、format 仍可执行。
    for invalid in ({}, {"decision":"pass", "reason":""}, {"decision":"pass", "reason":"错误", "error":"timeout"},
                    {"decision":"pass", "reason":"依据", "condition":None},
                    {"decision":"pass", "reason":"依据", "authenticity":{"evidence":"格式错误"}}):
        with pytest.raises(ValueError):
            normalize(invalid)


def test_late_workflow_callback_does_not_replace_final_review(workspace, monkeypatch):
    async def scenario():
        manager, calls = build(workspace, monkeypatch)
        run = start(manager, 1)
        batch = manager.make_batch(run, copy.deepcopy(manager.source.items[run["id"]]))
        manager.engine.save_result(batch["id"], "0", {"decision":"review", "reason":"调用中断", "error":"timeout"}, terminal=True)
        manager.engine.save_result(batch["id"], "0", {"decision":"pass", "reason":"延迟到达的回调"})
        assert manager.engine.batch(batch["id"])["results"]["0"]["decision"] == "review"
        manager.close_run(run["id"])
        await drain(manager, run["id"])
        assert not calls and not manager.source.items[run["id"]][0]["archived"]
        await manager.shutdown()
    asyncio.run(scenario())


def test_worker_rotates_between_real_queued_tasks(workspace, monkeypatch):
    async def scenario():
        manager, calls = build(workspace, monkeypatch)
        a, b = start(manager, 3), start(manager, 3)
        manager.close_run(a["id"])
        manager.close_run(b["id"])
        manager.start_worker()
        for _ in range(150):
            if all(manager.run(run["id"])["status"] == "completed" for run in (a,b)):
                break
            await asyncio.sleep(.05)
        else:
            raise AssertionError("后台轮转没有完成")
        assert [url for _, url in calls] == ["local://" + run["workflow_id"] for run in (a,b,a,b,a,b)]
        await manager.shutdown()
    asyncio.run(scenario())


def test_manual_and_scheduled_start_share_lock():
    from src.dify_mardi.integration import serialize_start
    async def scenario():
        processes = {}
        starts = []
        @serialize_start
        async def manual(task_id, task_name, fetcher_processes, owner_id=None):
            if task_name in fetcher_processes:
                return "existing"
            await asyncio.sleep(.01)
            fetcher_processes[task_name] = True
            starts.append(task_name)
            return "started"
        @serialize_start
        async def scheduled(task_id, task_name, fetcher_processes, update_task_running_status, owner_id=None):
            if task_name in fetcher_processes:
                return "existing"
            await asyncio.sleep(.01)
            fetcher_processes[task_name] = True
            starts.append(task_name)
            return "started"
        result = await asyncio.gather(manual(0,"同一任务",processes,owner_id="owner"), scheduled(0,"同一任务",processes,None,owner_id="owner"))
        assert result == ["started", "existing"] and starts == ["同一任务"]
    asyncio.run(scenario())
