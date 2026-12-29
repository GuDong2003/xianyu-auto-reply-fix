"""构建可读商品上下文，仅提取已知描述和规格字段。"""

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Optional


def _mapping(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            pass
    return {}


def _extract_item_do(data):
    if not isinstance(data, dict):
        return {}
    item_do = _mapping(data.get('itemDO'))
    if item_do:
        return item_do
    nested_data = _mapping(data.get('data'))
    if nested_data:
        return _mapping(nested_data.get('itemDO'))
    return {}


def readable_description(value, fallback=''):
    if isinstance(fallback, str) and fallback.strip():
        return fallback.strip()[:2000]
    data = _mapping(value)
    for key in ('description', 'desc', 'item_description', 'itemDesc', 'content', 'detail'):
        text = data.get(key)
        if isinstance(text, str) and text.strip() and not text.lstrip().startswith(('{', '[')):
            return text.strip()[:2000]
    item_do = _extract_item_do(data)
    if item_do:
        for key in ('desc', 'description', 'itemDesc', 'content'):
            text = item_do.get(key)
            if isinstance(text, str) and text.strip() and not text.lstrip().startswith(('{', '[')):
                return text.strip()[:2000]
    if isinstance(value, str) and value.strip() and not value.lstrip().startswith(('{', '[')):
        return value.strip()[:2000]
    return '暂无商品描述'


def _price(value, cents=False):
    try:
        if value is None or isinstance(value, bool):
            return None
        number = Decimal(str(value)) / (100 if cents else 1)
        if not number.is_finite() or number < 0:
            return None
        return format(number, '.2f')
    except (InvalidOperation, ValueError):
        return None


def _quantity(value):
    try:
        number = int(value)
        return number if not isinstance(value, bool) and str(number) == str(value) and number >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def extract_sku_rows(value):
    data = _mapping(value)
    config = _mapping(data.get('sku_config') or data.get('skuConfig'))
    rows = []
    if config and config.get('enabled') is not False:
        properties = config.get('properties')
        items = config.get('items')
        if isinstance(properties, list) and isinstance(items, list):
            names = [str(p.get('name') or '').strip() if isinstance(p, dict) else '' for p in properties]
            for item in items[:50]:
                if not isinstance(item, dict):
                    continue
                values = item.get('values')
                if not names or not all(names) or not isinstance(values, list) or len(values) != len(names):
                    continue
                if any(not isinstance(v, str) or not v.strip() for v in values):
                    continue
                rows.append({
                    'spec': ' / '.join(f'{n}: {v.strip()}' for n, v in zip(names, values))[:300],
                    'price': _price(item.get('price')), 'quantity': _quantity(item.get('quantity')),
                })
    platform_items = data.get('itemSkuList')
    if not isinstance(platform_items, list):
        item_do = _extract_item_do(data)
        platform_items = item_do.get('itemSkuList') if item_do else None
    if not rows and isinstance(platform_items, list):
        for item in platform_items[:50]:
            if not isinstance(item, dict) or not isinstance(item.get('propertyList'), list):
                continue
            pairs = item['propertyList']
            if not pairs or any(not isinstance(p, dict) or not p.get('propertyText') or not p.get('valueText') for p in pairs):
                continue
            rows.append({
                'spec': ' / '.join(f"{p['propertyText']}: {p['valueText']}" for p in pairs)[:300],
                'price': _price(item.get('priceInCent'), cents=True),
                'quantity': _quantity(item.get('quantity')),
            })
    return rows


def extract_item_fields_from_pc_detail(api_response):
    """从 mtop.taobao.idle.pc.detail 响应或 itemDO 中提取标准化商品字段。"""
    payload = _mapping(api_response)
    if not payload:
        return None
    item_do = _extract_item_do(payload)
    if not item_do and any(k in payload for k in ('title', 'desc', 'description', 'soldPrice', 'price', 'itemSkuList')):
        item_do = payload
    if not item_do:
        return None

    raw_desc = item_do.get('desc') if isinstance(item_do.get('desc'), str) else item_do.get('description')
    item_description = raw_desc.strip()[:2000] if isinstance(raw_desc, str) else ''

    raw_title = item_do.get('title')
    item_title = raw_title.strip()[:200] if isinstance(raw_title, str) else ''
    if not item_title and item_description:
        first_line = item_description.splitlines()[0].strip()
        item_title = first_line[:60]

    if not item_title and not item_description:
        return None

    sold_price = item_do.get('soldPrice')
    raw_price = sold_price if sold_price not in (None, '') else item_do.get('price')
    item_price = str(raw_price).strip() if raw_price not in (None, '') else ''

    raw_cat = item_do.get('categoryId')
    item_category = str(raw_cat).strip() if raw_cat not in (None, '') else ''

    raw_sku_list = item_do.get('itemSkuList')
    sku_list = raw_sku_list if isinstance(raw_sku_list, list) and len(raw_sku_list) > 0 else []

    if sku_list:
        item_detail = json.dumps({'content': item_description, 'itemSkuList': sku_list}, ensure_ascii=False)
    else:
        item_detail = item_description

    return {
        'item_title': item_title,
        'item_description': item_description,
        'item_price': item_price,
        'item_category': item_category,
        'sku_list': sku_list,
        'item_detail': item_detail,
        'is_multi_spec': bool(sku_list),
    }


def parse_price_number(value) -> Optional[float]:
    """从数字或价格文本（如 '¥120.50'、'120元'）中提取非负浮点数。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            num = float(value)
        except (TypeError, ValueError):
            return None
        return num if num >= 0 and num == num and num != float('inf') else None
    text = str(value).strip()
    if not text:
        return None
    match = re.search(r'(\d+(?:\.\d+)?)', text)
    if not match:
        return None
    try:
        num = float(match.group(1))
        return num if num >= 0 and num == num and num != float('inf') else None
    except (TypeError, ValueError):
        return None


def _coerce_float(value, min_val: float = 0.0, max_val: Optional[float] = None) -> Optional[float]:
    if value is None or isinstance(value, bool) or str(value).strip() == '':
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num == float('inf') or num < min_val:
        return None
    if max_val is not None and num > max_val:
        num = max_val
    return round(num, 2)


def _coerce_int(value, min_val: int = 0, max_val: Optional[int] = None) -> Optional[int]:
    if value is None or isinstance(value, bool) or str(value).strip() == '':
        return None
    try:
        num = int(float(value))
    except (TypeError, ValueError):
        return None
    if num < min_val:
        return None
    if max_val is not None and num > max_val:
        num = max_val
    return num


def _format_price_text(value: float) -> str:
    if value is None:
        return ''
    return f'{int(value)}' if float(value).is_integer() else f'{value:.2f}'.rstrip('0').rstrip('.')


def normalize_bargain_config(raw_config) -> dict:
    """规范化议价配置结构：{'mode': ..., 'items': {item_id: {...}}}。"""
    parsed = _mapping(raw_config)
    mode = str(parsed.get('mode') or 'all_except_disabled').strip()
    if mode not in ('selected_only', 'all_except_disabled', 'none'):
        mode = 'all_except_disabled'

    raw_items = parsed.get('items')
    normalized_items = {}
    if isinstance(raw_items, dict):
        for raw_id, item_cfg in raw_items.items():
            item_id = str(raw_id or '').strip()
            if not item_id or not isinstance(item_cfg, dict):
                continue
            entry = {}
            if isinstance(item_cfg.get('allow_bargain'), bool):
                entry['allow_bargain'] = item_cfg['allow_bargain']
            min_price = _coerce_float(item_cfg.get('min_price'), min_val=0.0)
            if min_price is not None:
                entry['min_price'] = min_price
            max_pct = _coerce_int(item_cfg.get('max_discount_percent'), min_val=0, max_val=100)
            if max_pct is not None:
                entry['max_discount_percent'] = max_pct
            max_amt = _coerce_float(item_cfg.get('max_discount_amount'), min_val=0.0)
            if max_amt is not None:
                entry['max_discount_amount'] = max_amt
            max_rounds = _coerce_int(item_cfg.get('max_bargain_rounds'), min_val=1, max_val=20)
            if max_rounds is not None:
                entry['max_bargain_rounds'] = max_rounds
            if entry:
                normalized_items[item_id] = entry

    return {
        'mode': mode,
        'items': normalized_items,
    }


def resolve_item_bargain_policy(settings: dict, item_id: str = '', item_price=None) -> dict:
    """解析指定商品最终生效的议价权限与议价区间策略。"""
    settings = settings or {}
    config = normalize_bargain_config(settings.get('bargain_config'))
    mode = config['mode']
    normalized_item_id = str(item_id or '').strip()
    item_cfg = config['items'].get(normalized_item_id, {}) if normalized_item_id else {}

    default_pct = _coerce_int(settings.get('max_discount_percent'), min_val=0, max_val=100)
    if default_pct is None:
        default_pct = 10
    default_amt = _coerce_float(settings.get('max_discount_amount'), min_val=0.0)
    if default_amt is None:
        default_amt = 100.0
    default_rounds = _coerce_int(settings.get('max_bargain_rounds'), min_val=1, max_val=20)
    if default_rounds is None:
        default_rounds = 3

    if mode == 'none':
        allow_bargain = False
    elif mode == 'selected_only':
        allow_bargain = item_cfg.get('allow_bargain') is True
    else:
        if isinstance(item_cfg.get('allow_bargain'), bool):
            allow_bargain = item_cfg['allow_bargain']
        else:
            allow_bargain = True

    min_price = item_cfg.get('min_price')
    max_pct = item_cfg.get('max_discount_percent')
    if max_pct is None:
        max_pct = default_pct
    max_amt = item_cfg.get('max_discount_amount')
    if max_amt is None:
        max_amt = default_amt
    max_rounds = item_cfg.get('max_bargain_rounds')
    if max_rounds is None:
        max_rounds = default_rounds

    if not allow_bargain:
        summary = '不支持议价（一口价），买家要求降价或优惠时请礼貌婉拒并坚持标价'
    else:
        parts = []
        listed_price = parse_price_number(item_price)
        if min_price is not None:
            min_text = _format_price_text(min_price)
            if listed_price is not None and listed_price >= min_price:
                parts.append(f'议价区间：{_format_price_text(min_price)} ~ {_format_price_text(listed_price)} 元（最低底价 {min_text} 元）')
            else:
                parts.append(f'最低底价：{min_text} 元')
        parts.append(f'最多议价 {max_rounds} 轮')
        parts.append(f'最大可优惠 {max_pct}% 或 {_format_price_text(max_amt)} 元')
        summary = '允许议价；' + '，'.join(parts)

    return {
        'allow_bargain': allow_bargain,
        'mode': mode,
        'min_price': min_price,
        'max_discount_percent': max_pct,
        'max_discount_amount': max_amt,
        'max_bargain_rounds': max_rounds,
        'summary': summary,
    }


_HTML_TAG_RE = re.compile(r'<[^>]+>')
_URL_RE = re.compile(r'(?:https?://\S+|www\.\S+)', re.IGNORECASE)
_HASHTAG_RE = re.compile(r'#[\u4e00-\u9fffA-Za-z0-9_]{2,20}#?')
_DECORATIVE_LINE_RE = re.compile(r'^[=\-*~_·•…\s]{4,}$')
_MARKDOWN_INLINE_RE = re.compile(r'(\*\*|__|~~|`)')
_MARKDOWN_LINE_PREFIX_RE = re.compile(r'^\s*(?:#{1,6}\s+|[-*•]\s+|\d+[.、)]\s+)')
_KNOWN_MEDIA_PLACEHOLDER_RE = re.compile(
    r'\[(?:图片|表情|语音|视频|卡片消息|商品卡片|链接|位置|文件|动画表情|'
    r'微笑|呲牙|偷笑|捂脸|玫瑰|点赞|握手|抱拳|OK|ok|好的|比心|哭笑|大笑|汗|害羞|得意|拜拜|加油|谢谢)[^\]]{0,20}\]'
)
_INLINE_PLACEHOLDER_RE = _KNOWN_MEDIA_PLACEHOLDER_RE
_BOILERPLATE_PATTERNS = (
    re.compile(r'感兴趣的话点[“"\']?我想要[”"\']?(?:和我私聊吧?)?', re.IGNORECASE),
    re.compile(r'(?:闲鱼)?信用极好[。！!]*'),
    re.compile(r'实人认证[。！!]*'),
    re.compile(r'芝麻信用[^\n。！!]{0,12}'),
)

_GREETING_FILLER_TOKENS = (
    '你好呀', '你好啊', '你好', '您好', '哈喽', '老板你好', '谢谢老板', '好的老板',
    '老板', '亲亲', '亲', '请问', '在不在', '还在吗', '在吗', '在么', '在的',
    '好的谢谢', '好的', '好哒', '好滴', '嗯嗯', '哦哦', '谢谢', '感谢', '多谢',
    '收到', '知道了', '明白', '了解', '麻烦了', '辛苦了', '稍等', '等一下',
    'hello', 'hi', 'ok', '好', '嗯', '哦', '行', '呀', '啊', '呢', '哈', '啦', '呗', '吗', '么',
)
_GREETING_FILLER_RE = re.compile(
    '|'.join(re.escape(tok) for tok in sorted(_GREETING_FILLER_TOKENS, key=len, reverse=True)),
    re.IGNORECASE,
)


def _strip_markdown_artifacts(text: str) -> str:
    lines = []
    for line in str(text or '').splitlines():
        cleaned = _MARKDOWN_LINE_PREFIX_RE.sub('', line)
        cleaned = _MARKDOWN_INLINE_RE.sub('', cleaned)
        lines.append(cleaned)
    return '\n'.join(lines)


def _is_address_like(text: str) -> bool:
    return (
        any(p in text for p in ('省', '市'))
        and any(a in text for a in ('区', '县', '镇', '街', '路', '号'))
        and len(text) >= 10
    )


def _redact_private_info(text: str) -> str:
    redacted = re.sub(r'(?<!\d)1[3-9]\d{9}(?!\d)', '[手机号]', text)
    redacted = re.sub(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', '[邮箱]', redacted)
    redacted = re.sub(r'(?<!\d)\d{10,}(?!\d)', '[编号]', redacted)
    return redacted


def _is_pure_greeting_or_chitchat(text: str) -> bool:
    dedup_key = _normalize_for_dedup(text)
    if not dedup_key:
        return True
    if dedup_key in _NOISE_EXACT_MESSAGES:
        return True
    remainder = _GREETING_FILLER_RE.sub('', dedup_key)
    return not remainder


def denoise_item_text(text: str, *, max_len: int = 800, strip_urls: bool = True) -> str:
    """清洗商品描述/说明中的 HTML、平台套话、标签云、装饰线与重复行（可选去链接）。"""
    raw = str(text or '')
    if not raw.strip():
        return ''
    cleaned = _HTML_TAG_RE.sub(' ', raw)
    if strip_urls:
        cleaned = _URL_RE.sub(' ', cleaned)
    for pattern in _BOILERPLATE_PATTERNS:
        cleaned = pattern.sub('', cleaned)

    seen_lines = set()
    kept_lines = []
    for line in cleaned.splitlines():
        cur = line.strip()
        if not cur:
            continue
        if _DECORATIVE_LINE_RE.match(cur):
            continue
        tags = _HASHTAG_RE.findall(cur)
        if tags:
            without_tags = _HASHTAG_RE.sub('', cur).strip()
            if not without_tags or len(tags) >= 2:
                cur = without_tags
                if not cur:
                    continue
        cur = _MARKDOWN_INLINE_RE.sub('', cur)
        cur = re.sub(r'([！!？?。.,，~～])\1{2,}', r'\1', cur)
        cur = re.sub(r'[ \t]{2,}', ' ', cur).strip()
        if not cur or _DECORATIVE_LINE_RE.match(cur):
            continue
        dedup_key = _normalize_for_dedup(cur)
        if dedup_key and dedup_key in seen_lines:
            continue
        if dedup_key:
            seen_lines.add(dedup_key)
        kept_lines.append(cur)

    result = '\n'.join(kept_lines).strip()
    if max_len > 0 and len(result) > max_len:
        result = result[:max_len].rstrip()
    return result


def format_item_auto_reply_context(item_reply_content: str = '', item_keywords=None) -> str:
    """将指定商品回复内容与商品专用文本关键词整理为去噪后的 AI 参考上下文（保留卖家填写的链接）。"""
    sections = []
    reply_text = denoise_item_text(str(item_reply_content or '').strip(), max_len=800, strip_urls=False)
    if reply_text:
        sections.append(f'指定商品自动回复内容：\n{reply_text}')

    kw_lines = []
    if isinstance(item_keywords, list):
        for kw in item_keywords:
            if not isinstance(kw, dict):
                continue
            kw_type = str(kw.get('type') or 'text').strip().lower()
            if kw_type == 'image':
                continue
            word = re.sub(r'\s+', ' ', _HTML_TAG_RE.sub(' ', str(kw.get('keyword') or ''))).strip()
            reply = re.sub(r'\s+', ' ', _HTML_TAG_RE.sub(' ', str(kw.get('reply') or ''))).strip()
            if not word or not reply:
                continue
            if _is_pure_greeting_or_chitchat(reply):
                continue
            kw_lines.append(f'- 买家问「{word[:80]}」可参考回复：{reply[:200]}')
            if len(kw_lines) >= 15:
                break
    if kw_lines:
        sections.append('商品专属关键词参考问答：\n' + '\n'.join(kw_lines))

    return '\n\n'.join(sections)[:1200]


_NOISE_EXACT_MESSAGES = {
    '在吗', '在么', '在不在', '在', '你好', '您好', '哈喽', 'hi', 'hello',
    '好的', '好', '好哒', '好滴', '嗯', '嗯嗯', '哦', '哦哦', '行', '可以', 'ok',
    '收到', '谢谢', '感谢', '谢了', '多谢', '没事', '不用', '好的谢谢', '知道了',
    '明白', '了解', '已拍', '拍了', '已拍下', '拍好了', '还在吗', '在的', '亲在的',
    '老板你好', '谢谢老板', '好的老板', '麻烦了', '辛苦了', '稍等', '等一下',
}

_NOISE_SUBSTRINGS = (
    '我已拍下', '待付款', '待发货', '等待卖家发货', '等待你发货', '确认收货',
    '交易关闭', '快给ta一个评价', '不想宝贝被砍价', 'ai正在帮你回复',
    '小心假客服骗钱', '蚂蚁森林能量', '曝光卡', '商品信息近期有过变更',
    '工作台通知', '钱款已原路退返', '我已小刀', '已成功小刀',
    '发来一条消息', '发来一条新消息', '我已付款', '快去发货', '卖家已发货',
    '买家已签收', '申请退款', '发起退款', '订单编号', '已改价',
    '自动回复', '系统消息', '温馨提示', '欢迎光临', '点击下方',
    '卡片消息', '语音通话', '视频通话',
    '等等，这个我需要看一看', '等等，这个问题我需要看看',
    '卡密', '兑换码', '激活码', '提取码', 'pan.baidu.com', 'quark.cn',
    'alipan.com', 'aliyundrive.com', '运单号', '快递单号', '收货地址',
    '加我微信', '微信号', '加vx', '加v',
)

_CONVERSATION_SYSTEM_NOISE_SUBSTRINGS = (
    '我已拍下', '待付款', '待发货', '等待卖家发货', '等待你发货', '确认收货',
    '交易关闭', '快给ta一个评价', '不想宝贝被砍价', 'ai正在帮你回复',
    '小心假客服骗钱', '蚂蚁森林能量', '曝光卡', '商品信息近期有过变更',
    '工作台通知', '钱款已原路退返', '我已小刀', '已成功小刀',
    '发来一条消息', '发来一条新消息', '我已付款', '快去发货', '卖家已发货',
    '买家已签收', '系统消息', '温馨提示', '点击下方',
    '卡片消息', '语音通话', '视频通话',
    '等等，这个我需要看一看', '等等，这个问题我需要看看',
)

_IGNORED_REPLY_SOURCES = {'默认', '指定商品', '自动发货', '发货', '系统'}


def _normalize_for_dedup(text: str) -> str:
    return re.sub(r'[\s\.,!?;:~～，。！？；：、…\'\"“”‘’（）()【】\[\]]+', '', str(text or '').lower())


def sanitize_chat_text_for_prompt(text: str) -> str:
    """清洗并脱敏单条历史聊天文本；若为噪音、系统消息或敏感发货内容则返回空串。"""
    raw = str(text or '').strip()
    if not raw:
        return ''
    raw_lower = raw.lower()
    if any(token in raw_lower for token in _NOISE_SUBSTRINGS):
        return ''
    if re.fullmatch(r'\[[^\]]{1,40}\]', raw):
        return ''

    cleaned = _KNOWN_MEDIA_PLACEHOLDER_RE.sub(' ', raw)
    cleaned = _INLINE_PLACEHOLDER_RE.sub(' ', cleaned)
    cleaned = _URL_RE.sub(' ', cleaned)
    cleaned = _strip_markdown_artifacts(cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    if not cleaned:
        return ''
    if re.fullmatch(r'[\W\d_]+', cleaned):
        return ''
    if len(cleaned) < 2:
        return ''
    if _is_address_like(cleaned):
        return ''
    if _is_pure_greeting_or_chitchat(cleaned):
        return ''

    redacted = _redact_private_info(cleaned)
    return redacted[:220]


def sanitize_conversation_message_for_prompt(text: str, role: str = 'user', *, max_len: int = 160) -> str:
    """清洗当前会话上下文消息：仅过滤平台系统卡片/占位符/纯地址行，保留买家正常售后与业务提问并脱敏隐私。"""
    _ = role
    raw = str(text or '').strip()
    if not raw:
        return ''
    raw_lower = raw.lower()
    if any(token in raw_lower for token in _CONVERSATION_SYSTEM_NOISE_SUBSTRINGS):
        return ''
    if re.fullmatch(r'\[[^\]]{1,40}\]', raw):
        return ''
    if _is_address_like(raw):
        return ''

    cleaned = _KNOWN_MEDIA_PLACEHOLDER_RE.sub(' ', raw)
    cleaned = _INLINE_PLACEHOLDER_RE.sub(' ', cleaned)
    cleaned = _URL_RE.sub(' ', cleaned)
    cleaned = _strip_markdown_artifacts(cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    if not cleaned:
        return ''
    redacted = _redact_private_info(cleaned)
    if max_len > 0 and len(redacted) > max_len:
        redacted = redacted[:max_len].rstrip()
    return redacted


def build_conversation_history_context(
    history_messages: list,
    *,
    max_messages: int = 8,
    max_msg_chars: int = 160,
    max_total_chars: int = 800,
) -> str:
    """构建去噪后的当前会话历史上下文（保留最近有效轮次，避免长回复滚雪球）。"""
    if not isinstance(history_messages, list) or not history_messages:
        return ''

    cleaned_entries = []
    last_key = None
    for msg in history_messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get('role') or '').strip().lower()
        if role not in ('user', 'assistant'):
            continue
        text = sanitize_conversation_message_for_prompt(msg.get('content', ''), role=role, max_len=max_msg_chars)
        if not text:
            continue
        norm_key = (role, _normalize_for_dedup(text))
        if norm_key == last_key:
            continue
        last_key = norm_key
        label = '买家' if role == 'user' else '我'
        cleaned_entries.append(f'{label}: {text}')

    if not cleaned_entries:
        return ''

    recent = cleaned_entries[-max_messages:] if max_messages > 0 else cleaned_entries
    selected = []
    total_chars = 0
    for line in reversed(recent):
        extra = len(line) + (1 if selected else 0)
        if selected and max_total_chars > 0 and total_chars + extra > max_total_chars:
            break
        selected.append(line)
        total_chars += extra
    selected.reverse()
    return '\n'.join(selected)


def sanitize_current_user_message_for_prompt(text: str, *, max_len: int = 500) -> str:
    """清洗当前买家消息中的表情/图片占位符与多余空白；若洗空则回退原文本。"""
    raw = str(text or '').strip()
    if not raw:
        return ''
    cleaned = re.sub(r'^(?:系统提示|系统消息)\s*[:：]\s*', '', raw)
    cleaned = _KNOWN_MEDIA_PLACEHOLDER_RE.sub(' ', cleaned)
    cleaned = _INLINE_PLACEHOLDER_RE.sub(' ', cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    final = cleaned if cleaned else raw
    if max_len > 0 and len(final) > max_len:
        final = final[:max_len].rstrip()
    return final


def build_item_chat_history_context(messages: list, *, max_pairs: int = 6, max_chars: int = 900) -> str:
    """从按时间正序排列的同商品历史消息列表中提取去噪、脱敏且人工优先的问答摘要。"""
    if not isinstance(messages, list) or not messages:
        return ''

    grouped = {}
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        content_type = msg.get('content_type')
        if content_type not in (None, 1, '1'):
            continue

        raw_direction = msg.get('direction')
        if raw_direction in (1, '1', 2, '2'):
            direction = int(raw_direction)
        else:
            role = str(msg.get('role') or '').strip().lower()
            if role == 'user':
                direction = 2
            elif role == 'assistant':
                direction = 1
            else:
                continue

        reply_source = str(msg.get('reply_source') or '').strip()
        if direction == 1 and reply_source in _IGNORED_REPLY_SOURCES:
            continue

        cleaned = sanitize_chat_text_for_prompt(msg.get('content', ''))
        if not cleaned:
            continue

        chat_key = str(msg.get('chat_id') or '_default_').strip()
        grouped.setdefault(chat_key, []).append({
            'direction': direction,
            'text': cleaned,
            'is_manual': direction == 1 and reply_source == '手动',
            'order_idx': idx,
        })

    qa_pairs = []
    for chat_msgs in grouped.values():
        buyer_parts = []
        seller_parts = []
        seller_manual = False
        last_order = 0

        def flush_pair():
            if buyer_parts and seller_parts:
                q_text = '；'.join(buyer_parts)[:120]
                a_text = '；'.join(seller_parts)[:160]
                qa_pairs.append({
                    'q': q_text,
                    'a': a_text,
                    'is_manual': seller_manual,
                    'order_idx': last_order,
                })

        for entry in chat_msgs:
            if entry['direction'] == 2:
                if seller_parts:
                    flush_pair()
                    buyer_parts = []
                    seller_parts = []
                    seller_manual = False
                if not buyer_parts or buyer_parts[-1] != entry['text']:
                    buyer_parts.append(entry['text'])
            else:
                if not buyer_parts:
                    continue
                if not seller_parts or seller_parts[-1] != entry['text']:
                    seller_parts.append(entry['text'])
                if entry['is_manual']:
                    seller_manual = True
                last_order = entry['order_idx']
        flush_pair()

    if not qa_pairs:
        return ''

    # 人工真实回复优先，其次按最近时间排序
    qa_pairs.sort(key=lambda item: (1 if item['is_manual'] else 0, item['order_idx']), reverse=True)

    selected_blocks = []
    seen_pairs = set()
    seen_answers = set()
    total_chars = 0

    for pair in qa_pairs:
        norm_q = _normalize_for_dedup(pair['q'])
        norm_a = _normalize_for_dedup(pair['a'])
        if not norm_q or not norm_a:
            continue
        if (norm_q, norm_a) in seen_pairs:
            continue
        if norm_a in seen_answers:
            continue

        block = f"- 买家问：{pair['q']}\n  卖家答：{pair['a']}"
        extra_len = len(block) + (1 if selected_blocks else 0)
        if selected_blocks and total_chars + extra_len > max_chars:
            continue

        seen_pairs.add((norm_q, norm_a))
        seen_answers.add(norm_a)
        selected_blocks.append(block)
        total_chars += extra_len
        if len(selected_blocks) >= max_pairs:
            break

    return '\n'.join(selected_blocks)


def extract_sku_specs_json_rows(value):
    items = value
    if isinstance(value, str):
        try:
            items = json.loads(value)
        except (TypeError, ValueError):
            return []
    if not isinstance(items, list):
        return []
    rows = []
    for item in items[:50]:
        if not isinstance(item, dict):
            continue
        pairs = []
        n1 = str(item.get('spec_name') or '').strip()
        v1 = str(item.get('spec_value') or '').strip()
        if not n1 or not v1:
            continue
        pairs.append(f'{n1}: {v1}')
        n2 = str(item.get('spec_name_2') or '').strip()
        v2 = str(item.get('spec_value_2') or '').strip()
        if n2 or v2:
            if not n2 or not v2:
                continue
            pairs.append(f'{n2}: {v2}')
        rows.append({
            'spec': ' / '.join(pairs)[:300],
            'price': _price(item.get('price')),
            'quantity': _quantity(item.get('quantity')),
        })
    return rows


def build_ai_item_info(raw, auto_reply_context='', item_chat_history_context=''):
    raw = raw or {}
    detail = raw.get('item_detail')
    sku_rows = extract_sku_rows(detail)
    if not sku_rows:
        sku_rows = extract_sku_specs_json_rows(raw.get('sku_specs_json'))
    merged_auto_reply = str(auto_reply_context or raw.get('auto_reply_context') or '').strip()[:2500]
    merged_chat_history = str(item_chat_history_context or raw.get('item_chat_history_context') or '').strip()[:1500]
    return {
        'title': str(raw.get('item_title') or '未知商品')[:200],
        'price': raw.get('item_price') if raw.get('item_price') not in (None, '') else '未知',
        'desc': readable_description(detail, raw.get('item_description')),
        'ai_prompt': str(raw.get('ai_prompt') or '')[:4000],
        'sku_rows': sku_rows,
        'is_multi_spec': bool(raw.get('is_multi_spec')),
        'auto_reply_context': merged_auto_reply,
        'item_chat_history_context': merged_chat_history,
    }


def format_ai_item_context(info):
    desc_text = denoise_item_text(readable_description(info.get('desc')), max_len=800) or '暂无商品描述'
    lines = [
        f"商品标题: {str(info.get('title') or '未知')[:200]}",
        f"商品参考价格: {info.get('price', '未知')}",
        f"商品描述: {desc_text}",
    ]
    if info.get('ai_prompt'):
        prompt_text = denoise_item_text(str(info['ai_prompt']), max_len=1500, strip_urls=False)
        if prompt_text:
            lines.append(f"商品专属说明: {prompt_text}")
    if info.get('auto_reply_context'):
        auto_text = denoise_item_text(str(info['auto_reply_context']), max_len=1200, strip_urls=False)
        if auto_text:
            lines.append(f"商品自动回复参考（仅供事实参考，请用自己简短口吻表达）：\n{auto_text}")
    rows = info.get('sku_rows') or []
    if rows:
        lines.append('已知规格资料（最近一次记录，不代表实时库存）：')
        for row in rows[:50]:
            price = f"{row['price']}元" if row.get('price') is not None else '价格未知'
            quantity = f"库存{row['quantity']}" if row.get('quantity') is not None else '库存未知'
            lines.append(f"- {row['spec']}：{price}，{quantity}")
    if rows or info.get('is_multi_spec'):
        lines.append('规格报价规则：买家未明确规格时先询问；只使用对应规格的已知价格，不能把参考价用于所有规格。')
        lines.append('缺少规格价格或库存时说明尚需确认，不编造信息；库存为0的规格不要推荐下单。')
    return '\n'.join(lines)


def normalize_item_system_prompts(raw_custom_prompts) -> dict:
    """规范化 custom_prompts JSON 中的指定商品系统提示词映射。"""
    parsed = _mapping(raw_custom_prompts)
    if not parsed:
        return {}
    source = parsed.get('item_system_prompts')
    if not isinstance(source, dict):
        return {}
    raw_items = source

    normalized = {}
    for raw_id, raw_entry in raw_items.items():
        item_id = str(raw_id or '').strip()
        if not item_id:
            continue
        if isinstance(raw_entry, str):
            prompt = raw_entry.strip()[:4000]
            mode = 'append'
        elif isinstance(raw_entry, dict):
            prompt = str(raw_entry.get('prompt') or '').strip()[:4000]
            raw_mode = str(raw_entry.get('mode') or '').strip().lower()
            mode = 'replace' if raw_mode == 'replace' else 'append'
        else:
            continue
        if not prompt:
            continue
        normalized[item_id] = {'prompt': prompt, 'mode': mode}
    return normalized


def resolve_item_system_prompt(raw_custom_prompts, item_id: str = '') -> dict:
    """解析指定商品最终生效的专属系统提示词配置。"""
    normalized_item_id = str(item_id or '').strip()
    if not normalized_item_id:
        return {'enabled': False, 'item_id': '', 'prompt': '', 'mode': 'append'}
    mapping = normalize_item_system_prompts(raw_custom_prompts)
    entry = mapping.get(normalized_item_id)
    if not entry:
        return {'enabled': False, 'item_id': normalized_item_id, 'prompt': '', 'mode': 'append'}
    return {
        'enabled': True,
        'item_id': normalized_item_id,
        'prompt': entry['prompt'],
        'mode': entry['mode'],
    }
