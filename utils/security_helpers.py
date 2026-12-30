"""安全辅助工具：内部接口令牌、环境变量安全开关、卡券凭据脱敏与热更新门禁。"""

import copy
import hmac
import json
import os
import re
import secrets
from typing import Any, Dict, Optional
from urllib.parse import urlparse

INTERNAL_REPLY_TOKEN_HEADER = "X-Internal-Reply-Token"
_PROCESS_INTERNAL_REPLY_TOKEN = secrets.token_urlsafe(32)

CARD_SECRET_MASK = "••••••••"
_MASKED_SCHEME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,24}\s+" + re.escape(CARD_SECRET_MASK) + r"$")
_AUTH_SCHEME_PATTERN = re.compile(r"^([A-Za-z][A-Za-z0-9_-]{1,23})\s+\S")
_PURE_PLACEHOLDER_PATTERN = re.compile(r"^(?:[A-Za-z][A-Za-z0-9_-]{1,23}\s+)?\{[A-Za-z_][A-Za-z0-9_]{0,63}\}$")

_SENSITIVE_HEADER_SUBSTRINGS = (
    "authorization",
    "cookie",
    "token",
    "secret",
    "password",
    "passwd",
    "api-key",
    "apikey",
    "api_key",
    "access-key",
    "access_key",
    "private-key",
    "private_key",
    "credential",
    "signature",
)

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})

_SAFE_ACCOUNT_ID_ASCII_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_SAFE_ACCOUNT_ID_UNICODE_RE = re.compile(r"^[A-Za-z0-9_.\-\u4e00-\u9fff]{1,64}$")
_UNSAFE_FS_ACCOUNT_CHARS_RE = re.compile(r"[^A-Za-z0-9_.\-\u4e00-\u9fff]+")


def is_safe_account_id(account_id: Any, *, allow_cjk: bool = True) -> bool:
    """校验账号/Cookie ID 是否合法，拦截路径穿越、通配符与控制/注入字符。"""
    if not isinstance(account_id, str):
        return False
    value = account_id.strip()
    if not value or value != account_id:
        return False
    if value in (".", "..") or ".." in value:
        return False
    pattern = _SAFE_ACCOUNT_ID_UNICODE_RE if allow_cjk else _SAFE_ACCOUNT_ID_ASCII_RE
    return bool(pattern.fullmatch(value))


def sanitize_account_id_for_filename(account_id: Any, *, fallback: str = "account") -> str:
    """将账号 ID 净化为可安全拼接文件/目录名的单段标识符，保留合法账号原样。"""
    raw = str(account_id or "").strip()
    if is_safe_account_id(raw, allow_cjk=True):
        return raw
    cleaned = _UNSAFE_FS_ACCOUNT_CHARS_RE.sub("_", raw).strip("._-")
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "_")
    cleaned = cleaned[:64].strip("._-")
    return cleaned or fallback


def parse_env_bool(name: str) -> Optional[bool]:
    """解析环境变量布尔值；未设置或无法识别时返回 None。"""
    raw = os.getenv(name)
    if raw is None:
        return None
    normalized = raw.strip().lower()
    if not normalized:
        return None
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"false", "0", "no", "off"}:
        return False
    return None


def is_registration_forced_disabled() -> bool:
    """环境变量是否强制关闭用户注册。"""
    if parse_env_bool("FORCE_DISABLE_REGISTRATION") is True:
        return True
    return parse_env_bool("USER_REGISTRATION_ENABLED") is False


def get_default_registration_enabled_str() -> str:
    """获取数据库初始化时的注册开关默认值。"""
    return "false" if is_registration_forced_disabled() else "true"


def is_registration_enabled(db_value: Optional[str]) -> bool:
    """结合环境变量与数据库配置判断用户注册是否开启。"""
    if is_registration_forced_disabled():
        return False
    if db_value is None:
        return True
    return str(db_value).strip().lower() == "true"


def is_show_login_info_forced_disabled() -> bool:
    """环境变量是否强制关闭默认登录信息提示。"""
    return parse_env_bool("SHOW_DEFAULT_LOGIN_INFO") is False


def get_default_show_login_info_str() -> str:
    """获取数据库初始化时的默认登录信息显示开关值（默认关闭，仅显式开启时显示）。"""
    return "true" if parse_env_bool("SHOW_DEFAULT_LOGIN_INFO") is True else "false"


def is_show_login_info_enabled(db_value: Optional[str]) -> bool:
    """结合环境变量与数据库配置判断是否显示默认登录信息。"""
    if is_show_login_info_forced_disabled():
        return False
    if db_value is None:
        return False
    return str(db_value).strip().lower() == "true"


_INITIAL_ADMIN_PASSWORD_UPPER = "ABCDEFGHJKLMNPQRSTUVWXYZ"
_INITIAL_ADMIN_PASSWORD_LOWER = "abcdefghijkmnopqrstuvwxyz"
_INITIAL_ADMIN_PASSWORD_DIGITS = "23456789"
_INITIAL_ADMIN_PASSWORD_ALPHABET = (
    _INITIAL_ADMIN_PASSWORD_UPPER
    + _INITIAL_ADMIN_PASSWORD_LOWER
    + _INITIAL_ADMIN_PASSWORD_DIGITS
)


def generate_initial_admin_password(length: int = 16) -> str:
    """生成首次部署用的随机强初始管理员密码（排除易混淆字符）。"""
    target_len = max(12, int(length))
    chars = [
        secrets.choice(_INITIAL_ADMIN_PASSWORD_UPPER),
        secrets.choice(_INITIAL_ADMIN_PASSWORD_LOWER),
        secrets.choice(_INITIAL_ADMIN_PASSWORD_DIGITS),
    ]
    chars.extend(
        secrets.choice(_INITIAL_ADMIN_PASSWORD_ALPHABET)
        for _ in range(target_len - len(chars))
    )
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def is_docker_hot_update_blocked() -> bool:
    """Docker 容器环境下默认禁止在线热更新与自重启，除非显式放开。"""
    if parse_env_bool("DOCKER_ENV") is not True:
        return False
    return parse_env_bool("ALLOW_DOCKER_HOT_UPDATE") is not True


def get_internal_reply_token() -> str:
    """获取 /xianyu/reply 进程内调用令牌（支持环境变量显式配置）。"""
    configured = (os.getenv("XIANYU_INTERNAL_API_TOKEN") or "").strip()
    return configured or _PROCESS_INTERNAL_REPLY_TOKEN


def verify_internal_reply_token(provided_token: Optional[str]) -> bool:
    """恒定时间校验内部回复令牌。"""
    candidate = (provided_token or "").strip()
    expected = get_internal_reply_token()
    if not candidate or not expected:
        return False
    return hmac.compare_digest(candidate, expected)


def is_loopback_url(url: str) -> bool:
    """判断目标 URL 是否指向本机回环地址，防止内部令牌泄漏到外部服务。"""
    try:
        parsed = urlparse(str(url or "").strip())
        host = (parsed.hostname or "").strip().lower()
        return parsed.scheme.lower() in {"http", "https"} and host in _LOOPBACK_HOSTS
    except Exception:
        return False


def is_sensitive_header_name(header_name: Any) -> bool:
    """判断请求头名称是否属于敏感认证凭据。"""
    normalized = str(header_name or "").strip().lower()
    if not normalized:
        return False
    return any(token in normalized for token in _SENSITIVE_HEADER_SUBSTRINGS)


def is_masked_secret_value(value: Any) -> bool:
    """判断值是否为脱敏占位符。"""
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped:
        return False
    return stripped == CARD_SECRET_MASK or bool(_MASKED_SCHEME_PATTERN.match(stripped))


def mask_sensitive_header_value(value: Any) -> Any:
    """对敏感请求头的值进行掩码，保留如 Bearer/Basic 等认证前缀类型。"""
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return value
        if is_masked_secret_value(stripped):
            return stripped
        if _PURE_PLACEHOLDER_PATTERN.match(stripped):
            return stripped
        match = _AUTH_SCHEME_PATTERN.match(stripped)
        if match:
            return f"{match.group(1)} {CARD_SECRET_MASK}"
        return CARD_SECRET_MASK
    return CARD_SECRET_MASK


def _parse_headers_container(raw_headers: Any) -> tuple[Optional[Dict[str, Any]], bool]:
    """解析 headers 字段，返回 (字典或 None, 原始是否为 JSON 字符串)。"""
    if isinstance(raw_headers, dict):
        return copy.deepcopy(raw_headers), False
    if isinstance(raw_headers, str):
        text = raw_headers.strip()
        if not text:
            return None, True
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed, True
        except (json.JSONDecodeError, TypeError):
            return None, True
    return None, False


def mask_api_config_secrets(api_config: Any) -> Any:
    """对卡券 api_config 中的敏感头与商户密钥脱敏，保持原有数据结构类型。"""
    if api_config is None:
        return None

    was_json_str = False
    if isinstance(api_config, str):
        try:
            parsed = json.loads(api_config)
        except (json.JSONDecodeError, TypeError):
            return api_config
        if not isinstance(parsed, dict):
            return api_config
        cfg = parsed
        was_json_str = True
    elif isinstance(api_config, dict):
        cfg = copy.deepcopy(api_config)
    else:
        return api_config

    if "headers" in cfg:
        headers_dict, headers_was_str = _parse_headers_container(cfg.get("headers"))
        if headers_dict is not None:
            masked_headers = {
                k: (mask_sensitive_header_value(v) if is_sensitive_header_name(k) else v)
                for k, v in headers_dict.items()
            }
            cfg["headers"] = (
                json.dumps(masked_headers, ensure_ascii=False)
                if headers_was_str
                else masked_headers
            )

    if "user_key" in cfg and isinstance(cfg.get("user_key"), str) and cfg["user_key"].strip():
        cfg["user_key"] = CARD_SECRET_MASK

    return json.dumps(cfg, ensure_ascii=False) if was_json_str else cfg


def sanitize_card_for_response(card: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """返回脱敏后的卡券对象，供 HTTP 接口响应使用。"""
    if not isinstance(card, dict):
        return card
    sanitized = copy.deepcopy(card)
    if "api_config" in sanitized:
        sanitized["api_config"] = mask_api_config_secrets(sanitized.get("api_config"))
    return sanitized


def restore_masked_api_config_secrets(new_api_config: Any, existing_api_config: Any) -> Any:
    """更新卡券时，若提交的敏感头或商户密钥仍为脱敏占位符，则回填数据库原值。"""
    if new_api_config is None or existing_api_config is None:
        return new_api_config

    new_was_json_str = False
    if isinstance(new_api_config, str):
        try:
            parsed_new = json.loads(new_api_config)
        except (json.JSONDecodeError, TypeError):
            return new_api_config
        if not isinstance(parsed_new, dict):
            return new_api_config
        new_cfg = parsed_new
        new_was_json_str = True
    elif isinstance(new_api_config, dict):
        new_cfg = copy.deepcopy(new_api_config)
    else:
        return new_api_config

    if isinstance(existing_api_config, str):
        try:
            existing_cfg = json.loads(existing_api_config)
        except (json.JSONDecodeError, TypeError):
            existing_cfg = None
    elif isinstance(existing_api_config, dict):
        existing_cfg = existing_api_config
    else:
        existing_cfg = None

    if not isinstance(existing_cfg, dict):
        return new_api_config

    if "headers" in new_cfg and "headers" in existing_cfg:
        new_headers, new_headers_was_str = _parse_headers_container(new_cfg.get("headers"))
        existing_headers, _ = _parse_headers_container(existing_cfg.get("headers"))
        if new_headers is not None and existing_headers is not None:
            existing_lookup = {
                str(k).strip().lower(): v for k, v in existing_headers.items()
            }
            restored_headers: Dict[str, Any] = {}
            for key, value in new_headers.items():
                key_lower = str(key).strip().lower()
                if (
                    is_sensitive_header_name(key)
                    and is_masked_secret_value(value)
                    and key_lower in existing_lookup
                ):
                    restored_headers[key] = existing_lookup[key_lower]
                else:
                    restored_headers[key] = value
            new_cfg["headers"] = (
                json.dumps(restored_headers, ensure_ascii=False)
                if new_headers_was_str
                else restored_headers
            )

    if (
        "user_key" in new_cfg
        and is_masked_secret_value(new_cfg.get("user_key"))
        and isinstance(existing_cfg.get("user_key"), str)
        and existing_cfg["user_key"].strip()
    ):
        new_cfg["user_key"] = existing_cfg["user_key"]

    return json.dumps(new_cfg, ensure_ascii=False) if new_was_json_str else new_cfg
