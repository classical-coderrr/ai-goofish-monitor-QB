"""用户确认的描述关键词规则；自定义提示词仍走既有模型审核。"""

from __future__ import annotations

import re
import unicodedata

from .prompts import CONDITION_PROMPT

KEYWORD_MODE = "description_keywords_v1"
ALLOW_WORDS = ("全新", "吊牌", "试穿", "盲盒")
NEGATED_WEAR = re.compile(r"(?:从来没有|从没有|并没有|没有|从来没|从没|从未|未曾|不曾|未|没|不)$")
DOUBLE_NEGATION = re.compile(r"(?:不是|并非|并不是|不算)(?:从来没有|没有|从没|从未|未曾|不曾|未|没)$")


def mode_for_prompt(prompt):
    return KEYWORD_MODE if prompt.strip() == CONDITION_PROMPT.strip() else "model"


def analyze_description(description):
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(description or "")))
    allowed = [word for word in ALLOW_WORDS if word in text]
    vetoes, evidence = [], []
    for match in re.finditer("非全新|穿过|穿了", text):
        word = match.group()
        prefix, suffix = text[:match.start()], text[match.end():]
        if word != "非全新":
            # “试穿过/试穿了”被用户明确允许；其他独立穿着事实仍正常否决。
            if prefix.endswith("试"):
                continue
            negated = NEGATED_WEAR.search(prefix) and not DOUBLE_NEGATION.search(prefix)
            rare_use = re.match(r"(?:几|多|多少)", suffix)
            if negated and not rare_use:
                continue
        vetoes.append(word)
        evidence.append("描述片段（合并空白）：“" + text[max(0, match.start()-20):match.end()+24] + "”")
    vetoes = list(dict.fromkeys(vetoes))
    if vetoes:
        status, summary, missing = "fail", "描述命中否决表述：" + "、".join(vetoes) + "；优先排除", []
    elif allowed:
        status, summary, missing = "pass", "描述命中通过词：" + "、".join(allowed) + "；无明确否决表述", []
        for word in allowed:
            position = text.index(word)
            evidence.append("描述片段（合并空白）：“" + text[max(0, position-20):position+len(word)+24] + "”")
    else:
        status, summary = "unknown", "描述未命中通过词或否决词，需人工复核"
        missing = ["商品描述"] if not text else ["描述中至少一个通过词：全新、吊牌、试穿、盲盒"]
    return {"status": status, "summary": summary, "grade": {"pass": "关键词通过", "fail": "触发否决", "unknown": "待确认"}[status],
            "evidence": list(dict.fromkeys(evidence)), "missing": missing, "conflict": bool(allowed and vetoes),
            "coverage": [], "groups": [], "analysis_method": KEYWORD_MODE,
            "matched_allow_words": allowed, "matched_veto_words": vetoes}
