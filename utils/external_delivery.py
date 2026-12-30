"""外部授权发货、触发模式隔离、API Token 鉴权与严格卡券响应解析工具。"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

VALID_TRIGGER_MODES = ('auto', 'manual_only', 'external_only')
VALID_DELIVERY_TRIGGERS = ('auto', 'manual', 'external')

EXTERNAL_TOKEN_PREFIX = 'xyext_'
VALID_EXTERNAL_TOKEN_SCOPES = (
    'orders:deliver',
    'orders:read',
    'products:publish',
    'products:read',
    'accounts:read',
    'cards:read',
    'cards:write',
    'delivery:read',
    'delivery:write',
    'messages:read',
    'messages:stream',
    'messages:send',
)
DEFAULT_EXTERNAL_TOKEN_SCOPES = ('orders:deliver', 'orders:read')

SENSITIVE_PLACEHOLDERS: Set[str] = {'delivery_token'}
CONTROLLED_PLACEHOLDERS: Set[str] = {
    'delivery_trigger',
    'delivery_request_id',
    'idempotency_key',
    'delivery_token',
}
BUSINESS_PLACEHOLDERS: Set[str] = {
    'order_id',
    'item_id',
    'buyer_id',
    'cookie_id',
    'spec_name',
    'spec_value',
    'timestamp',
    'order_amount',
    'order_quantity',
    'item_detail',
}
ALL_ALLOWED_PLACEHOLDERS: Set[str] = BUSINESS_PLACEHOLDERS | CONTROLLED_PLACEHOLDERS

STRICT_FAILURE_STATUSES: Set[str] = {
    'failed',
    'fail',
    'error',
    'rejected',
    'denied',
    'unauthorized',
    'forbidden',
    'invalid',
    'cancelled',
    'canceled',
}

STRICT_UNKNOWN_STATUSES: Set[str] = {
    'unknown',
    'timeout',
    'uncertain',
    'indeterminate',
    'needs_review',
}

DEFAULT_STRICT_SUCCESS_STATUSES: Set[str] = {
    'ok',
    'success',
    'succeeded',
    'ready',
    'completed',
    'delivered',
}

# 外部授权首次新领卡仅允许明确已付款待发货的订单状态
EXTERNAL_INITIAL_DELIVERABLE_ORDER_STATUSES: Set[str] = {'pending_ship'}
# 已有本地已发送记录、仅需补平台确认收尾时允许推进的订单状态
EXTERNAL_FINALIZE_ONLY_ORDER_STATUSES: Set[str] = {
    'pending_ship',
    'partial_pending_finalize',
    'partial_success',
}

EXTERNAL_REQUEST_ACTIVE_STATUSES: Set[str] = {'processing'}
EXTERNAL_REQUEST_REVIEW_STATUSES: Set[str] = {'unknown'}


def normalize_trigger_mode(value: Any, *, default: str = 'auto', strict: bool = False) -> str:
    """规范化发货规则触发模式。"""
    if value is None or str(value).strip() == '':
        return default
    normalized = str(value).strip().lower()
    if normalized in VALID_TRIGGER_MODES:
        return normalized
    if strict:
        raise ValueError(f"无效的触发模式: {value}，仅支持 {', '.join(VALID_TRIGGER_MODES)}")
    return default


def normalize_delivery_trigger(value: Any, *, default: str = 'auto') -> str:
    """规范化服务端可信触发来源。"""
    if value is None or str(value).strip() == '':
        return default
    normalized = str(value).strip().lower()
    if normalized in VALID_DELIVERY_TRIGGERS:
        return normalized
    return default


def evaluate_rule_trigger_access(trigger_mode: Any, delivery_trigger: Any) -> Dict[str, Any]:
    """根据规则触发模式与服务端可信触发来源判定是否允许执行发货。"""
    mode = normalize_trigger_mode(trigger_mode, default='auto')
    trigger = normalize_delivery_trigger(delivery_trigger, default='auto')

    if mode == 'auto':
        return {
            'allowed': True,
            'trigger_mode': mode,
            'delivery_trigger': trigger,
            'outcome': 'allowed',
            'error_code': None,
            'match_mode': None,
            'reason': None,
        }

    if mode == 'external_only':
        if trigger == 'external':
            return {
                'allowed': True,
                'trigger_mode': mode,
                'delivery_trigger': trigger,
                'outcome': 'allowed',
                'error_code': None,
                'match_mode': None,
                'reason': None,
            }
        if trigger == 'auto':
            return {
                'allowed': False,
                'trigger_mode': mode,
                'delivery_trigger': trigger,
                'outcome': 'deferred',
                'error_code': 'DEFERRED_EXTERNAL_ONLY',
                'match_mode': 'deferred_external_only',
                'reason': '命中仅外部授权发货规则，付款事件已静默跳过并等待外部授权触发',
            }
        return {
            'allowed': False,
            'trigger_mode': mode,
            'delivery_trigger': trigger,
            'outcome': 'blocked_trigger',
            'error_code': 'BLOCKED_EXTERNAL_ONLY_MANUAL',
            'match_mode': 'blocked_external_only_manual',
            'reason': '该发货规则已配置为仅外部授权发货，已拦截后台手动发货',
        }

    # mode == 'manual_only'
    if trigger == 'manual':
        return {
            'allowed': True,
            'trigger_mode': mode,
            'delivery_trigger': trigger,
            'outcome': 'allowed',
            'error_code': None,
            'match_mode': None,
            'reason': None,
        }
    if trigger == 'auto':
        return {
            'allowed': False,
            'trigger_mode': mode,
            'delivery_trigger': trigger,
            'outcome': 'deferred',
            'error_code': 'DEFERRED_MANUAL_ONLY',
            'match_mode': 'deferred_manual_only',
            'reason': '命中仅手动发货规则，付款事件已静默跳过',
        }
    return {
        'allowed': False,
        'trigger_mode': mode,
        'delivery_trigger': trigger,
        'outcome': 'blocked_trigger',
        'error_code': 'TRIGGER_NOT_ALLOWED',
        'match_mode': 'blocked_manual_only_external',
        'reason': '该发货规则已配置为仅后台手动发货，不允许通过外部授权接口触发',
    }


def hash_external_api_token(raw_token: str) -> str:
    """计算外部 API Token 的 SHA-256 哈希（数据库不保存明文）。"""
    return hashlib.sha256(str(raw_token or '').encode('utf-8')).hexdigest()


def generate_external_api_token() -> Tuple[str, str, str]:
    """生成新的外部 API Token，返回 (raw_token, token_prefix, token_hash)。"""
    raw_token = f"{EXTERNAL_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    token_prefix = raw_token[:14]
    token_hash = hash_external_api_token(raw_token)
    return raw_token, token_prefix, token_hash


def normalize_external_token_scopes(raw_scopes: Any = None) -> List[str]:
    """规范化并校验外部 API Token 权限范围。"""
    if raw_scopes is None:
        return list(DEFAULT_EXTERNAL_TOKEN_SCOPES)
    if isinstance(raw_scopes, str):
        items = [part.strip() for part in raw_scopes.split(',') if part.strip()]
    elif isinstance(raw_scopes, (list, tuple, set)):
        items = [str(part).strip() for part in raw_scopes if str(part).strip()]
    else:
        raise ValueError('scopes 格式无效')

    if not items:
        return list(DEFAULT_EXTERNAL_TOKEN_SCOPES)

    normalized: List[str] = []
    for scope in items:
        if scope not in VALID_EXTERNAL_TOKEN_SCOPES:
            raise ValueError(f"不支持的外部 Token 权限: {scope}")
        if scope not in normalized:
            normalized.append(scope)
    return normalized


def token_has_scope(token_record: Optional[Dict[str, Any]], required_scope: str) -> bool:
    """检查外部 API Token 是否包含指定最小权限。"""
    if not token_record or token_record.get('status') != 'active':
        return False
    scopes = token_record.get('scopes')
    if isinstance(scopes, str):
        scope_set = {part.strip() for part in scopes.split(',') if part.strip()}
    elif isinstance(scopes, Iterable):
        scope_set = {str(part).strip() for part in scopes if str(part).strip()}
    else:
        scope_set = set()
    return required_scope in scope_set


def contains_placeholder(obj: Any, placeholder_name: str) -> bool:
    """递归检查任意结构中是否引用了指定占位符 {placeholder_name}。"""
    token = f"{{{placeholder_name}}}"
    if isinstance(obj, str):
        return token in obj
    if isinstance(obj, dict):
        return any(
            contains_placeholder(k, placeholder_name) or contains_placeholder(v, placeholder_name)
            for k, v in obj.items()
        )
    if isinstance(obj, (list, tuple)):
        return any(contains_placeholder(item, placeholder_name) for item in obj)
    return False


def has_crlf(value: Any) -> bool:
    """检查字符串中是否包含 CR/LF，用于防御 HTTP Header 注入。"""
    text = str(value or '')
    return '\r' in text or '\n' in text


_CONTROLLED_PLACEHOLDER_RE = re.compile(r'\{([A-Za-z_][A-Za-z0-9_]*)\}')


def render_controlled_placeholders(
    obj: Any,
    param_mapping: Dict[str, Any],
    *,
    allowed_keys: Optional[Set[str]] = None,
) -> Tuple[Any, List[str]]:
    """按白名单单轮递归替换占位符，避免业务字段字面量触发二次展开，返回替换结果及命中占位符名称列表。"""
    effective_allowed = allowed_keys if allowed_keys is not None else ALL_ALLOWED_PLACEHOLDERS
    replaced_names: List[str] = []

    def _replace_match(match: re.Match) -> str:
        key = match.group(1)
        if key in effective_allowed and key in param_mapping:
            if key not in replaced_names:
                replaced_names.append(key)
            return str(param_mapping[key])
        return match.group(0)

    def _walk(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: _walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, str):
            if '{' not in node:
                return node
            return _CONTROLLED_PLACEHOLDER_RE.sub(_replace_match, node)
        return node

    return _walk(obj), replaced_names


def validate_api_card_placeholder_security(
    *,
    url: str,
    method: str,
    headers: Dict[str, Any],
    params: Dict[str, Any],
    delivery_context: Optional[Dict[str, Any]] = None,
) -> Optional[Tuple[str, str]]:
    """校验 API 卡券占位符与 Header 安全边界。

    返回 None 表示通过；否则返回 (error_code, message)。
    """
    ctx = delivery_context or {}
    upper_method = str(method or 'GET').strip().upper()

    for sensitive_key in SENSITIVE_PLACEHOLDERS:
        if contains_placeholder(url, sensitive_key):
            return (
                'SENSITIVE_PLACEHOLDER_IN_URL',
                f"安全拦截：敏感占位符 {{{sensitive_key}}} 禁止用于 API URL",
            )
        if upper_method == 'GET' and contains_placeholder(params, sensitive_key):
            return (
                'SENSITIVE_PLACEHOLDER_IN_URL',
                f"安全拦截：GET 请求 Query 参数禁止使用敏感占位符 {{{sensitive_key}}}，请改用固定 Header 模板或 POST JSON Body",
            )

    uses_delivery_token = (
        contains_placeholder(headers, 'delivery_token')
        or contains_placeholder(params, 'delivery_token')
    )
    if uses_delivery_token:
        token_value = str(ctx.get('delivery_token') or '').strip()
        if not token_value:
            return (
                'MISSING_DELIVERY_TOKEN',
                '卡券模板要求提供一次性授权凭证 {delivery_token}，但当前请求未提供有效凭证，已拒绝调用',
            )
        if has_crlf(token_value):
            return (
                'INVALID_HEADER_VALUE',
                '安全拦截：delivery_token 包含非法换行字符',
            )

    for key in ('delivery_request_id', 'idempotency_key'):
        raw_val = ctx.get(key)
        if raw_val is not None and has_crlf(raw_val):
            return (
                'INVALID_HEADER_VALUE',
                f"安全拦截：{key} 包含非法换行字符",
            )

    return None


def validate_rendered_headers(headers: Dict[str, str]) -> Optional[Tuple[str, str]]:
    """校验渲染后的请求头不包含 CR/LF。"""
    for k, v in headers.items():
        if has_crlf(k) or has_crlf(v):
            return ('INVALID_HEADER_VALUE', '安全拦截：请求头名称或内容包含非法换行字符')
    return None


def redact_secret(text: Any, secret: Optional[str]) -> str:
    """从文本中剥离敏感凭证，避免进入日志或异常消息。"""
    rendered = '' if text is None else str(text)
    secret_str = str(secret or '').strip()
    if secret_str and secret_str in rendered:
        rendered = rendered.replace(secret_str, '***')
    return rendered


def parse_pending_statuses(api_config: Optional[Dict[str, Any]]) -> Set[str]:
    """解析严格模式下视为 pending 等待态的 status 取值集合（默认仅 {'pending'}）。"""
    if not isinstance(api_config, dict):
        return {'pending'}
    raw = api_config.get('pending_statuses')
    if raw is None or raw == '':
        return {'pending'}
    if isinstance(raw, str):
        parsed = {part.strip().lower() for part in raw.split(',') if part.strip()}
    elif isinstance(raw, (list, tuple, set)):
        parsed = {str(part).strip().lower() for part in raw if str(part).strip()}
    else:
        parsed = set()
    return parsed or {'pending'}


def parse_success_statuses(api_config: Optional[Dict[str, Any]]) -> Set[str]:
    """解析严格模式下允许提取交付内容的显式成功 status 白名单。"""
    if not isinstance(api_config, dict):
        return set(DEFAULT_STRICT_SUCCESS_STATUSES)
    raw = api_config.get('success_statuses')
    if raw is None or raw == '':
        return set(DEFAULT_STRICT_SUCCESS_STATUSES)
    if isinstance(raw, str):
        parsed = {part.strip().lower() for part in raw.split(',') if part.strip()}
    elif isinstance(raw, (list, tuple, set)):
        parsed = {str(part).strip().lower() for part in raw if str(part).strip()}
    else:
        parsed = set()
    return parsed or set(DEFAULT_STRICT_SUCCESS_STATUSES)


def _extract_dotted_field(payload: Dict[str, Any], field_path: str) -> Any:
    current: Any = payload
    for segment in str(field_path or '').split('.'):
        key = segment.strip()
        if not key or not isinstance(current, dict) or key not in current:
            return None
        current = current[key]
    return current


def _coerce_strict_scalar(value: Any) -> Optional[str]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, (int, float)):
        return str(value)
    return None


def parse_api_card_response(
    status_code: int,
    response_text: str,
    api_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """解析第三方 API 卡券 HTTP 响应。

    Returns:
        {
            'outcome': 'ok' | 'pending' | 'failed' | 'unknown',
            'content': Optional[str],
            'error_code': Optional[str],
            'message': Optional[str],
            'retryable': bool,
        }
    """
    cfg = api_config if isinstance(api_config, dict) else {}
    strict_response = bool(cfg.get('strict_response', False))

    if status_code != 200:
        if status_code in (408, 429) or status_code >= 500:
            return {
                'outcome': 'unknown',
                'content': None,
                'error_code': f'API_HTTP_{status_code}',
                'message': f'第三方 API 返回 HTTP {status_code}，结果不确定，请先核对上游发卡状态',
                'retryable': status_code == 408 or status_code >= 500,
            }
        if 400 <= status_code < 500:
            return {
                'outcome': 'failed',
                'content': None,
                'error_code': f'API_HTTP_{status_code}',
                'message': f'第三方 API 拒绝请求: HTTP {status_code}',
                'retryable': False,
            }
        return {
            'outcome': 'unknown',
            'content': None,
            'error_code': f'API_HTTP_{status_code}',
            'message': f'第三方 API 返回异常状态码 HTTP {status_code}，结果不确定',
            'retryable': False,
        }

    # HTTP 200
    if not strict_response:
        try:
            result = json.loads(response_text)
            if isinstance(result, dict):
                raw_content = None
                for field in ('data', 'content', 'card'):
                    candidate = result.get(field)
                    if candidate is not None and candidate != '':
                        raw_content = candidate
                        break
                if raw_content is None:
                    content = json.dumps(result, ensure_ascii=False)
                elif isinstance(raw_content, (dict, list)):
                    content = json.dumps(raw_content, ensure_ascii=False)
                else:
                    content = str(raw_content)
            else:
                content = str(result)
        except Exception:
            content = response_text

        if content:
            return {
                'outcome': 'ok',
                'content': content,
                'error_code': None,
                'message': None,
                'retryable': False,
            }
        return {
            'outcome': 'failed',
            'content': None,
            'error_code': 'EMPTY_API_RESPONSE',
            'message': '第三方 API 返回内容为空',
            'retryable': False,
        }

    # 严格解析模式：仅接受合法 JSON 对象，绝不将非交付 JSON 原文发给买家
    try:
        result = json.loads(response_text)
    except Exception:
        return {
            'outcome': 'failed',
            'content': None,
            'error_code': 'INVALID_STRICT_RESPONSE',
            'message': '严格解析模式要求接口返回合法 JSON 对象，已阻断发送',
            'retryable': False,
        }

    if not isinstance(result, dict):
        return {
            'outcome': 'failed',
            'content': None,
            'error_code': 'INVALID_STRICT_RESPONSE',
            'message': '严格解析模式要求接口返回 JSON 对象，已阻断发送',
            'retryable': False,
        }

    raw_status = str(result.get('status') or '').strip().lower()
    pending_statuses = parse_pending_statuses(cfg)
    if raw_status and raw_status in pending_statuses:
        pending_msg = str(result.get('message') or result.get('msg') or '交付内容准备中，等待后续触发').strip()
        return {
            'outcome': 'pending',
            'content': None,
            'error_code': 'DELIVERY_PENDING',
            'message': pending_msg,
            'retryable': False,
        }

    if raw_status and raw_status in STRICT_UNKNOWN_STATUSES:
        unknown_msg = str(
            result.get('message')
            or result.get('msg')
            or f'第三方 API 返回不确定业务状态({raw_status})，已转入待核查并阻断发送'
        ).strip()
        return {
            'outcome': 'unknown',
            'content': None,
            'error_code': 'API_BUSINESS_UNKNOWN',
            'message': unknown_msg,
            'retryable': False,
        }

    if (
        (raw_status and raw_status in STRICT_FAILURE_STATUSES)
        or result.get('success') is False
        or result.get('ok') is False
    ):
        fail_msg = str(
            result.get('message')
            or result.get('msg')
            or result.get('error')
            or '第三方 API 返回业务失败状态，已阻断发送'
        ).strip()
        return {
            'outcome': 'failed',
            'content': None,
            'error_code': 'API_BUSINESS_REJECTED',
            'message': fail_msg,
            'retryable': False,
        }

    if raw_status:
        success_statuses = parse_success_statuses(cfg)
        if raw_status not in success_statuses:
            unrecognized_msg = str(
                result.get('message')
                or result.get('msg')
                or f'严格解析模式遇到未识别的业务状态({raw_status})，已默认阻断发送'
            ).strip()
            return {
                'outcome': 'failed',
                'content': None,
                'error_code': 'UNRECOGNIZED_STRICT_STATUS',
                'message': unrecognized_msg,
                'retryable': False,
            }

    extracted: Optional[str] = None
    explicit_field = str(cfg.get('content_field') or '').strip()
    if explicit_field:
        extracted = _coerce_strict_scalar(_extract_dotted_field(result, explicit_field))
    else:
        for field in ('content', 'card', 'data'):
            candidate = result.get(field)
            scalar = _coerce_strict_scalar(candidate)
            if scalar is not None:
                extracted = scalar
                break
            if field == 'data' and isinstance(candidate, dict):
                for nested_field in ('content', 'card', 'text'):
                    nested_scalar = _coerce_strict_scalar(candidate.get(nested_field))
                    if nested_scalar is not None:
                        extracted = nested_scalar
                        break
                if extracted is not None:
                    break

    if extracted is not None:
        return {
            'outcome': 'ok',
            'content': extracted,
            'error_code': None,
            'message': None,
            'retryable': False,
        }

    invalid_msg = str(
        result.get('message')
        or result.get('msg')
        or '严格解析模式未在响应中找到有效交付内容字段，已阻断发送'
    ).strip()
    return {
        'outcome': 'failed',
        'content': None,
        'error_code': 'INVALID_STRICT_RESPONSE',
        'message': invalid_msg,
        'retryable': False,
    }
