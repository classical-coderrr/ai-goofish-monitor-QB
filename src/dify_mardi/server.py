"""独立本机 HTTP 服务；不导入或重启监控项目 Web 服务。"""

from __future__ import annotations

import logging
import asyncio
import time
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from filelock import FileLock

from .common import PROJECT, authorize, identity, load_settings, logger
from .engine import Engine
from .report_page import PAGE
from .reports import LABELS, download_url, signature as sign, verify_download
from .source import Source
from .streaming import StreamManager


def create_app(settings=None, engine=None, stream_manager=None):
    settings = settings or load_settings()
    engine = engine or Engine(settings, Source(settings["owner_id"]))
    stream = stream_manager or (StreamManager(engine) if hasattr(engine.source, "engine") else None)

    @asynccontextmanager
    async def lifespan(app):
        lock = FileLock(str(engine.store.root / "service.lock"), timeout=0)
        with lock:
            engine.recover()
            if stream:
                stream.start_worker()
            yield
            if stream:
                await stream.shutdown()
            await engine.close()
        engine.source.engine.dispose() if hasattr(engine.source, "engine") else None

    app = FastAPI(title="Mardi 卫衣 Dify 连接服务", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine = engine

    async def delivery(result):
        batch_id = result["batch_id"]
        if result["status"] == "completed":
            report = await asyncio.to_thread(engine.ensure_excel, batch_id)
            result["report_error"] = engine.batch(batch_id).get("report_error", "")
            if report:
                result["export_id"] = report["export_id"]
                result["download_url"] = download_url(settings["token"], report["export_id"])
        result["done"] = result["status"] not in {"queued", "running"}
        expires = int(time.time()) + 3600
        result["report_url"] = f"http://127.0.0.1:18081/report/{batch_id}?expires={expires}&signature={sign(settings['token'], 'report:' + batch_id, expires)}"
        c = result["counts"]
        status = {"queued": "排队中", "running": "分析中", "completed": "分析完成", "cancelled": "已取消", "paused": "已暂停"}.get(result["status"], result["status"])
        mode = "图片条件筛选（非正品鉴定）" if result.get("authenticity_mode") == "visual_rules" else "正品参考比对"
        result["summary"] = (f"{status}：完成 {c['processed']}/{c['total']}；通过 {c['pass']}、排除 {c['exclude']}、待复核 {c['review']}。\n"
                             f"批次编号：{batch_id}\n正品判定方式：{mode}\n")
        if result.get("download_url"):
            result["summary"] += "\n[下载 Excel（含全部结果及三个分类页）](" + result["download_url"] + ")\n"
        elif result.get("report_error"):
            result["summary"] += result["report_error"] + "\n"
        elif not result["done"]:
            result["summary"] += "后台会继续分析并自动生成 Excel，无需重新创建批次。\n"
        result["summary"] += "\n[打开报表与自动更新进度](" + result["report_url"] + ")（链接1小时有效）"
        result["items"] = [{key: row.get(key, "") for key in ("item_id", "title", "decision", "reason", "error")} for row in result["items"]]
        return result

    @app.middleware("http")
    async def boundary(request: Request, call_next):
        try:
            if request.url.path.startswith("/v1/"):
                authorize(request.headers.get("Authorization"), settings["token"])
            if int(request.headers.get("content-length", "0")) > 2 * 1024**2:
                return JSONResponse({"error": "请求资料超过2 MiB"}, status_code=413)
            return await call_next(request)
        except PermissionError as error:
            return JSONResponse({"error": str(error)}, status_code=403)
        except FileNotFoundError as error:
            return JSONResponse({"error": str(error)}, status_code=404)
        except ValueError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        except RuntimeError as error:
            logger.warning("Mardi操作暂不可用：%s", str(error))
            return JSONResponse({"error": str(error)}, status_code=503)
        except Exception:
            logger.exception("Mardi HTTP 请求失败")
            return JSONResponse({"error": "本机工作流服务错误，请查看连接日志"}, status_code=500)

    @app.get("/health")
    async def health():
        return {"ready": True, "service": "dify-mardi", "version": 1}

    def streaming():
        if stream is None:
            raise ValueError("当前环境未启用持续筛选")
        return stream

    @app.get("/v1/stream/workflows")
    async def workflows():
        return {"items": await asyncio.to_thread(streaming().catalog.list)}

    @app.post("/v1/stream/start")
    async def stream_start(payload: dict):
        run = await asyncio.to_thread(streaming().start, payload["task_id"], payload["request_id"])
        return {"session_id": run["id"], "status": run["status"]}

    @app.post("/v1/stream/sessions/{run_id}/action")
    async def stream_action(run_id: str, payload: dict):
        manager = streaming()
        if payload["operation"] == "opened":
            await asyncio.to_thread(manager.opened, run_id, payload["pid"])
        elif payload["operation"] == "close":
            await asyncio.to_thread(manager.close_run, run_id, payload.get("reason", "采集结束"), payload.get("failed", False))
        elif payload["operation"] == "resume":
            await asyncio.to_thread(manager.resume, run_id)
        elif payload["operation"] == "end_as_review":
            await asyncio.to_thread(manager.end_as_review, run_id)
        elif payload["operation"] == "retry_export":
            if manager.run(run_id)["status"] != "export_failed":
                raise ValueError("该会话没有需要重试的报表")
            await manager.export_run(run_id)
        else:
            raise ValueError("不支持的会话操作")
        return manager.report(manager.run(run_id))

    @app.get("/v1/stream/reports")
    async def stream_reports(task_name: str = "", date_from: str = "", date_to: str = ""):
        manager = streaming()
        runs = await asyncio.to_thread(manager.list_runs, task_name, date_from, date_to)
        reports = [manager.report(run) for run in runs]
        labels = {"collecting": "采集中", "draining": "正在处理剩余商品", "paused": "已暂停", "exporting": "正在生成Excel",
                  "export_failed": "报表生成失败", "completed": "已完成", "start_failed": "采集启动失败"}
        summaries = []
        for row in reports:
            c = row["counts"]
            from zoneinfo import ZoneInfo
            local_time = lambda value: Source.date(value).astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
            period = local_time(row["created_at"]) + (" 至 " + local_time(row["closed_at"]) if row["closed_at"] else "")
            summary = row["task_name"] + " · " + period + "\n\n"
            summary += f"通过：{c['pass']} 件\n\n未通过：{c['exclude']} 件\n\n待复核：{c['review']} 件"
            summary += "\n\n[下载 Excel](" + row["download_url"] + ")" if row.get("download_url") else "\n\n" + labels.get(row["status"], row["status"]) + ("：" + row["error"] if row["error"] else "")
            if row["status"] in {"paused", "export_failed"}:
                summary += "\n\n恢复或重试用会话编号：" + row["id"]
            summaries.append(summary)
        return {"items": reports, "summary": "\n\n---\n\n".join(summaries) or "还没有监控任务的筛选会话。"}

    @app.get("/v1/stream/sessions/{run_id}")
    async def stream_session(run_id: str):
        manager = streaming()
        return await asyncio.to_thread(lambda: manager.report(manager.run(identity(run_id))))

    @app.post("/v1/mardi/batches/action")
    async def batch_action(payload: dict):
        operation = payload.get("operation")
        if operation == "开始分析":
            result = engine.status(engine.create_batch(payload)["id"])
        elif operation == "查询进度":
            result = engine.status(payload.get("batch_id"))
        elif operation == "取消批次":
            result = engine.cancel(payload.get("batch_id"))
        elif operation == "恢复批次":
            result = engine.resume(payload.get("batch_id"))
        else:
            raise ValueError("请选择有效的批次操作")
        return await delivery(result)

    @app.get("/v1/mardi/batches/{batch_id}/wait")
    async def batch_wait(batch_id: str, wait: int = Query(0, ge=0, le=20)):
        result = await engine.batch_wait(identity(batch_id), wait)
        return JSONResponse({"done": result["status"] not in {"queued", "running"}, "status": result["status"], "counts": result["counts"]})

    @app.get("/v1/mardi/batches/{batch_id}/result")
    async def batch_result(batch_id: str):
        return await delivery(engine.status(identity(batch_id)))

    def check_report(batch_id, expires, signature):
        batch_id = identity(batch_id)
        verify_download(settings["token"], "report:" + batch_id, expires, signature)
        engine.batch(batch_id)
        return batch_id

    @app.get("/report/{batch_id}")
    async def report_page(batch_id: str, expires: int, signature: str):
        check_report(batch_id, expires, signature)
        return HTMLResponse(PAGE, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @app.get("/report/{batch_id}/status")
    async def report_status(batch_id: str, expires: int, signature: str):
        batch_id = check_report(batch_id, expires, signature)
        return JSONResponse(await delivery(engine.status(batch_id)), headers={"Cache-Control": "no-store"})

    @app.get("/v1/mardi/items/context")
    async def context(batch_id: str, item_id: str):
        return engine.context(batch_id, item_id)

    @app.post("/v1/mardi/phases")
    async def phase(payload: dict):
        job = engine.start_phase(payload.get("batch_id"), payload.get("item_id"), payload.get("phase"), payload.get("prompt", ""))
        return {"job_id": job["id"]}

    @app.get("/v1/mardi/jobs/{job_id}")
    async def job(job_id: str, wait: int = Query(0, ge=0, le=20)):
        return await engine.job_status(identity(job_id), wait)

    @app.post("/v1/mardi/items/finish")
    async def finish(payload: dict):
        result = engine.finish(payload.get("batch_id"), payload.get("item_id"))
        result["summary"] = LABELS[result["decision"]] + "：" + result["reason"]
        return result

    @app.post("/v1/mardi/references/action")
    async def references(payload: dict):
        job = await engine.reference_action(payload)
        return {"job_id": job["id"]}

    @app.post("/v1/mardi/exports")
    async def exports(payload: dict):
        result = await asyncio.to_thread(engine.export, payload.get("batch_id"), payload.get("format", "Excel"))
        result["summary"] = "报表已生成（链接1小时有效）：\n" + result["download_url"]
        return result

    @app.post("/v1/mardi/exports/query")
    async def export_query(payload: dict):
        operation = payload.get("operation") or "查看最近10轮"
        if payload.get("batch_id") or operation == "按旧批次导出":
            return await exports(payload)
        if operation != "查看最近10轮":
            action_name = {"恢复暂停会话": "resume", "重试Excel": "retry_export", "结束剩余并标为待复核": "end_as_review"}.get(operation)
            if not action_name:
                raise ValueError("结果操作无效")
            await stream_action(identity(payload.get("session_id")), {"operation": action_name})
        return await stream_reports(payload.get("task_name", ""), payload.get("date_from", ""), payload.get("date_to", ""))

    @app.get("/download/{export_id}")
    async def download(export_id: str, expires: int, signature: str):
        export_id = identity(export_id)
        verify_download(settings["token"], export_id, expires, signature)
        record = engine.store.get("exports", export_id)
        path = engine.store.path("exports", export_id, ".data." + record["extension"])
        if not path.is_file():
            raise FileNotFoundError("导出文件不存在")
        return FileResponse(path, filename=record["filename"])

    return app


def main():
    import uvicorn
    load_dotenv(PROJECT / ".env", override=False)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(create_app(), host="127.0.0.1", port=18081, access_log=False)


if __name__ == "__main__":
    main()
