"""项目内管理工作流绑定、环境与整轮报表交付；提示词仍在 Dify。"""

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
import httpx

from src.dify_mardi import integration
from src.dify_mardi.common import CREDENTIALS, identity, load_settings, logger
from src.web.auth import has_category
from src.web.user_manager import get_current_user_required

router = APIRouter(prefix="/api/dify-workflows")


def report_owner(user):
    if not (has_category(user, "tasks") or has_category(user, "results")):
        raise HTTPException(status_code=403, detail="没有筛选报表访问权限")
    return str(user.get("user_id") or user.get("id"))


def public_report(row):
    # 页面只接收项目内的下载入口，连接令牌和临时签名不进入页面状态。
    result = {key: row.get(key) for key in ("id", "task_id", "task_name", "status", "created_at", "closed_at", "error", "counts")}
    if row.get("download_url") and row.get("status") == "completed":
        result["download_url"] = "/api/dify-workflows/sessions/" + identity(row["id"]) + "/excel"
    return result


@router.get("/reports")
async def reports(user=Depends(get_current_user_required)):
    user_owner = report_owner(user)
    try:
        if not CREDENTIALS.is_file():
            return {"enabled": False, "owner_id": user_owner, "items": []}
        settings = load_settings()
        if settings["owner_id"] != user_owner or not settings.get("streaming_enabled"):
            return {"enabled": False, "owner_id": user_owner, "items": []}
        data = await integration.request(user_owner, "stream/reports")
        return {"enabled": True, "owner_id": user_owner, "items": [public_report(row) for row in data["items"]]}
    except Exception as error:
        logger.exception("获取自动筛选报表失败")
        raise HTTPException(status_code=503, detail="自动筛选连接暂不可用，恢复后会继续更新报表") from error


@router.get("/sessions/{run_id}/excel")
async def excel(run_id: str, user=Depends(get_current_user_required)):
    user_owner = report_owner(user)
    try:
        row = await integration.request(user_owner, "stream/sessions/" + identity(run_id))
        if row.get("status") != "completed" or not row.get("download_url"):
            raise HTTPException(status_code=409, detail="本轮仍在处理，Excel完成后会自动下载")
        from urllib.parse import urlsplit
        url = row["download_url"]
        parsed = urlsplit(url)
        if parsed.scheme != "http" or parsed.netloc != "127.0.0.1:18081" or not parsed.path.startswith("/download/"):
            raise ValueError("报表下载地址无效")
        # 直接返回同站附件，避免浏览器阻止无手势的跨端口跳转下载。
        client = httpx.AsyncClient(trust_env=False, timeout=120)
        response = None
        try:
            response = await client.send(client.build_request("GET", url), stream=True)
            if response.status_code != 200:
                raise RuntimeError("连接服务未返回有效报表")
        except Exception:
            if response is not None:
                await response.aclose()
            await client.aclose()
            raise

        async def attachment():
            try:
                async for chunk in response.aiter_bytes():
                    yield chunk
            except Exception:
                logger.exception("整轮筛选报表传输中断")
                raise
            finally:
                await response.aclose()
                await client.aclose()

        headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                   "Content-Disposition": response.headers.get("content-disposition", 'attachment; filename="workflow.xlsx"')}
        return StreamingResponse(attachment(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers=headers)
    except HTTPException:
        raise
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from None
    except (ValueError, FileNotFoundError) as error:
        raise HTTPException(status_code=404, detail="报表不存在或无权访问") from error
    except Exception as error:
        logger.exception("下载整轮筛选报表失败")
        raise HTTPException(status_code=503, detail="报表下载暂不可用，请稍后点击下载Excel重试") from error


def owner(user):
    if not has_category(user, "tasks"):
        raise HTTPException(status_code=403, detail="没有任务配置权限")
    return str(user.get("user_id") or user.get("id"))


@router.get("")
async def catalog(user=Depends(get_current_user_required)):
    try:
        return await integration.request(owner(user), "stream/workflows")
    except (PermissionError, RuntimeError, OSError) as error:
        raise HTTPException(status_code=503, detail=str(error)) from None


@router.get("/runtime")
async def runtime(user=Depends(get_current_user_required)):
    user_owner = owner(user)
    try:
        await integration.request(user_owner, "stream/workflows")
        return {"status": "ready", "error": ""}
    except Exception:
        return {**integration.runtime_state, "error": integration.runtime_state.get("error") or "Dify连接服务未就绪"}


@router.post("/runtime/retry")
async def retry(user=Depends(get_current_user_required)):
    owner(user)
    await integration.startup()
    return integration.runtime_state


@router.post("/sessions/{run_id}/resume")
async def resume(run_id: str, user=Depends(get_current_user_required)):
    from src.dify_mardi.common import identity
    try:
        return await integration.request(owner(user), "stream/sessions/" + identity(run_id) + "/action", {"operation": "resume"})
    except (ValueError, RuntimeError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
