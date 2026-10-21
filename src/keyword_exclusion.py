"""任务排除关键词配置及商品标题、描述的字面匹配。"""

import unicodedata

from pydantic import BaseModel, Field, StrictBool, StrictStr, field_validator, model_validator


def normalize_exclusion_text(text: str) -> str:
    """统一全半角与大小写，保留短语内部的空格。"""
    return unicodedata.normalize("NFKC", text).casefold().strip()


def clean_exclude_keywords(words: list[str]) -> list[str]:
    result = []
    seen = set()
    for word in words:
        word = word.strip()
        key = normalize_exclusion_text(word)
        if key and key not in seen:
            result.append(word)
            seen.add(key)
    return result


class KeywordExclusionSettings(BaseModel):
    """局部更新可单独提交开关或词表，完整校验在合并旧配置后执行。"""

    exclude_keywords_enabled: StrictBool = False
    exclude_keywords: list[StrictStr] = Field(default_factory=list)

    @field_validator("exclude_keywords")
    @classmethod
    def clean_keywords(cls, words):
        return clean_exclude_keywords(words)


class KeywordExclusionTaskSettings(KeywordExclusionSettings):
    @model_validator(mode="after")
    def require_enabled_keywords(self):
        if self.exclude_keywords_enabled and not self.exclude_keywords:
            raise ValueError("开启排除关键词后，请填写至少一个有效关键词")
        return self


def matching_excluded_keywords(settings: dict, item, item_do=None) -> list[str]:
    """只检查商品自己的标题和描述；不拼接字段、不读取卖家或标签。"""
    if settings.get("exclude_keywords_enabled") is not True:
        return []
    item = item if isinstance(item, dict) else {}
    item_do = item_do if isinstance(item_do, dict) else {}
    texts = [item.get("商品标题"), item.get("商品描述"),
             item_do.get("title"), item_do.get("desc")]
    normalized = [normalize_exclusion_text(text) for text in texts if isinstance(text, str)]
    return [word for word in settings.get("exclude_keywords", [])
            if normalize_exclusion_text(word)
            and any(normalize_exclusion_text(word) in text for text in normalized)]
