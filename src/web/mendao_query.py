"""得物货号查询演示接口，沿用用户提供的全链路包接口约定。"""

import asyncio
import hashlib
import json
import os
import re
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from src.logging_config import get_logger
from src.log_context import log_context
from src.web.auth import can_access_page
from src.web.mendao_credential import CredentialReadError, load_mendao_headers
from src.web.user_manager import get_current_user_required


router = APIRouter(tags=["mendao-query"])
logger = get_logger(__name__, service="web")
BASE_URL = "https://appgw.mendaoapp.com/api/v1/h5/commerce-eco"
DEFAULT_PACKAGE = Path("D:/Agent-Team/mendao-fullchain-1.0.0.zip")
ROUTES = {
    "search": ("POST", "/search/aggregate"),
    "product": ("POST", "/product/query-by-spu"),
    "prices": ("POST", "/sellerBidding/queryMinPrice"),
    "trend": ("GET", "/market/sku-stock"),
}
PERIODS = ((7, 1), (30, 2), (60, 3))


class MendaoQueryError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class QueryInput(BaseModel):
    articleNo: str
    size: str | None = None
    days: list[int] | None = None


def _valid_article(article_no: str) -> str:
    article_no = article_no.strip().upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9 _./-]{0,99}", article_no):
        raise MendaoQueryError("INVALID_ARTICLE", "请输入有效货号。")
    return article_no


def _valid_size(size: str | None) -> str | None:
    if size is None:
        return None
    if not isinstance(size, str) or len(size) > 100:
        raise MendaoQueryError("INVALID_SIZE", "请输入有效尺码。")
    return size.strip() or None


def _selected_periods(days: list[int] | None) -> tuple[tuple[int, int], ...]:
    if days is None or days == []:
        return PERIODS
    if not isinstance(days, list) or any(type(day) is not int or day not in (7, 30, 60) for day in days):
        raise MendaoQueryError("INVALID_PERIOD", "销量天数只能选择 7、30、60 天。")
    selected = set(days)
    return tuple(period for period in PERIODS if period[0] in selected)


def _variant_size(item: dict) -> str:
    properties = item.get("propertyDTOList") or []
    if not isinstance(properties, list):
        properties = []
    value = next((entry.get("value") for entry in properties if isinstance(entry, dict) and entry.get("name") == "尺码"), None)
    return str(value or item.get("showSkuPropertyStr") or "")


def _load_signing_suffix() -> str:
    suffix = os.getenv("MENDAO_SIGNING_SUFFIX", "").strip()
    if not suffix:
        package = Path(os.getenv("MENDAO_FULLCHAIN_PACKAGE", str(DEFAULT_PACKAGE)))
        try:
            with zipfile.ZipFile(package) as archive:
                config = json.loads(archive.read("mendao-fullchain/signing-config.json"))
            suffix = config.get("suffix", "") if isinstance(config, dict) else ""
        except (OSError, KeyError, ValueError, zipfile.BadZipFile) as exc:
            logger.error("读取得物查询包配置失败：%s", type(exc).__name__)
            raise MendaoQueryError("SIGNING_UNAVAILABLE", "查询包不可用，请检查 MENDAO_FULLCHAIN_PACKAGE 配置。") from exc
    if not re.fullmatch(r"[a-f0-9]{32}", suffix):
        raise MendaoQueryError("SIGNING_UNAVAILABLE", "查询包的签名配置无效。")
    return suffix


async def _load_headers() -> dict[str, str]:
    try:
        return await asyncio.to_thread(load_mendao_headers)
    except CredentialReadError as exc:
        logger.error("读取得物登录凭证失败：%s；检查路径：%s；文件探测：%s", exc.reason, exc.checked_paths, exc.probes)
        raise MendaoQueryError("CREDENTIAL_UNAVAILABLE", str(exc)) from exc


def _price_values(payload: dict, sku_id: int) -> dict:
    items = payload.get("data")
    if not isinstance(items, list):
        raise MendaoQueryError("INVALID_RESPONSE", "价格响应缺少报价列表。")
    result = {}
    for trade_type, field in ((0, "dewuSpotPrice"), (2, "dewuLightningPrice"), (3, "netPrice40")):
        matched = [item for item in items if isinstance(item, dict) and item.get("skuId") == sku_id and item.get("tradeType") == trade_type]
        if len(matched) > 1 or (matched and (type(matched[0].get("price")) is not int or matched[0]["price"] < 0)):
            raise MendaoQueryError("INVALID_RESPONSE", "价格记录重复或金额异常。")
        result[field] = matched[0]["price"] / 100 if matched else None
    return result


def _sales_total(payload: dict) -> int | None:
    sales = payload.get("data", {}).get("sales") if isinstance(payload.get("data"), dict) else None
    if not isinstance(sales, list):
        raise MendaoQueryError("INVALID_RESPONSE", "趋势响应缺少每日销量。")
    if not sales:
        return None
    days = set()
    total = 0
    for item in sales:
        if not isinstance(item, dict) or not re.fullmatch(r"\d{2}-\d{2}", str(item.get("day", ""))) or type(item.get("count")) is not int or item["count"] < 0 or item["day"] in days:
            raise MendaoQueryError("INVALID_RESPONSE", "每日销量记录异常或重复。")
        days.add(item["day"])
        total += item["count"]
    return total


async def collect_report(article_no: str, request, size: str | None = None, days: list[int] | None = None) -> dict:
    """收集所有规格；request 可注入，便于离线验证。"""
    article_no = _valid_article(article_no)
    requested_size = _valid_size(size)
    selected_periods = _selected_periods(days)
    search = await request("search", {"keyword": article_no, "scene": "MALL", "page": 1, "pageSize": 20})
    search_data = search.get("data") if isinstance(search, dict) else None
    products = search_data.get("list") if isinstance(search_data, dict) else None
    if not isinstance(products, list):
        raise MendaoQueryError("INVALID_RESPONSE", "搜索响应缺少商品列表。")
    matches = [item for item in products if isinstance(item, dict) and str(item.get("artNo", "")).strip().upper() == article_no]
    if len(matches) != 1:
        code = "AMBIGUOUS_PRODUCT" if matches else "PRODUCT_NOT_FOUND"
        raise MendaoQueryError(code, "同一货号对应多个商品，无法自动选择。" if matches else "没有找到完全匹配的货号。")
    try:
        spu_id = int(matches[0].get("spuId"))
    except (TypeError, ValueError) as exc:
        raise MendaoQueryError("INVALID_RESPONSE", "商品 ID 无效。") from exc
    if spu_id <= 0:
        raise MendaoQueryError("INVALID_RESPONSE", "商品 ID 无效。")
    detail = await request("product", {"spuId": spu_id})
    product = detail.get("data") if isinstance(detail, dict) else None
    if not isinstance(product, dict) or str(product.get("spuId")) != str(spu_id) or str(product.get("articleNumber", "")).strip().upper() != article_no or not isinstance(product.get("productSkuInfoList"), list):
        raise MendaoQueryError("INVALID_RESPONSE", "商品详情不匹配或缺少规格列表。")
    all_variants = product["productSkuInfoList"]
    if not all_variants:
        raise MendaoQueryError("VARIANT_NOT_FOUND", "商品没有可查询的规格。")
    if any(not isinstance(item, dict) for item in all_variants):
        raise MendaoQueryError("INVALID_RESPONSE", "规格列表格式无效。")
    variants = (all_variants if requested_size is None else
                [item for item in all_variants if _variant_size(item).strip().casefold() == requested_size.casefold()])
    if not variants:
        raise MendaoQueryError("SIZE_NOT_FOUND", f"没有找到尺码“{requested_size}”，请按商品实际尺码输入。")
    try:
        sku_ids = [int(item["skuId"]) for item in variants]
    except (TypeError, ValueError, KeyError) as exc:
        raise MendaoQueryError("INVALID_RESPONSE", "规格 ID 无效或重复。") from exc
    if any(sku <= 0 for sku in sku_ids) or len(set(sku_ids)) != len(sku_ids):
        raise MendaoQueryError("INVALID_RESPONSE", "规格 ID 无效或重复。")
    results = [None] * len(variants)
    next_index = 0
    fatal = None

    async def step(route, params, parser):
        nonlocal fatal
        if fatal:
            return None, {"code": fatal.code, "message": str(fatal)}
        try:
            return parser(await request(route, params)), None
        except MendaoQueryError as exc:
            if exc.code in ("AUTH_EXPIRED", "VERIFICATION_REQUIRED"):
                fatal = exc
            return None, {"code": exc.code, "message": str(exc)}

    async def worker():
        nonlocal next_index
        while next_index < len(variants) and not fatal:
            index = next_index
            next_index += 1
            item = variants[index]
            sku_id = sku_ids[index]
            properties = item.get("propertyDTOList") or []
            if not isinstance(properties, list):
                properties = []
            properties = [entry for entry in properties if isinstance(entry, dict)]
            size = _variant_size(item)
            color = next((entry.get("value") for entry in properties if entry.get("name") == "颜色"), None)
            prices, price_error = await step("prices", {"skuId": sku_id}, lambda payload: _price_values(payload, sku_id))
            sales = {}
            errors = []
            if price_error:
                errors.append({"field": "prices", **price_error})
            for days, day in selected_periods:
                sales[days], error = await step("trend", {"skuId": sku_id, "day": day}, _sales_total)
                if error:
                    errors.append({"field": f"sales{days}", **error})
            results[index] = {"skuId": sku_id, "size": str(size), "color": color, "sales": sales, "prices": prices, "errors": errors}

    await asyncio.gather(*(worker() for _ in range(min(2, len(variants)))))
    for index, item in enumerate(variants):
        if results[index] is None:
            results[index] = {"skuId": sku_ids[index], "size": "", "color": None, "sales": {}, "prices": None,
                              "errors": [{"field": "query", "code": fatal.code, "message": str(fatal)}] if fatal else []}
    errors = [{"skuId": row["skuId"], **error} for row in results for error in row["errors"]]
    return {"status": "partial" if errors else "complete", "articleNo": article_no,
            "title": product.get("title") or matches[0].get("title") or article_no,
            "queriedAt": datetime.now(timezone.utc).isoformat(), "totalVariantCount": len(variants),
            "variants": results, "errors": errors}


async def query_live(article_no: str, size: str | None = None, days: list[int] | None = None) -> dict:
    article_no = _valid_article(article_no)
    size = _valid_size(size)
    _selected_periods(days)
    suffix = _load_signing_suffix()
    headers = await _load_headers()
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
        async def request(route: str, params: dict) -> dict:
            method, path = ROUTES[route]
            signed_text = "".join(key + str(params[key]) for key in sorted(params)) + suffix
            sign = hashlib.md5(signed_text.encode("utf-8")).hexdigest()
            started = time.monotonic()
            safe_params = {key: value for key, value in params.items() if key in {"articleNo", "skuId", "spuId", "day", "page", "pageSize", "keyword"}}
            def diagnostic(http_status=None, status=None, error=None):
                logger.debug("得物请求：步骤=%s，方法=%s，参数=%s，耗时毫秒=%.0f，HTTP=%s，状态=%s，错误=%s",
                             route, method, safe_params, (time.monotonic() - started) * 1000,
                             http_status, status, error, extra={"diagnostic": True, "stage": "得物比较"})
            try:
                with log_context(dewu_request=True):
                    response = await client.request(method, BASE_URL + path,
                                                    params={"sign": sign, **params} if method == "GET" else {"sign": sign},
                                                    headers=headers, json=params if method == "POST" else None)
                payload = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                diagnostic(error=type(exc).__name__)
                raise MendaoQueryError("NETWORK_ERROR", "得物接口请求失败或返回了无效数据。") from exc
            except asyncio.CancelledError:
                diagnostic(error="CancelledError")
                raise
            raw_status = payload.get("status", payload.get("code")) if isinstance(payload, dict) else None
            try:
                status = int(raw_status)
            except (TypeError, ValueError):
                status = None
            diagnostic(response.status_code, status)
            if response.status_code != 200 or status != 200:
                code = "AUTH_EXPIRED" if status == 700 else "VERIFICATION_REQUIRED" if status == 485 else "API_ERROR"
                messages = {"AUTH_EXPIRED": "登录凭证已失效，请重新登录更新。", "VERIFICATION_REQUIRED": "接口要求在官方客户端完成验证。", "API_ERROR": "得物接口未返回成功数据。"}
                raise MendaoQueryError(code, messages[code])
            return payload

        async with asyncio.timeout(120):
            return await collect_report(article_no, request, size=size, days=days)


@router.post("/api/mendao/query")
async def query_mendao(data: QueryInput, user: dict = Depends(get_current_user_required)):
    if not can_access_page(user, "settings"):
        raise HTTPException(status_code=403, detail="需要系统设置权限。")
    try:
        return await query_live(data.articleNo, data.size, data.days)
    except MendaoQueryError as exc:
        logger.warning("得物查询结束：%s", exc.code, extra={"stage": "得物比较"})
        status_code = 422 if exc.code in ("INVALID_ARTICLE", "INVALID_SIZE", "INVALID_PERIOD") else 404 if exc.code in ("PRODUCT_NOT_FOUND", "SIZE_NOT_FOUND") else 503 if exc.code in ("CREDENTIAL_UNAVAILABLE", "SIGNING_UNAVAILABLE", "AUTH_EXPIRED", "VERIFICATION_REQUIRED") else 502
        raise HTTPException(status_code=status_code, detail={"code": exc.code, "message": str(exc)}) from exc
    except asyncio.TimeoutError as exc:
        logger.error("得物货号查询超时")
        raise HTTPException(status_code=504, detail={"code": "TIMEOUT", "message": "查询超时，请稍后重试。"}) from exc
    except Exception as exc:
        logger.exception("得物货号查询出现未预期错误")
        raise HTTPException(status_code=500, detail={"code": "QUERY_FAILED", "message": "查询失败，请查看服务端日志。"}) from exc
