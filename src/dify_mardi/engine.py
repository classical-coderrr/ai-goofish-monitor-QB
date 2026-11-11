"""可恢复批次、阶段任务与参考草稿；批次以 MCP 逐件编排 Dify。"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from filelock import FileLock

from src.workflow_assets import WorkflowAssetStore

from .analysis import Analyzer
from .common import Store, digest, identity, logger, now
from .condition_rules import KEYWORD_MODE, analyze_description, mode_for_prompt
from .reports import EXCEL_REPORT_VERSION, counts, download_url, export

AUTHENTICITY_PROMPT = "比对已确认的适用参考特征；不确定或缺证据应待复核，不给专业鉴定认证。"


class Engine:
    def __init__(self, settings, source, analyzer=None):
        self.settings, self.source = settings, source
        self.store = Store(settings["state_root"], settings["owner_id"])
        self.assets = WorkflowAssetStore(self.store.root / "reference-assets")
        self.analyzer = analyzer or Analyzer()
        self.tasks = {}
        self.batch_lock = asyncio.Lock()
        self.events = {}

    def spawn(self, key, coroutine):
        existing = self.tasks.get(key)
        if existing and not existing.done():
            coroutine.close()
            return
        self.tasks[key] = asyncio.create_task(coroutine)

    def recover(self):
        for job in self.store.records("jobs"):
            if job["status"] in {"queued", "running"}:
                self.store.update("jobs", job["id"], lambda value: value.update(status="interrupted", error="连接服务中断，请显式恢复或重试"))
        for batch in self.store.records("batches"):
            if batch["status"] in {"queued", "running"} and not batch.get("stream_session_id"):
                self.store.update("batches", batch["id"], lambda value: value.update(status="paused", error="连接服务重启，等待恢复"))

    async def close(self):
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)

    def batch(self, batch_id):
        value = self.store.get("batches", batch_id)
        if value["task_id"] != self.settings["task_id"]:
            session_id = value.get("stream_session_id")
            if not session_id or self.store.get("sessions", session_id)["task_id"] != value["task_id"]:
                raise PermissionError("批次不属于授权的工作流任务")
        return value

    def item(self, batch_id, item_id):
        batch = self.batch(batch_id)
        item = next((item for item in batch["items"] if item["item_id"] == str(item_id)), None)
        if item is None:
            raise PermissionError("商品不属于该批次快照")
        return batch, item

    def check_cancel(self, batch_id):
        if self.batch(batch_id)["status"] not in {"queued", "running"}:
            raise RuntimeError("批次已暂停或取消，不再发起模型调用")

    def reference(self, ref_id):
        if not ref_id:
            return None
        reference = self.store.get("references", ref_id)
        if reference["status"] != "approved":
            raise ValueError("参考规则仍是草稿，须先人工确认")
        return reference

    def create_batch(self, payload):
        prompt = str(payload.get("condition_prompt") or "").strip()
        if not prompt or len(prompt) > 20000:
            raise ValueError("请填写1至20000字的成色判定提示词")
        authenticity_prompt = str(payload.get("authenticity_prompt") or "").strip()
        if len(authenticity_prompt) > 20000:
            raise ValueError("正品判定提示词不能超过20000字")
        requested = payload.get("request_id") or str(uuid.uuid4())
        identity(requested)
        reference_id = str(payload.get("reference_id") or "").strip()
        reference = self.reference(reference_id)
        item_ids = payload.get("item_ids") or []
        if isinstance(item_ids, str):
            item_ids = re.split(r"[，,\s]+", item_ids.strip())
        limit = payload.get("limit", 5)
        if isinstance(limit, float) and limit.is_integer():
            limit = int(limit)
        selection = {"limit": limit, "item_ids": item_ids, "date_from": payload.get("date_from", ""),
                     "date_to": payload.get("date_to", ""), "condition_prompt": prompt, "reference_id": reference_id}
        # 空值不改变旧版请求指纹，保留已有请求编号的重试语义。
        if authenticity_prompt:
            selection["authenticity_prompt"] = authenticity_prompt
        with self.store.lock:
            for old in self.store.records("batches"):
                if old["request_id"] == requested:
                    if old["selection_hash"] != digest(selection):
                        raise ValueError("同一请求编号不能用于不同批次参数")
                    return old
            if reference and not authenticity_prompt:
                raise ValueError("使用正品参考版本时，请填写正品判定提示词")
            items = self.source.snapshot(limit, item_ids, selection["date_from"], selection["date_to"])
            if not 1 <= len(items) <= 20:
                raise ValueError("所选范围须包含1至20件商品")
            batch = self.store.put("batches", {"id": str(uuid.uuid4()), "request_id": requested,
                "task_id": self.settings["task_id"], "status": "queued", "created_at": now(),
                "selection_hash": digest(selection), "condition_prompt": prompt, "prompt_hash": digest(prompt),
                "condition_mode": mode_for_prompt(prompt),
                "authenticity_prompt": authenticity_prompt,
                "authenticity_mode": "visual_rules" if authenticity_prompt and reference is None else "reference",
                "reference_id": reference_id, "reference": reference, "model": self.source.model(),
                "items": list({item["item_id"]: item for item in items}.values()), "results": {}, "error": ""})
        self.spawn("batch:" + batch["id"], self.run_batch(batch["id"]))
        return batch

    def status(self, batch_id):
        batch = self.batch(batch_id)
        return {"batch_id": batch["id"], "status": batch["status"], "counts": counts(batch), "error": batch["error"],
                "report_error": batch.get("report_error", ""),
                "model": batch["model"], "reference_id": batch["reference_id"], "prompt_hash": batch["prompt_hash"],
                "authenticity_mode": batch.get("authenticity_mode", "reference"),
                "condition_mode": batch.get("condition_mode", "model"),
                "items": [{"item_id": item["item_id"], "title": item["title"],
                           **batch["results"].get(item["item_id"], {"decision": "pending"})} for item in batch["items"]]}

    def cancel(self, batch_id):
        self.batch(batch_id)
        def update(batch):
            batch["status"] = "cancelled"
            for item in batch["items"]:
                batch["results"].setdefault(item["item_id"], {"decision": "review", "reason": "已取消，商品未完成分析", "error": "cancelled"})
        self.store.update("batches", batch_id, update)
        for key, task in self.tasks.items():
            if key.startswith("batch:" + batch_id):
                task.cancel()
        return self.status(batch_id)

    def resume(self, batch_id):
        batch = self.batch(batch_id)
        if batch["status"] in {"queued", "running"}:
            return self.status(batch_id)
        def update(value):
            value["results"] = {key: row for key, row in value["results"].items() if not row.get("error")}
            value.update(status="queued", error="")
            value.pop("auto_excel", None)
            value.pop("report_error", None)
        self.store.update("batches", batch_id, update)
        # 仅显式恢复时才允许重新启动上次中断/失败的阶段。
        for job in self.store.records("jobs"):
            if job.get("batch_id") == batch_id and job["status"] in {"failed", "interrupted"}:
                self.store.update("jobs", job["id"], lambda value: value.update(status="retry_allowed"))
        self.spawn("batch:" + batch_id + ":" + uuid.uuid4().hex, self.run_batch(batch_id))
        return self.status(batch_id)

    async def run_batch(self, batch_id):
        async with self.batch_lock:
            try:
                self.check_cancel(batch_id)
                self.store.update("batches", batch_id, lambda value: value.update(status="running"))
                for item in self.batch(batch_id)["items"]:
                    self.check_cancel(batch_id)
                    if item["item_id"] in self.batch(batch_id)["results"]:
                        continue
                    try:
                        await self.call_mcp({"batch_id": batch_id, "item_id": item["item_id"]})
                        if item["item_id"] not in self.batch(batch_id)["results"]:
                            raise RuntimeError("Dify 未保存该商品的完整结果")
                    except Exception:
                        logger.exception("Dify 单商品编排失败")
                        if self.batch(batch_id)["status"] == "cancelled":
                            return
                        self.save_result(batch_id, item["item_id"], {"decision": "review", "reason": "Dify 调用失败，需复核或显式恢复", "error": "dify_call_failed"})
                if self.batch(batch_id)["status"] == "running":
                    self.store.update("batches", batch_id, lambda value: value.update(status="completed"))
                    # 文件由后台生成，页面关闭也不影响最终交付。
                    await asyncio.to_thread(self.ensure_excel, batch_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Mardi 批次暂停")
                if self.batch(batch_id)["status"] != "cancelled":
                    self.store.update("batches", batch_id, lambda value: value.update(status="paused", error="批次已暂停，可显式恢复"))

    async def call_mcp(self, arguments, url=None):
        try:
            return await self._call_mcp(arguments, url) if url else await self._call_mcp(arguments)
        except (httpx.HTTPError, KeyError, ValueError):
            # MCP 地址内含凭据，不能将网络异常的完整 URL 写入日志。
            raise RuntimeError("本机 Dify MCP 连接或返回协议错误") from None

    async def _call_mcp(self, arguments, url=None):
        url = url or self.settings.get("item_mcp_url")
        if not url:
            raise RuntimeError("商品分析工作流尚未发布")
        async with httpx.AsyncClient(trust_env=False, timeout=3600) as client:
            headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}
            response = await client.post(url, headers=headers, json={"jsonrpc": "2.0", "id": 0, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "mardi-batch-bridge", "version": "1"}}})
            response.raise_for_status()
            if response.json().get("error"):
                raise RuntimeError("Dify MCP 初始化失败")
            response = await client.post(url, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            response.raise_for_status()
            name = response.json()["result"]["tools"][0]["name"]
            response = await client.post(url, headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                         "params": {"name": name, "arguments": arguments}})
            response.raise_for_status()
            result = response.json()
            if result.get("error") or result.get("result", {}).get("isError"):
                raise RuntimeError("Dify MCP 返回执行错误")
            answer = result["result"]
            content = answer.get("content") or []
            return answer.get("structuredContent") or (json.loads(content[0]["text"]) if content else {})

    def save_result(self, batch_id, item_id, result, *, terminal=False):
        self.item(batch_id, item_id)
        def update(batch):
            if not terminal and str(item_id) in batch.get("finalized_items", []):
                return
            if batch["status"] != "cancelled":
                batch["results"][str(item_id)] = result
                if terminal and str(item_id) not in batch.setdefault("finalized_items", []):
                    batch["finalized_items"].append(str(item_id))
        self.store.update("batches", batch_id, update)

    def context(self, batch_id, item_id):
        batch, item = self.item(batch_id, item_id)
        condition = self.phase_result(batch_id, item_id, "condition")
        return {"item": item, "condition_prompt": batch["condition_prompt"], "condition": condition,
                "proceed": "yes" if condition and condition.get("status") == "pass" else "no",
                "reference_id": batch["reference_id"],
                "authenticity_prompt": batch.get("authenticity_prompt", AUTHENTICITY_PROMPT)}

    def phase_jobs(self, batch_id, item_id, phase):
        return sorted([job for job in self.store.records("jobs") if job.get("batch_id") == batch_id
                       and job.get("item_id") == str(item_id) and job.get("phase") == phase],
                      key=lambda job: job["created_at"])

    def phase_result(self, batch_id, item_id, phase):
        jobs = self.phase_jobs(batch_id, item_id, phase)
        if not jobs:
            return None
        job = jobs[-1]
        if job["status"] == "completed":
            return job["result"]
        return {"status": "unknown", "summary": "阶段尚未成功完成", "missing": [], "evidence": [],
                "error": job.get("error") or job["status"]}

    def start_phase(self, batch_id, item_id, phase, prompt):
        if phase not in {"condition", "authenticity"}:
            raise ValueError("无效分析阶段")
        batch, item = self.item(batch_id, item_id)
        self.check_cancel(batch_id)
        prompt = str(prompt).strip()
        allow_empty_auth = phase == "authenticity" and not batch.get("reference") and not batch.get("authenticity_prompt", AUTHENTICITY_PROMPT)
        if (not prompt and not allow_empty_auth) or len(prompt) > 24000:
            raise ValueError("阶段提示词为空或过长")
        if phase == "condition" and prompt != batch["condition_prompt"]:
            raise ValueError("阶段提示词与批次冻结版本不一致，请新建批次")
        if phase == "authenticity" and prompt != batch.get("authenticity_prompt", AUTHENTICITY_PROMPT):
            raise ValueError("参考比对提示词与批次冻结版本不一致，请新建批次")
        if phase == "authenticity" and (self.phase_result(batch_id, item_id, "condition") or {}).get("status") != "pass":
            raise ValueError("成色尚未通过，不能启动参考比对")
        with self.store.lock:
            jobs = self.phase_jobs(batch_id, item_id, phase)
            if jobs and jobs[-1]["status"] != "retry_allowed":
                return jobs[-1]
            job = self.store.put("jobs", {"id": str(uuid.uuid4()), "batch_id": batch_id,
                "item_id": str(item_id), "phase": phase, "status": "queued", "error": "", "result": None, "created_at": now()})
        self.spawn("job:" + job["id"], self.execute_phase(job, batch, item, prompt))
        return job

    async def execute_phase(self, job, batch, item, prompt):
        try:
            self.store.update("jobs", job["id"], lambda value: value.update(status="running"))
            reference = batch["reference"]
            keyword_condition = job["phase"] == "condition" and batch.get("condition_mode") == KEYWORD_MODE
            if keyword_condition:
                self.check_cancel(batch["id"])
                result = analyze_description(item["description"])
            else:
                paths = [self.assets.resolve_model(self.store.owner, asset) for asset in reference["assets"]] if reference else []
                result = await self.analyzer.analyze(job["phase"], item, prompt, batch["model"], reference, paths,
                                                    lambda: self.check_cancel(batch["id"]),
                                                    authenticity_mode=batch.get("authenticity_mode", "reference"))
            if job["phase"] == "condition":
                status = result["status"]
                result.update(result={"pass": "PASS", "fail": "REJECT", "unknown": "UNCERTAIN"}[status],
                              is_new=True if status == "pass" and not keyword_condition else False if status == "fail" else None,
                              reason=result["summary"])
            self.store.update("jobs", job["id"], lambda value: value.update(status="completed", result=result))
        except asyncio.CancelledError:
            self.store.update("jobs", job["id"], lambda value: value.update(status="interrupted", error="服务中断"))
            raise
        except Exception as error:
            logger.exception("Mardi 图片分析阶段失败")
            message = str(error)[:400] if isinstance(error, (ValueError, RuntimeError)) else "图片分析失败，请查看本机日志"
            self.store.update("jobs", job["id"], lambda value: value.update(status="failed", error=message))
        finally:
            self.events.setdefault(job["id"], asyncio.Event()).set()

    async def job_status(self, job_id, wait=0):
        job = self.store.get("jobs", job_id)
        if job["status"] in {"queued", "running"} and wait:
            try:
                await asyncio.wait_for(self.events.setdefault(job_id, asyncio.Event()).wait(), min(max(wait, 0), 20))
            except asyncio.TimeoutError:
                pass
            job = self.store.get("jobs", job_id)
        return {"job_id": job_id, "done": job["status"] not in {"queued", "running"},
                "status": job["status"], "result": job["result"], "error": job["error"]}

    def finish(self, batch_id, item_id):
        batch, _ = self.item(batch_id, item_id)
        condition = self.phase_result(batch_id, item_id, "condition") or {}
        auth = self.phase_result(batch_id, item_id, "authenticity") or {}
        if condition.get("status") == "fail":
            decision, reason = "exclude", "成色不满足所填标准"
            auth = {"status": "skipped", "summary": "成色未通过，跳过真伪风险分析"}
        elif condition.get("status") != "pass":
            decision, reason = "review", "成色证据不足或阶段失败"
        elif auth.get("status") == "fail":
            decision, reason = "exclude", "发现与适用参考规则不一致的风险证据"
        elif auth.get("status") == "pass":
            decision, reason = "pass", "满足当前成色标准，且适用参考特征证据一致"
        else:
            decision, reason = "review", "正品参考或比对证据不足"
        if batch.get("authenticity_mode") == "visual_rules" and condition.get("status") == "pass":
            reason = {"pass": "满足成色标准及所填图片条件，不代表正品鉴定", "exclude": "不满足所填图片筛选条件",
                      "review": "所填图片条件证据不足或存在冲突，需补图复核"}[decision]
        error = condition.get("error") or auth.get("error") or ""
        result = {"decision": decision, "reason": reason, "condition": condition, "authenticity": auth, "error": error}
        self.save_result(batch_id, item_id, result)
        return result

    def export(self, batch_id, format_name):
        batch = self.batch(batch_id)
        export_id = export(self.store, batch, format_name)
        return {"export_id": export_id, "counts": counts(batch),
                "download_url": download_url(self.settings["token"], export_id)}

    def ensure_excel(self, batch_id):
        """完成后生成一次 Excel；重查复用文件，恢复后的新结果重新生成。"""
        # 图片 I/O 不占用全局状态锁，查询与其他商品阶段仍可读取状态。
        with FileLock(str(self.store.path("batches", batch_id, ".excel.lock")), timeout=1200):
            batch = self.batch(batch_id)
            if batch["status"] != "completed":
                return None
            fingerprint = digest({"results": batch["results"], "report_version": EXCEL_REPORT_VERSION})
            report = batch.get("auto_excel", {})
            if report.get("fingerprint") == fingerprint and self.store.path("exports", report["export_id"], ".data.xlsx").is_file():
                return report
            try:
                report = {"export_id": export(self.store, batch, "Excel"), "fingerprint": fingerprint}
                self.store.update("batches", batch_id, lambda value: value.update(auto_excel=report, report_error=""))
                return report
            except Exception:
                logger.exception("Mardi 自动 Excel 生成失败，分析结果仍保留")
                self.store.update("batches", batch_id, lambda value: value.update(report_error="Excel 生成失败，分析结果已保存；可再次查询重试导出"))
                return None

    async def batch_wait(self, batch_id, wait=0):
        """短轮询只等待，绝不启动或恢复模型调用。"""
        deadline = asyncio.get_running_loop().time() + min(max(wait, 0), 20)
        while self.batch(batch_id)["status"] in {"queued", "running"}:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(.5, remaining))
        return self.status(batch_id)

    async def ingest_files(self, files):
        if not isinstance(files, list) or not 1 <= len(files) <= 9:
            raise ValueError("请上传1至9张已确认正品参考图")
        assets = []
        async with httpx.AsyncClient(trust_env=False, timeout=15, follow_redirects=False) as client:
            for entry in files:
                if not isinstance(entry, dict):
                    raise ValueError("参考图上传资料无效")
                url = entry.get("url") or entry.get("remote_url") or ""
                parsed = urlsplit(url)
                relative = not parsed.scheme and not parsed.netloc and url.startswith("/files/")
                absolute = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "host.docker.internal"} and parsed.port == 18080
                match = re.fullmatch(r"/files/([0-9a-f-]{36})/file-preview", parsed.path)
                if not (relative or absolute) or not match or parsed.username or parsed.password:
                    raise ValueError("参考图必须来自本机 Dify 文件上传，不接受任意地址")
                identity(match.group(1))
                local_url = "http://127.0.0.1:18080" + parsed.path + ("?" + parsed.query if parsed.query else "")
                try:
                    async with client.stream("GET", local_url) as response:
                        response.raise_for_status()
                        data = bytearray()
                        async for chunk in response.aiter_bytes():
                            data.extend(chunk)
                            if len(data) > 10 * 1024**2:
                                raise ValueError("单张参考图不能超过10 MiB")
                        asset = self.assets.create(self.store.owner, str(entry.get("filename") or "reference.jpg"),
                                                   response.headers.get("content-type", "").split(";")[0], bytes(data))
                        assets.append(asset["id"])
                except httpx.HTTPError:
                    # 文件地址含短期签名，不进入错误日志。
                    raise ValueError("参考图片下载失败，请重新上传后重试") from None
                except SyntaxError:
                    raise ValueError("参考图片文件损坏，请重新上传有效图片") from None
        return assets

    async def reference_action(self, payload):
        operation = payload.get("operation")
        if operation == "列出参考版本":
            result = [{k: row.get(k) for k in ("id", "status", "style", "season", "source", "summary", "rules", "version")}
                      for row in self.store.records("references")]
            return self.completed_job({"references": result})
        if operation == "确认规则入库":
            draft = self.store.get("references", payload.get("reference_id"))
            if payload.get("confirm") is not True:
                raise ValueError("请明确勾选人工确认规则")
            if draft["status"] != "draft_ready":
                raise ValueError("参考草稿尚未生成完成")
            rules = draft["rules"]
            if str(payload.get("rules_text") or "").strip():
                rules = [{"id": "R"+str(i+1), "criterion": line.strip(), "required": True, "image_labels": []}
                         for i, line in enumerate(str(payload["rules_text"]).splitlines()) if line.strip()]
            if not rules or not any(rule["required"] for rule in rules) or len({r["id"] for r in rules}) != len(rules):
                raise ValueError("参考规则必须具有唯一编号，且至少包含一条必需特征")
            approved = {**draft, "id": str(uuid.uuid4()), "status": "approved", "rules": rules,
                        "draft_id": draft["id"], "version": digest({"assets": draft["assets"], "rules": rules}), "approved_at": now()}
            self.store.put("references", approved)
            return self.completed_job({"reference_id": approved["id"], "version": approved["version"], "rules": rules})
        if operation != "生成参考草稿":
            raise ValueError("请选择参考库操作")
        if payload.get("known_genuine") is not True or not str(payload.get("style") or "").strip() or not str(payload.get("source") or "").strip():
            raise ValueError("请填写款式及来源说明，并确认图片为已确认正品")
        assets = await self.ingest_files(payload.get("files"))
        ref = self.store.put("references", {"id": str(uuid.uuid4()), "status": "draft_pending", "assets": assets,
            "style": str(payload["style"])[:300], "season": str(payload.get("season") or "")[:100],
            "source": str(payload["source"])[:2000], "rules": [], "summary": "", "created_at": now()})
        job = self.store.put("jobs", {"id": str(uuid.uuid4()), "status": "queued", "phase": "reference",
                                      "reference_id": ref["id"], "error": "", "result": None})
        self.spawn("job:" + job["id"], self.extract_reference(job, ref, self.source.model()))
        return job

    def completed_job(self, result):
        return self.store.put("jobs", {"id": str(uuid.uuid4()), "status": "completed", "error": "", "result": result})

    async def extract_reference(self, job, ref, model):
        try:
            self.store.update("jobs", job["id"], lambda value: value.update(status="running"))
            paths = [self.assets.resolve_model(self.store.owner, asset) for asset in ref["assets"]]
            result = await self.analyzer.reference_rules(paths, {k: ref[k] for k in ("style", "season", "source")}, model, lambda: None)
            self.store.update("references", ref["id"], lambda value: value.update(status="draft_ready", **result, model=model))
            self.store.update("jobs", job["id"], lambda value: value.update(status="completed", result={"draft_id": ref["id"], **result, "requires_confirmation": True}))
        except asyncio.CancelledError:
            self.store.update("jobs", job["id"], lambda value: value.update(status="interrupted", error="服务中断，请重新生成参考草稿"))
            raise
        except Exception:
            logger.exception("参考规则草稿生成失败")
            self.store.update("jobs", job["id"], lambda value: value.update(status="failed", error="参考草稿生成失败，原图保留，可重新提交"))
        finally:
            self.events.setdefault(job["id"], asyncio.Event()).set()
