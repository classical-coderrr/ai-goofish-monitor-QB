"""商品清理专用完整词候选。分词器仅使用固定本地词典，不共享用户词表。"""

import hashlib
import logging
import re
import threading

from src.keyword_exclusion import normalize_exclusion_text

logger = logging.getLogger(__name__)
BUSINESS_TERMS = ("退换货", "纯原", "公司级", "工厂直销", "原厂直销", "真标", "复刻", "莆田")
VERSION = {"algorithm": "jieba-accurate-v1", "package": "0.42.1",
           "dictionary": hashlib.sha256("\n".join(BUSINESS_TERMS).encode("utf-8")).hexdigest()[:16]}
_lock = threading.Lock()
_instance = None
_HAN = re.compile(r"[㐀-䶿一-鿿]+")


def tokenizer():
    global _instance
    with _lock:
        if _instance is None:
            try:
                import jieba
                if jieba.__version__ != VERSION["package"]:
                    raise ValueError("jieba 版本与项目锁定版本不一致")
                instance = jieba.Tokenizer()
                # 固定版本的词典加载到内存，避免向系统临时目录或共享用户路径写缓存。
                with instance.get_dict_file() as stream:
                    instance.FREQ, instance.total = instance.gen_pfdict(stream)
                instance.initialized = True
                for word in BUSINESS_TERMS:
                    instance.add_word(word, freq=1000000)
                _instance = instance
            except Exception as exc:
                logger.exception("商品清理中文分词词典初始化失败")
                raise ValueError("中文分词词典不可用，请检查 jieba==0.42.1 依赖及词典文件") from exc
        return _instance


def phrase_map(document):
    result = {}
    segmenter = tokenizer()
    for field in ("title", "description"):
        text = normalize_exclusion_text(document.get(field) or "")
        # 数字、标点及字段边界不参与拼接；只接受精确模式输出的完整词。
        for match in _HAN.finditer(text):
            for word in segmenter.cut(match.group(), cut_all=False, HMM=False):
                if 2 <= len(word) <= 4:
                    result.setdefault(word, word)
    return result
