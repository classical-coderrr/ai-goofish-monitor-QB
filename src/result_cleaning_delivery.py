"""报表附件发送。持久记录发送意图，网络结果未知时不自动重发。"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import uuid
from urllib.parse import parse_qs, urlsplit

import httpx

from src import result_cleaning as cleaning
from src import result_cleaning_reports as reports

logger = logging.getLogger(__name__)
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class DeliveryFailure(Exception):
    def __init__(self, message: str, *, unknown=False, retryable=False):
        super().__init__(message)
        self.unknown = unknown
        self.retryable = retryable


async def post(client, url: str, *, platform: str, message=False, **kwargs) -> dict:
    """只对明确拒绝/限流进行消息重试；不记录可能含密钥的 URL 或响应正文。"""
    try:
        response = await client.post(url, **kwargs)
        if response.status_code == 429:
            raise DeliveryFailure("平台限流", retryable=True)
        if response.status_code >= 500:
            raise DeliveryFailure("平台服务异常，发送结果需核查" if message else "平台上传暂不可用",
                                  unknown=message, retryable=not message)
        if not response.is_success:
            raise DeliveryFailure(f"平台请求被拒绝（HTTP {response.status_code}）")
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("invalid response")
        code = payload.get("errcode" if platform == "wecom" else "code")
        if code != 0:
            if code is None:
                raise ValueError("missing result code")
            retryable = code in {45009, 45011, -1, 99991400, 99991401}
            raise DeliveryFailure(f"平台拒绝请求（错误码 {code}），请检查配置或权限", retryable=retryable)
        return payload
    except DeliveryFailure:
        raise
    except (httpx.RequestError, ValueError, TypeError):
        raise DeliveryFailure("发送结果未知，请到目标平台核查" if message else "平台连接或上传响应异常",
                              unknown=message, retryable=not message) from None


async def retry(action):
    for attempt in range(3):
        try:
            return await action()
        except DeliveryFailure as exc:
            if exc.unknown or not exc.retryable or attempt == 2:
                raise
            await asyncio.sleep(0.5 * (attempt + 1))


async def send_file(client, owner: str, batch_id: str, descriptor: dict, channel: str, settings, token: str = ""):
    path, filename = await asyncio.to_thread(reports.download_path, owner, batch_id, descriptor["category"])
    maximum = (20 if channel == "wecom" else 30) * 1024 * 1024
    if path.stat().st_size > maximum:
        raise DeliveryFailure(f"文件超过平台 {maximum // (1024 * 1024)} MiB 附件上限，请在项目内下载")
    if channel == "wecom":
        url = await asyncio.to_thread(reports.wecom_url, owner, settings.wecom)
        key = parse_qs(urlsplit(url).query)["key"][0]

        async def upload():
            with path.open("rb") as stream:
                return await post(client, "https://qyapi.weixin.qq.com/cgi-bin/webhook/upload_media",
                                  platform="wecom", params={"key": key, "type": "file"},
                                  files={"media": (filename, stream, MIME)})
        payload = await retry(upload)
        media_id = payload.get("media_id")
        if not media_id:
            raise DeliveryFailure("上传响应缺少附件编号")

        async def send():
            return await post(client, url, platform="wecom", message=True,
                              json={"msgtype": "file", "file": {"media_id": media_id}})
        await retry(send)
    else:
        headers = {"Authorization": f"Bearer {token}"}

        async def upload():
            with path.open("rb") as stream:
                return await post(client, "https://open.feishu.cn/open-apis/im/v1/files", platform="feishu",
                                  headers=headers, data={"file_type": "xls", "file_name": filename},
                                  files={"file": (filename, stream, MIME)})
        payload = await retry(upload)
        file_key = (payload.get("data") or {}).get("file_key")
        if not file_key:
            raise DeliveryFailure("上传响应缺少附件编号")
        message_id = str(uuid.uuid5(uuid.UUID(batch_id), "feishu:" + descriptor["category"]))

        async def send():
            return await post(client, "https://open.feishu.cn/open-apis/im/v1/messages", platform="feishu", message=True,
                              headers=headers, params={"receive_id_type": settings.feishu.receive_id_type},
                              json={"receive_id": settings.feishu.receive_id, "msg_type": "file",
                                    "content": json.dumps({"file_key": file_key}), "uuid": message_id})
        await retry(send)


async def send_batch(owner: str, batch_id: str, settings: cleaning.DeliverySettings) -> dict:
    batch = await asyncio.to_thread(reports.get_batch, owner, batch_id)
    channels = copy.deepcopy(batch.get("channels") or {})
    enabled = [name for name in ("wecom", "feishu") if getattr(settings, name).enabled]
    if not enabled:
        raise ValueError("没有启用报表渠道")
    for channel in enabled:
        channels[channel] = {item["category"]: {"status": "pending", "error": ""} for item in batch["files"]}
    await asyncio.to_thread(reports.patch_batch, owner, batch_id, status="sending", channels=channels)
    async with httpx.AsyncClient(timeout=httpx.Timeout(90, connect=15), follow_redirects=False) as client:
        for channel in enabled:
            token, channel_error = "", None
            if channel == "feishu":
                try:
                    async def auth():
                        return await post(client, "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
                                          platform="feishu", json={"app_id": settings.feishu.app_id, "app_secret": settings.feishu.app_secret})
                    payload = await retry(auth)
                    token = payload.get("tenant_access_token") or ""
                    if not token:
                        raise DeliveryFailure("飞书授权响应缺少访问令牌")
                except DeliveryFailure as exc:
                    channel_error = exc
            for descriptor in batch["files"]:
                target = channels[channel][descriptor["category"]]
                target["status"] = "sending"
                await asyncio.to_thread(reports.patch_batch, owner, batch_id, channels=channels)
                try:
                    if channel_error:
                        raise channel_error
                    await send_file(client, owner, batch_id, descriptor, channel, settings, token)
                    target.update(status="success", error="")
                except DeliveryFailure as exc:
                    target.update(status="unknown" if exc.unknown else "failed", error=str(exc))
                    logger.warning("报表附件发送未成功", extra={"channel": channel, "status": target["status"]})
                except Exception as exc:
                    # 意图已落盘后出现未分类异常，保守视为未知，避免重复通知。
                    target.update(status="unknown", error="发送过程异常，请到目标平台核查")
                    logger.error("报表附件发送异常", extra={"channel": channel, "error_type": type(exc).__name__})
                await asyncio.to_thread(reports.patch_batch, owner, batch_id, channels=channels)
    statuses = [item["status"] for group in channels.values() for item in group.values()]
    status = "sent" if all(value == "success" for value in statuses) else "unknown" if "unknown" in statuses else "partial" if "success" in statuses else "failed"
    return await asyncio.to_thread(reports.patch_batch, owner, batch_id, status=status, channels=channels)
