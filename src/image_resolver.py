"""Download trusted marketplace images to an analysis-scoped temporary directory."""

import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests

from src.config import IMAGE_DOWNLOAD_HEADERS


logger = logging.getLogger(__name__)

_ALLOWED_HOST_SUFFIXES = ("alicdn.com", "tbcdn.cn", "taobao.com")
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 3
_IMAGE_TYPES = {
    "image/jpeg": (".jpg", "jpeg"),
    "image/jpg": (".jpg", "jpeg"),
    "image/png": (".png", "png"),
    "image/webp": (".webp", "webp"),
}


class ImageDownloadError(Exception):
    """An image download failure with a safe, non-sensitive reason code."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass
class ResolvedImages:
    local_paths: list[str]
    failed_count: int = 0


class ImageResolver:
    def __init__(self, *, max_images: int, max_bytes: int, timeout_seconds: int):
        self.max_images = max_images
        self.max_bytes = max_bytes
        self.timeout_seconds = timeout_seconds

    async def resolve(self, image_urls: list[str], destination_dir: str) -> ResolvedImages:
        local_paths = []
        failed_count = 0
        output_dir = Path(destination_dir)

        for index, image_url in enumerate(image_urls[: self.max_images]):
            try:
                path = await asyncio.to_thread(
                    self._download_image,
                    image_url,
                    output_dir,
                    index,
                )
                local_paths.append(path)
            except ImageDownloadError as exc:
                failed_count += 1
                logger.warning(
                    "Codex 商品图片下载失败，已跳过",
                    extra={
                        "event": "codex_image_download_failed",
                        "image_index": index + 1,
                        "reason": exc.reason,
                    },
                )
            except Exception:
                failed_count += 1
                logger.error(
                    "Codex 商品图片下载遇到未预期错误，已跳过",
                    extra={
                        "event": "codex_image_download_unexpected_error",
                        "image_index": index + 1,
                    },
                )

        return ResolvedImages(local_paths=local_paths, failed_count=failed_count)

    def _download_image(self, image_url: str, output_dir: Path, index: int) -> str:
        current_url = self._validated_url(image_url)
        output_path = None
        temporary_path = None

        for redirect_count in range(_MAX_REDIRECTS + 1):
            response = None
            try:
                request_headers = dict(IMAGE_DOWNLOAD_HEADERS)
                request_headers["Accept"] = "image/jpeg,image/png,image/webp,*/*;q=0.8"
                response = requests.get(
                    current_url,
                    headers=request_headers,
                    timeout=(5, self.timeout_seconds),
                    stream=True,
                    allow_redirects=False,
                )

                if response.status_code in _REDIRECT_STATUSES:
                    location = response.headers.get("Location")
                    if not location or redirect_count >= _MAX_REDIRECTS:
                        raise ImageDownloadError("redirect_limit")
                    current_url = self._validated_url(urljoin(current_url, location))
                    continue

                if response.status_code < 200 or response.status_code >= 300:
                    raise ImageDownloadError("http_status")

                media_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                image_type = _IMAGE_TYPES.get(media_type)
                if image_type is None:
                    raise ImageDownloadError("unsupported_content_type")

                content_length = response.headers.get("Content-Length")
                if content_length:
                    try:
                        declared_length = int(content_length)
                    except ValueError as exc:
                        raise ImageDownloadError("invalid_content_length") from exc
                    if declared_length < 0 or declared_length > self.max_bytes:
                        raise ImageDownloadError("image_too_large")

                extension, expected_signature = image_type
                output_path = output_dir / f"image-{index + 1}{extension}"
                temporary_path = output_path.with_suffix(output_path.suffix + ".part")
                total_bytes = 0
                signature = bytearray()

                with temporary_path.open("wb") as image_file:
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        total_bytes += len(chunk)
                        if total_bytes > self.max_bytes:
                            raise ImageDownloadError("image_too_large")
                        if len(signature) < 12:
                            signature.extend(chunk[: 12 - len(signature)])
                        image_file.write(chunk)

                if total_bytes == 0 or not self._matches_signature(expected_signature, bytes(signature)):
                    raise ImageDownloadError("invalid_image_data")

                os.replace(temporary_path, output_path)
                temporary_path = None
                return str(output_path)
            except ImageDownloadError:
                raise
            except requests.RequestException as exc:
                raise ImageDownloadError("network_error") from exc
            except OSError as exc:
                raise ImageDownloadError("file_error") from exc
            finally:
                if response is not None:
                    response.close()
                if temporary_path is not None and temporary_path.exists():
                    try:
                        temporary_path.unlink()
                    except OSError:
                        logger.warning(
                            "未能移除 Codex 图片下载的部分文件",
                            extra={"event": "codex_image_partial_file_cleanup_failed"},
                        )

        raise ImageDownloadError("redirect_limit")

    @staticmethod
    def _validated_url(image_url: str) -> str:
        if not isinstance(image_url, str) or not image_url.strip():
            raise ImageDownloadError("invalid_url")

        candidate = image_url.strip()
        try:
            parsed = urlsplit(candidate)
            hostname = (parsed.hostname or "").rstrip(".").lower()
            port = parsed.port
        except ValueError as exc:
            raise ImageDownloadError("invalid_url") from exc

        if parsed.scheme.lower() not in {"http", "https"} or not hostname:
            raise ImageDownloadError("invalid_url")
        if parsed.username is not None or parsed.password is not None:
            raise ImageDownloadError("invalid_url")
        expected_port = 443 if parsed.scheme.lower() == "https" else 80
        if port not in {None, expected_port}:
            raise ImageDownloadError("invalid_port")
        if not any(
            hostname == suffix or hostname.endswith(f".{suffix}")
            for suffix in _ALLOWED_HOST_SUFFIXES
        ):
            raise ImageDownloadError("untrusted_host")

        return candidate

    @staticmethod
    def _matches_signature(expected_signature: str, content: bytes) -> bool:
        if expected_signature == "jpeg":
            return content.startswith(b"\xff\xd8\xff")
        if expected_signature == "png":
            return content.startswith(b"\x89PNG\r\n\x1a\n")
        if expected_signature == "webp":
            return content[:4] == b"RIFF" and content[8:12] == b"WEBP"
        return False
