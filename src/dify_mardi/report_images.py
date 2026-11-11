"""复用可信商城下载器，将快照图片排成可离线查看的 Excel 缩略图。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import math
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError
from openpyxl.drawing.image import Image as ExcelImage
from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, OneCellAnchor
from openpyxl.drawing.xdr import XDRPositiveSize2D
from openpyxl.styles import Alignment
from openpyxl.utils.units import pixels_to_EMU, pixels_to_points

from src.image_resolver import ImageDownloadError, ImageResolver

from .analysis import WorkDirectory
from .common import logger

MAX_IMAGES = 30
TILE = 168
GAP = 8
MAX_HEIGHT = 488


def _thumbnail(resolver, url, directory, index):
    path = None
    try:
        path = resolver._download_image(url, directory, index)
        with Image.open(path) as original:
            if original.width * original.height > 20_000_000:
                raise ValueError("图片像素过大")
            original.draft("RGB", (TILE * 2, TILE * 2))
            with ImageOps.exif_transpose(original) as oriented:
                oriented.thumbnail((TILE, TILE), Image.Resampling.LANCZOS)
                rgba = oriented.convert("RGBA")
                background = Image.new("RGB", rgba.size, "white")
                try:
                    background.paste(rgba, mask=rgba.getchannel("A"))
                    with BytesIO() as stream:
                        background.save(stream, "PNG")
                        return stream.getvalue(), ""
                finally:
                    rgba.close()
                    background.close()
    except ImageDownloadError as error:
        reason = {"untrusted_host": "图片地址不受信任", "network_error": "图片下载超时或网络失败",
                  "image_too_large": "图片超过10 MiB", "unsupported_content_type": "图片格式不支持"}.get(error.reason, "图片下载失败")
        logger.warning("Mardi 报表图片下载失败：%s", error.reason)
        return None, reason
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        logger.warning("Mardi 报表图片无法解码或尺寸超限")
        return None, "图片损坏或尺寸过大"
    except Exception:
        logger.exception("Mardi 报表图片处理失败")
        return None, "图片处理失败"
    finally:
        if path is not None:
            try:
                Path(path).unlink()
            except OSError:
                logger.warning("Mardi 报表自有下载中间件清理失败")


def prepare(items):
    """每个地址只下载一次，限制并发；不接收本地路径，不改动商品和筛选结果。"""
    urls = list(dict.fromkeys(url for item in items for url in item["images"][:MAX_IMAGES]))
    if not urls:
        return {item["item_id"]: (None, 0, 0, "暂无商品图片") for item in items}
    work = WorkDirectory()
    try:
        resolver = ImageResolver(max_images=MAX_IMAGES, max_bytes=10 * 1024**2, timeout_seconds=8)
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="mardi-excel") as pool:
            futures = {url: pool.submit(_thumbnail, resolver, url, work.path, index) for index, url in enumerate(urls)}
            thumbnails = {url: future.result() for url, future in futures.items()}
        return {item["item_id"]: _gallery(item["images"], thumbnails) for item in items}
    finally:
        work.cleanup()


def _gallery(urls, thumbnails):
    pictures, failures = [], []
    for url in urls[:MAX_IMAGES]:
        picture, reason = thumbnails[url]
        if picture:
            pictures.append(picture)
        else:
            failures.append(reason)
    label = f"{len(pictures)} 张图片" if pictures else "暂无商品图片" if not urls else "图片加载失败"
    if failures:
        label += f"；{len(failures)} 张加载失败（{'、'.join(dict.fromkeys(failures))}）"
    if len(urls) > MAX_IMAGES:
        label += f"；仅展示前 {MAX_IMAGES} 张"
    if not pictures:
        return None, 0, 0, label
    columns = min(3, len(pictures))
    row_count = math.ceil(len(pictures) / columns)
    tile = min(TILE, (MAX_HEIGHT - GAP * (row_count + 1)) // row_count)
    width, height = columns * (tile + GAP) + GAP, row_count * (tile + GAP) + GAP
    with Image.new("RGB", (width, height), "white") as gallery:
        for index, data in enumerate(pictures):
            with Image.open(BytesIO(data)) as picture:
                picture.thumbnail((tile, tile), Image.Resampling.LANCZOS)
                left = GAP + (index % columns) * (tile + GAP) + (tile - picture.width) // 2
                top = GAP + (index // columns) * (tile + GAP) + (tile - picture.height) // 2
                gallery.paste(picture, (left, top))
        with BytesIO() as stream:
            gallery.save(stream, "JPEG", quality=90)
            return stream.getvalue(), width, height, label


def embed(sheet, row, gallery):
    data, width, height, label = gallery
    cell = sheet.cell(row, 6, label)
    cell.alignment = Alignment(vertical="top", wrap_text=True)
    # 留出状态说明，且总高度低于 Excel 单行 409 磅上限。
    sheet.row_dimensions[row].height = pixels_to_points(height + 48) if data else 54
    if data:
        picture = ExcelImage(BytesIO(data))
        picture.anchor = OneCellAnchor(
            _from=AnchorMarker(col=5, row=row - 1, colOff=pixels_to_EMU(6), rowOff=pixels_to_EMU(44)),
            ext=XDRPositiveSize2D(cx=pixels_to_EMU(width), cy=pixels_to_EMU(height)),
        )
        sheet.add_image(picture)
