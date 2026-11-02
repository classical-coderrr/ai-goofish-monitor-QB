import json
import re
from datetime import datetime

from src.config import AI_DEBUG_MODE
from src.utils import safe_get
from src.logging_config import get_logger


_detail_logger = get_logger(__name__, service="collector")


def attach_product_description(item: dict, item_do: dict) -> None:
    """仅保存本次已取得的详情描述，不增加详情请求。"""
    description = item_do.get("desc") if isinstance(item_do, dict) else None
    if isinstance(description, str):
        item["商品描述"] = description


def _time_diagnostic_value(value):
    """只记录有界的时间标量，不转储接口载荷或复杂对象。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return repr(value)[:160]
    return f"<{type(value).__name__}，不记录复杂值>"


def _publish_time_unit_hint(value):
    if not isinstance(value, str) or not value.isdigit():
        return "非数字字符串；当前解析器只接受数字字符串"
    if len(value) == 10:
        return "10位数字，疑似秒；当前解析仍按毫秒处理"
    if len(value) == 13:
        return "13位数字，符合毫秒时间戳长度"
    return f"{len(value)}位数字，单位待核对；当前解析仍按毫秒处理"


_EU_SHOE_SIZE = re.compile(r'(?:EU(?:R)?\s*)?(?:3\d|4\d|50)(?:\.5)?(?:\s*[-~～至到/、]\s*(?:3\d|4\d|50)(?:\.5)?)?\s*码?', re.IGNORECASE)
_US_UK_SHOE_SIZE = re.compile(r'(?:US|UK)\s*(?:[3-9]|1[0-6])(?:\.5)?', re.IGNORECASE)


def extract_shoe_size(cpv_labels, item_label_ext_list) -> str:
    """从详情页规格读取明确鞋码；泛称“尺码”仅接受合理的欧码。"""
    def accepted(name, raw_value):
        value = str(raw_value or '').strip()
        if not value or len(value) > 30 or value in {'无', '未知', '未选择', '未标注'}:
            return ''
        if name in {'鞋码', '欧码'}:
            return value
        return value if name == '尺码' and (_EU_SHOE_SIZE.fullmatch(value) or _US_UK_SHOE_SIZE.fullmatch(value)) else ''

    if isinstance(cpv_labels, list):
        for label in cpv_labels:
            if isinstance(label, dict):
                value = accepted(str(label.get('propertyName') or '').strip(), label.get('valueName'))
                if value:
                    return value
    if isinstance(item_label_ext_list, list):
        for label in item_label_ext_list:
            if not isinstance(label, dict):
                continue
            props = str(label.get('properties') or '')
            for match in re.finditer(r'(?:^|##)\s*(鞋码|欧码|尺码)\s*[:：]\s*([^#]+)', props):
                value = accepted(match.group(1), match.group(2))
                if value:
                    return value
    return ''


async def _parse_search_results_json(json_data: dict, source: str) -> list:
    """解析搜索API的JSON数据，返回基础商品信息列表。"""
    page_data = []
    current_item_id = "未知"
    try:
        items = await safe_get(json_data, "data", "resultList", default=[])
        if not items:
            print(f"LOG: ({source}) API响应中未找到商品列表 (resultList)。")
            if AI_DEBUG_MODE:
                print(f"--- [SEARCH DEBUG] RAW JSON RESPONSE from {source} ---")
                print(json.dumps(json_data, ensure_ascii=False, indent=2))
                print("----------------------------------------------------")
            return []

        for item in items:
            main_data = await safe_get(item, "data", "item", "main", "exContent", default={})
            click_params = await safe_get(item, "data", "item", "main", "clickParam", "args", default={})

            title = await safe_get(main_data, "title", default="未知标题")
            price_parts = await safe_get(main_data, "price", default=[])
            price = "".join([str(p.get("text", "")) for p in price_parts if isinstance(p, dict)]).replace("当前价", "").strip() if isinstance(price_parts, list) else "价格异常"
            if "万" in price: price = f"¥{float(price.replace('¥', '').replace('万', '')) * 10000:.0f}"
            area = await safe_get(main_data, "area", default="地区未知")
            seller = await safe_get(main_data, "userNickName", default="匿名卖家")
            raw_link = await safe_get(item, "data", "item", "main", "targetUrl", default="")
            image_url = await safe_get(main_data, "picUrl", default="")
            pub_time_ts = click_params.get("publishTime", "")
            item_id = await safe_get(main_data, "itemId", default="未知ID")
            current_item_id = str(item_id)
            original_price = await safe_get(main_data, "oriPrice", default="暂无")
            wants_count = await safe_get(click_params, "wantNum", default='NaN')

            time_log_context = {"diagnostic": "detail", "event": "publish_time_parse", "item_id": str(item_id), "stage": "发布时间解析"}
            _detail_logger.debug(
                "发布时间原始字段：页=%s，位置=clickParam.args.publishTime，字段存在=%s，类型=%s，原始值=%s，单位提示=%s",
                source, "publishTime" in click_params, type(pub_time_ts).__name__,
                _time_diagnostic_value(pub_time_ts), _publish_time_unit_hint(pub_time_ts), extra=time_log_context,
            )
            parsed_publish_time = datetime.fromtimestamp(int(pub_time_ts)/1000).strftime("%Y-%m-%d %H:%M") if pub_time_ts.isdigit() else "未知时间"
            _detail_logger.debug("发布时间解析结果：页=%s，解析值=%s，时区=%s，解析规则=本地时间/毫秒转秒/精确到分钟",
                                 source, parsed_publish_time, datetime.now().astimezone().strftime("%Z %z"), extra=time_log_context)


            tags = []
            if await safe_get(click_params, "tag") == "freeship":
                tags.append("包邮")
            r1_tags = await safe_get(main_data, "fishTags", "r1", "tagList", default=[])
            for tag_item in r1_tags:
                content = await safe_get(tag_item, "data", "content", default="")
                if "验货宝" in content:
                    tags.append("验货宝")

            page_data.append({
                "商品标题": title,
                "当前售价": price,
                "商品原价": original_price,
                "“想要”人数": wants_count,
                "商品标签": tags,
                "发货地区": area,
                "卖家昵称": seller,
                "商品链接": raw_link.replace("fleamarket://", "https://www.goofish.com/"),
                "发布时间": parsed_publish_time,
                "商品ID": item_id
            })
        print(f"LOG: ({source}) 成功解析到 {len(page_data)} 条商品基础信息。")
        return page_data
    except Exception as e:
        _detail_logger.debug("搜索结果解析中断：页=%s，已解析数量=%d，错误类型=%s，原因=%s", source, len(page_data), type(e).__name__, e,
                             extra={"diagnostic": "detail", "stage": "发布时间解析", "item_id": current_item_id, "event": "search_parse_failed"})
        print(f"LOG: ({source}) JSON数据处理异常: {str(e)}")
        return []


async def calculate_reputation_from_ratings(ratings_json: list) -> dict:
    """从原始评价API数据列表中，计算作为卖家和买家的好评数与好评率。"""
    seller_total = 0
    seller_positive = 0
    buyer_total = 0
    buyer_positive = 0

    for card in ratings_json:
        # 使用 safe_get 保证安全访问
        data = await safe_get(card, 'cardData', default={})
        role_tag = await safe_get(data, 'rateTagList', 0, 'text', default='')
        rate_type = await safe_get(data, 'rate') # 1=好评, 0=中评, -1=差评

        if "卖家" in role_tag:
            seller_total += 1
            if rate_type == 1:
                seller_positive += 1
        elif "买家" in role_tag:
            buyer_total += 1
            if rate_type == 1:
                buyer_positive += 1

    # 计算比率，并处理除以零的情况
    seller_rate = f"{(seller_positive / seller_total * 100):.2f}%" if seller_total > 0 else "N/A"
    buyer_rate = f"{(buyer_positive / buyer_total * 100):.2f}%" if buyer_total > 0 else "N/A"

    return {
        "作为卖家的好评数": f"{seller_positive}/{seller_total}",
        "作为卖家的好评率": seller_rate,
        "作为买家的好评数": f"{buyer_positive}/{buyer_total}",
        "作为买家的好评率": buyer_rate
    }


async def _parse_user_items_data(items_json: list) -> list:
    """解析用户主页的商品列表API的JSON数据。"""
    parsed_list = []
    for card in items_json:
        data = card.get('cardData', {})
        status_code = data.get('itemStatus')
        if status_code == 0:
            status_text = "在售"
        elif status_code == 1:
            status_text = "已售"
        else:
            status_text = f"未知状态 ({status_code})"

        parsed_list.append({
            "商品ID": data.get('id'),
            "商品标题": data.get('title'),
            "商品价格": data.get('priceInfo', {}).get('price'),
            "商品主图": data.get('picInfo', {}).get('picUrl'),
            "商品状态": status_text
        })
    return parsed_list


async def parse_user_head_data(head_json: dict) -> dict:
    """解析用户头部API的JSON数据。"""
    data = head_json.get('data', {})
    ylz_tags = await safe_get(data, 'module', 'base', 'ylzTags', default=[])
    seller_credit, buyer_credit = {}, {}
    for tag in ylz_tags:
        if await safe_get(tag, 'attributes', 'role') == 'seller':
            seller_credit = {'level': await safe_get(tag, 'attributes', 'level'), 'text': tag.get('text')}
        elif await safe_get(tag, 'attributes', 'role') == 'buyer':
            buyer_credit = {'level': await safe_get(tag, 'attributes', 'level'), 'text': tag.get('text')}
    return {
        "卖家昵称": await safe_get(data, 'module', 'base', 'displayName'),
        "卖家头像链接": await safe_get(data, 'module', 'base', 'avatar', 'avatar'),
        "卖家个性签名": await safe_get(data, 'module', 'base', 'introduction', default=''),
        "卖家在售/已售商品数": await safe_get(data, 'module', 'tabs', 'item', 'number'),
        "卖家收到的评价总数": await safe_get(data, 'module', 'tabs', 'rate', 'number'),
        "卖家信用等级": seller_credit.get('text', '暂无'),
        "买家信用等级": buyer_credit.get('text', '暂无')
    }


async def parse_ratings_data(ratings_json: list) -> list:
    """解析评价列表API的JSON数据。"""
    parsed_list = []
    for card in ratings_json:
        data = await safe_get(card, 'cardData', default={})
        rate_tag = await safe_get(data, 'rateTagList', 0, 'text', default='未知角色')
        rate_type = await safe_get(data, 'rate')
        if rate_type == 1: rate_text = "好评"
        elif rate_type == 0: rate_text = "中评"
        elif rate_type == -1: rate_text = "差评"
        else: rate_text = "未知"
        parsed_list.append({
            "评价ID": data.get('rateId'),
            "评价内容": data.get('feedback'),
            "评价类型": rate_text,
            "评价来源角色": rate_tag,
            "评价者昵称": data.get('raterUserNick'),
            "评价时间": data.get('gmtCreate'),
            "评价图片": await safe_get(data, 'pictCdnUrlList', default=[])
        })
    return parsed_list
