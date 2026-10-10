"""Private, user-scoped image attachments for prompt workflow runs."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from filelock import FileLock
from PIL import Image, ImageOps, UnidentifiedImageError

from src.file_safety import UnsafeFilePathError, check_scoped_path
from src.prompt_workflow import WorkflowError, WorkflowStoreError

logger = logging.getLogger(__name__)
MAX_IMAGES_PER_RUN = 3
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 50_000_000
MAX_MODEL_EDGE = 2048
FORMATS = {
    "JPEG": ("image/jpeg", {".jpg", ".jpeg"}),
    "PNG": ("image/png", {".png"}),
    "WEBP": ("image/webp", {".webp"}),
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _safe_filename(name: str) -> str:
    base = Path(str(name or "image")).name.replace("\\", "_").replace("/", "_")
    base = re.sub(r"[^\w.() -]", "_", base, flags=re.UNICODE).strip(" .")
    return (base or "image")[:120]


class WorkflowAssetStore:
    def __init__(self, root: Path):
        self.root = Path(root).absolute()

    def _directory(self, owner: str, identity: str | None = None) -> Path:
        if not isinstance(owner, str) or not owner:
            raise WorkflowError("图片附件作用域无效。")
        scope = hashlib.sha256(owner.encode("utf-8")).hexdigest()
        path = self.root / "assets" / scope
        if identity is not None:
            try:
                identity = str(uuid.UUID(identity))
            except (ValueError, TypeError, AttributeError) as exc:
                raise WorkflowError("图片附件编号无效。") from exc
            path /= identity
        check_scoped_path(path, self.root.parent, directory=True)
        return path

    def _atomic_write(self, path: Path, content: bytes | str) -> None:
        temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".pending")
        try:
            check_scoped_path(temporary, self.root.parent)
            if isinstance(content, bytes):
                with temporary.open("xb") as target:
                    target.write(content)
                    target.flush()
                    os.fsync(target.fileno())
            else:
                with temporary.open("x", encoding="utf-8", newline="\n") as target:
                    target.write(content)
                    target.flush()
                    os.fsync(target.fileno())
            check_scoped_path(path, self.root.parent)
            os.replace(temporary, path)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                logger.warning("工作流图片临时文件清理失败", extra={"event": "workflow_attachment_temp_cleanup_failed"})

    @staticmethod
    def _decode(data: bytes, filename: str, claimed_type: str | None):
        if not data or len(data) > MAX_UPLOAD_BYTES:
            raise WorkflowError("图片不能为空，且每张不能超过10 MiB。")
        extension = Path(_safe_filename(filename)).suffix.lower()
        try:
            with Image.open(io.BytesIO(data)) as probe:
                image_format = str(probe.format or "").upper()
                if image_format not in FORMATS:
                    raise WorkflowError("只支持静态JPEG、PNG或WebP图片。")
                width, height = probe.size
                if width < 1 or height < 1 or width * height > MAX_PIXELS:
                    raise WorkflowError("图片解码像素不能超过5000万。")
                if getattr(probe, "n_frames", 1) != 1:
                    raise WorkflowError("暂不支持动图，请上传静态图片。")
                mime, extensions = FORMATS[image_format]
                if extension and extension not in extensions:
                    raise WorkflowError("图片扩展名与实际文件格式不匹配。")
                if claimed_type and claimed_type not in {mime, "application/octet-stream"}:
                    raise WorkflowError("图片声明类型与实际文件格式不匹配。")
                probe.verify()
            with Image.open(io.BytesIO(data)) as source:
                source.load()
                image = ImageOps.exif_transpose(source)
                model = image.copy()
            model_width, model_height = model.size
            if max(model.size) > MAX_MODEL_EDGE:
                model.thumbnail((MAX_MODEL_EDGE, MAX_MODEL_EDGE), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            save_options = {}
            if image_format == "JPEG":
                if model.mode not in {"RGB", "L"}:
                    model = model.convert("RGB")
                save_options = {"quality": 88, "optimize": True}
            elif image_format == "PNG":
                if model.mode not in {"RGB", "RGBA", "L", "LA", "P"}:
                    model = model.convert("RGBA" if "A" in model.getbands() else "RGB")
                save_options = {"optimize": True}
            else:
                if model.mode not in {"RGB", "RGBA"}:
                    model = model.convert("RGBA" if "A" in model.getbands() else "RGB")
                save_options = {"quality": 88, "method": 4}
            model.save(output, format=image_format, **save_options)
            model_data = output.getvalue()
            if len(model_data) > MAX_UPLOAD_BYTES:
                raise WorkflowError("处理后的模型图片仍超过10 MiB，请压缩后重试。")
            return {
                "format": image_format, "mime_type": mime, "original_size": [width, height],
                "model_size": list(model.size), "model_data": model_data,
                "transformation": "EXIF方向校正；最长边缩放至2048像素以内；模型副本不含EXIF元数据。",
            }
        except WorkflowError:
            raise
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
            raise WorkflowError("图片无法安全解码，请检查文件是否损坏。") from exc

    def create(self, owner: str, filename: str, claimed_type: str | None, data: bytes) -> dict:
        parsed = self._decode(data, filename, claimed_type)
        identity = str(uuid.uuid4())
        directory = self._directory(owner, identity)
        directory.mkdir(parents=True, exist_ok=False)
        extension = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}[parsed["format"]]
        original_path = directory / ("original" + extension)
        model_path = directory / ("model" + extension)
        manifest_path = directory / "manifest.json"
        manifest = {
            "id": identity, "filename": _safe_filename(filename), "format": parsed["format"],
            "mime_type": parsed["mime_type"], "original_size": parsed["original_size"],
            "model_size": parsed["model_size"], "original_bytes": len(data),
            "model_bytes": len(parsed["model_data"]), "original_sha256": hashlib.sha256(data).hexdigest(),
            "model_sha256": hashlib.sha256(parsed["model_data"]).hexdigest(),
            "transformation": parsed["transformation"], "created_at": _now(),
        }
        try:
            for path, content in ((original_path, data), (model_path, parsed["model_data"])):
                check_scoped_path(path, self.root.parent)
                self._atomic_write(path, content)
            self._atomic_write(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2))
        except Exception as exc:
            for path in (original_path, model_path, manifest_path):
                try:
                    check_scoped_path(path, self.root.parent)
                    path.unlink(missing_ok=True)
                except (OSError, UnsafeFilePathError):
                    logger.warning("失败的工作流图片文件未能清理", extra={"event": "workflow_attachment_failed_write_cleanup_failed"})
            try:
                check_scoped_path(directory, self.root.parent, directory=True)
                directory.rmdir()
            except OSError:
                logger.warning("失败的工作流图片目录未能清理", extra={"event": "workflow_attachment_failed_directory_cleanup_failed"})
            logger.error("保存提示词工作流图片失败", extra={"event": "workflow_attachment_write_failed", "error_type": type(exc).__name__})
            raise WorkflowStoreError("图片保存失败，请检查工作流数据目录权限和磁盘空间。") from exc
        return manifest

    def get(self, owner: str, identity: str) -> tuple[dict, Path, Path]:
        directory = self._directory(owner, identity)
        manifest_path = check_scoped_path(directory / "manifest.json", self.root.parent)
        try:
            lock = check_scoped_path(directory / "attachment.lock", self.root.parent)
            with FileLock(str(lock), timeout=10):
                with manifest_path.open("r", encoding="utf-8") as source:
                    manifest = json.load(source)
                suffix = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}.get(manifest.get("format"))
                if not suffix or manifest.get("id") != str(uuid.UUID(identity)):
                    raise ValueError("manifest")
                original = check_scoped_path(directory / ("original" + suffix), self.root.parent)
                model = check_scoped_path(directory / ("model" + suffix), self.root.parent)
                if hashlib.sha256(model.read_bytes()).hexdigest() != manifest.get("model_sha256"):
                    raise ValueError("hash")
                if hashlib.sha256(original.read_bytes()).hexdigest() != manifest.get("original_sha256"):
                    raise ValueError("original hash")
            return manifest, original, model
        except FileNotFoundError:
            raise
        except (OSError, ValueError, UnicodeError, KeyError) as exc:
            logger.error("读取提示词工作流图片失败", extra={"event": "workflow_attachment_read_failed"})
            raise WorkflowStoreError("图片附件记录损坏或无法读取。") from exc

    def delete(self, owner: str, identity: str) -> None:
        manifest, original, model = self.get(owner, identity)
        directory = self._directory(owner, identity)
        lock = check_scoped_path(directory / "attachment.lock", self.root.parent)
        with FileLock(str(lock), timeout=10):
            for path in (original, model, check_scoped_path(directory / "manifest.json", self.root.parent)):
                path.unlink(missing_ok=False)
        directory.rmdir()

    def referenced(self, owner: str, identity: str) -> bool:
        for record in self._run_records(owner):
            if any(item.get("id") == identity for item in record.get("attachments", [])):
                return True
        return False

    def _run_records(self, owner: str):
        scope = hashlib.sha256(owner.encode("utf-8")).hexdigest()
        directory = self.root / scope / "runs"
        if not directory.exists():
            return []
        check_scoped_path(directory, self.root.parent, directory=True)
        results = []
        for path in directory.glob("*.json"):
            check_scoped_path(path, self.root.parent)
            try:
                with path.open("r", encoding="utf-8") as source:
                    results.append(json.load(source))
            except (OSError, ValueError, UnicodeError) as exc:
                logger.error("扫描工作流图片引用失败", extra={"event": "workflow_attachment_reference_scan_failed"})
                raise WorkflowStoreError("无法确认图片是否被历史记录引用。") from exc
        return results

    def resolve_model(self, owner: str, identity: str) -> Path:
        _, _, model = self.get(owner, identity)
        return model
