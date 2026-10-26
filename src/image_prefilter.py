"""A separate image-only first pass, completed for the page before recommendations."""

import asyncio
import base64
import json
import logging
from pathlib import Path

from src.visual_filters import VisualFilterSettings


logger = logging.getLogger(__name__)


class PrefilterRiskControl(RuntimeError):
    """Marketplace validation must terminate both processing stages immediately."""


class PrefilterItemRejected(RuntimeError):
    """商品被前置规则排除，无须调用图片模型或记录为图片预筛失败。"""


def prefilter_result(requirement, status="UNKNOWN", evidence="图片证据不足", image_indices=None, image_input=None):
    return {
        "version": 1, "status": status, "requirement": requirement,
        "evidence": evidence, "image_indices": image_indices or [],
        "image_input": image_input or {"attached_count": 0},
    }


def validate_prefilter_result(payload, requirement, image_input):
    count = image_input.get("attached_count", 0)
    if type(count) is not int or count <= 0:
        return prefilter_result(requirement, evidence="没有实际可用的图片附件", image_input=image_input)
    if not isinstance(payload, dict):
        return prefilter_result(requirement, evidence="图片识别结果格式无效", image_input=image_input)
    status, evidence, indices = (payload.get(key) for key in ("status", "evidence", "image_indices"))
    valid_indices = (
        isinstance(indices, list) and bool(indices)
        and all(type(index) is int and 1 <= index <= count for index in indices)
        and len(set(indices)) == len(indices)
    )
    if not isinstance(evidence, str) or not evidence.strip():
        return prefilter_result(requirement, evidence="图片识别缺少具体依据", image_input=image_input)
    if status not in ("PASS", "FAIL", "UNKNOWN") or (status != "UNKNOWN" and not valid_indices):
        return prefilter_result(requirement, evidence="图片识别状态或附件引用无效", image_input=image_input)
    return prefilter_result(requirement, status, evidence.strip(), indices if valid_indices else [], image_input)


def _parse_prefilter_json(text):
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("重复图片识别字段")
            result[key] = value
        return result

    text = str(text).strip()
    if text.startswith("```json") and text.endswith("```"):
        text = text[7:-3].strip()
    return json.loads(text, object_pairs_hook=unique_pairs)


async def recognize_product_images(item, config, *, owner_id=None):
    """One small recognition request: no seller data, scoring or recommendation prompt."""
    settings = VisualFilterSettings.model_validate(config)
    requirement = settings.image_prefilter_requirement
    if not settings.image_prefilter_enabled:
        return prefilter_result(requirement, "PASS", "未开启图片预筛")
    urls = item.get("商品图片列表") or []
    # 闲鱼详情接口会返回 http 图片地址；ImageResolver 随后会校验可信域名和每次重定向。
    urls = [
        url.strip() for url in urls
        if isinstance(url, str) and url.strip().lower().startswith(("https://", "http://"))
    ]
    if not urls:
        return prefilter_result(requirement, evidence="商品没有可用图片，不能通过图片预筛")

    prepared = None
    transport = None
    try:
        from src import config as runtime_config
        from src.ai_response import extract_final_text
        from src.codex_provider import CodexImageProcessor
        from src.prompt_utils import _resolve_criteria_ai_runtime

        client, model, transport, codex = _resolve_criteria_ai_runtime(owner_id)
        # The first pass inspects up to all nine marketplace images, independently
        # of the smaller attachment limit used by the later recommendation call.
        processor = CodexImageProcessor(max_images=9)
        prepared = await processor.prepare_images(urls)
        image_input = {"attached_count": len(prepared.local_paths), "requested_count": prepared.requested_count,
                       "failed_count": prepared.failed_count}
        if not prepared.local_paths:
            return prefilter_result(requirement, evidence="商品图片下载失败，不能通过图片预筛", image_input=image_input)
        prompt = (
            "你只负责商品图片预筛，不进行购买推荐、卖家分析或评分。"
            "判断本次实际附件是否满足以下图片条件：" + json.dumps(requirement, ensure_ascii=False)
            + "。只能依据实际收到的图片，不得依据商品文字或猜测。"
            "明确满足为PASS；图片中没有所需物件、颜色不符等明确不满足为FAIL；"
            "模糊、遮挡、无法辨认或证据不足为UNKNOWN。不要把普通领标、洗标当作吊牌。"
            f"本次共有{len(prepared.local_paths)}张实际附件，按附加顺序编号1起。"
            '只返回单个JSON对象：{"status":"PASS|FAIL|UNKNOWN","evidence":"具体可见依据",'
            '"image_indices":[1]}。PASS和FAIL都必须引用有效附件编号。'
        )
        if codex is not None:
            text = await codex.analyze(prompt, prepared, attempt=1, structured_output=False)
        else:
            content = [{"type": "text", "text": prompt}]
            for local_path in prepared.local_paths:
                path = Path(local_path)
                mime = {".png": "image/png", ".webp": "image/webp"}.get(path.suffix.lower(), "image/jpeg")
                encoded = base64.b64encode(path.read_bytes()).decode("ascii")
                content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}})
            request = runtime_config.get_ai_request_params(
                model=model, messages=[{"role": "user", "content": content}], temperature=0.0,
            )
            response = await client.with_options(timeout=120.0, max_retries=0).chat.completions.create(**request)
            text = extract_final_text(response)
        result = validate_prefilter_result(_parse_prefilter_json(text), requirement, image_input)
        logger.info("图片预筛识别完成", extra={"event": "image_prefilter_result", "status": result["status"],
                                              "attached_count": image_input["attached_count"]})
        return result
    except asyncio.CancelledError:
        raise
    except Exception as error:
        logger.warning("图片预筛识别失败，不放行商品", extra={"event": "image_prefilter_error", "error_type": type(error).__name__})
        return prefilter_result(requirement, evidence="图片识别失败，本次不进入后续推荐")
    finally:
        if prepared is not None:
            prepared.cleanup()
        if transport is not None:
            try:
                await transport.aclose()
            except Exception:
                logger.warning("未能关闭图片预筛临时连接", extra={"event": "image_prefilter_transport_cleanup_failed"})


async def prefilter_page(items, *, collect, recognize, is_duplicate, reject, progress, limit=0,
                         fatal_exceptions=()):
    """Collect and check each product in turn, returning only verified candidates."""
    pending = []
    seen = set()
    for item in items:
        key = item.get("商品链接") or item.get("商品ID")
        if not key or key in seen or await is_duplicate(item):
            continue
        seen.add(key)
        if limit > 0 and len(pending) >= limit:
            break

        # Keep only the page's basic listing data until this item reaches its turn.
        pending.append(item)

    accepted = []
    total = len(pending)
    for index, item in enumerate(pending, 1):
        entry = {"item": item, "detail_json": None}
        try:
            entry["detail_json"] = await collect(item)
        except PrefilterItemRejected:
            continue
        except PrefilterRiskControl:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if isinstance(error, fatal_exceptions):
                raise
            logger.warning("图片预筛采集详情失败", extra={"event": "image_prefilter_collect_failed", "error_type": type(error).__name__})
        result = await recognize(item) if entry["detail_json"] is not None else prefilter_result(
            "图片预筛", evidence="无法采集商品详情及完整图片，本次不进入推荐",
        )
        entry["image_prefilter"] = result
        if result.get("status") == "PASS":
            accepted.append(entry)
        else:
            await reject(entry)
        progress(index, total, result)
    return accepted


def prefilter_analysis(result, *, candidate=False):
    """Store first-pass outcomes without pretending that AI made a recommendation."""
    return {
        "analysis_stage": "CANDIDATE_ONLY" if candidate else "IMAGE_PREFILTER",
        "is_recommended": False,
        "recommendation_level": "NOT_RECOMMENDED" if not candidate else None,
        "reason": "图片预筛通过，未启用AI推荐" if candidate else result["evidence"],
        "image_prefilter": result,
        "program_gate": {"status": result["status"], "checks": [{
            "requirement": result["requirement"], "mode": "required", "status": result["status"],
            "evidence": result["evidence"], "image_indices": result["image_indices"],
        }]},
    }
