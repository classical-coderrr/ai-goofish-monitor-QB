"""Independent image-prefilter settings and final recommendation safety checks."""

import copy

from pydantic import BaseModel, Field, StrictBool


class VisualFilterSettings(BaseModel):
    image_prefilter_enabled: StrictBool = False
    image_prefilter_requirement: str = Field(
        default="图片中清楚展示红色吊牌", strict=True, min_length=1, max_length=300,
        pattern=r"\S",
    )
    ai_recommendation_enabled: StrictBool = True


def reported_vetoes(analysis: dict) -> list[str]:
    reasons = []
    flags = analysis.get("veto_flags")
    if flags:
        if isinstance(flags, list) and all(isinstance(flag, str) for flag in flags):
            reasons.extend(flag.strip() for flag in flags if flag.strip())
        else:
            reasons.append("一票否决字段格式无效")
    criteria = analysis.get("criteria_analysis")
    if isinstance(criteria, dict):
        for name in ("用户实际需求与产品描述偏差", "全新状态与吊牌证据"):
            dimension = criteria.get(name)
            if isinstance(dimension, dict) and dimension.get("status") == "FAIL":
                reasons.append(f"{name}未通过")
    return list(dict.fromkeys(reasons))


def enforce_reported_vetoes(analysis: dict) -> dict:
    result = copy.deepcopy(analysis)
    # A model must never create a trusted program decision.
    result.pop("program_gate", None)
    result.pop("ai_original_decision", None)
    vetoes = reported_vetoes(result)
    if vetoes:
        result["ai_original_decision"] = {key: result.get(key) for key in (
            "recommendation_level", "is_recommended", "reason", "confidence_score",
        )}
        result.update(recommendation_level="NOT_RECOMMENDED", is_recommended=False,
                      veto_flags=vetoes, reason="硬性筛选未通过：" + "；".join(vetoes))
    return result


def is_analysis_recommended(analysis) -> bool:
    if not isinstance(analysis, dict) or reported_vetoes(analysis):
        return False
    if analysis.get("analysis_stage") in {"IMAGE_PREFILTER", "CANDIDATE_ONLY"}:
        return False
    prefilter = analysis.get("image_prefilter")
    if prefilter is not None and (not isinstance(prefilter, dict) or prefilter.get("status") != "PASS"):
        return False
    gate = analysis.get("program_gate")
    if gate is not None and (not isinstance(gate, dict) or gate.get("status") != "PASS"):
        return False
    level = analysis.get("recommendation_level")
    if isinstance(level, str):
        return level in {"STRONG_BUY", "CAUTIOUS_BUY", "CONDITIONAL_BUY"}
    return analysis.get("is_recommended") is True
