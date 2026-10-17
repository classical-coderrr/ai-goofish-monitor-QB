"""商品关键词准入规则，只使用商品自身的公开文字。"""

import unicodedata


def _normalize(text: str) -> str:
    """统一大小写、全半角和排版空白，不跨字段拼接商品信息。"""
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def _keyword_script(char: str) -> str:
    name = unicodedata.name(char, "")
    if name.startswith(("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-")):
        return "han"
    if name.startswith("LATIN ") or char.isdecimal():
        return "latin_number"
    return "other"


def _keyword_terms(keyword: str):
    """按空白和汉字/拉丁字母数字交界拆词，保留同类文字及标点的字面含义。"""
    for part in keyword.split():
        part = unicodedata.normalize("NFKC", part)
        start = 0
        for index in range(1, len(part)):
            if {_keyword_script(part[index - 1]), _keyword_script(part[index])} == {"han", "latin_number"}:
                yield part[start:index]
                start = index
        yield part[start:]


def missing_product_keywords(keyword, item, item_do) -> list[str]:
    """空格或中英文交界拆出的词须全部命中；空关键词或缺少商品文字时不放行。"""
    if not isinstance(keyword, str) or not keyword.strip():
        return ["（空关键词）"]
    item = item if isinstance(item, dict) else {}
    item_do = item_do if isinstance(item_do, dict) else {}
    texts = [item.get("商品标题"), item.get("商品描述"),
             item_do.get("title"), item_do.get("desc")]
    for field, names in (("cpvLabels", ("valueName",)),
                         ("itemLabelExtList", ("valueText", "text"))):
        labels = item_do.get(field)
        if isinstance(labels, list):
            for label in labels:
                if isinstance(label, dict):
                    texts.extend(label.get(name) for name in names)
    normalized_texts = [_normalize(text) for text in texts if isinstance(text, str) and text.strip()]
    missing = []
    for term in _keyword_terms(keyword):
        normalized_term = _normalize(term)
        if not normalized_term or not any(normalized_term in text for text in normalized_texts):
            missing.append(term)
    return missing
