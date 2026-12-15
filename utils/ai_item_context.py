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


def format_item_auto_reply_context(item_reply_content: str = '', item_keywords=None) -> str:
    """将指定商品回复内容与商品专用文本关键词整理为 AI 参考上下文。"""
    sections = []
    reply_text = str(item_reply_content or '').strip()
    if reply_text:
        sections.append(f'指定商品自动回复内容：\n{reply_text[:1500]}')

    kw_lines = []
    if isinstance(item_keywords, list):
        for kw in item_keywords:
            if not isinstance(kw, dict):
                continue
            kw_type = str(kw.get('type') or 'text').strip().lower()
            if kw_type == 'image':
                continue
            word = str(kw.get('keyword') or '').strip()
            reply = str(kw.get('reply') or '').strip()
            if word and reply:
                kw_lines.append(f'- 买家问「{word[:100]}」可参考回复：{reply[:400]}')
            if len(kw_lines) >= 20:
                break
    if kw_lines:
        sections.append('商品专属关键词参考问答：\n' + '\n'.join(kw_lines))

    return '\n\n'.join(sections)[:2500]


def build_ai_item_info(raw, auto_reply_context=''):
    raw = raw or {}
    detail = raw.get('item_detail')
    merged_auto_reply = str(auto_reply_context or raw.get('auto_reply_context') or '').strip()[:2500]
    return {
        'title': str(raw.get('item_title') or '未知商品')[:200],
        'price': raw.get('item_price') if raw.get('item_price') not in (None, '') else '未知',
        'desc': readable_description(detail, raw.get('item_description')),
        'ai_prompt': str(raw.get('ai_prompt') or '')[:4000],
        'sku_rows': extract_sku_rows(detail),
        'is_multi_spec': bool(raw.get('is_multi_spec')),
        'auto_reply_context': merged_auto_reply,
    }


def format_ai_item_context(info):
    lines = [
        f"商品标题: {str(info.get('title') or '未知')[:200]}",
        f"商品参考价格: {info.get('price', '未知')}",
        f"商品描述: {readable_description(info.get('desc'))}",
    ]
    if info.get('ai_prompt'):
        lines.append(f"商品专属说明: {str(info['ai_prompt'])[:4000]}")
    if info.get('auto_reply_context'):
        lines.append(f"商品自动回复参考内容（请结合买家问题自然表达，无需生硬照搬）：\n{str(info['auto_reply_context'])[:2500]}")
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
