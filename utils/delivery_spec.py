"""自动发货规则规格模型、闲鱼 SKU 提取与匹配工具。"""

import json
from typing import Any, Dict, List, Optional


def normalize_spec_text(value: Any) -> str:
    """规格匹配标准化：忽略大小写、前后空白、半角/全角空格差异。"""
    if value is None:
        return ''
    return str(value).strip().lower().replace(' ', '').replace('\u3000', '')


def split_bound_item_ids(raw: Any) -> List[str]:
    """将商品ID（换行/逗号分隔字符串或列表）拆分为去重保序列表。"""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        parts = [str(x).strip() for x in raw]
    else:
        parts = [x.strip() for x in str(raw).splitlines()]
    seen = set()
    result: List[str] = []
    for part in parts:
        for piece in part.split(','):
            cleaned = piece.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
    return result


def normalize_spec_rules(raw_spec_rules: Any, *, strict: bool = False) -> List[Dict[str, str]]:
    """规范化发货规则的规格匹配条目列表。

    每条结构：
    {
      "item_id": "1107562711691",  # 空串表示不限定商品ID（关键字模式或旧迁移规则）
      "spec_name": "款式",
      "spec_value": "win 版",
      "spec_name_2": "远程",        # 单规格为空串
      "spec_value_2": "自行安装"    # 单规格为空串
    }
    """
    if raw_spec_rules is None:
        return []

    parsed = raw_spec_rules
    if isinstance(raw_spec_rules, str):
        text = raw_spec_rules.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError) as exc:
            if strict:
                raise ValueError("规格配置 JSON 格式无效") from exc
            return []

    if not isinstance(parsed, list):
        if strict:
            raise ValueError("规格配置必须是数组")
        return []

    seen = set()
    normalized: List[Dict[str, str]] = []
    for idx, entry in enumerate(parsed, start=1):
        if not isinstance(entry, dict):
            if strict:
                raise ValueError(f"第 {idx} 条规格配置格式无效")
            continue

        item_id = str(entry.get('item_id') or '').strip()
        spec_name = str(entry.get('spec_name') or '').strip()
        spec_value = str(entry.get('spec_value') or '').strip()
        spec_name_2 = str(entry.get('spec_name_2') or '').strip()
        spec_value_2 = str(entry.get('spec_value_2') or '').strip()

        if not spec_name or not spec_value:
            if strict:
                raise ValueError(f"第 {idx} 条规格缺少规格1名称或规格1值")
            continue

        if bool(spec_name_2) != bool(spec_value_2):
            if strict:
                raise ValueError(f"第 {idx} 条规格的规格2名称与规格2值需同时填写")
            spec_name_2 = ''
            spec_value_2 = ''

        dedupe_key = (
            item_id,
            normalize_spec_text(spec_name),
            normalize_spec_text(spec_value),
            normalize_spec_text(spec_name_2),
            normalize_spec_text(spec_value_2),
        )
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        normalized.append({
            'item_id': item_id,
            'spec_name': spec_name,
            'spec_value': spec_value,
            'spec_name_2': spec_name_2,
            'spec_value_2': spec_value_2,
        })

    return normalized


def parse_spec_rules_json(raw_json: Any) -> Optional[List[Dict[str, str]]]:
    """区分 NULL（未设置/历史未迁移）与已显式设置的列表（含 [] 通用规则）。"""
    if raw_json is None:
        return None
    if isinstance(raw_json, str) and not raw_json.strip():
        return None
    return normalize_spec_rules(raw_json, strict=False)


def serialize_spec_rules(spec_rules: Optional[List[Dict[str, str]]], *, strict: bool = False) -> Optional[str]:
    """序列化规格列表；None 保持为 None，[] 序列化为 '[]'。"""
    if spec_rules is None:
        return None
    normalized = normalize_spec_rules(spec_rules, strict=strict)
    return json.dumps(normalized, ensure_ascii=False)


def build_legacy_spec_rules(
    *,
    bound_item_id: Any = None,
    legacy_card_is_multi_spec: Any = False,
    legacy_spec_name: Any = None,
    legacy_spec_value: Any = None,
    legacy_spec_name_2: Any = None,
    legacy_spec_value_2: Any = None,
) -> List[Dict[str, str]]:
    """从旧版多规格卡券字段构造等效的发货规则规格条目。"""
    if not legacy_card_is_multi_spec:
        return []
    s1n = str(legacy_spec_name or '').strip()
    s1v = str(legacy_spec_value or '').strip()
    if not s1n or not s1v:
        return []
    s2n = str(legacy_spec_name_2 or '').strip()
    s2v = str(legacy_spec_value_2 or '').strip()
    if bool(s2n) != bool(s2v):
        s2n = ''
        s2v = ''

    bound_ids = split_bound_item_ids(bound_item_id)
    if bound_ids:
        return [
            {
                'item_id': bid,
                'spec_name': s1n,
                'spec_value': s1v,
                'spec_name_2': s2n,
                'spec_value_2': s2v,
            }
            for bid in bound_ids
        ]
    return [{
        'item_id': '',
        'spec_name': s1n,
        'spec_value': s1v,
        'spec_name_2': s2n,
        'spec_value_2': s2v,
    }]


def resolve_effective_spec_rules(
    rule_spec_rules_json: Any,
    *,
    bound_item_id: Any = None,
    legacy_card_is_multi_spec: Any = False,
    legacy_spec_name: Any = None,
    legacy_spec_value: Any = None,
    legacy_spec_name_2: Any = None,
    legacy_spec_value_2: Any = None,
) -> List[Dict[str, str]]:
    """解析发货规则的生效规格列表：规则自身优先，NULL 时回退旧卡券规格，'[]' 表示明确无规格。"""
    parsed = parse_spec_rules_json(rule_spec_rules_json)
    if parsed is not None:
        return parsed
    return build_legacy_spec_rules(
        bound_item_id=bound_item_id,
        legacy_card_is_multi_spec=legacy_card_is_multi_spec,
        legacy_spec_name=legacy_spec_name,
        legacy_spec_value=legacy_spec_value,
        legacy_spec_name_2=legacy_spec_name_2,
        legacy_spec_value_2=legacy_spec_value_2,
    )


def get_spec_entry_mode(entry: Optional[Dict[str, Any]]) -> str:
    """返回单条规格的维度模式：two_spec / one_spec / no_spec。"""
    if not isinstance(entry, dict):
        return 'no_spec'
    s1n = str(entry.get('spec_name') or '').strip()
    s1v = str(entry.get('spec_value') or '').strip()
    s2n = str(entry.get('spec_name_2') or '').strip()
    s2v = str(entry.get('spec_value_2') or '').strip()
    if s1n and s1v and s2n and s2v:
        return 'two_spec'
    if s1n and s1v:
        return 'one_spec'
    return 'no_spec'


def find_matching_spec_entry(
    spec_rules: List[Dict[str, str]],
    *,
    spec_name: Any,
    spec_value: Any,
    spec_name_2: Any = '',
    spec_value_2: Any = '',
    expected_mode: Optional[str] = None,
    target_item_id: Optional[str] = None,
    bound_item_ids: Optional[List[str]] = None,
) -> Optional[Dict[str, str]]:
    """在规则的规格列表中查找与订单规格完全匹配的条目。"""
    norm_s1n = normalize_spec_text(spec_name)
    norm_s1v = normalize_spec_text(spec_value)
    norm_s2n = normalize_spec_text(spec_name_2)
    norm_s2v = normalize_spec_text(spec_value_2)

    if not norm_s1n or not norm_s1v:
        return None

    mode = expected_mode or ('two_spec' if (norm_s2n and norm_s2v) else 'one_spec')
    if mode not in {'one_spec', 'two_spec'}:
        return None
    if mode == 'two_spec' and not (norm_s2n and norm_s2v):
        return None

    clean_target_item_id = str(target_item_id or '').strip()
    bound_set = set(bound_item_ids or [])

    for entry in spec_rules or []:
        entry_mode = get_spec_entry_mode(entry)
        if entry_mode != mode:
            continue

        entry_item_id = str(entry.get('item_id') or '').strip()
        if clean_target_item_id:
            if entry_item_id:
                if entry_item_id != clean_target_item_id:
                    continue
            elif clean_target_item_id not in bound_set:
                continue

        if (
            normalize_spec_text(entry.get('spec_name')) != norm_s1n
            or normalize_spec_text(entry.get('spec_value')) != norm_s1v
        ):
            continue

        if mode == 'two_spec':
            if (
                normalize_spec_text(entry.get('spec_name_2')) != norm_s2n
                or normalize_spec_text(entry.get('spec_value_2')) != norm_s2v
            ):
                continue

        return dict(entry)

    return None


def normalize_item_sku_specs(raw_specs: Any, *, default_source: str = 'cache') -> List[Dict[str, Any]]:
    """规范化商品缓存的 SKU 规格列表。"""
    if raw_specs is None:
        return []
    parsed = raw_specs
    if isinstance(raw_specs, str):
        text = raw_specs.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            return []
    if not isinstance(parsed, list):
        return []

    seen = set()
    result: List[Dict[str, Any]] = []
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        s1n = str(entry.get('spec_name') or '').strip()
        s1v = str(entry.get('spec_value') or '').strip()
        if not s1n or not s1v:
            continue
        s2n = str(entry.get('spec_name_2') or '').strip()
        s2v = str(entry.get('spec_value_2') or '').strip()
        if bool(s2n) != bool(s2v):
            s2n = ''
            s2v = ''

        dedupe_key = (
            normalize_spec_text(s1n),
            normalize_spec_text(s1v),
            normalize_spec_text(s2n),
            normalize_spec_text(s2v),
        )
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)

        price_val = entry.get('price')
        price_str = '' if price_val is None else str(price_val).strip()
        qty_raw = entry.get('quantity')
        try:
            quantity = int(qty_raw) if qty_raw is not None and str(qty_raw).strip() != '' else None
        except (TypeError, ValueError):
            quantity = None

        result.append({
            'sku_id': str(entry.get('sku_id') or '').strip(),
            'spec_name': s1n,
            'spec_value': s1v,
            'spec_name_2': s2n,
            'spec_value_2': s2v,
            'price': price_str,
            'quantity': quantity,
            'source': str(entry.get('source') or default_source).strip() or default_source,
        })
    return result


def extract_sku_specs_from_awesome_detail(payload: Any) -> List[Dict[str, Any]]:
    """从闲鱼 mtop.taobao.idle.awesome.detail 响应中提取结构化 SKU 列表。"""
    obj = payload
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            return []
        if text.startswith('mtopjsonp') and '(' in text and text.endswith(')'):
            text = text[text.index('(') + 1:-1].strip()
        try:
            obj = json.loads(text)
        except (ValueError, TypeError):
            return []

    if not isinstance(obj, dict):
        return []

    data = obj.get('data') if isinstance(obj.get('data'), dict) else obj
    item_do = data.get('itemDO') if isinstance(data.get('itemDO'), dict) else data
    raw_sku_list = item_do.get('skuList')
    if not isinstance(raw_sku_list, list) or not raw_sku_list:
        raw_sku_list = item_do.get('idleItemSkuList')
    if not isinstance(raw_sku_list, list) or not raw_sku_list:
        return []

    extracted: List[Dict[str, Any]] = []
    for sku in raw_sku_list:
        if not isinstance(sku, dict):
            continue
        prop_list = sku.get('propertyList')
        if not isinstance(prop_list, list) or not prop_list:
            continue

        sorted_props = sorted(
            [p for p in prop_list if isinstance(p, dict)],
            key=lambda p: (
                int(p.get('propertySortOrder') or 0)
                if str(p.get('propertySortOrder') or '').lstrip('-').isdigit()
                else 0
            ),
        )
        pairs: List[tuple] = []
        for prop in sorted_props:
            p_name = str(prop.get('propertyText') or prop.get('propertyName') or '').strip()
            p_val = str(
                prop.get('valueText')
                or prop.get('actualValueText')
                or prop.get('propertyValue')
                or ''
            ).strip()
            if p_name and p_val:
                pairs.append((p_name, p_val))
        if not pairs:
            continue

        s1n, s1v = pairs[0]
        s2n, s2v = pairs[1] if len(pairs) >= 2 else ('', '')

        price_str = ''
        price_cent = sku.get('priceInCent')
        if price_cent is None:
            price_cent = sku.get('price')
        if price_cent is not None and str(price_cent).strip() != '':
            try:
                cents = int(price_cent)
                price_str = f"{cents / 100:.2f}"
            except (TypeError, ValueError):
                price_str = str(price_cent).strip()

        extracted.append({
            'sku_id': str(sku.get('skuId') or sku.get('sku_id') or '').strip(),
            'spec_name': s1n,
            'spec_value': s1v,
            'spec_name_2': s2n,
            'spec_value_2': s2v,
            'price': price_str,
            'quantity': sku.get('quantity'),
            'source': 'cache',
        })

    return normalize_item_sku_specs(extracted, default_source='cache')


def detect_list_item_multi_spec(card_data: Any) -> Optional[bool]:
    """从闲鱼商品列表项（mtop.idle.web.xyh.item.list）解析当前是否为多规格商品。

    - 明确携带 isSKU/hasSku/isMultiSpec 字段时按布尔真假返回；
    - 携带非空 detailParams/detail_params（真实列表接口数据）但省略 isSKU 时，返回 False；
    - 完全缺少相关元数据时返回 None（避免覆盖未知状态）。
    """
    if not isinstance(card_data, dict):
        return None

    def _parse_flag(raw: Any) -> Optional[bool]:
        if raw is None:
            return None
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)):
            return bool(raw)
        text = str(raw).strip().lower()
        if not text:
            return None
        if text in {'1', 'true', 'yes', 'y', 'on'}:
            return True
        if text in {'0', 'false', 'no', 'n', 'off'}:
            return False
        return None

    detail_params = card_data.get('detailParams')
    if not isinstance(detail_params, dict):
        detail_params = card_data.get('detail_params')

    for source in (detail_params, card_data):
        if not isinstance(source, dict):
            continue
        for key in ('isSKU', 'isSku', 'is_sku', 'hasSku', 'hasSKU', 'isMultiSpec', 'is_multi_spec'):
            if key in source:
                parsed = _parse_flag(source.get(key))
                if parsed is not None:
                    return parsed

    if isinstance(detail_params, dict) and detail_params:
        return False
    return None


def migrate_spec_rules_item_id(raw_spec_rules_json: Any, old_item_id: str, new_item_id: str) -> Optional[str]:
    """自动续售替换商品ID时，为 spec_rules 中关联旧商品的规格条目追加新商品条目。"""
    parsed = parse_spec_rules_json(raw_spec_rules_json)
    if not parsed:
        return None
    old_id = str(old_item_id or '').strip()
    new_id = str(new_item_id or '').strip()
    if not old_id or not new_id or old_id == new_id:
        return None

    cloned = list(parsed)
    changed = False
    for entry in parsed:
        if entry.get('item_id') == old_id:
            cloned.append({
                'item_id': new_id,
                'spec_name': entry['spec_name'],
                'spec_value': entry['spec_value'],
                'spec_name_2': entry.get('spec_name_2', ''),
                'spec_value_2': entry.get('spec_value_2', ''),
            })
            changed = True
    if not changed:
        return None
    return serialize_spec_rules(cloned, strict=False)
