"""逐件处理、任务间轮转和整轮交付；恢复不重新启动采集或未知模型调用。"""

from __future__ import annotations

import asyncio
import json
import uuid

from .catalog import Catalog, check_model
from .common import digest, identity, logger, now
from .condition_rules import mode_for_prompt
from .reports import counts, download_url
from .source import Source
from .stream_source import StreamSource

ACTIVE = {"collecting", "draining", "paused", "exporting"}


def normalize(value):
    if isinstance(value, dict) and "result" in value and isinstance(value["result"], str):
        value = json.loads(value["result"])
    if not isinstance(value, dict) or value.get("decision") not in {"pass", "exclude", "review"} or not isinstance(value.get("reason"), str) or not value["reason"].strip():
        raise ValueError("工作流未返回有效的三种分类与理由")
    if value.get("error") and value["decision"] != "review":
        raise ValueError("有执行错误的商品必须待复核")
    for name in ("evidence", "missing"):
        if name in value and (not isinstance(value[name], list) or len(value[name]) > 100 or any(not isinstance(x, str) for x in value[name])):
            raise ValueError("工作流证据或缺失信息格式无效")
    for name in ("condition", "authenticity"):
        phase = value.get(name, {})
        if not isinstance(phase, dict) or any(not isinstance(phase.get(key, []), list) or any(not isinstance(x, str) for x in phase.get(key, [])) for key in ("evidence", "missing")):
            raise ValueError("工作流阶段明细格式无效")
    return value


class StreamManager:
    def __init__(self, engine, source=None, catalog=None):
        self.engine, self.store = engine, engine.store
        self.source = source or StreamSource(engine.source)
        self.catalog = catalog or Catalog()
        self.worker = None
        self.exports = {}
        self.last = ""

    def run(self, run_id):
        return self.store.get("sessions", identity(run_id))

    def workflow(self, task_id, refresh=False):
        task = self.source.task(identity(task_id))
        binding = (task.get("filters") or {}).get("workflow_binding") or {}
        if not binding.get("enabled"):
            raise ValueError("任务未启用工作流联动")
        return task, self.catalog.get(binding["workflow_id"], refresh)

    def start(self, task_id, request_id):
        task, workflow = self.workflow(task_id, True)
        identity(request_id)
        with self.store.lock:
            for old in self.store.records("sessions"):
                if old.get("request_id") == request_id:
                    if old["task_id"] != task_id:
                        raise ValueError("启动请求编号已用于其他任务")
                    return old
                if old["task_id"] == task_id and old["status"] in {"collecting", "paused"} and not old["closed_at"]:
                    if not old.get("collector_pid"):
                        return old
                    from .process_identity import birth
                    if old.get("collector_created") is not None and birth(old["collector_pid"]) == old["collector_created"]:
                        raise RuntimeError("上一轮采集尚未退出，请先停止原任务")
                    self.close_run(old["id"], "核对到上一轮采集已退出")
            # 仍通过本机 Codex 阶段节点运行的画布使用任务所属用户的模型配置。
            source = Source(self.engine.settings["owner_id"], task_id)
            try:
                model = source.model() if workflow.get("bridge_analysis", True) else {"provider": "dify", "model": "Dify画布模型", "service_tier": ""}
                if workflow.get("bridge_analysis", True):
                    check_model(model)
            finally:
                source.engine.dispose()
            defaults = workflow["defaults"]
            reference_id = str(defaults.get("reference_id") or "")
            reference = self.engine.reference(reference_id)
            return self.store.put("sessions", {"id": str(uuid.uuid4()), "request_id": request_id, "task_id": task_id,
                "task_name": task["task_name"], "workflow_id": workflow["id"], "workflow_name": workflow["name"],
                "structure": workflow["structure"], "version": workflow["version"], "inputs": defaults,
                "model": model, "reference_id": reference_id, "reference": reference, "status": "collecting",
                "created_at": now(), "closed_at": "", "children": [], "error": "", "collector_pid": None})

    def opened(self, run_id, pid):
        run = self.run(run_id)
        if run["status"] != "collecting":
            raise ValueError("采集会话已经关闭")
        from .process_identity import birth
        self.store.update("sessions", run_id, lambda row: row.update(collector_pid=int(pid), collector_created=birth(pid)))

    def close_run(self, run_id, reason="采集结束", failed=False):
        run = self.run(run_id)
        if run["status"] not in {"collecting", "paused"}:
            return run
        return self.store.update("sessions", run_id, lambda row: row.update(
            status="start_failed" if failed else "draining", closed_at=now(), end_reason=reason,
            error="采集启动失败" if failed else ""))

    def resume(self, run_id):
        run = self.run(run_id)
        self.source.task(run["task_id"])
        workflow = self.catalog.get(run["workflow_id"], True)
        if workflow["structure"] != run["structure"]:
            raise ValueError("Dify 画布结构已变化，请恢复原结构，或结束本轮将剩余商品转待复核")
        return self.store.update("sessions", run_id, lambda row: row.update(status="draining" if row["closed_at"] else "collecting", error=""))

    def end_as_review(self, run_id):
        run = self.run(run_id)
        if not run["closed_at"] or run["status"] != "paused":
            raise ValueError("请先停止采集；仅暂停中的会话可以结束剩余分析")
        self.store.update("sessions", run_id, lambda row: row.update(status="draining", force_review=True, error=""))

    def start_worker(self):
        for run in self.store.records("sessions"):
            if run["status"] == "exporting":
                self.exports[run["id"]] = asyncio.create_task(self.export_run(run["id"]))
        self.worker = asyncio.create_task(self.loop())

    async def shutdown(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        await asyncio.gather(*self.exports.values(), return_exceptions=True)

    async def loop(self):
        while True:
            try:
                runs = [x for x in self.store.records("sessions") if x["status"] in {"collecting", "draining"}]
                runs.sort(key=lambda x: (x["id"] <= self.last, x["created_at"], x["id"]))
                progressed = False
                for run in runs:
                    self.last = run["id"]
                    try:
                        progressed = await self.step(run) or progressed
                    except Exception:
                        logger.exception("持续筛选暂停，数据和队列保留")
                        self.store.update("sessions", run["id"], lambda row: row.update(status="paused", error="工作流暂不可用，请检查环境后恢复本轮"))
                await asyncio.sleep(.2 if progressed else 1)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("持续筛选队列读取失败")
                await asyncio.sleep(2)

    def make_batch(self, run, items):
        prompt = str(run["inputs"].get("condition_prompt") or "按绑定的 Dify 工作流标准筛选")
        auth = str(run["inputs"].get("authenticity_prompt") or "")
        batch = self.store.put("batches", {"id": str(uuid.uuid4()), "stream_session_id": run["id"],
            "request_id": str(uuid.uuid4()), "task_id": run["task_id"], "status": "running", "created_at": now(),
            "condition_prompt": prompt, "authenticity_prompt": auth, "prompt_hash": digest(run["inputs"]),
            "condition_mode": mode_for_prompt(prompt), "authenticity_mode": "reference" if run["reference"] else "visual_rules",
            "reference_id": run["reference_id"], "reference": run["reference"], "model": run["model"],
            "items": items, "results": {}, "settled": [], "inflight": "", "error": ""})
        self.store.update("sessions", run["id"], lambda row: row["children"].append(batch["id"]))
        for item in items:
            self.source.patch(run, item, batch_id=batch["id"])
        return batch

    async def step(self, run):
        if run["status"] == "collecting" and run.get("collector_pid"):
            from .process_identity import birth
            alive = run.get("collector_created") is not None and birth(run["collector_pid"]) == run["collector_created"]
            if not alive:
                run = self.close_run(run["id"], "采集进程已结束")
        elif run["status"] == "collecting" and (Source.date(now()) - Source.date(run["created_at"])).total_seconds() > 240:
            self.close_run(run["id"], "采集进程未成功登记", failed=True)
            return False
        workflow = await asyncio.to_thread(self.catalog.get, run["workflow_id"]) if not run.get("force_review") else {}
        if not run.get("force_review") and workflow["structure"] != run["structure"]:
            self.store.update("sessions", run["id"], lambda row: row.update(status="paused", error="Dify画布结构已变化，已暂停，标准默认值修改会在下轮生效"))
            return False
        batch = next((self.store.get("batches", key) for key in run["children"]
                      if self.store.get("batches", key)["status"] != "completed"), None)
        if batch is None:
            items = await asyncio.to_thread(self.source.rows, run)
            eligible = [item for item in items if item["ready"] or run["closed_at"]]
            if not eligible:
                if run["closed_at"] and not items:
                    await self.finalize(run)
                return False
            # 修复文件已保存、数据库尚未标记的领取，不重复创建商品分析。
            known = {item["result_id"] for key in run["children"] for item in self.store.get("batches", key)["items"]}
            eligible = [item for item in eligible if item["result_id"] not in known]
            if not eligible:
                return False
            batch = self.make_batch(run, eligible)
        for item in batch["items"]:
            key = item["item_id"]
            if key in batch.get("settled", []):
                continue
            outcome = batch["results"].get(key)
            if not outcome:
                if run.get("force_review"):
                    outcome = {"decision": "review", "reason": "用户结束剩余筛选，未完成的商品需人工复核", "error": "manual_end"}
                elif batch.get("inflight") == key:
                    outcome = {"decision": "review", "reason": "服务中断，无法确认上次调用是否完成，请人工复核或显式重试", "error": "interrupted"}
                elif not item["ready"]:
                    outcome = {"decision": "review", "reason": "采集中断，商品详情不完整", "error": "incomplete_capture"}
                else:
                    self.store.update("batches", batch["id"], lambda row: row.update(inflight=key))
                    try:
                        result = await self.engine.call_mcp({**run["inputs"], "batch_id": batch["id"], "item_id": key}, workflow["mcp_url"])
                        saved = self.store.get("batches", batch["id"])["results"].get(key)
                        outcome = normalize(saved or result)
                        current = await asyncio.to_thread(self.catalog.get, run["workflow_id"], True)
                        if current["structure"] != run["structure"]:
                            self.store.update("sessions", run["id"], lambda row: row.update(status="paused", error="执行期间Dify结构发生变化，请核对后恢复"))
                            outcome = {"decision":"review", "reason":"执行期间工作流结构发生变化，需复核", "error":"workflow_changed"}
                    except Exception:
                        logger.exception("单商品工作流失败，商品留待复核")
                        outcome = {"decision": "review", "reason": "工作流执行失败或输出不完整，请复核", "error": "workflow_failed"}
                self.engine.save_result(batch["id"], key, outcome, terminal=True)
            archived = await asyncio.to_thread(self.source.patch, run, item, outcome)
            if not archived:
                outcome = {"decision": "review", "reason": "商品内容变化或原记录不存在，未归档新版本", "error": "source_changed"}
                self.engine.save_result(batch["id"], key, outcome, terminal=True)
            self.store.update("batches", batch["id"], lambda row: (row["settled"].append(key), row.update(inflight="")))
            finished = self.store.get("batches", batch["id"])
            if len(finished["settled"]) == len(finished["items"]):
                self.store.update("batches", batch["id"], lambda row: row.update(status="completed"))
            return True
        return False

    async def finalize(self, run):
        children = [self.store.get("batches", key) for key in run["children"]]
        parent = {"id": run["id"], "stream_session_id": run["id"], "task_id": run["task_id"], "status": "completed",
                  "task_name": run["task_name"], "workflow_name": run["workflow_name"],
                  "created_at": run["created_at"], "items": [item for child in children for item in child["items"]],
                  "results": {key: value for child in children for key, value in child["results"].items()},
                  "model": run["model"], "prompt_hash": digest(run["inputs"]), "reference_id": run["reference_id"],
                  "condition_mode": mode_for_prompt(str(run["inputs"].get("condition_prompt") or "")),
                  "authenticity_mode": "reference" if run["reference"] else "visual_rules", "error": ""}
        self.store.put("batches", parent)
        self.store.update("sessions", run["id"], lambda row: row.update(status="exporting", error=""))
        self.exports[run["id"]] = asyncio.create_task(self.export_run(run["id"]))

    async def export_run(self, run_id):
        try:
            report = await asyncio.to_thread(self.engine.ensure_excel, run_id)
            if not report:
                raise RuntimeError("报表生成失败")
            self.store.update("sessions", run_id, lambda row: row.update(status="completed", completed_at=now(), export_id=report["export_id"], error=""))
        except Exception:
            logger.exception("整轮 Excel 生成失败，筛选结果保留")
            self.store.update("sessions", run_id, lambda row: row.update(status="export_failed", error="Excel生成失败，可在结果导出中重试，不会重新分析"))

    def list_runs(self, task_name="", date_from="", date_to=""):
        start, end = Source.date(date_from), Source.date(date_to)
        values = []
        for run in reversed(self.store.records("sessions")):
            if task_name and run["task_name"] != task_name:
                continue
            created = Source.date(run["created_at"])
            if (start and created < start) or (end and created > end):
                continue
            values.append(run)
        return sorted(values, key=lambda row: row["created_at"], reverse=True)[:10]

    def report(self, run):
        batches = [self.store.get("batches", key) for key in run["children"]]
        result = {"id": run["id"], "task_id": run["task_id"], "task_name": run["task_name"], "status": run["status"], "created_at": run["created_at"],
                  "closed_at": run["closed_at"], "error": run.get("error", ""),
                  "counts": {key: sum(counts(batch)[key] for batch in batches) for key in ("total", "processed", "pass", "exclude", "review")}}
        if run.get("export_id"):
            result["download_url"] = download_url(self.engine.settings["token"], run["export_id"])
        return result
