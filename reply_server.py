from fastapi import FastAPI, HTTPException, Depends, status, UploadFile, File, Form, Request, BackgroundTasks, Query
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, StreamingResponse, Response
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from typing import List, Tuple, Optional, Dict, Any, Callable, Awaitable
from pathlib import Path
from urllib.parse import unquote, urlparse, parse_qs
from urllib import request as urllib_request, error as urllib_error
import hashlib
import hmac
import secrets
import time
import json
import os
import re
import uuid
import base64
from datetime import datetime, timedelta
import uvicorn
import pandas as pd
import io
import asyncio
import concurrent.futures
import queue
from collections import defaultdict

from utils.node_runtime import configure_playwright_node

configure_playwright_node()

import cookie_manager
from db_manager import db_manager
from config import RISK_CONTROL
from file_log_collector import setup_file_logging, get_file_log_collector
from ai_reply_engine import ai_reply_engine, AIReplyGenerationError
from utils.ai_item_context import build_ai_item_info, format_ai_item_context, resolve_item_bargain_policy, resolve_item_system_prompt
from blacklist_service import blacklist_service
from message_filter_service import message_filter_service
from utils.qr_login import qr_login_manager
from utils.qr_login_lite import qrcode_login_lite
from utils.xianyu_utils import trans_cookies
from utils.image_utils import image_manager
from utils.item_pagination import MAX_ITEM_LIST_PAGE_SIZE
from utils.item_sync import ItemSyncInProgress, item_sync_slot
from utils.item_sync_jobs import ItemSyncJobs
from utils.item_polish_jobs import ItemPolishJobs
from utils.static_assets import (
    etag_matches,
    get_bundled_app_css,
    inject_admin_asset_versions,
)
from utils.notification_templates import validate_channel_templates
from utils.product_sku import ProductSkuValidationError, normalize_sku_config
from utils.time_utils import (
    LOCAL_TIMEZONE,
    get_local_now,
    local_date_to_utc_end_exclusive,
    local_date_to_utc_start,
    parse_db_timestamp,
    utc_timestamp_to_local_date_string,
    utc_timestamp_to_local_datetime,
)
from utils.notification_dispatcher import (
    parse_notification_config,
    build_face_verify_notification,
    SUPPORTED_NOTIFICATION_TEMPLATE_TYPES,
    dispatch_account_notifications_sync,
    render_notification_template,
    resolve_verification_type_label,
)
from chat_event_hub import (
    ChatStreamLimitExceeded,
    STREAM_CLOSE_SENTINEL,
    chat_event_hub,
    publish_chat_message,
)
from order_event_hub import order_event_hub, publish_order_update_event
from utils.security_helpers import (
    INTERNAL_REPLY_TOKEN_HEADER,
    is_docker_hot_update_blocked,
    is_registration_enabled,
    is_registration_forced_disabled,
    is_show_login_info_enabled,
    is_show_login_info_forced_disabled,
    restore_masked_api_config_secrets,
    sanitize_card_for_response,
    verify_internal_reply_token,
)

from loguru import logger

# 远程过滑块路由
try:
    from api_captcha_remote import router as captcha_router
    CAPTCHA_ROUTER_AVAILABLE = True
except ImportError:
    logger.warning("⚠️ api_captcha_remote 未找到，远程过滑块接口不可用")
    CAPTCHA_ROUTER_AVAILABLE = False

# 关键字文件路径
KEYWORDS_FILE = Path(__file__).parent / "回复关键字.txt"

# 简单的用户认证配置
ADMIN_USERNAME = "admin"
SESSION_TOKENS = {}  # 存储会话token: {token: {'user_id': int, 'username': str, 'timestamp': float}}
TOKEN_EXPIRE_TIME = 24 * 60 * 60  # token过期时间：24小时

# HTTP Bearer认证
security = HTTPBearer(auto_error=False)

# 扫码登录检查锁 - 防止并发处理同一个session
qr_check_locks = defaultdict(lambda: asyncio.Lock())
qr_check_processed = {}  # 记录已处理的session: {session_id: {'processed': bool, 'timestamp': float}}

# ========================= 会话列表限流 =========================
# 平台 IM 的 `listNewestPagination` 是会被流控的接口（400600001）。
# 会话页会频繁轮询（本项目自用客户端 30 秒一轮、总览页 90 秒），
# 多客户端/多标签同时开时会成倍放大；一旦触发流控，继续按原节奏重试
# 只会不断续上冷却期。
#
# 两层保护：
#   ① 命中 400600001 后按店冷却，冷却期内返回缓存或本地缓存（指数退避 5→30 分钟）
#   ② 20 秒短缓存，把「短窗口内重复查询」合并成一次平台请求
#
# ⚠️ 冷却与缓存都是**进程内**字典。本项目 Start.py 用 uvicorn 单进程起，
# 直接可用；若改用 gunicorn 多 worker，每个 worker 各算各的，退避会变成 N 倍。
CHAT_SESSION_REMOTE_COOLDOWN: Dict[str, float] = {}
CHAT_SESSION_REMOTE_FAILURES: Dict[str, int] = {}
CHAT_SESSION_REMOTE_COOLDOWN_SECONDS = 300
CHAT_SESSION_REMOTE_CACHE: Dict[str, Any] = {}
CHAT_SESSION_REMOTE_CACHE_TTL = 20.0   # 秒


def _chat_session_cache_get(cookie_id: str, limit: int, cursor) -> Optional[Dict[str, Any]]:
    """取远端会话缓存。只缓存「完整成功」的结果，失败/流控一律不缓存。"""
    key = f'{cookie_id}|{limit}|{cursor}'
    item = CHAT_SESSION_REMOTE_CACHE.get(key)
    if not item:
        return None
    if time.time() - float(item.get('at') or 0) > CHAT_SESSION_REMOTE_CACHE_TTL:
        CHAT_SESSION_REMOTE_CACHE.pop(key, None)
        return None
    payload = item.get('payload')
    # 浅拷贝隔离：调用方后面会拿去做 enrich/backfill，虽然目前那些函数
    # 都不原地改元素，但缓存不该依赖下游「不会写」这种隐式约定。
    return dict(payload) if isinstance(payload, dict) else payload


def _chat_session_cache_put(cookie_id: str, limit: int, cursor, payload: Dict[str, Any]) -> None:
    """写入远端会话缓存；顺带清掉过期的，避免字典无限增长。"""
    now_ts = time.time()
    if len(CHAT_SESSION_REMOTE_CACHE) > 64:
        for k in [k for k, v in CHAT_SESSION_REMOTE_CACHE.items()
                  if now_ts - float(v.get('at') or 0) > CHAT_SESSION_REMOTE_CACHE_TTL]:
            CHAT_SESSION_REMOTE_CACHE.pop(k, None)
    CHAT_SESSION_REMOTE_CACHE[f'{cookie_id}|{limit}|{cursor}'] = {'at': now_ts, 'payload': payload}


def _invalidate_chat_session_cache(cookie_id: str) -> None:
    """会话发生变化时主动失效，保证「刚发完消息刷新就能看到」。"""
    for key in [k for k in CHAT_SESSION_REMOTE_CACHE if k.startswith(f'{cookie_id}|')]:
        CHAT_SESSION_REMOTE_CACHE.pop(key, None)


def _cool_down_chat_remote(cookie_id: str) -> int:
    """平台 IM 流控指数退避：5 → 10 → 20 → 30 分钟（上限 30）。"""
    failures = CHAT_SESSION_REMOTE_FAILURES.get(cookie_id, 0) + 1
    CHAT_SESSION_REMOTE_FAILURES[cookie_id] = failures
    seconds = min(
        CHAT_SESSION_REMOTE_COOLDOWN_SECONDS * (2 ** max(0, failures - 1)),
        1800,
    )
    CHAT_SESSION_REMOTE_COOLDOWN[cookie_id] = time.time() + seconds
    return seconds


# ========================= 防暴力破解配置 =========================
# IP 登录失败记录: {ip: {'attempts': int, 'first_attempt': float, 'last_attempt': float, 'blocked_until': float}}
login_ip_tracker = {}
# 用户名登录失败记录: {username: {'attempts': int, 'first_attempt': float, 'last_attempt': float, 'locked_until': float}}
login_user_tracker = {}
# 永久黑名单IP列表
ip_blacklist = set()

# 验证码存储: {captcha_id: {'code': str, 'created_at': float, 'ip': str}}
captcha_storage = {}
CAPTCHA_EXPIRE_SECONDS = 300  # 验证码5分钟过期
CAPTCHA_REQUIRE_AFTER_FAILURES = 2  # 失败2次后要求验证码
CAPTCHA_MAX_STORAGE_SIZE = 2000  # 内存中同时保存的验证码上限
CAPTCHA_GENERATE_WINDOW_SECONDS = 60  # 单IP生成验证码限流窗口（秒）
CAPTCHA_GENERATE_MAX_REQUESTS_PER_IP = 30  # 单IP每分钟最多生成验证码次数
CAPTCHA_RATE_TRACKER_MAX_IPS = 10000  # 限流追踪表最多保留IP条数
captcha_generate_rate_tracker: Dict[str, List[float]] = {}

# 防暴力破解参数
BRUTE_FORCE_CONFIG = {
    'ip_max_attempts': 5,           # 单IP最大尝试次数
    'ip_window_seconds': 300,       # IP计数窗口时间（5分钟）
    'ip_block_seconds': 1800,       # IP封禁时间（30分钟）
    'user_max_attempts': 10,        # 单用户名最大尝试次数
    'user_window_seconds': 600,     # 用户名计数窗口时间（10分钟）
    'user_lock_seconds': 3600,      # 用户名锁定时间（1小时）
    'auto_blacklist_threshold': 20, # 自动加入永久黑名单的失败次数阈值
    'response_delay_base': 1,       # 基础响应延迟（秒）
    'response_delay_multiplier': 0.5,  # 每次失败增加的延迟（秒）
    'max_response_delay': 10,       # 最大响应延迟（秒）
    'captcha_require_failures': 2,  # 失败多少次后需要验证码
}

SENSITIVE_FIELD_PATTERNS = [
    re.compile(r'((?:api[_-]?key|secret|token|cookie|password|proxy_pass)\s*[=:]\s*)([^\s,;]+)', re.IGNORECASE),
    re.compile(r'([?&](?:api[_-]?key|secret|token|cookie|password|proxy_pass)=)([^&\s]+)', re.IGNORECASE),
]

ORDER_STATUS_ALIASES = {
    'success': 'completed',
    'finished': 'completed',
    'pending_delivery': 'pending_ship',
    'delivered': 'shipped',
    'closed': 'cancelled',
    'refunded': 'cancelled',
    'canceled': 'cancelled',
    '处理中': 'processing',
    '待付款': 'pending_payment',
    '待发货': 'pending_ship',
    '部分发货': 'partial_success',
    '待补确认': 'partial_pending_finalize',
    '卡券已发出、平台确认失败、等待补确认': 'partial_pending_finalize',
    '部分待收尾': 'partial_pending_finalize',
    '已发货': 'shipped',
    '已完成': 'completed',
    '退款中': 'refunding',
    '退款撤销': 'refund_cancelled',
    '已关闭': 'cancelled',
}

SALES_ELIGIBLE_ORDER_STATUSES = {
    'pending_ship',
    'partial_success',
    'partial_pending_finalize',
    'shipped',
    'completed',
}

ORDER_SALES_TIME_SQL = "COALESCE(NULLIF(platform_paid_at, ''), NULLIF(platform_created_at, ''), created_at)"

ORDER_HISTORY_SYNC_JOB_RETENTION_SECONDS = 3600
order_history_sync_jobs: Dict[str, Dict[str, Any]] = {}
order_history_sync_tasks: Dict[str, asyncio.Task] = {}
ANNOUNCEMENT_CACHE_TTL_SECONDS = 300
announcement_cache: Dict[str, Any] = {
    'expires_at': 0.0,
    'current': None,
    'history': [],
    'last_success_current': None,
    'last_success_history': [],
    'has_remote_success': False,
}


def _get_announcement_remote_url() -> str:
    configured_url = str(os.getenv('DASHBOARD_ANNOUNCEMENT_URL') or '').strip()
    if configured_url:
        return configured_url

    owner = str(os.getenv('UPDATE_GITHUB_OWNER') or 'GuDong2003').strip() or 'GuDong2003'
    repo = str(os.getenv('UPDATE_GITHUB_REPO') or 'xianyu-auto-reply-fix').strip() or 'xianyu-auto-reply-fix'
    branch = str(os.getenv('DASHBOARD_ANNOUNCEMENT_BRANCH') or 'main').strip() or 'main'
    file_path = str(os.getenv('DASHBOARD_ANNOUNCEMENT_FILE') or 'announcement.json').strip().lstrip('/')
    return f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{file_path}"


def _get_announcement_local_path() -> Path:
    file_path = str(os.getenv('DASHBOARD_ANNOUNCEMENT_FILE') or 'announcement.json').strip().lstrip('/')
    return Path(__file__).parent / file_path


def _parse_announcement_datetime(value: Any) -> Optional[datetime]:
    raw_value = str(value or '').strip()
    if not raw_value:
        return None

    normalized_value = raw_value.replace('Z', '+00:00') if raw_value.endswith('Z') else raw_value
    try:
        parsed = datetime.fromisoformat(normalized_value)
    except ValueError:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=LOCAL_TIMEZONE)
    return parsed.astimezone(LOCAL_TIMEZONE)


def _build_announcement_id(payload: Dict[str, Any]) -> str:
    raw_id = str(payload.get('id') or '').strip()
    if raw_id:
        return raw_id

    stable_source = json.dumps(
        {
            'level': str(payload.get('level') or '').strip(),
            'title': str(payload.get('title') or '').strip(),
            'message': str(payload.get('message') or '').strip(),
            'action_text': str(payload.get('action_text') or '').strip(),
            'action_type': str(payload.get('action_type') or '').strip(),
            'action_url': str(payload.get('action_url') or '').strip(),
            'dismissible': payload.get('dismissible', True),
            'start_at': str(payload.get('start_at') or '').strip(),
            'end_at': str(payload.get('end_at') or '').strip(),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return f"announcement-{hashlib.sha1(stable_source.encode('utf-8')).hexdigest()[:12]}"


def _coerce_announcement_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)

    normalized = str(value).strip().lower()
    if normalized in {'1', 'true', 'yes', 'y', 'on', 'enabled'}:
        return True
    if normalized in {'0', 'false', 'no', 'n', 'off', 'disabled', ''}:
        return False
    return default


def _empty_dashboard_announcement_snapshot() -> Dict[str, Any]:
    return {
        'current': None,
        'history': [],
    }


def _normalize_dashboard_announcement_entry(payload: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return None

    enabled = _coerce_announcement_bool(payload.get('enabled'), default=False)
    start_at = _parse_announcement_datetime(payload.get('start_at'))
    end_at = _parse_announcement_datetime(payload.get('end_at'))
    title = str(payload.get('title') or '').strip()
    message = str(payload.get('message') or '').strip()
    summary = str(payload.get('summary') or payload.get('brief') or payload.get('short_message') or '').strip()
    if not title and not message and not summary:
        return None

    level = str(payload.get('level') or 'info').strip().lower()
    if level not in {'info', 'success', 'warning', 'danger'}:
        level = 'info'

    action_type = str(payload.get('action_type') or '').strip().lower()
    if action_type not in {'', 'url', 'changelog', 'update'}:
        action_type = ''

    action_url = str(payload.get('action_url') or '').strip()
    if action_type == 'url' and not action_url:
        action_type = ''

    action_text = str(payload.get('action_text') or '').strip()
    if action_type and not action_text:
        action_text = '查看详情' if action_type == 'url' else '立即查看'
    if not action_type:
        action_text = ''

    published_at = _parse_announcement_datetime(payload.get('published_at'))
    now = get_local_now()
    if not enabled:
        status = 'disabled'
    elif start_at and now < start_at:
        status = 'scheduled'
    elif end_at and now > end_at:
        status = 'expired'
    else:
        status = 'active'

    return {
        'id': _build_announcement_id(payload),
        'enabled': enabled,
        'status': status,
        'level': level,
        'title': title,
        'summary': summary,
        'message': message,
        'action_text': action_text,
        'action_type': action_type,
        'action_url': action_url,
        'dismissible': _coerce_announcement_bool(payload.get('dismissible'), default=True),
        'published_at': published_at.isoformat() if published_at else '',
        'start_at': start_at.isoformat() if start_at else '',
        'end_at': end_at.isoformat() if end_at else '',
    }


def _normalize_dashboard_announcement_snapshot(payload: Any) -> Optional[Dict[str, Any]]:
    announcements_payload = payload if isinstance(payload, list) else payload.get('announcements') if isinstance(payload, dict) else None
    if not isinstance(announcements_payload, list):
        return None

    history: List[Dict[str, Any]] = []
    for item in announcements_payload:
        normalized_item = _normalize_dashboard_announcement_entry(item)
        if normalized_item:
            history.append(normalized_item)

    history.sort(
        key=lambda item: item.get('published_at') or item.get('start_at') or item.get('end_at') or '',
        reverse=True,
    )

    current_id = ''
    for item in history:
        if item.get('status') == 'active':
            current_id = str(item.get('id') or '').strip()
            break

    normalized_history: List[Dict[str, Any]] = []
    current_announcement: Optional[Dict[str, Any]] = None
    for item in history:
        normalized_item = dict(item)
        normalized_item['is_current'] = bool(current_id and normalized_item.get('id') == current_id)
        normalized_history.append(normalized_item)
        if normalized_item['is_current'] and current_announcement is None:
            current_announcement = dict(normalized_item)

    return {
        'current': current_announcement,
        'history': normalized_history,
    }


def _try_load_dashboard_announcement_snapshot_from_remote() -> Tuple[bool, Optional[Dict[str, Any]]]:
    remote_url = _get_announcement_remote_url()
    try:
        request = urllib_request.Request(
            remote_url,
            headers={
                'User-Agent': 'XianyuDashboardAnnouncement/1.0',
                'Accept': 'application/json',
            }
        )
        with urllib_request.urlopen(request, timeout=8) as response:
            status_code = getattr(response, 'status', 200)
            if status_code != 200:
                logger.warning(f"获取远端公告失败: http_status={status_code}, url={remote_url}")
                return False, None
            raw_content = response.read().decode('utf-8')
    except urllib_error.HTTPError as exc:
        logger.warning(f"获取远端公告失败: http_status={exc.code}, url={remote_url}")
        return False, None
    except Exception as exc:
        logger.warning(f"获取远端公告异常: url={remote_url}, error={mask_sensitive_text(exc)}")
        return False, None

    try:
        payload = json.loads(raw_content)
    except json.JSONDecodeError as exc:
        logger.warning(f"解析远端公告失败: url={remote_url}, error={exc}")
        return False, None

    snapshot = _normalize_dashboard_announcement_snapshot(payload)
    if snapshot is None:
        logger.warning(f"远端公告格式无效: url={remote_url}")
        return False, None

    return True, snapshot


def _try_load_dashboard_announcement_snapshot_from_local() -> Optional[Dict[str, Any]]:
    local_path = _get_announcement_local_path()
    if not local_path.exists():
        return None

    try:
        payload = json.loads(local_path.read_text(encoding='utf-8'))
    except Exception as exc:
        logger.warning(f"读取本地公告文件失败: path={local_path}, error={mask_sensitive_text(exc)}")
        return None

    snapshot = _normalize_dashboard_announcement_snapshot(payload)
    if snapshot is None:
        logger.warning(f"本地公告格式无效: path={local_path}")
        return None

    return snapshot


def _get_dashboard_announcement_payload(force_refresh: bool = False) -> Dict[str, Any]:
    now_ts = time.time()
    if not force_refresh and announcement_cache.get('expires_at', 0) > now_ts:
        return {
            'current': announcement_cache.get('current'),
            'history': list(announcement_cache.get('history') or []),
        }

    loaded_remote, remote_snapshot = _try_load_dashboard_announcement_snapshot_from_remote()
    if loaded_remote and remote_snapshot is not None:
        announcement_cache.update({
            'expires_at': now_ts + ANNOUNCEMENT_CACHE_TTL_SECONDS,
            'current': remote_snapshot.get('current'),
            'history': list(remote_snapshot.get('history') or []),
            'last_success_current': remote_snapshot.get('current'),
            'last_success_history': list(remote_snapshot.get('history') or []),
            'has_remote_success': True,
        })
        return remote_snapshot

    if announcement_cache.get('has_remote_success'):
        snapshot = {
            'current': announcement_cache.get('last_success_current'),
            'history': list(announcement_cache.get('last_success_history') or []),
        }
    else:
        snapshot = _try_load_dashboard_announcement_snapshot_from_local() or _empty_dashboard_announcement_snapshot()

    announcement_cache.update({
        'expires_at': now_ts + ANNOUNCEMENT_CACHE_TTL_SECONDS,
        'current': snapshot.get('current'),
        'history': list(snapshot.get('history') or []),
    })
    return snapshot


def mask_sensitive_text(text: Any) -> str:
    raw_text = str(text or '')
    masked_text = raw_text

    def _mask_match(match):
        prefix = match.group(1)
        secret = match.group(2)
        if len(secret) <= 8:
            masked = '***'
        else:
            masked = f"{secret[:3]}***{secret[-2:]}"
        return f"{prefix}{masked}"

    for pattern in SENSITIVE_FIELD_PATTERNS:
        masked_text = pattern.sub(_mask_match, masked_text)

    return masked_text


def mask_cookie_value(cookie_value: str) -> str:
    cookie_value = str(cookie_value or '')
    if not cookie_value:
        return ''
    if len(cookie_value) <= 16:
        return '***'
    return f"{cookie_value[:8]}...{cookie_value[-8:]}"


def mask_secret_value(secret_value: str) -> str:
    secret_value = str(secret_value or '')
    if not secret_value:
        return ''
    if len(secret_value) <= 8:
        return '***'
    return f"{secret_value[:2]}***{secret_value[-2:]}"


def safe_client_error(message: str = '操作失败，请稍后重试') -> str:
    return message


def normalize_order_status_value(status: Any) -> str:
    normalized = str(status or '').strip().lower()
    if not normalized:
        return 'unknown'
    return ORDER_STATUS_ALIASES.get(normalized, normalized)


def is_sales_eligible_order_status(status: Any) -> bool:
    return normalize_order_status_value(status) in SALES_ELIGIBLE_ORDER_STATUSES


def parse_order_amount_value(raw_amount: Any) -> Optional[float]:
    if raw_amount is None:
        return None

    amount_text = str(raw_amount).strip()
    if not amount_text or amount_text.lower() in {'none', 'null', 'nan'}:
        return None

    normalized = re.sub(r'[^\d.-]', '', amount_text)
    if normalized in {'', '-', '.', '-.'}:
        return None

    try:
        return float(normalized)
    except (TypeError, ValueError):
        return None


def format_sse_event(event_name: str, data: Dict[str, Any]) -> str:
    return f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def cleanup_login_trackers():
    """清理过期的登录追踪记录"""
    current_time = time.time()
    
    # 清理IP追踪记录
    expired_ips = []
    for ip, data in login_ip_tracker.items():
        # 如果封禁已过期且超出窗口时间，则清理
        if data.get('blocked_until', 0) < current_time:
            if current_time - data.get('last_attempt', 0) > BRUTE_FORCE_CONFIG['ip_window_seconds'] * 2:
                expired_ips.append(ip)
    for ip in expired_ips:
        del login_ip_tracker[ip]
    
    # 清理用户名追踪记录
    expired_users = []
    for username, data in login_user_tracker.items():
        if data.get('locked_until', 0) < current_time:
            if current_time - data.get('last_attempt', 0) > BRUTE_FORCE_CONFIG['user_window_seconds'] * 2:
                expired_users.append(username)
    for username in expired_users:
        del login_user_tracker[username]


def check_ip_blocked(client_ip: str) -> tuple[bool, str, int]:
    """
    检查IP是否被封禁
    返回: (是否封禁, 原因, 剩余封禁秒数)
    """
    # 检查永久黑名单
    if client_ip in ip_blacklist:
        return True, "IP已被永久封禁", -1
    
    current_time = time.time()
    
    if client_ip in login_ip_tracker:
        data = login_ip_tracker[client_ip]
        
        # 检查是否在封禁期内
        if data.get('blocked_until', 0) > current_time:
            remaining = int(data['blocked_until'] - current_time)
            return True, f"IP登录失败次数过多，请{remaining}秒后再试", remaining
        
        # 检查窗口内的失败次数
        if current_time - data.get('first_attempt', 0) <= BRUTE_FORCE_CONFIG['ip_window_seconds']:
            if data.get('attempts', 0) >= BRUTE_FORCE_CONFIG['ip_max_attempts']:
                # 触发封禁
                block_duration = BRUTE_FORCE_CONFIG['ip_block_seconds']
                data['blocked_until'] = current_time + block_duration
                logger.warning(f"🚫 IP {client_ip} 登录失败{data['attempts']}次，封禁{block_duration}秒")
                return True, f"登录失败次数过多，请{block_duration}秒后再试", block_duration
    
    return False, "", 0


def check_user_locked(username: str) -> tuple[bool, str, int]:
    """
    检查用户名是否被锁定
    返回: (是否锁定, 原因, 剩余锁定秒数)
    """
    current_time = time.time()
    
    if username in login_user_tracker:
        data = login_user_tracker[username]
        
        # 检查是否在锁定期内
        if data.get('locked_until', 0) > current_time:
            remaining = int(data['locked_until'] - current_time)
            return True, f"账户已被临时锁定，请{remaining}秒后再试", remaining
        
        # 检查窗口内的失败次数
        if current_time - data.get('first_attempt', 0) <= BRUTE_FORCE_CONFIG['user_window_seconds']:
            if data.get('attempts', 0) >= BRUTE_FORCE_CONFIG['user_max_attempts']:
                # 触发锁定
                lock_duration = BRUTE_FORCE_CONFIG['user_lock_seconds']
                data['locked_until'] = current_time + lock_duration
                logger.warning(f"🔒 用户 {username} 登录失败{data['attempts']}次，锁定{lock_duration}秒")
                return True, f"账户登录失败次数过多，已被临时锁定，请{lock_duration}秒后再试", lock_duration
    
    return False, "", 0


def record_login_failure(client_ip: str, username: str):
    """记录登录失败"""
    current_time = time.time()
    
    # 更新IP记录
    if client_ip not in login_ip_tracker:
        login_ip_tracker[client_ip] = {
            'attempts': 0,
            'first_attempt': current_time,
            'last_attempt': current_time,
            'blocked_until': 0
        }
    
    ip_data = login_ip_tracker[client_ip]
    
    # 如果超出窗口时间，重置计数
    if current_time - ip_data['first_attempt'] > BRUTE_FORCE_CONFIG['ip_window_seconds']:
        ip_data['attempts'] = 0
        ip_data['first_attempt'] = current_time
    
    ip_data['attempts'] += 1
    ip_data['last_attempt'] = current_time
    
    # 检查是否需要加入永久黑名单
    if ip_data['attempts'] >= BRUTE_FORCE_CONFIG['auto_blacklist_threshold']:
        ip_blacklist.add(client_ip)
        logger.error(f"⛔ IP {client_ip} 登录失败{ip_data['attempts']}次，已加入永久黑名单！")
    
    # 更新用户名记录
    if username:
        if username not in login_user_tracker:
            login_user_tracker[username] = {
                'attempts': 0,
                'first_attempt': current_time,
                'last_attempt': current_time,
                'locked_until': 0
            }
        
        user_data = login_user_tracker[username]
        
        # 如果超出窗口时间，重置计数
        if current_time - user_data['first_attempt'] > BRUTE_FORCE_CONFIG['user_window_seconds']:
            user_data['attempts'] = 0
            user_data['first_attempt'] = current_time
        
        user_data['attempts'] += 1
        user_data['last_attempt'] = current_time


def record_login_success(client_ip: str, username: str):
    """记录登录成功，重置计数"""
    if client_ip in login_ip_tracker:
        login_ip_tracker[client_ip]['attempts'] = 0
    if username and username in login_user_tracker:
        login_user_tracker[username]['attempts'] = 0


def get_response_delay(client_ip: str) -> float:
    """计算响应延迟时间（失败次数越多，延迟越长）"""
    if client_ip not in login_ip_tracker:
        return 0
    
    attempts = login_ip_tracker[client_ip].get('attempts', 0)
    if attempts <= 1:
        return 0
    
    delay = BRUTE_FORCE_CONFIG['response_delay_base'] + \
            (attempts - 1) * BRUTE_FORCE_CONFIG['response_delay_multiplier']
    return min(delay, BRUTE_FORCE_CONFIG['max_response_delay'])


def is_captcha_required(client_ip: str) -> bool:
    """检查是否需要验证码"""
    if client_ip not in login_ip_tracker:
        return False
    attempts = login_ip_tracker[client_ip].get('attempts', 0)
    return attempts >= BRUTE_FORCE_CONFIG.get('captcha_require_failures', 2)


def generate_captcha_image(code: str) -> bytes:
    """生成验证码图片"""
    from PIL import Image, ImageDraw, ImageFont, ImageFilter
    import random
    
    # 图片尺寸
    width, height = 150, 50
    
    # 创建图片
    image = Image.new('RGB', (width, height), color=(255, 255, 255))
    draw = ImageDraw.Draw(image)
    
    # 添加干扰线
    for _ in range(5):
        x1 = random.randint(0, width)
        y1 = random.randint(0, height)
        x2 = random.randint(0, width)
        y2 = random.randint(0, height)
        draw.line([(x1, y1), (x2, y2)], fill=(random.randint(100, 200), random.randint(100, 200), random.randint(100, 200)), width=1)
    
    # 添加干扰点
    for _ in range(50):
        x = random.randint(0, width)
        y = random.randint(0, height)
        draw.point((x, y), fill=(random.randint(0, 150), random.randint(0, 150), random.randint(0, 150)))
    
    # 尝试加载字体，如果失败则使用默认字体
    font = None
    font_paths = [
        "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/ARIALBD.TTF", 
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ]
    
    for font_path in font_paths:
        try:
            font = ImageFont.truetype(font_path, 32)
            break
        except:
            continue
    
    if font is None:
        # 使用默认字体
        font = ImageFont.load_default()
    
    # 绘制验证码字符
    colors = [
        (0, 0, 139),      # 深蓝
        (139, 0, 0),      # 深红
        (0, 100, 0),      # 深绿
        (139, 69, 19),    # 棕色
        (75, 0, 130),     # 靛蓝
    ]
    
    x_offset = 15
    for i, char in enumerate(code):
        # 随机颜色
        color = random.choice(colors)
        # 随机角度（-15到15度）
        angle = random.randint(-15, 15)
        
        # 创建单个字符的图片用于旋转
        char_image = Image.new('RGBA', (35, 45), (255, 255, 255, 0))
        char_draw = ImageDraw.Draw(char_image)
        char_draw.text((5, 5), char, font=font, fill=color)
        
        # 旋转
        char_image = char_image.rotate(angle, expand=False, fillcolor=(255, 255, 255, 0))
        
        # 粘贴到主图
        y_offset = random.randint(2, 10)
        image.paste(char_image, (x_offset, y_offset), char_image)
        x_offset += 28
    
    # 添加轻微模糊
    image = image.filter(ImageFilter.SMOOTH)
    
    # 转换为bytes
    buffer = io.BytesIO()
    image.save(buffer, format='PNG')
    buffer.seek(0)
    return buffer.getvalue()


def generate_captcha_code(length: int = 4) -> str:
    """生成验证码字符串（排除容易混淆的字符）"""
    # 排除 0, O, 1, I, l 等容易混淆的字符
    chars = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
    return ''.join(secrets.choice(chars) for _ in range(length))


def cleanup_expired_captchas(now: Optional[float] = None):
    """清理过期的验证码"""
    current_time = time.time() if now is None else now
    expired = [
        cid for cid, data in captcha_storage.items()
        if current_time - data['created_at'] > CAPTCHA_EXPIRE_SECONDS
    ]
    for cid in expired:
        del captcha_storage[cid]


def enforce_captcha_storage_limit(max_size: Optional[int] = None):
    """限制验证码内存存储上限，超限时优先淘汰最旧的记录。"""
    limit = CAPTCHA_MAX_STORAGE_SIZE if max_size is None else max_size
    if limit <= 0:
        captcha_storage.clear()
        return
    overflow = len(captcha_storage) - limit
    if overflow <= 0:
        return
    oldest_ids = sorted(
        captcha_storage.keys(),
        key=lambda cid: captcha_storage[cid].get('created_at', 0.0),
    )[:overflow]
    for cid in oldest_ids:
        captcha_storage.pop(cid, None)


def check_captcha_generate_rate_limit(client_ip: str, now: Optional[float] = None) -> tuple[bool, int]:
    """检查单IP生成验证码的滑动窗口限流。返回 (是否允许, 建议重试秒数)。"""
    current_time = time.time() if now is None else now
    window = CAPTCHA_GENERATE_WINDOW_SECONDS
    max_requests = CAPTCHA_GENERATE_MAX_REQUESTS_PER_IP
    cutoff = current_time - window

    stale_ips = []
    for ip_key, timestamps in captcha_generate_rate_tracker.items():
        fresh = [ts for ts in timestamps if ts > cutoff]
        if fresh:
            captcha_generate_rate_tracker[ip_key] = fresh
        else:
            stale_ips.append(ip_key)
    for ip_key in stale_ips:
        captcha_generate_rate_tracker.pop(ip_key, None)

    if (
        client_ip not in captcha_generate_rate_tracker
        and len(captcha_generate_rate_tracker) >= CAPTCHA_RATE_TRACKER_MAX_IPS
    ):
        evict_count = len(captcha_generate_rate_tracker) - CAPTCHA_RATE_TRACKER_MAX_IPS + 1
        oldest_ips = sorted(
            captcha_generate_rate_tracker.keys(),
            key=lambda ip_key: captcha_generate_rate_tracker[ip_key][-1] if captcha_generate_rate_tracker[ip_key] else 0.0,
        )[:evict_count]
        for ip_key in oldest_ips:
            captcha_generate_rate_tracker.pop(ip_key, None)

    timestamps = captcha_generate_rate_tracker.get(client_ip, [])
    if len(timestamps) >= max_requests:
        retry_after = max(1, int(window - (current_time - timestamps[0])) + 1)
        return False, retry_after

    timestamps.append(current_time)
    captcha_generate_rate_tracker[client_ip] = timestamps
    return True, 0


def verify_login_captcha(captcha_id: str, captcha_code: str, client_ip: str) -> tuple[bool, str]:
    """
    验证登录验证码
    返回: (是否验证成功, 错误消息)
    """
    if not captcha_id or not captcha_code:
        return False, "请输入验证码"
    
    if captcha_id not in captcha_storage:
        return False, "验证码已过期，请刷新"
    
    captcha_data = captcha_storage[captcha_id]
    
    # 检查是否过期
    if time.time() - captcha_data['created_at'] > CAPTCHA_EXPIRE_SECONDS:
        del captcha_storage[captcha_id]
        return False, "验证码已过期，请刷新"
    
    # 检查IP是否匹配（防止验证码被其他IP使用）
    if captcha_data.get('ip') and captcha_data['ip'] != client_ip:
        return False, "验证码无效，请刷新"
    
    # 验证码比较（忽略大小写；无论成功与否均单次消费，防止对同一 captcha_id 反复爆破）
    expected_code = str(captcha_data.get('code') or '').upper()
    del captcha_storage[captcha_id]
    if not hmac.compare_digest(str(captcha_code or '').strip().upper(), expected_code):
        return False, "验证码错误，请刷新重试"

    return True, ""


def _parse_trusted_proxies() -> List[str]:
    """解析受信任反向代理白名单（默认仅本机回环，避免公网直连伪造 X-Forwarded-For）。"""
    raw = os.getenv('TRUSTED_PROXIES', '127.0.0.1,::1')
    return [item.strip() for item in str(raw or '').split(',') if item.strip()]


def _is_trusted_proxy_peer(peer_ip: str) -> bool:
    if not peer_ip:
        return False
    trusted_entries = _parse_trusted_proxies()
    if '*' in trusted_entries:
        return True
    if peer_ip in trusted_entries:
        return True
    try:
        import ipaddress
        peer_addr = ipaddress.ip_address(peer_ip)
    except ValueError:
        return False
    for entry in trusted_entries:
        try:
            if '/' in entry:
                if peer_addr in ipaddress.ip_network(entry, strict=False):
                    return True
            elif peer_addr == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue
    return False


def _extract_client_ip(request: Request) -> str:
    """安全提取客户端 IP：仅当直连对端属于 TRUSTED_PROXIES 时才采信转发头。"""
    peer_ip = (request.client.host if request.client and request.client.host else '').strip()
    if _is_trusted_proxy_peer(peer_ip):
        xff = request.headers.get('X-Forwarded-For', '')
        if xff:
            candidate = xff.split(',')[0].strip()
            if candidate:
                return candidate
        real_ip = request.headers.get('X-Real-IP', '').strip()
        if real_ip:
            return real_ip
    return peer_ip or 'unknown'


# 已通过 /verify-captcha 校验的图形码会话表（用于 /send-verification-code 单次消费）
VERIFIED_CAPTCHA_TTL_SECONDS = 300
VERIFIED_CAPTCHA_MAX_SIZE = 5000
verified_captcha_sessions: Dict[str, Dict[str, Any]] = {}

# 邮箱验证码发送限流表（每邮箱 60s 冷却 + 每 IP 10 分钟最多 10 次）
EMAIL_SEND_COOLDOWN_SECONDS = 60
EMAIL_SEND_IP_WINDOW_SECONDS = 600
EMAIL_SEND_IP_MAX_REQUESTS = 10
email_send_cooldown_tracker: Dict[str, float] = {}
email_send_ip_tracker: Dict[str, List[float]] = {}


def _cleanup_verified_captcha_sessions(now: Optional[float] = None) -> None:
    current = time.time() if now is None else now
    expired = [
        sid for sid, item in verified_captcha_sessions.items()
        if current - item.get('verified_at', 0) > VERIFIED_CAPTCHA_TTL_SECONDS
    ]
    for sid in expired:
        verified_captcha_sessions.pop(sid, None)
    if len(verified_captcha_sessions) > VERIFIED_CAPTCHA_MAX_SIZE:
        overflow = len(verified_captcha_sessions) - VERIFIED_CAPTCHA_MAX_SIZE
        oldest = sorted(verified_captcha_sessions.items(), key=lambda kv: kv[1].get('verified_at', 0))
        for sid, _ in oldest[:overflow]:
            verified_captcha_sessions.pop(sid, None)


def revoke_user_sessions(user_id: int, *, exclude_token: Optional[str] = None) -> int:
    """吊销指定用户的所有在线会话 Token（改密、降权、删除或禁用时立即生效）。"""
    to_remove = [
        tok for tok, info in list(SESSION_TOKENS.items())
        if info.get('user_id') == user_id and tok != exclude_token
    ]
    for tok in to_remove:
        SESSION_TOKENS.pop(tok, None)
    return len(to_remove)


def get_ip_failure_count(client_ip: str) -> int:
    """获取IP的登录失败次数"""
    if client_ip not in login_ip_tracker:
        return 0
    return login_ip_tracker[client_ip].get('attempts', 0)


# 账号密码登录会话管理
password_login_sessions = {}  # {session_id: {'account_id': str, 'account': str, 'show_browser': bool, 'status': str, 'verification_url': str, 'qr_code_url': str, 'slider_instance': object, 'task': asyncio.Task, 'timestamp': float}}
password_login_locks = defaultdict(lambda: asyncio.Lock())
manual_cookie_import_sessions = {}  # {session_id: {'account_id': str, 'status': str, 'verification_url': str, 'screenshot_path': str, 'slider_instance': object, 'task': asyncio.Task, 'timestamp': float}}
manual_cookie_import_locks = defaultdict(lambda: asyncio.Lock())
PASSWORD_LOGIN_TERMINAL_STATUSES = {'success', 'failed', 'cancelled'}

# ── 轻量扫码登录(qr_login_lite)会话表 ───────────────────────────
# value: {state, qr_data_url, error_message, account_info, started_at, finished, user_id}
# state: pending | waiting | success | error | expired
qr_lite_sessions: Dict[str, Dict[str, Any]] = {}
QR_LITE_SESSION_TTL = 600  # 10 分钟未完结即清理

# 不再需要单独的密码初始化，由数据库初始化时处理


def cleanup_qr_check_records():
    """清理过期的扫码检查记录"""
    current_time = time.time()
    expired_sessions = []

    for session_id, record in qr_check_processed.items():
        # 清理超过1小时的记录
        if current_time - record['timestamp'] > 3600:
            expired_sessions.append(session_id)

    for session_id in expired_sessions:
        if session_id in qr_check_processed:
            del qr_check_processed[session_id]
        if session_id in qr_check_locks:
            del qr_check_locks[session_id]


def load_keywords() -> List[Tuple[str, str]]:
    """读取关键字→回复映射表

    文件格式支持：
        关键字<空格/制表符/冒号>回复内容
    忽略空行和以 # 开头的注释行
    """
    mapping: List[Tuple[str, str]] = []
    if not KEYWORDS_FILE.exists():
        return mapping

    with KEYWORDS_FILE.open('r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            # 尝试用\t、空格、冒号分隔
            if '\t' in line:
                key, reply = line.split('\t', 1)
            elif ' ' in line:
                key, reply = line.split(' ', 1)
            elif ':' in line:
                key, reply = line.split(':', 1)
            else:
                # 无法解析的行，跳过
                continue
            mapping.append((key.strip(), reply.strip()))
    return mapping


KEYWORDS_MAPPING = load_keywords()


# 认证相关模型
class LoginRequest(BaseModel):
    username: Optional[str] = None
    password: Optional[str] = None
    email: Optional[str] = None
    verification_code: Optional[str] = None
    captcha_id: Optional[str] = None      # 验证码ID
    captcha_code: Optional[str] = None    # 用户输入的验证码


class LoginResponse(BaseModel):
    success: bool
    token: Optional[str] = None
    message: str
    user_id: Optional[int] = None
    username: Optional[str] = None
    is_admin: Optional[bool] = None
    captcha_required: Optional[bool] = None  # 是否需要验证码


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class RegisterRequest(BaseModel):
    username: str
    email: str
    password: str
    verification_code: str


class RegisterResponse(BaseModel):
    success: bool
    message: str


class SendCodeRequest(BaseModel):
    email: str
    session_id: Optional[str] = None
    type: Optional[str] = 'register'  # 'register' 或 'login'


class SendCodeResponse(BaseModel):
    success: bool
    message: str


class CaptchaRequest(BaseModel):
    session_id: str


class CaptchaResponse(BaseModel):
    success: bool
    captcha_image: str
    session_id: str
    message: str


class VerifyCaptchaRequest(BaseModel):
    session_id: str
    captcha_code: str


class VerifyCaptchaResponse(BaseModel):
    success: bool
    message: str


def generate_token() -> str:
    """生成随机token"""
    return secrets.token_urlsafe(32)


def verify_token(credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)) -> Optional[Dict[str, Any]]:
    """验证token并返回用户信息（同步核对数据库启用状态与管理员权限，防止禁用/降权后旧会话继续生效）"""
    if not credentials:
        return None

    token = credentials.credentials
    if token not in SESSION_TOKENS:
        return None

    token_data = SESSION_TOKENS[token]

    # 检查token是否过期
    if time.time() - token_data['timestamp'] > TOKEN_EXPIRE_TIME:
        SESSION_TOKENS.pop(token, None)
        return None

    # 核对数据库实时用户状态（仅针对有效 int user_id）
    uid = token_data.get('user_id')
    if isinstance(uid, int):
        try:
            db_user = db_manager.get_user_by_id(uid)
            if isinstance(db_user, dict):
                if not db_user.get('is_active', 1):
                    SESSION_TOKENS.pop(token, None)
                    return None
                # 同步数据库最新管理员状态，防止取消管理员权限后旧会话沿用 is_admin=True
                token_data['is_admin'] = bool(db_user.get('is_admin', False))
            elif db_user is None and token_data.get('db_backed'):
                SESSION_TOKENS.pop(token, None)
                return None
        except Exception:
            pass

    return token_data


def verify_admin_token(credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)) -> Dict[str, Any]:
    """验证管理员token"""
    user_info = verify_token(credentials)
    if not user_info:
        raise HTTPException(status_code=401, detail="未授权访问")

    # 检查是否是管理员（优先使用is_admin字段，兼容旧的admin用户名判断）
    is_admin = user_info.get('is_admin', False) or user_info['username'] == ADMIN_USERNAME
    if not is_admin:
        raise HTTPException(status_code=403, detail="需要管理员权限")

    return user_info


def require_auth(user_info: Optional[Dict[str, Any]] = Depends(verify_token)):
    """需要认证的依赖，返回用户信息"""
    if not user_info:
        raise HTTPException(status_code=401, detail="未授权访问")
    return user_info


def get_current_user(user_info: Dict[str, Any] = Depends(require_auth)) -> Dict[str, Any]:
    """获取当前登录用户信息"""
    return user_info


def get_current_user_optional(user_info: Optional[Dict[str, Any]] = Depends(verify_token)) -> Optional[Dict[str, Any]]:
    """获取当前用户信息（可选，不强制要求登录）"""
    return user_info


def get_user_log_prefix(user_info: Dict[str, Any] = None) -> str:
    """获取用户日志前缀"""
    if user_info:
        ext_tok = user_info.get('external_token_id')
        if ext_tok:
            return f"【{user_info['username']}#{user_info['user_id']} ext_tok={ext_tok}】"
        return f"【{user_info['username']}#{user_info['user_id']}】"
    return "【系统】"


def require_admin(current_user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """要求管理员权限"""
    # 优先使用is_admin字段，兼容旧的admin用户名判断
    is_admin = current_user.get('is_admin', False) or current_user['username'] == 'admin'
    if not is_admin:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return current_user


class CreateExternalTokenRequest(BaseModel):
    name: str
    scopes: Optional[List[str]] = None


class ExternalDeliverOrderRequest(BaseModel):
    idempotency_key: str
    delivery_request_id: Optional[str] = None
    delivery_token: Optional[str] = None


class ResolveExternalReviewRequest(BaseModel):
    note: Optional[str] = None


def _extract_raw_external_token(request: Request, credentials: Optional[HTTPAuthorizationCredentials]) -> Optional[str]:
    header_token = (request.headers.get('X-API-Token') or '').strip()
    if header_token:
        return header_token
    if credentials and credentials.credentials:
        return credentials.credentials.strip()
    return None


def require_external_token(required_scope: Optional[str] = None):
    """独立外部 API Token 鉴权依赖（与 Web 登录会话 SESSION_TOKENS 完全隔离，强制最小权限）。"""
    def _dependency(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    ) -> Dict[str, Any]:
        from db_manager import db_manager
        from utils.external_delivery import token_has_scope

        raw_token = _extract_raw_external_token(request, credentials)
        if not raw_token:
            raise HTTPException(status_code=401, detail="缺少外部授权 API Token")

        client_ip = request.client.host if request.client else None
        token_info = db_manager.verify_external_api_token(raw_token, client_ip=client_ip)
        if not token_info:
            raise HTTPException(status_code=401, detail="外部授权 API Token 无效或已吊销")

        if required_scope and not token_has_scope(token_info, required_scope):
            raise HTTPException(status_code=403, detail=f"外部授权 API Token 缺少所需权限: {required_scope}")

        return token_info

    return _dependency


def require_user_or_external_scope(required_scope: str):
    """兼容后台登录会话与具备指定最小权限 Scope 的外部 API Token（xyext_）。"""
    def _dependency(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    ) -> Dict[str, Any]:
        from db_manager import db_manager
        from utils.external_delivery import EXTERNAL_TOKEN_PREFIX, token_has_scope

        header_api_token = (request.headers.get('X-API-Token') or '').strip()
        bearer_token = (
            (credentials.credentials or '').strip()
            if credentials and credentials.credentials else ''
        )
        candidate_ext = header_api_token or (
            bearer_token if bearer_token.startswith(EXTERNAL_TOKEN_PREFIX) else ''
        )

        if candidate_ext:
            client_ip = request.client.host if request.client else None
            token_info = db_manager.verify_external_api_token(candidate_ext, client_ip=client_ip)
            if not token_info:
                raise HTTPException(status_code=401, detail="外部授权 API Token 无效或已吊销")
            if not token_has_scope(token_info, required_scope):
                raise HTTPException(status_code=403, detail=f"外部授权 API Token 缺少所需权限: {required_scope}")
            return {
                'user_id': token_info['user_id'],
                'username': token_info.get('username') or f"user_{token_info['user_id']}",
                'is_admin': False,
                'auth_type': 'external_token',
                'external_token_id': token_info.get('token_id'),
                'external_scopes': token_info.get('scopes') or [],
            }

        user_info = verify_token(credentials)
        if not user_info:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="未授权访问",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return user_info

    return _dependency


def log_with_user(level: str, message: str, user_info: Dict[str, Any] = None):
    """带用户信息的日志记录"""
    prefix = get_user_log_prefix(user_info)
    full_message = f"{prefix} {message}"

    if level.lower() == 'info':
        logger.info(full_message)
    elif level.lower() == 'error':
        logger.error(full_message)
    elif level.lower() == 'warning':
        logger.warning(full_message)
    elif level.lower() == 'debug':
        logger.debug(full_message)
    else:
        logger.info(full_message)


def _get_blacklist_block_by_cookie(cookie_id: str, buyer_id: str, item_id: str = None) -> Optional[Dict[str, Any]]:
    """按 cookie 归属检查买家是否命中个人黑名单。"""
    try:
        normalized_cookie_id = str(cookie_id or '').strip()
        normalized_buyer_id = str(buyer_id or '').strip()
        if not normalized_cookie_id or not normalized_buyer_id:
            return None
        cookie_details = db_manager.get_cookie_details(normalized_cookie_id)
        user_id = cookie_details.get('user_id') if cookie_details else None
        if not user_id:
            return None
        return blacklist_service.is_buyer_blacklisted(
            user_id=user_id,
            buyer_id=normalized_buyer_id,
            cookie_id=normalized_cookie_id,
            item_id=str(item_id or '').strip() or None,
        )
    except Exception as e:
        logger.warning(f"检查黑名单失败: cookie_id={cookie_id}, buyer_id={buyer_id}, error={mask_sensitive_text(e)}")
        return None


def _format_blacklist_block_message(hit: Dict[str, Any]) -> str:
    if not hit:
        return '买家命中黑名单，已拦截'
    scope_label = {'item': '商品级', 'account': '账号级', 'user': '用户级'}.get(hit.get('scope'), hit.get('scope') or '未知级别')
    reason = str(hit.get('reason') or '').strip()
    reason_part = f"，原因：{reason}" if reason else ''
    return f"买家 {hit.get('buyer_id') or ''} 命中{scope_label}黑名单{reason_part}，已拦截"


def _find_exact_account_blacklist_record(user_id: int, buyer_id: str, cookie_id: str) -> Optional[Dict[str, Any]]:
    """查找当前账号维度的个人黑名单记录（包含禁用记录）。"""
    normalized_buyer_id = str(buyer_id or '').strip()
    normalized_cookie_id = str(cookie_id or '').strip()
    if not user_id or not normalized_buyer_id or not normalized_cookie_id:
        return None

    result = blacklist_service.list_personal(
        user_id=user_id,
        buyer_id=normalized_buyer_id,
        page=1,
        page_size=200,
    )
    for record in result.get('data') or []:
        if (
            str(record.get('buyer_id') or '').strip() == normalized_buyer_id
            and str(record.get('cookie_id') or '').strip() == normalized_cookie_id
            and not str(record.get('item_id') or '').strip()
        ):
            return record
    return None


def _build_chat_blacklist_status(user_id: int, buyer_id: str, cookie_id: str) -> Dict[str, Any]:
    normalized_buyer_id = str(buyer_id or '').strip()
    normalized_cookie_id = str(cookie_id or '').strip()
    exact_record = _find_exact_account_blacklist_record(user_id, normalized_buyer_id, normalized_cookie_id)
    effective_hit = blacklist_service.is_buyer_blacklisted(
        user_id=user_id,
        buyer_id=normalized_buyer_id,
        cookie_id=normalized_cookie_id,
    )
    exact_enabled = bool(exact_record and exact_record.get('is_enabled'))
    return {
        'blacklisted': bool(effective_hit),
        'can_unblock': exact_enabled,
        'scope': (effective_hit or {}).get('scope'),
        'record': effective_hit,
        'account_record': exact_record,
    }


def match_reply(cookie_id: str, message: str) -> Optional[str]:
    """根据 cookie_id 及消息内容匹配回复
    只有启用的账号才会匹配关键字回复
    """
    mgr = cookie_manager.manager
    if mgr is None:
        return None

    # 检查账号是否启用
    if not mgr.get_cookie_status(cookie_id):
        return None  # 禁用的账号不参与自动回复

    # 优先账号级关键字
    if mgr.get_keywords(cookie_id):
        for k, r in mgr.get_keywords(cookie_id):
            if k in message:
                return r

    # 全局关键字
    for k, r in KEYWORDS_MAPPING:
        if k in message:
            return r
    return None


class RequestModel(BaseModel):
    cookie_id: str
    msg_time: str
    user_url: str
    send_user_id: str
    send_user_name: str
    item_id: str
    send_message: str
    chat_id: str


class ResponseData(BaseModel):
    send_msg: str


class ResponseModel(BaseModel):
    code: int
    data: ResponseData


class MessageFilterRuleRequest(BaseModel):
    name: str
    patterns: Any
    cookie_id: Optional[str] = None
    item_id: Optional[str] = None
    match_type: str = 'contains'
    message_source: str = 'user'
    is_enabled: bool = True
    action_skip_auto_reply: bool = True
    action_skip_ai_reply: bool = False
    action_pause_minutes: int = 0
    action_notify: bool = False


class MessageFilterToggleRequest(BaseModel):
    is_enabled: bool


class PersonalBlacklistCreateRequest(BaseModel):
    buyer_ids: Any
    cookie_id: Optional[str] = None
    item_id: Optional[str] = None
    buyer_nick: Optional[str] = ''
    reason: Optional[str] = ''
    is_enabled: bool = True


class PersonalBlacklistBatchDeleteRequest(BaseModel):
    ids: List[int]


class PersonalBlacklistToggleRequest(BaseModel):
    is_enabled: bool


app = FastAPI(
    title="Xianyu Management API",
    version="1.0.0",
    description="闲鱼管理系统API",
    docs_url="/docs",
    redoc_url="/redoc"
)

# 注册远程过滑块路由
if CAPTCHA_ROUTER_AVAILABLE:
    app.include_router(captcha_router)
    logger.info("✅ 已注册远程过滑块路由: /api/captcha")
else:
    logger.warning("⚠️ 远程过滑块路由未注册")

# 初始化文件日志收集器
setup_file_logging()

# 添加一条测试日志
from loguru import logger
logger.info("Web服务器启动，文件日志收集器已初始化")


# 启动定时任务调度器
@app.on_event("startup")
async def start_scheduled_task_checker():
    """应用启动时开启定时任务检查协程"""
    # 先快照重启前遗留的「发布中且无 item_id」记录（必须在 cleanup 之前），
    # 供对账任务对这份快照做有限次只读对账，避免误伤当前进程正在正常发布的任务。
    try:
        interrupted_snapshot = db_manager.snapshot_interrupted_publish_logs()
    except Exception as snapshot_exc:
        interrupted_snapshot = []
        logger.error(f"快照中断发布记录失败: {snapshot_exc}")

    # 再把遗留的待发布/发布中/待重试记录标失败（「发布中」标「可能已发布，请核对」）。
    try:
        orphaned = db_manager.cleanup_orphaned_publish_logs()
        if orphaned:
            logger.warning(f"已清理 {orphaned} 条因重启中断的发布记录（标记为失败）")
    except Exception as cleanup_exc:
        logger.error(f"清理遗留发布记录失败: {cleanup_exc}")
    asyncio.create_task(scheduled_task_checker())
    from auto_relist_task import auto_relist_task_loop
    asyncio.create_task(auto_relist_task_loop())
    logger.info("定时任务调度器已启动")
    try:
        from publish_reconcile_task import publish_reconcile_loop
        asyncio.create_task(publish_reconcile_loop(interrupted_snapshot))
        logger.info("发布中断对账任务已启动")
    except Exception as exc:
        logger.error(f"发布中断对账任务启动失败: {exc}")
    try:
        from auto_rate_task import auto_rate_task_loop
        asyncio.create_task(auto_rate_task_loop())
        logger.info("自动补评价任务已启动")
    except Exception as exc:
        logger.error(f"自动补评价任务启动失败: {exc}")
    try:
        from auto_red_flower_task import auto_red_flower_task_loop
        asyncio.create_task(auto_red_flower_task_loop())
        logger.info("自动求小红花任务已启动")
    except Exception as exc:
        logger.error(f"自动求小红花任务启动失败: {exc}")
    try:
        from utils.slider_debug_cleanup import slider_debug_cleanup_loop
        asyncio.create_task(slider_debug_cleanup_loop())
        logger.info("滑块调试快照定期清理任务已启动")
    except Exception as exc:
        logger.error(f"滑块调试快照定期清理任务启动失败: {exc}")


# 添加请求日志中间件
@app.middleware("http")
async def log_requests(request, call_next):
    start_time = time.time()

    # 获取用户信息
    user_info = "未登录"
    try:
        # 从请求头中获取Authorization
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1].strip()
            if token in SESSION_TOKENS:
                token_data = SESSION_TOKENS[token]
                # 检查token是否过期
                if time.time() - token_data['timestamp'] <= TOKEN_EXPIRE_TIME:
                    user_info = f"【{token_data['username']}#{token_data['user_id']}】"
            elif token.startswith("xyext_"):
                user_info = "【外部Token】"
        elif request.headers.get("X-API-Token"):
            user_info = "【外部Token】"
    except Exception:
        pass

    logger.info(f"🌐 {user_info} API请求: {request.method} {request.url.path}")

    response = await call_next(request)

    # 统一附加基础安全响应头（不覆盖路由已显式声明的响应头）
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")

    process_time = time.time() - start_time
    logger.info(f"✅ {user_info} API响应: {request.method} {request.url.path} - {response.status_code} ({process_time:.3f}s)")

    return response

# 提供前端静态文件
import os
static_dir = os.path.join(os.path.dirname(__file__), 'static')
if not os.path.exists(static_dir):
    os.makedirs(static_dir, exist_ok=True)

@app.api_route('/static/css/app.css', methods=['GET', 'HEAD'], include_in_schema=False)
async def bundled_app_css(request: Request):
    """合并输出主样式表，避免浏览器串行 @import 多个子样式并规避单路径缓存/WAF 拦截。"""
    bundle = get_bundled_app_css(static_dir)
    if bundle is None:
        raise HTTPException(status_code=404, detail='Stylesheet not found')

    requested_version = request.query_params.get('v')
    cache_control = (
        'public, max-age=31536000, immutable'
        if requested_version and requested_version == bundle.version
        else 'no-cache'
    )
    if etag_matches(request.headers.get('if-none-match'), bundle.etag):
        return Response(
            status_code=304,
            headers={
                'Cache-Control': cache_control,
                'ETag': bundle.etag,
            },
        )

    headers = {
        'Cache-Control': cache_control,
        'ETag': bundle.etag,
        'Content-Length': str(len(bundle.content)),
    }
    if request.method == 'HEAD':
        return Response(
            content=b'',
            media_type='text/css; charset=utf-8',
            headers=headers,
        )

    return Response(
        content=bundle.content,
        media_type='text/css; charset=utf-8',
        headers=headers,
    )


app.mount('/static', StaticFiles(directory=static_dir), name='static')

# 确保图片上传目录存在
uploads_dir = os.path.join(static_dir, 'uploads', 'images')
if not os.path.exists(uploads_dir):
    os.makedirs(uploads_dir, exist_ok=True)
    logger.info(f"创建图片上传目录: {uploads_dir}")

# 健康检查端点
@app.get('/health')
async def health_check():
    """健康检查端点，用于Docker健康检查和负载均衡器"""
    try:
        # 检查Cookie管理器状态
        manager_status = "ok" if cookie_manager.manager is not None else "error"

        # 检查数据库连接
        from db_manager import db_manager
        try:
            db_manager.get_all_cookies()
            db_status = "ok"
        except Exception:
            db_status = "error"

        # 获取系统状态
        import psutil
        cpu_percent = psutil.cpu_percent(interval=1)
        memory_info = psutil.virtual_memory()

        status = {
            "status": "healthy" if manager_status == "ok" and db_status == "ok" else "unhealthy",
            "timestamp": time.time(),
            "services": {
                "cookie_manager": manager_status,
                "database": db_status
            },
            "system": {
                "cpu_percent": cpu_percent,
                "memory_percent": memory_info.percent,
                "memory_available": memory_info.available
            }
        }

        if status["status"] == "unhealthy":
            raise HTTPException(status_code=503, detail=status)

        return status

    except HTTPException:
        raise
    except Exception as e:
        return {
            "status": "unhealthy",
            "timestamp": time.time(),
            "error": str(e)
        }


def _get_login_page_public_config() -> Dict[str, bool]:
    """获取登录页首屏公开开关配置，供服务端直出避免刷新闪现。"""
    from db_manager import db_manager

    try:
        reg_str = db_manager.get_system_setting('registration_enabled')
        registration_enabled = is_registration_enabled(reg_str)
    except Exception as e:
        logger.error(f"获取注册状态失败: {e}")
        registration_enabled = not is_registration_forced_disabled()

    try:
        info_str = db_manager.get_system_setting('show_default_login_info')
        show_default_login_info = is_show_login_info_enabled(info_str)
    except Exception as e:
        logger.error(f"获取登录信息显示状态失败: {e}")
        show_default_login_info = False

    try:
        captcha_str = db_manager.get_system_setting('login_captcha_enabled')
        login_captcha_enabled = captcha_str == 'true' if captcha_str is not None else True
    except Exception as e:
        logger.error(f"获取登录验证码设置失败: {e}")
        login_captcha_enabled = True

    return {
        'loginCaptchaEnabled': bool(login_captcha_enabled),
        'showDefaultLoginInfo': bool(show_default_login_info),
        'registrationEnabled': bool(registration_enabled),
    }


def _render_login_page_response() -> HTMLResponse:
    from db_manager import db_manager
    from utils.site_branding import apply_branding_to_html, get_public_site_branding

    login_path = os.path.join(static_dir, 'login.html')
    if not os.path.exists(login_path):
        return HTMLResponse('<h3>Login page not found</h3>')

    with open(login_path, 'r', encoding='utf-8') as f:
        html = f.read()

    config_payload = json.dumps(_get_login_page_public_config(), ensure_ascii=False)
    config_script = f'<script>window.__LOGIN_CONFIG__ = {config_payload};</script>'
    placeholder = '<!-- __LOGIN_CONFIG_SCRIPT__ -->'
    if placeholder in html:
        html = html.replace(placeholder, config_script, 1)

    html = apply_branding_to_html(html, get_public_site_branding(db_manager), page='login')

    return HTMLResponse(
        html,
        headers={'Cache-Control': 'no-cache, no-store, must-revalidate'},
    )


@app.get('/favicon.ico')
async def site_favicon_ico():
    from db_manager import db_manager
    from fastapi.responses import FileResponse
    from utils.site_branding import resolve_branding_asset_path

    asset_path, media_type, _is_custom = resolve_branding_asset_path(db_manager, static_dir, 'favicon')
    if not asset_path.is_file():
        raise HTTPException(status_code=404, detail='图标文件不存在')
    return FileResponse(
        str(asset_path),
        media_type=media_type,
        headers={
            'Cache-Control': 'no-cache',
            'X-Content-Type-Options': 'nosniff',
        },
    )


@app.get('/api/branding')
def get_site_branding_config():
    """公开接口：获取当前站点名称、Logo 与 Favicon 配置。"""
    from db_manager import db_manager
    from utils.site_branding import get_public_site_branding

    return JSONResponse(
        content=get_public_site_branding(db_manager),
        headers={'Cache-Control': 'no-cache, no-store, must-revalidate'},
    )


@app.get('/api/changelog')
def get_paginated_changelog_api(
    offset: int = Query(0, ge=0),
    limit: int = Query(6, ge=1, le=50),
    include_index: bool = Query(False),
):
    """公开接口：分页返回本地更新日志明细及轻量时间轴索引，供弹窗按需懒加载。"""
    from utils.changelog_loader import get_paginated_changelog

    payload = get_paginated_changelog(
        static_dir,
        offset=offset,
        limit=limit,
        include_index=include_index,
    )
    return JSONResponse(
        content=payload,
        headers={'Cache-Control': 'no-cache'},
    )


@app.get('/api/branding/{slot}')
def get_site_branding_asset(slot: str, v: Optional[str] = None):
    """公开接口：读取站点自定义 Logo 或 Favicon，缺失时自动回退默认图标。"""
    from db_manager import db_manager
    from fastapi.responses import FileResponse
    from utils.site_branding import resolve_branding_asset_path

    try:
        asset_path, media_type, _is_custom = resolve_branding_asset_path(db_manager, static_dir, slot)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    if not asset_path.is_file():
        raise HTTPException(status_code=404, detail='图标文件不存在')

    cache_control = 'public, max-age=31536000, immutable' if v else 'no-cache'
    return FileResponse(
        str(asset_path),
        media_type=media_type,
        headers={
            'Cache-Control': cache_control,
            'X-Content-Type-Options': 'nosniff',
        },
    )


class SiteBrandingNameUpdate(BaseModel):
    site_name: str = ''


@app.put('/api/admin/branding/name')
def update_site_branding_name(
    payload: SiteBrandingNameUpdate,
    admin_user: Dict[str, Any] = Depends(require_admin),
):
    """管理员接口：更新或重置站点名称。"""
    from db_manager import db_manager
    from utils.site_branding import save_site_name

    try:
        branding = save_site_name(db_manager, payload.site_name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    log_with_user('info', f"更新站点名称: {branding['site_name']}", admin_user)
    return {'success': True, 'branding': branding}


@app.post('/api/admin/branding/{slot}')
async def upload_site_branding_asset(
    slot: str,
    file: UploadFile = File(...),
    admin_user: Dict[str, Any] = Depends(require_admin),
):
    """管理员接口：上传自定义 Logo 或 Favicon。"""
    from db_manager import db_manager
    from utils.site_branding import MAX_BRANDING_IMAGE_BYTES, validate_and_save_branding_image

    raw_bytes = await file.read(MAX_BRANDING_IMAGE_BYTES + 1)
    if len(raw_bytes) > MAX_BRANDING_IMAGE_BYTES:
        raise HTTPException(status_code=400, detail='图片大小不能超过 2MB')

    try:
        branding = validate_and_save_branding_image(
            db_manager,
            slot,
            raw_bytes,
            filename=file.filename,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    log_with_user('info', f"上传自定义站点图标成功: slot={slot}, filename={file.filename}", admin_user)
    return {'success': True, 'branding': branding}


@app.delete('/api/admin/branding/{slot}')
def delete_site_branding_asset(
    slot: str,
    admin_user: Dict[str, Any] = Depends(require_admin),
):
    """管理员接口：重置自定义 Logo 或 Favicon 为默认图标。"""
    from db_manager import db_manager
    from utils.site_branding import reset_branding_image

    try:
        branding = reset_branding_image(db_manager, slot)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    log_with_user('info', f"重置站点图标为默认: slot={slot}", admin_user)
    return {'success': True, 'branding': branding}


# 重定向根路径到登录页面
@app.get('/', response_class=HTMLResponse)
async def root():
    return _render_login_page_response()


# ========================= 验证码API =========================

@app.get('/captcha/generate')
async def generate_captcha(request: Request):
    """生成验证码图片"""
    # 安全提取客户端IP（仅信任白名单反代转发头）
    client_ip = _extract_client_ip(request)

    now = time.time()
    allowed, retry_after = check_captcha_generate_rate_limit(client_ip, now=now)
    if not allowed:
        logger.warning(f"🚫 IP {client_ip} 生成验证码过于频繁，已限流 ({retry_after}s)")
        raise HTTPException(
            status_code=429,
            detail="验证码请求过于频繁，请稍后再试",
            headers={"Retry-After": str(retry_after)},
        )

    # 清理过期验证码，并限制内存存储上限
    cleanup_expired_captchas(now=now)
    enforce_captcha_storage_limit(CAPTCHA_MAX_STORAGE_SIZE - 1)

    # 生成验证码
    code = generate_captcha_code(4)
    captcha_id = secrets.token_urlsafe(16)

    # 存储验证码
    captcha_storage[captcha_id] = {
        'code': code,
        'created_at': now,
        'ip': client_ip
    }
    
    # 生成图片
    image_bytes = generate_captcha_image(code)
    
    logger.debug(f"🔢 生成验证码: {captcha_id[:8]}... (IP: {client_ip})")
    
    # 返回图片和ID
    return StreamingResponse(
        io.BytesIO(image_bytes),
        media_type="image/png",
        headers={
            "X-Captcha-Id": captcha_id,
            "Cache-Control": "no-cache, no-store, must-revalidate"
        }
    )


@app.get('/captcha/check-required')
async def check_captcha_required(request: Request):
    """检查是否需要验证码"""
    client_ip = _extract_client_ip(request)
    
    required = is_captcha_required(client_ip)
    failure_count = get_ip_failure_count(client_ip)
    
    return {
        'required': required,
        'failure_count': failure_count,
        'threshold': BRUTE_FORCE_CONFIG.get('captcha_require_failures', 2)
    }


# ========================= 验证码API结束 =========================


# 登录页面路由
@app.get('/login.html', response_class=HTMLResponse)
async def login_page():
    return _render_login_page_response()


# 注册页面路由
@app.get('/register.html', response_class=HTMLResponse)
async def register_page():
    # 检查注册是否开启（同时受环境变量与数据库设置约束）
    from db_manager import db_manager
    registration_enabled = db_manager.get_system_setting('registration_enabled')
    if not is_registration_enabled(registration_enabled):
        return HTMLResponse('''
        <!DOCTYPE html>
        <html>
        <head>
            <title>注册已关闭</title>
            <meta charset="utf-8">
            <style>
                body { font-family: Arial, sans-serif; text-align: center; padding: 50px; }
                .message { color: #666; font-size: 18px; }
                .back-link { margin-top: 20px; }
                .back-link a { color: #007bff; text-decoration: none; }
            </style>
        </head>
        <body>
            <h2>🚫 注册功能已关闭</h2>
            <p class="message">系统管理员已关闭用户注册功能</p>
            <div class="back-link">
                <a href="/">← 返回首页</a>
            </div>
        </body>
        </html>
        ''', status_code=403)

    register_path = os.path.join(static_dir, 'register.html')
    if os.path.exists(register_path):
        from utils.site_branding import apply_branding_to_html, get_public_site_branding
        with open(register_path, 'r', encoding='utf-8') as f:
            rendered_html = apply_branding_to_html(
                f.read(),
                get_public_site_branding(db_manager),
                page='register',
            )
            return HTMLResponse(
                rendered_html,
                headers={'Cache-Control': 'no-cache, no-store, must-revalidate'},
            )
    else:
        return HTMLResponse('<h3>Register page not found</h3>')


# 管理页面（不需要服务器端认证，由前端JavaScript处理）
@app.get('/admin', response_class=HTMLResponse)
async def admin_page():
    from db_manager import db_manager
    from utils.site_branding import apply_branding_to_html, get_public_site_branding

    index_path = os.path.join(static_dir, 'index.html')
    if not os.path.exists(index_path):
        return HTMLResponse('<h3>No front-end found</h3>')

    try:
        with open(index_path, 'r', encoding='utf-8') as f:
            html_content = inject_admin_asset_versions(f.read(), static_dir)
            html_content = apply_branding_to_html(
                html_content,
                get_public_site_branding(db_manager),
                page='admin',
            )
            return HTMLResponse(
                html_content,
                headers={'Cache-Control': 'no-cache'},
            )
    except Exception as e:
        logger.error(f"读取或处理 index.html 失败: {e}")
        return HTMLResponse('<h3>Error loading page</h3>')
















# 登录接口
async def _login_with_credentials(login_request: LoginRequest, request: Request):
    from db_manager import db_manager
    
    # 安全提取客户端IP（仅信任白名单反代转发头）
    client_ip = _extract_client_ip(request)
    
    # 定期清理过期记录
    cleanup_login_trackers()
    
    # 检查IP是否被封禁
    ip_blocked, ip_block_reason, ip_remaining = check_ip_blocked(client_ip)
    if ip_blocked:
        logger.warning(f"🚫 IP {client_ip} 尝试登录但已被封禁: {ip_block_reason}")
        return LoginResponse(
            success=False,
            message=ip_block_reason
        )
    
    # 获取登录标识（用户名或邮箱）
    login_identifier = login_request.username or login_request.email or ''
    
    # 检查用户名是否被锁定
    if login_identifier:
        user_locked, user_lock_reason, user_remaining = check_user_locked(login_identifier)
        if user_locked:
            logger.warning(f"🔒 用户 {login_identifier} 尝试登录但账户已锁定 (IP: {client_ip})")
            # 即使锁定也要记录IP的尝试
            record_login_failure(client_ip, login_identifier)
            return LoginResponse(
                success=False,
                message=user_lock_reason,
                captcha_required=True
            )
    
    # 检查是否需要验证码
    captcha_enabled_str = db_manager.get_system_setting('login_captcha_enabled')
    captcha_enabled = captcha_enabled_str == 'true' if captcha_enabled_str is not None else True

    if captcha_enabled:
        # 验证码已开启，需要验证
        captcha_valid, captcha_error = verify_login_captcha(
            login_request.captcha_id,
            login_request.captcha_code,
            client_ip
        )
        if not captcha_valid:
            record_login_failure(client_ip, login_identifier)
            logger.warning(f"🔢 IP {client_ip} 验证码验证失败: {captcha_error}")
            return LoginResponse(
                success=False,
                message=captcha_error,
                captcha_required=True
            )
        logger.info(f"🔢 IP {client_ip} 验证码验证成功")
    else:
        logger.info(f"🔢 IP {client_ip} 登录验证码已关闭，跳过验证")

    # 判断登录方式
    if login_request.username and login_request.password:
        # 用户名/密码登录
        logger.info(f"【{login_request.username}】尝试用户名登录 (IP: {client_ip})")

        # 统一使用用户表验证（包括admin用户）
        if db_manager.verify_user_password(login_request.username, login_request.password):
            user = db_manager.get_user_by_username(login_request.username)
            if user:
                # 登录成功，重置计数
                record_login_success(client_ip, login_request.username)

                # 获取is_admin状态
                user_is_admin = user.get('is_admin', False)

                # 生成token
                token = generate_token()
                SESSION_TOKENS[token] = {
                    'user_id': user['id'],
                    'username': user['username'],
                    'is_admin': bool(user_is_admin),
                    'db_backed': True,
                    'timestamp': time.time()
                }

                # 区分管理员和普通用户的日志
                if user_is_admin:
                    logger.info(f"【{user['username']}#{user['id']}】登录成功（管理员）(IP: {client_ip})")
                else:
                    logger.info(f"【{user['username']}#{user['id']}】登录成功 (IP: {client_ip})")

                return LoginResponse(
                    success=True,
                    token=token,
                    message="登录成功",
                    user_id=user['id'],
                    username=user['username'],
                    is_admin=user_is_admin
                )

        # 登录失败，记录失败次数
        record_login_failure(client_ip, login_request.username)
        
        # 计算响应延迟（防止快速暴力破解）
        delay = get_response_delay(client_ip)
        if delay > 0:
            logger.info(f"🐢 IP {client_ip} 登录失败，延迟响应 {delay:.1f} 秒")
            await asyncio.sleep(delay)
        
        logger.warning(f"【{login_request.username}】登录失败：用户名或密码错误 (IP: {client_ip})")
        # 检查下次是否需要验证码
        next_captcha_required = is_captcha_required(client_ip)
        return LoginResponse(
            success=False,
            message="用户名或密码错误",
            captcha_required=next_captcha_required
        )

    elif login_request.email and login_request.password:
        # 邮箱/密码登录
        logger.info(f"【{login_request.email}】尝试邮箱密码登录 (IP: {client_ip})")

        user = db_manager.get_user_by_email(login_request.email)
        if user and db_manager.verify_user_password(user['username'], login_request.password):
            # 登录成功，重置计数
            record_login_success(client_ip, login_request.email)

            # 获取is_admin状态
            user_is_admin = user.get('is_admin', False)

            # 生成token
            token = generate_token()
            SESSION_TOKENS[token] = {
                'user_id': user['id'],
                'username': user['username'],
                'is_admin': user_is_admin,
                'timestamp': time.time()
            }

            if user_is_admin:
                logger.info(f"【{user['username']}#{user['id']}】邮箱登录成功（管理员）(IP: {client_ip})")
            else:
                logger.info(f"【{user['username']}#{user['id']}】邮箱登录成功 (IP: {client_ip})")

            return LoginResponse(
                success=True,
                token=token,
                message="登录成功",
                user_id=user['id'],
                username=user['username'],
                is_admin=user_is_admin
            )

        # 登录失败，记录失败次数
        record_login_failure(client_ip, login_request.email)
        
        # 计算响应延迟
        delay = get_response_delay(client_ip)
        if delay > 0:
            await asyncio.sleep(delay)
        
        logger.warning(f"【{login_request.email}】邮箱登录失败：邮箱或密码错误 (IP: {client_ip})")
        next_captcha_required = is_captcha_required(client_ip)
        return LoginResponse(
            success=False,
            message="邮箱或密码错误",
            captcha_required=next_captcha_required
        )

    elif login_request.email and login_request.verification_code:
        # 邮箱/验证码登录
        logger.info(f"【{login_request.email}】尝试邮箱验证码登录 (IP: {client_ip})")

        # 验证邮箱验证码
        if not db_manager.verify_email_code(login_request.email, login_request.verification_code, 'login'):
            # 验证码错误也记录失败
            record_login_failure(client_ip, login_request.email)
            delay = get_response_delay(client_ip)
            if delay > 0:
                await asyncio.sleep(delay)

            logger.warning(f"【{login_request.email}】验证码登录失败：验证码错误或已过期 (IP: {client_ip})")
            next_captcha_required = is_captcha_required(client_ip)
            return LoginResponse(
                success=False,
                message="验证码错误或已过期",
                captcha_required=next_captcha_required
            )

        # 获取用户信息并校验启用状态（禁止已禁用用户通过邮箱验证码绕过登录）
        user = db_manager.get_user_by_email(login_request.email)
        if not user:
            logger.warning(f"【{login_request.email}】验证码登录失败：用户不存在 (IP: {client_ip})")
            return LoginResponse(
                success=False,
                message="用户不存在"
            )
        if not user.get('is_active', 1):
            logger.warning(f"【{user['username']}#{user['id']}】验证码登录失败：账号已被禁用 (IP: {client_ip})")
            return LoginResponse(
                success=False,
                message="账号已被禁用，请联系管理员"
            )

        # 登录成功，重置计数
        record_login_success(client_ip, login_request.email)

        # 获取is_admin状态
        user_is_admin = bool(user.get('is_admin', False))

        # 生成token
        token = generate_token()
        SESSION_TOKENS[token] = {
            'user_id': user['id'],
            'username': user['username'],
            'is_admin': user_is_admin,
            'db_backed': True,
            'timestamp': time.time()
        }

        if user_is_admin:
            logger.info(f"【{user['username']}#{user['id']}】验证码登录成功（管理员）(IP: {client_ip})")
        else:
            logger.info(f"【{user['username']}#{user['id']}】验证码登录成功 (IP: {client_ip})")

        return LoginResponse(
            success=True,
            token=token,
            message="登录成功",
            user_id=user['id'],
            username=user['username'],
            is_admin=user_is_admin
        )

    else:
        return LoginResponse(
            success=False,
            message="请提供有效的登录信息"
        )


@app.post('/login')
async def login(login_request: LoginRequest, request: Request):
    response = None
    try:
        response = await _login_with_credentials(login_request,request)
        return response
    finally:
        try:
            from utils.login_audit import record_login_result
            record_login_result(db_manager,login_request,request,response)
        except Exception:
            logger.warning('登录审计记录未写入')


@app.get('/api/login-audit/users')
def list_user_login_audit(page:int=1,page_size:int=50,success:Optional[bool]=None,keyword:str='',
                          admin:Dict[str,Any]=Depends(require_admin)):
    from utils.login_audit import LoginAuditStore
    return LoginAuditStore(db_manager).list_users(page,page_size,success,keyword)


@app.get('/api/login-audit/accounts')
def list_account_login_audit(page:int=1,page_size:int=50,success:Optional[bool]=None,keyword:str='',
                             current_user:Dict[str,Any]=Depends(get_current_user)):
    from utils.login_audit import LoginAuditStore
    return LoginAuditStore(db_manager).list_accounts(current_user['user_id'],page,page_size,success,keyword)


# 验证token接口
@app.get('/verify')
async def verify(user_info: Optional[Dict[str, Any]] = Depends(verify_token)):
    if user_info:
        return {
            "authenticated": True,
            "user_id": user_info['user_id'],
            "username": user_info['username'],
            "is_admin": user_info.get('is_admin', False) or user_info['username'] == ADMIN_USERNAME
        }
    return {"authenticated": False}


# 登出接口
@app.post('/logout')
async def logout(credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)):
    if credentials and credentials.credentials in SESSION_TOKENS:
        del SESSION_TOKENS[credentials.credentials]
    return {"message": "已登出"}


# 销售额数据查询接口
@app.get('/api/sales')
async def get_sales_data(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    user_info: Optional[Dict[str, Any]] = Depends(verify_token)
):
    """
    获取销售额数据
    - start_date: 开始日期 (格式: YYYY-MM-DD)
    - end_date: 结束日期 (格式: YYYY-MM-DD)
    """
    try:
        from db_manager import db_manager

        current_user_id = (user_info or {}).get('user_id')
        if current_user_id is None:
            raise HTTPException(status_code=401, detail='未登录或登录已过期')

        user_cookies = db_manager.get_all_cookies(current_user_id)
        cookie_ids = list(user_cookies.keys())
        if not cookie_ids:
            return {
                'success': True,
                'data': {
                    'sales': [],
                    'total': 0.0,
                    'count': 0
                },
                'message': '获取销售额数据成功'
            }
        
        # 构建查询
        placeholders = ','.join(['?'] * len(cookie_ids))
        query = (
            f"SELECT amount, {ORDER_SALES_TIME_SQL} AS effective_sales_at, order_status "
            f"FROM orders WHERE cookie_id IN ({placeholders})"
        )
        params = list(cookie_ids)
        
        if start_date:
            utc_start = local_date_to_utc_start(start_date)
            if not utc_start:
                raise HTTPException(status_code=400, detail='开始日期格式错误，应为 YYYY-MM-DD')
            query += f" AND {ORDER_SALES_TIME_SQL} >= ?"
            params.append(utc_start)
        if end_date:
            utc_end_exclusive = local_date_to_utc_end_exclusive(end_date)
            if not utc_end_exclusive:
                raise HTTPException(status_code=400, detail='结束日期格式错误，应为 YYYY-MM-DD')
            query += f" AND {ORDER_SALES_TIME_SQL} < ?"
            params.append(utc_end_exclusive)
        
        # 执行查询
        orders = db_manager.execute_query(query, params)
        
        # 处理数据
        sales_by_date = {}
        total_sales = 0.0
        valid_count = 0
        skipped_invalid_amount = 0
        skipped_ineligible_status = 0

        for order in orders:
            amount_str = order[0]
            effective_sales_at = order[1]
            order_status = order[2]

            if not is_sales_eligible_order_status(order_status):
                skipped_ineligible_status += 1
                continue

            amount = parse_order_amount_value(amount_str)
            if amount is None:
                skipped_invalid_amount += 1
                continue

            local_date = utc_timestamp_to_local_date_string(effective_sales_at)
            if not local_date:
                continue

            total_sales += amount
            valid_count += 1

            if local_date not in sales_by_date:
                sales_by_date[local_date] = 0
            sales_by_date[local_date] += amount

        logger.info(
            f"销售额数据统计完成: valid_count={valid_count}, skipped_invalid_amount={skipped_invalid_amount}, "
            f"skipped_ineligible_status={skipped_ineligible_status}"
        )
        
        # 转换为列表格式
        formatted_data = [
            {
                'date': date,
                'amount': round(amount, 2)
            }
            for date, amount in sorted(sales_by_date.items())
        ]
        
        return {
            'success': True,
            'data': {
                'sales': formatted_data,
                'total': round(total_sales, 2),
                'count': valid_count
            },
            'message': '获取销售额数据成功'
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取销售额数据失败: {e}")
        return {
            'success': False,
            'data': None,
            'message': f'获取销售额数据失败: {str(e)}'
        }


# 周销售额和月销售额查询接口
@app.get('/api/sales/summary')
async def get_sales_summary(
    user_info: Optional[Dict[str, Any]] = Depends(verify_token)
):
    """
    获取当日、本周和本月销售额摘要
    """
    try:
        from db_manager import db_manager

        current_user_id = (user_info or {}).get('user_id')
        if current_user_id is None:
            raise HTTPException(status_code=401, detail='未登录或登录已过期')

        user_cookies = db_manager.get_all_cookies(current_user_id)
        cookie_ids = list(user_cookies.keys())
        if not cookie_ids:
            now = get_local_now()
            return {
                'success': True,
                'data': {
                    'today_sales': 0.0,
                    'week_sales': 0.0,
                    'month_sales': 0.0,
                    'update_time': now.strftime('%Y-%m-%d %H:%M:%S')
                },
                'message': '获取销售额摘要成功'
            }
        
        # 计算时间范围
        now = get_local_now()
        
        # 当日开始
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_start_str = today_start.strftime('%Y-%m-%d')
        
        # 本周开始（周一）
        week_start = today_start - timedelta(days=today_start.weekday())
        week_start_str = week_start.strftime('%Y-%m-%d')
        
        # 本月开始
        month_start = today_start.replace(day=1)
        month_start_str = month_start.strftime('%Y-%m-%d')
        
        # 单次查询获取所有数据，减少数据库访问
        placeholders = ','.join(['?'] * len(cookie_ids))
        month_start_utc = local_date_to_utc_start(month_start_str)
        query = (
            f"SELECT amount, {ORDER_SALES_TIME_SQL} AS effective_sales_at, order_status "
            f"FROM orders WHERE {ORDER_SALES_TIME_SQL} >= ? AND cookie_id IN ({placeholders})"
        )
        all_orders = db_manager.execute_query(query, [month_start_utc] + cookie_ids)

        # 计算销售额
        today_sales = 0.0
        week_sales = 0.0
        month_sales = 0.0
        skipped_invalid_amount = 0
        skipped_ineligible_status = 0

        for order in all_orders:
            amount_str = order[0]
            effective_sales_at = order[1]
            order_status = order[2]

            if not is_sales_eligible_order_status(order_status):
                skipped_ineligible_status += 1
                continue

            amount = parse_order_amount_value(amount_str)
            if amount is None:
                skipped_invalid_amount += 1
                continue

            local_effective_sales_at = utc_timestamp_to_local_datetime(effective_sales_at)
            if not local_effective_sales_at:
                continue

            if local_effective_sales_at >= month_start:
                month_sales += amount

            if local_effective_sales_at >= week_start:
                week_sales += amount

            if local_effective_sales_at >= today_start:
                today_sales += amount

        logger.info(
            f"销售额摘要统计完成: skipped_invalid_amount={skipped_invalid_amount}, "
            f"skipped_ineligible_status={skipped_ineligible_status}"
        )
        
        today_sales = round(today_sales, 2)
        week_sales = round(week_sales, 2)
        month_sales = round(month_sales, 2)
        
        return {
            'success': True,
            'data': {
                'today_sales': today_sales,
                'week_sales': week_sales,
                'month_sales': month_sales,
                'update_time': now.strftime('%Y-%m-%d %H:%M:%S')
            },
            'message': '获取销售额摘要成功'
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取销售额摘要失败: {e}")
        return {
            'success': False,
            'data': None,
            'message': f'获取销售额摘要失败: {str(e)}'
        }


# ========================= 防暴力破解管理API =========================

@app.get('/admin/security/login-stats')
async def get_login_security_stats(admin_user: Dict[str, Any] = Depends(verify_admin_token)):
    """获取登录安全统计信息（仅管理员）"""
    current_time = time.time()
    
    # 统计IP封禁信息
    blocked_ips = []
    for ip, data in login_ip_tracker.items():
        if data.get('blocked_until', 0) > current_time:
            blocked_ips.append({
                'ip': ip,
                'attempts': data.get('attempts', 0),
                'blocked_until': data.get('blocked_until', 0),
                'remaining_seconds': int(data['blocked_until'] - current_time)
            })
    
    # 统计用户锁定信息
    locked_users = []
    for username, data in login_user_tracker.items():
        if data.get('locked_until', 0) > current_time:
            locked_users.append({
                'username': username,
                'attempts': data.get('attempts', 0),
                'locked_until': data.get('locked_until', 0),
                'remaining_seconds': int(data['locked_until'] - current_time)
            })
    
    # 最近失败的IP
    recent_failed_ips = []
    for ip, data in login_ip_tracker.items():
        if data.get('attempts', 0) > 0:
            recent_failed_ips.append({
                'ip': ip,
                'attempts': data.get('attempts', 0),
                'last_attempt': data.get('last_attempt', 0)
            })
    recent_failed_ips.sort(key=lambda x: x['last_attempt'], reverse=True)
    
    return {
        'success': True,
        'data': {
            'blocked_ips': blocked_ips,
            'blocked_ip_count': len(blocked_ips),
            'locked_users': locked_users,
            'locked_user_count': len(locked_users),
            'blacklisted_ips': list(ip_blacklist),
            'blacklist_count': len(ip_blacklist),
            'recent_failed_ips': recent_failed_ips[:20],  # 最近20个
            'config': BRUTE_FORCE_CONFIG
        }
    }


@app.post('/admin/security/unblock-ip/{ip}')
async def unblock_ip(ip: str, admin_user: Dict[str, Any] = Depends(verify_admin_token)):
    """解除IP封禁（仅管理员）"""
    unblocked = False
    
    # 从临时封禁中移除
    if ip in login_ip_tracker:
        login_ip_tracker[ip]['blocked_until'] = 0
        login_ip_tracker[ip]['attempts'] = 0
        unblocked = True
        logger.info(f"🔓 管理员 {admin_user['username']} 解除了IP {ip} 的临时封禁")
    
    # 从永久黑名单中移除
    if ip in ip_blacklist:
        ip_blacklist.discard(ip)
        unblocked = True
        logger.info(f"🔓 管理员 {admin_user['username']} 将IP {ip} 从永久黑名单中移除")
    
    if unblocked:
        return {'success': True, 'message': f'IP {ip} 已解除封禁'}
    else:
        return {'success': False, 'message': f'IP {ip} 未在封禁列表中'}


@app.post('/admin/security/unlock-user/{username}')
async def unlock_user(username: str, admin_user: Dict[str, Any] = Depends(verify_admin_token)):
    """解除用户锁定（仅管理员）"""
    if username in login_user_tracker:
        login_user_tracker[username]['locked_until'] = 0
        login_user_tracker[username]['attempts'] = 0
        logger.info(f"🔓 管理员 {admin_user['username']} 解除了用户 {username} 的锁定")
        return {'success': True, 'message': f'用户 {username} 已解除锁定'}
    else:
        return {'success': False, 'message': f'用户 {username} 未在锁定列表中'}


@app.post('/admin/security/blacklist-ip/{ip}')
async def add_ip_to_blacklist(ip: str, admin_user: Dict[str, Any] = Depends(verify_admin_token)):
    """将IP加入永久黑名单（仅管理员）"""
    ip_blacklist.add(ip)
    logger.warning(f"⛔ 管理员 {admin_user['username']} 将IP {ip} 加入永久黑名单")
    return {'success': True, 'message': f'IP {ip} 已加入永久黑名单'}


@app.post('/admin/security/update-config')
async def update_brute_force_config(
    config: Dict[str, Any],
    admin_user: Dict[str, Any] = Depends(verify_admin_token)
):
    """更新防暴力破解配置（仅管理员）"""
    valid_keys = set(BRUTE_FORCE_CONFIG.keys())
    updated = []
    
    for key, value in config.items():
        if key in valid_keys and isinstance(value, (int, float)):
            BRUTE_FORCE_CONFIG[key] = value
            updated.append(key)
    
    if updated:
        logger.info(f"⚙️ 管理员 {admin_user['username']} 更新了防暴力破解配置: {updated}")
        return {'success': True, 'message': f'已更新配置: {updated}', 'config': BRUTE_FORCE_CONFIG}
    else:
        return {'success': False, 'message': '没有有效的配置项被更新'}


# ========================= 防暴力破解管理API结束 =========================


# 修改管理员密码接口
@app.post('/change-admin-password')
async def change_admin_password(request: ChangePasswordRequest, admin_user: Dict[str, Any] = Depends(verify_admin_token)):
    from db_manager import db_manager

    try:
        target_username = str(admin_user.get('username') or ADMIN_USERNAME).strip()
        new_password = str(request.new_password or '')
        if len(new_password) < 6:
            return {"success": False, "message": "新密码长度至少为 6 个字符"}

        # 验证当前管理员本人的密码
        if not db_manager.verify_user_password(target_username, request.current_password):
            return {"success": False, "message": "当前密码错误"}

        # 更新密码并吊销该管理员的所有历史会话 Token
        success = db_manager.update_user_password(target_username, new_password)

        if success:
            revoked = revoke_user_sessions(admin_user['user_id'])
            logger.info(f"【{target_username}#{admin_user['user_id']}】管理员密码修改成功，已吊销 {revoked} 个旧会话")
            return {"success": True, "message": "密码修改成功，请重新登录"}
        else:
            return {"success": False, "message": "密码修改失败"}

    except Exception as e:
        logger.error(f"修改管理员密码异常: {e}")
        return {"success": False, "message": "系统错误"}


# 生成图形验证码接口（兼容注册/邮箱登录页）
@app.post('/generate-captcha')
async def generate_legacy_captcha(request: CaptchaRequest, http_request: Request):
    from db_manager import db_manager

    client_ip = _extract_client_ip(http_request)
    allowed, retry_after = check_captcha_generate_rate_limit(client_ip)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="验证码请求过于频繁，请稍后再试",
            headers={"Retry-After": str(retry_after)},
        )

    session_id = str(request.session_id or '').strip()
    if not session_id or len(session_id) > 128:
        return CaptchaResponse(
            success=False,
            captcha_image="",
            session_id="",
            message="无效的会话ID"
        )

    try:
        # 生成图形验证码
        captcha_text, captcha_image = db_manager.generate_captcha()

        if not captcha_image:
            return CaptchaResponse(
                success=False,
                captcha_image="",
                session_id=session_id,
                message="图形验证码生成失败"
            )

        # 保存验证码到数据库
        if db_manager.save_captcha(session_id, captcha_text):
            return CaptchaResponse(
                success=True,
                captcha_image=captcha_image,
                session_id=session_id,
                message="图形验证码生成成功"
            )
        else:
            return CaptchaResponse(
                success=False,
                captcha_image="",
                session_id=session_id,
                message="图形验证码保存失败"
            )

    except Exception as e:
        logger.error(f"生成图形验证码失败: {e}")
        return CaptchaResponse(
            success=False,
            captcha_image="",
            session_id=session_id,
            message="图形验证码生成失败"
        )


# 验证图形验证码接口
@app.post('/verify-captcha')
async def verify_captcha(request: VerifyCaptchaRequest, http_request: Request):
    from db_manager import db_manager

    try:
        session_id = str(request.session_id or '').strip()
        if not session_id or len(session_id) > 128:
            return VerifyCaptchaResponse(success=False, message="图形验证码错误或已过期")

        if db_manager.verify_captcha(session_id, request.captcha_code):
            now = time.time()
            _cleanup_verified_captcha_sessions(now=now)
            verified_captcha_sessions[session_id] = {
                'verified_at': now,
                'ip': _extract_client_ip(http_request),
            }
            return VerifyCaptchaResponse(
                success=True,
                message="图形验证码验证成功"
            )
        else:
            return VerifyCaptchaResponse(
                success=False,
                message="图形验证码错误或已过期"
            )

    except Exception as e:
        logger.error(f"验证图形验证码失败: {e}")
        return VerifyCaptchaResponse(
            success=False,
            message="图形验证码验证失败"
        )


# 发送验证码接口（必须先通过图形验证码校验，并受 IP + 邮箱冷却限流保护）
@app.post('/send-verification-code')
async def send_verification_code(request: SendCodeRequest, http_request: Request):
    from db_manager import db_manager

    try:
        now = time.time()
        client_ip = _extract_client_ip(http_request)
        email = str(request.email or '').strip()
        session_id = str(request.session_id or '').strip()

        # 0) 注册已关闭时优先直接拒绝，不泄露或走后续流程
        if request.type == 'register' and not is_registration_enabled(db_manager.get_system_setting('registration_enabled')):
            return SendCodeResponse(
                success=False,
                message="注册功能已关闭，请联系管理员"
            )

        # 1) 强制校验邮箱格式
        if len(email) > 254 or not _REGISTER_EMAIL_RE.fullmatch(email):
            return SendCodeResponse(success=False, message="请输入有效的邮箱地址")

        # 2) 强制校验图形验证码已通过且 IP 一致（单次消费）
        _cleanup_verified_captcha_sessions(now=now)
        verified_record = verified_captcha_sessions.get(session_id) if session_id else None
        if (
            not verified_record
            or (now - verified_record.get('verified_at', 0)) > VERIFIED_CAPTCHA_TTL_SECONDS
            or verified_record.get('ip') != client_ip
        ):
            return SendCodeResponse(
                success=False,
                message="请先完成图形验证码验证"
            )

        # 3) 按 IP 与按邮箱冷却限流
        ip_history = [
            ts for ts in email_send_ip_tracker.get(client_ip, [])
            if now - ts < EMAIL_SEND_IP_WINDOW_SECONDS
        ]
        if len(ip_history) >= EMAIL_SEND_IP_MAX_REQUESTS:
            return SendCodeResponse(
                success=False,
                message="发送过于频繁，请稍后再试"
            )
        email_key = email.lower()
        last_sent = email_send_cooldown_tracker.get(email_key, 0.0)
        if now - last_sent < EMAIL_SEND_COOLDOWN_SECONDS:
            wait_sec = max(1, int(EMAIL_SEND_COOLDOWN_SECONDS - (now - last_sent)))
            return SendCodeResponse(
                success=False,
                message=f"请 {wait_sec} 秒后再重新获取验证码"
            )

        # 校验通过后立即消费图形码授权，防止重放
        verified_captcha_sessions.pop(session_id, None)

        # 根据验证码类型进行不同的检查
        if request.type == 'register':
            if not is_registration_enabled(db_manager.get_system_setting('registration_enabled')):
                return SendCodeResponse(
                    success=False,
                    message="注册功能已关闭，请联系管理员"
                )
            # 注册验证码：检查邮箱是否已注册
            existing_user = db_manager.get_user_by_email(email)
            if existing_user:
                return SendCodeResponse(
                    success=False,
                    message="该邮箱已被注册"
                )
        elif request.type == 'login':
            # 登录验证码：检查邮箱是否存在且已启用
            existing_user = db_manager.get_user_by_email(email)
            if not existing_user:
                return SendCodeResponse(
                    success=False,
                    message="该邮箱未注册"
                )
            if not existing_user.get('is_active', 1):
                return SendCodeResponse(
                    success=False,
                    message="账号已被禁用，请联系管理员"
                )

        # 记录本次发送频控
        ip_history.append(now)
        email_send_ip_tracker[client_ip] = ip_history
        if len(email_send_cooldown_tracker) > 10000:
            email_send_cooldown_tracker.clear()
        email_send_cooldown_tracker[email_key] = now

        # 生成验证码
        code = db_manager.generate_verification_code()

        # 保存验证码到数据库
        if not db_manager.save_verification_code(email, code, request.type):
            return SendCodeResponse(
                success=False,
                message="验证码保存失败，请稍后重试"
            )

        # 发送验证码邮件
        if await db_manager.send_verification_email(email, code):
            return SendCodeResponse(
                success=True,
                message="验证码已发送到您的邮箱，请查收"
            )
        else:
            return SendCodeResponse(
                success=False,
                message="验证码发送失败，请检查邮箱地址或稍后重试"
            )

    except Exception as e:
        logger.error(f"发送验证码失败: {e}")
        return SendCodeResponse(
            success=False,
            message="发送验证码失败，请稍后重试"
        )


# 用户注册接口
_REGISTER_USERNAME_RE = re.compile(r'^[A-Za-z0-9_-]{3,32}$')
_REGISTER_EMAIL_RE = re.compile(r'^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$')


@app.post('/register')
async def register(request: RegisterRequest):
    from db_manager import db_manager

    username = str(request.username or '').strip()
    email = str(request.email or '').strip()
    password = str(request.password or '')

    # 检查注册是否开启（同时受环境变量与数据库设置约束）
    registration_enabled = db_manager.get_system_setting('registration_enabled')
    if not is_registration_enabled(registration_enabled):
        logger.warning(f"【{username}】注册失败: 注册功能已关闭")
        return RegisterResponse(
            success=False,
            message="注册功能已关闭，请联系管理员"
        )

    # 严格校验用户名、邮箱与密码格式，防止在管理界面持久化脚本/HTML 字符
    if not _REGISTER_USERNAME_RE.fullmatch(username):
        return RegisterResponse(
            success=False,
            message="用户名仅支持 3-32 位字母、数字、下划线或连字符"
        )
    if len(email) > 254 or not _REGISTER_EMAIL_RE.fullmatch(email):
        return RegisterResponse(
            success=False,
            message="请输入有效的邮箱地址"
        )
    if len(password) < 6:
        return RegisterResponse(
            success=False,
            message="密码长度至少为 6 个字符"
        )

    try:
        logger.info(f"【{username}】尝试注册，邮箱: {email}")

        # 验证邮箱验证码
        if not db_manager.verify_email_code(email, request.verification_code):
            logger.warning(f"【{username}】注册失败: 验证码错误或已过期")
            return RegisterResponse(
                success=False,
                message="验证码错误或已过期"
            )

        # 检查用户名是否已存在
        existing_user = db_manager.get_user_by_username(username)
        if existing_user:
            logger.warning(f"【{username}】注册失败: 用户名已存在")
            return RegisterResponse(
                success=False,
                message="用户名已存在"
            )

        # 检查邮箱是否已注册
        existing_email = db_manager.get_user_by_email(email)
        if existing_email:
            logger.warning(f"【{username}】注册失败: 邮箱已被注册")
            return RegisterResponse(
                success=False,
                message="该邮箱已被注册"
            )

        # 创建用户
        if db_manager.create_user(username, email, password):
            logger.info(f"【{username}】注册成功")
            return RegisterResponse(
                success=True,
                message="注册成功，请登录"
            )
        else:
            logger.error(f"【{username}】注册失败: 数据库操作失败")
            return RegisterResponse(
                success=False,
                message="注册失败，请稍后重试"
            )

    except Exception as e:
        logger.error(f"【{username}】注册异常: {e}")
        return RegisterResponse(
            success=False,
            message="注册失败，请稍后重试"
        )


# ------------------------- 发送消息接口 -------------------------

# 历史公开秘钥始终禁用，包括旧数据库或备份中残留的值。
_INSECURE_SEND_API_KEYS = frozenset({
    "xianyu_qq_reply_2024",
    "xianyu_api_secret_2024",
    "zhinina_test_key",
})

class SendMessageRequest(BaseModel):
    api_key: Optional[str] = None
    cookie_id: str
    chat_id: str
    to_user_id: str
    message: str


class SendMessageResponse(BaseModel):
    success: bool
    message: str


def verify_api_key(api_key: str) -> bool:
    """验证显式配置的发送秘钥；未配置、旧默认值或读取失败时拒绝请求。"""
    if not isinstance(api_key, str) or not api_key.strip():
        return False
    try:
        qq_secret_key = db_manager.get_system_setting('qq_reply_secret_key')
        if (
            not isinstance(qq_secret_key, str)
            or not qq_secret_key.strip()
            or qq_secret_key.strip() in _INSECURE_SEND_API_KEYS
        ):
            return False
        return hmac.compare_digest(api_key.encode('utf-8'), qq_secret_key.encode('utf-8'))
    except Exception:
        logger.error("读取发送消息API秘钥失败，拒绝请求")
        return False


MAX_SEND_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_SEND_IMAGE_B64_CHARS = (MAX_SEND_IMAGE_BYTES * 4) // 3 + 1024


class SendImageRequest(BaseModel):
    api_key: Optional[str] = None
    cookie_id: str
    chat_id: str
    to_user_id: str
    image_data: str  # base64 或 data URI


def _decode_and_validate_send_image(raw_image_data: str) -> Tuple[Optional[bytes], Optional[str]]:
    """解析并校验 /send-image 提交的 base64 / data URI 图片数据。"""
    import base64
    import io
    from PIL import Image

    image_data = (raw_image_data or "").strip()
    if not image_data:
        return None, "参数 image_data 不能为空"

    if image_data.startswith("data:"):
        if "," not in image_data:
            return None, "图片数据格式错误"
        image_data = image_data.split(",", 1)[1]

    b64_payload = "".join(image_data.split())
    if not b64_payload:
        return None, "图片数据不能为空"
    if len(b64_payload) > MAX_SEND_IMAGE_B64_CHARS:
        return None, "图片大小超过限制（最大 10MB）"

    try:
        img_bytes = base64.b64decode(b64_payload, validate=True)
    except Exception:
        return None, "图片数据解码失败"

    if not img_bytes:
        return None, "图片数据不能为空"
    if len(img_bytes) > MAX_SEND_IMAGE_BYTES:
        return None, "图片大小超过限制（最大 10MB）"

    try:
        with Image.open(io.BytesIO(img_bytes)) as img:
            img.verify()
    except Exception:
        return None, "无效的图片文件，请提供有效的图片数据"

    return img_bytes, None


@app.post('/send-image', response_model=SendMessageResponse)
async def send_image_api(
    request: SendImageRequest,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('messages:send')),
):
    """使用登录凭证（会话+API秘钥，或带 messages:send 的外部 Token）发送图片消息，仅允许操作当前用户自己的账号。"""
    try:
        # 清理所有参数中的换行符
        def clean_param(param_str):
            """清理参数中的换行符"""
            if isinstance(param_str, str):
                return param_str.replace('\\n', '').replace('\n', '')
            return param_str

        # 秘钥必须精确匹配，仅清理业务参数
        cleaned_api_key = request.api_key
        cleaned_cookie_id = clean_param(request.cookie_id)
        cleaned_chat_id = clean_param(request.chat_id)
        cleaned_to_user_id = clean_param(request.to_user_id)

        # 外部授权 API Token（messages:send）本身即最小权限凭证，不再叠加发送秘钥；
        # 后台会话 token 调用仍保持原有「会话 + 显式发送秘钥」双重校验。
        is_external = current_user.get('auth_type') == 'external_token'
        if not is_external:
            if not cleaned_api_key:
                logger.warning("API秘钥为空")
                return SendMessageResponse(success=False, message="API秘钥不能为空")
            if not verify_api_key(cleaned_api_key):
                logger.warning("API秘钥验证失败")
                return SendMessageResponse(success=False, message="API秘钥验证失败")

        # 验证必需参数不能为空
        required_params = {
            'cookie_id': cleaned_cookie_id,
            'chat_id': cleaned_chat_id,
            'to_user_id': cleaned_to_user_id,
            'image_data': request.image_data,
        }
        for param_name, param_value in required_params.items():
            if not param_value:
                logger.warning(f"必需参数 {param_name} 为空")
                return SendMessageResponse(success=False, message=f"参数 {param_name} 不能为空")

        # 必须在黑名单查询、图片解码、实例查找和发送之前验证账号归属。
        cleaned_cookie_id = _ensure_cookie_access(cleaned_cookie_id, current_user)

        blacklist_hit = _get_blacklist_block_by_cookie(cleaned_cookie_id, cleaned_to_user_id)
        if blacklist_hit:
            block_message = _format_blacklist_block_message(blacklist_hit)
            logger.warning(f"API发送图片被黑名单拦截: cookie_id={cleaned_cookie_id}, buyer_id={cleaned_to_user_id}, scope={blacklist_hit.get('scope')}")
            return SendMessageResponse(success=False, message=block_message)

        img_bytes, image_error = _decode_and_validate_send_image(request.image_data)
        if image_error:
            logger.warning(f"API发送图片数据校验失败: cookie_id={cleaned_cookie_id}, 原因: {image_error}")
            return SendMessageResponse(success=False, message=image_error)

        # 仅查找已经通过当前用户归属检查的账号实例
        from XianyuAutoAsync import XianyuLive, ConnectionState
        live_instance = XianyuLive.get_instance(cleaned_cookie_id)

        if not live_instance:
            logger.warning(f"账号实例不存在或未连接: {cleaned_cookie_id}")
            return SendMessageResponse(success=False, message="账号实例不存在或未连接，请检查账号状态")

        if live_instance.connection_state != ConnectionState.CONNECTED:
            logger.warning(f"账号WebSocket连接状态异常: {cleaned_cookie_id}, 状态: {live_instance.connection_state}")
            return SendMessageResponse(success=False, message=f"账号WebSocket连接状态异常({live_instance.connection_state.value})，请等待重连")

        if not live_instance.ws:
            logger.warning(f"账号WebSocket对象不存在: {cleaned_cookie_id}")
            return SendMessageResponse(success=False, message="账号WebSocket连接未就绪，请等待重连")

        import tempfile

        image_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
                tmp.write(img_bytes)
                image_path = tmp.name
            result = await _run_live_instance_on_manager_loop(
                cleaned_cookie_id,
                lambda: live_instance.send_image_from_file(
                    live_instance.ws, cleaned_chat_id, cleaned_to_user_id, image_path),
                timeout=60,
            )
        finally:
            if image_path:
                try:
                    os.remove(image_path)
                except OSError:
                    pass

        if result:
            log_with_user('info', f"API成功发送图片: {cleaned_cookie_id} -> {cleaned_to_user_id}", current_user)
            return SendMessageResponse(success=True, message="图片发送成功")
        return SendMessageResponse(success=False, message="图片发送失败")

    except HTTPException as e:
        cookie_id_for_log = clean_param(request.cookie_id) if 'clean_param' in locals() else request.cookie_id
        to_user_id_for_log = clean_param(request.to_user_id) if 'clean_param' in locals() else request.to_user_id
        logger.warning(f"API发送图片被拒绝: {cookie_id_for_log} -> {to_user_id_for_log}, 原因: {mask_sensitive_text(e.detail)}")
        raise
    except Exception as e:
        cookie_id_for_log = clean_param(request.cookie_id) if 'clean_param' in locals() else request.cookie_id
        to_user_id_for_log = clean_param(request.to_user_id) if 'clean_param' in locals() else request.to_user_id
        logger.error(f"API发送图片异常: {cookie_id_for_log} -> {to_user_id_for_log}, 错误: {mask_sensitive_text(e)}")
        return SendMessageResponse(success=False, message="发送图片失败，请稍后重试")


@app.post('/send-message', response_model=SendMessageResponse)
async def send_message_api(
    request: SendMessageRequest,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('messages:send')),
):
    """使用登录凭证和API秘钥发送消息，仅允许操作当前用户自己的账号。"""
    try:
        # 清理 ID 类参数中的换行符（防注入）；正文 message 保留换行
        def clean_param(param_str):
            """清理参数中的换行符"""
            if isinstance(param_str, str):
                return param_str.replace('\\n', '').replace('\n', '')
            return param_str

        # 秘钥必须精确匹配，仅清理 ID 类参数；正文 message 保留换行（目录等需换行展示）
        cleaned_api_key = request.api_key
        cleaned_cookie_id = clean_param(request.cookie_id)
        cleaned_chat_id = clean_param(request.chat_id)
        cleaned_to_user_id = clean_param(request.to_user_id)
        cleaned_message = request.message

        # 外部授权 API Token（messages:send）本身即最小权限凭证，不再叠加发送秘钥；
        # 后台会话 token 调用仍保持原有「会话 + 显式发送秘钥」双重校验，行为不变。
        is_external = current_user.get('auth_type') == 'external_token'
        if not is_external:
            if not cleaned_api_key:
                logger.warning("API秘钥为空")
                return SendMessageResponse(
                    success=False,
                    message="API秘钥不能为空"
                )
            if not verify_api_key(cleaned_api_key):
                logger.warning("API秘钥验证失败")
                return SendMessageResponse(
                    success=False,
                    message="API秘钥验证失败"
                )

        # 验证必需参数不能为空
        required_params = {
            'cookie_id': cleaned_cookie_id,
            'chat_id': cleaned_chat_id,
            'to_user_id': cleaned_to_user_id,
            'message': cleaned_message
        }

        for param_name, param_value in required_params.items():
            if not param_value:
                logger.warning(f"必需参数 {param_name} 为空")
                return SendMessageResponse(
                    success=False,
                    message=f"参数 {param_name} 不能为空"
                )

        # 必须在黑名单查询、实例查找和发送之前验证账号归属。
        cleaned_cookie_id = _ensure_cookie_access(cleaned_cookie_id, current_user)

        blacklist_hit = _get_blacklist_block_by_cookie(cleaned_cookie_id, cleaned_to_user_id)
        if blacklist_hit:
            block_message = _format_blacklist_block_message(blacklist_hit)
            logger.warning(f"API发送消息被黑名单拦截: cookie_id={cleaned_cookie_id}, buyer_id={cleaned_to_user_id}, scope={blacklist_hit.get('scope')}")
            return SendMessageResponse(success=False, message=block_message)

        # 仅查找已经通过当前用户归属检查的账号实例
        from XianyuAutoAsync import XianyuLive, ConnectionState
        live_instance = XianyuLive.get_instance(cleaned_cookie_id)

        if not live_instance:
            logger.warning(f"账号实例不存在或未连接: {cleaned_cookie_id}")
            return SendMessageResponse(
                success=False,
                message="账号实例不存在或未连接，请检查账号状态"
            )

        # 检查WebSocket连接状态（使用connection_state作为主要判断依据）
        # connection_state 是项目维护的连接状态，比 ws.closed 更可靠
        if live_instance.connection_state != ConnectionState.CONNECTED:
            logger.warning(f"账号WebSocket连接状态异常: {cleaned_cookie_id}, 状态: {live_instance.connection_state}")
            return SendMessageResponse(
                success=False,
                message=f"账号WebSocket连接状态异常({live_instance.connection_state.value})，请等待重连"
            )
        
        # 额外检查ws对象是否存在
        if not live_instance.ws:
            logger.warning(f"账号WebSocket对象不存在: {cleaned_cookie_id}")
            return SendMessageResponse(
                success=False,
                message="账号WebSocket连接未就绪，请等待重连"
            )

        # 发送消息时需要回到账号实例所属事件循环，避免跨 loop 直接操作 ws
        await _run_live_instance_on_manager_loop(
            cleaned_cookie_id,
            lambda: live_instance.send_msg(
                live_instance.ws,
                cleaned_chat_id,
                cleaned_to_user_id,
                cleaned_message
            ),
            timeout=15,
        )

        log_with_user('info', f"API成功发送消息: {cleaned_cookie_id} -> {cleaned_to_user_id}", current_user)

        return SendMessageResponse(
            success=True,
            message="消息发送成功"
        )

    except HTTPException as e:
        # 使用清理后的参数记录日志
        cookie_id_for_log = clean_param(request.cookie_id) if 'clean_param' in locals() else request.cookie_id
        to_user_id_for_log = clean_param(request.to_user_id) if 'clean_param' in locals() else request.to_user_id
        logger.warning(f"API发送消息被拒绝: {cookie_id_for_log} -> {to_user_id_for_log}, 原因: {mask_sensitive_text(e.detail)}")
        raise
    except Exception as e:
        # 使用清理后的参数记录日志
        cookie_id_for_log = clean_param(request.cookie_id) if 'clean_param' in locals() else request.cookie_id
        to_user_id_for_log = clean_param(request.to_user_id) if 'clean_param' in locals() else request.to_user_id
        logger.error(f"API发送消息异常: {cookie_id_for_log} -> {to_user_id_for_log}, 错误: {mask_sensitive_text(e)}")
        return SendMessageResponse(
            success=False,
            message="发送消息失败，请稍后重试"
        )


@app.post("/xianyu/reply", response_model=ResponseModel)
async def xianyu_reply(
    req: RequestModel,
    http_request: Request,
    current_user: Optional[Dict[str, Any]] = Depends(get_current_user_optional),
):
    internal_token = http_request.headers.get(INTERNAL_REPLY_TOKEN_HEADER)
    if not verify_internal_reply_token(internal_token):
        if not current_user:
            raise HTTPException(status_code=401, detail="未授权访问")
        _ensure_cookie_access(req.cookie_id, current_user)

    blacklist_hit = _get_blacklist_block_by_cookie(req.cookie_id, req.send_user_id, req.item_id)
    if blacklist_hit:
        logger.warning(
            f"/xianyu/reply 被黑名单拦截: cookie_id={req.cookie_id}, buyer_id={req.send_user_id}, "
            f"item_id={req.item_id}, scope={blacklist_hit.get('scope')}"
        )
        return JSONResponse(
            status_code=403,
            content={
                'success': False,
                'blocked': True,
                'reason': 'buyer_blacklisted',
                'message': _format_blacklist_block_message(blacklist_hit),
                'blacklist': blacklist_hit,
            },
        )

    msg_template = match_reply(req.cookie_id, req.send_message)
    is_default_reply = False

    if not msg_template:
        # 从数据库获取默认回复
        from db_manager import db_manager
        default_reply_settings = db_manager.get_default_reply(req.cookie_id)

        if default_reply_settings and default_reply_settings.get('enabled', False):
            # 检查是否开启了"只回复一次"功能
            if default_reply_settings.get('reply_once', False):
                # 检查是否已经回复过这个chat_id
                if db_manager.has_default_reply_record(req.cookie_id, req.chat_id):
                    raise HTTPException(status_code=404, detail="该对话已使用默认回复，不再重复回复")

            msg_template = default_reply_settings.get('reply_content', '')
            is_default_reply = True

        # 如果数据库中没有设置或为空，返回错误
        if not msg_template:
            raise HTTPException(status_code=404, detail="未找到匹配的回复规则且未设置默认回复")

    # 按占位符格式化
    try:
        send_msg = msg_template.format(
            send_user_id=req.send_user_id,
            send_user_name=req.send_user_name,
            send_message=req.send_message,
        )
    except Exception:
        # 如果格式化失败，返回原始内容
        send_msg = msg_template

    # 如果是默认回复且开启了"只回复一次"，记录回复记录
    if is_default_reply:
        from db_manager import db_manager
        default_reply_settings = db_manager.get_default_reply(req.cookie_id)
        if default_reply_settings and default_reply_settings.get('reply_once', False):
            db_manager.add_default_reply_record(req.cookie_id, req.chat_id)

    return {"code": 200, "data": {"send_msg": send_msg}}


# ------------------------- 消息过滤规则接口 -------------------------


def _normalize_message_filter_payload(request: MessageFilterRuleRequest, current_user: Dict[str, Any]) -> Dict[str, Any]:
    payload = request.dict()
    cookie_id = str(payload.get('cookie_id') or '').strip()
    if cookie_id:
        payload['cookie_id'] = _ensure_cookie_access(cookie_id, current_user)
    else:
        payload['cookie_id'] = None
    payload['item_id'] = str(payload.get('item_id') or '').strip() or None
    return payload


@app.get('/api/message-filters')
def get_message_filters(
    keyword: str = None,
    page: int = 1,
    page_size: int = 20,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        result = message_filter_service.list_rules(
            user_id=current_user['user_id'],
            keyword=keyword,
            page=page,
            page_size=page_size,
        )
        return {'success': True, **result}
    except Exception as e:
        log_with_user('error', f"查询消息过滤规则失败: {mask_sensitive_text(e)}", current_user)
        raise HTTPException(status_code=500, detail='查询消息过滤规则失败')


@app.post('/api/message-filters')
def create_message_filter(
    request: MessageFilterRuleRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        payload = _normalize_message_filter_payload(request, current_user)
        record = message_filter_service.create_rule(current_user['user_id'], payload)
        log_with_user('info', f"新增消息过滤规则: {record.get('name') or ''}", current_user)
        return {'success': True, 'message': '消息过滤规则已保存', 'data': record}
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        log_with_user('error', f"新增消息过滤规则失败: {mask_sensitive_text(e)}", current_user)
        raise HTTPException(status_code=500, detail='新增消息过滤规则失败')


@app.put('/api/message-filters/{rule_id}')
def update_message_filter(
    rule_id: int,
    request: MessageFilterRuleRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        payload = _normalize_message_filter_payload(request, current_user)
        record = message_filter_service.update_rule(rule_id, current_user['user_id'], payload)
        if not record:
            raise HTTPException(status_code=404, detail='消息过滤规则不存在')
        return {'success': True, 'message': '消息过滤规则已更新', 'data': record}
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        log_with_user('error', f"更新消息过滤规则失败: {mask_sensitive_text(e)}", current_user)
        raise HTTPException(status_code=500, detail='更新消息过滤规则失败')


@app.patch('/api/message-filters/{rule_id}/toggle')
def toggle_message_filter(
    rule_id: int,
    request: MessageFilterToggleRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        success = message_filter_service.toggle_rule(rule_id, current_user['user_id'], request.is_enabled)
        if not success:
            raise HTTPException(status_code=404, detail='消息过滤规则不存在')
        return {'success': True, 'message': '状态已更新'}
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"更新消息过滤规则状态失败: {mask_sensitive_text(e)}", current_user)
        raise HTTPException(status_code=500, detail='更新消息过滤规则状态失败')


@app.delete('/api/message-filters/{rule_id}')
def delete_message_filter(
    rule_id: int,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        success = message_filter_service.delete_rule(rule_id, current_user['user_id'])
        if not success:
            raise HTTPException(status_code=404, detail='消息过滤规则不存在')
        return {'success': True, 'message': '删除成功'}
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"删除消息过滤规则失败: {mask_sensitive_text(e)}", current_user)
        raise HTTPException(status_code=500, detail='删除消息过滤规则失败')


# ------------------------- 黑名单接口 -------------------------


@app.get('/api/blacklist/personal')
def get_personal_blacklist(
    buyer_id: str = None,
    buyer_nick: str = None,
    page: int = 1,
    page_size: int = 20,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        result = blacklist_service.list_personal(
            user_id=current_user['user_id'],
            buyer_id=buyer_id,
            buyer_nick=buyer_nick,
            page=page,
            page_size=page_size,
        )
        return {'success': True, **result}
    except Exception as e:
        log_with_user('error', f"查询个人黑名单失败: {mask_sensitive_text(e)}", current_user)
        raise HTTPException(status_code=500, detail='查询个人黑名单失败')


@app.post('/api/blacklist/personal')
def create_personal_blacklist(
    request: PersonalBlacklistCreateRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        cookie_id = str(request.cookie_id or '').strip() or None
        if cookie_id:
            cookie_id = _ensure_cookie_access(cookie_id, current_user)

        result = blacklist_service.create_personal(
            user_id=current_user['user_id'],
            buyer_ids=request.buyer_ids,
            cookie_id=cookie_id,
            item_id=str(request.item_id or '').strip() or None,
            reason=str(request.reason or '').strip(),
            is_enabled=bool(request.is_enabled),
            buyer_nick=str(request.buyer_nick or '').strip(),
        )
        created = int(result.get('created') or 0)
        skipped = int(result.get('skipped') or 0)
        message = f"成功添加 {created} 条黑名单"
        if skipped:
            message += f"，跳过 {skipped} 条"
        log_with_user('info', f"新增个人黑名单: created={created}, skipped={skipped}", current_user)
        return {'success': True, 'message': message, 'data': {'count': created, 'skipped': skipped, 'records': result.get('records') or []}}
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"新增个人黑名单失败: {mask_sensitive_text(e)}", current_user)
        raise HTTPException(status_code=500, detail='新增个人黑名单失败')


@app.post('/api/blacklist/personal/batch-delete')
def batch_delete_personal_blacklist(
    request: PersonalBlacklistBatchDeleteRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        deleted = blacklist_service.batch_delete_personal(request.ids, current_user['user_id'])
        return {'success': True, 'message': f'成功删除 {deleted} 条黑名单', 'data': {'deleted': deleted}}
    except Exception as e:
        log_with_user('error', f"批量删除个人黑名单失败: {mask_sensitive_text(e)}", current_user)
        raise HTTPException(status_code=500, detail='批量删除个人黑名单失败')


@app.patch('/api/blacklist/personal/{record_id}/toggle')
def toggle_personal_blacklist(
    record_id: int,
    request: PersonalBlacklistToggleRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        success = blacklist_service.toggle_personal(record_id, current_user['user_id'], request.is_enabled)
        if not success:
            raise HTTPException(status_code=404, detail='黑名单记录不存在')
        return {'success': True, 'message': '状态已更新'}
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"更新个人黑名单状态失败: {mask_sensitive_text(e)}", current_user)
        raise HTTPException(status_code=500, detail='更新个人黑名单状态失败')


@app.delete('/api/blacklist/personal/{record_id}')
def delete_personal_blacklist(
    record_id: int,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        success = blacklist_service.delete_personal(record_id, current_user['user_id'])
        if not success:
            raise HTTPException(status_code=404, detail='黑名单记录不存在')
        return {'success': True, 'message': '删除成功'}
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"删除个人黑名单失败: {mask_sensitive_text(e)}", current_user)
        raise HTTPException(status_code=500, detail='删除个人黑名单失败')


@app.get('/api/blacklist/personal/export')
def export_personal_blacklist(current_user: Dict[str, Any] = Depends(get_current_user)):
    try:
        content = blacklist_service.export_personal_xlsx(current_user['user_id'])
        filename = f"personal_blacklist_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        headers = {'Content-Disposition': f'attachment; filename="{filename}"'}
        return Response(
            content=content,
            media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers=headers,
        )
    except Exception as e:
        log_with_user('error', f"导出个人黑名单失败: {mask_sensitive_text(e)}", current_user)
        raise HTTPException(status_code=500, detail='导出个人黑名单失败')


@app.post('/api/blacklist/personal/import')
async def import_personal_blacklist(
    file: UploadFile = File(...),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        filename = file.filename or ''
        if not filename.lower().endswith('.xlsx'):
            raise HTTPException(status_code=400, detail='仅支持 .xlsx 文件')
        content = await file.read()
        result = blacklist_service.import_personal_xlsx(current_user['user_id'], content)
        return {
            'success': True,
            'message': f"导入完成：新增 {result.get('created', 0)} 条，跳过 {result.get('skipped', 0)} 条",
            'data': result,
        }
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        log_with_user('error', f"导入个人黑名单失败: {mask_sensitive_text(e)}", current_user)
        raise HTTPException(status_code=500, detail='导入个人黑名单失败')


@app.get('/api/blacklist/platform')
def get_platform_blacklist(
    page: int = 1,
    page_size: int = 20,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        result = blacklist_service.list_platform(current_user['user_id'], page=page, page_size=page_size)
        return {'success': True, **result}
    except Exception as e:
        log_with_user('error', f"查询平台黑名单失败: {mask_sensitive_text(e)}", current_user)
        raise HTTPException(status_code=500, detail='查询平台黑名单失败')


# ------------------------- 账号 / 关键字管理接口 -------------------------


class CookieIn(BaseModel):
    id: str
    value: str


class ManualCookieImportRequest(BaseModel):
    account_id: str
    cookie: str
    show_browser: bool = False


class CookieStatusIn(BaseModel):
    enabled: bool


class DefaultReplyIn(BaseModel):
    enabled: bool
    reply_content: Optional[str] = None
    reply_once: bool = False


class NotificationChannelIn(BaseModel):
    name: str
    type: str = "qq"
    config: str


class NotificationChannelUpdate(BaseModel):
    name: str
    config: str
    enabled: bool = True


class MessageNotificationIn(BaseModel):
    channel_id: int
    enabled: bool = True


class SystemSettingIn(BaseModel):
    value: str
    description: Optional[str] = None


NIGHT_MODE_SYSTEM_SETTING_KEYS = {
    'risk_control_night_mode_enabled',
    'risk_control_night_start_hour',
    'risk_control_night_end_hour',
}

PUBLIC_READABLE_SYSTEM_SETTING_KEYS = frozenset({
    'theme_color',
    'registration_enabled',
    'show_default_login_info',
    'login_captcha_enabled',
    'message_debounce_delay',
    'risk_control_night_mode_enabled',
    'risk_control_night_start_hour',
    'risk_control_night_end_hour',
})

ADMIN_MUTABLE_SYSTEM_SETTING_KEYS = frozenset({
    'theme_color',
    'registration_enabled',
    'show_default_login_info',
    'login_captcha_enabled',
    'message_debounce_delay',
    'risk_control_night_mode_enabled',
    'risk_control_night_start_hour',
    'risk_control_night_end_hour',
    'smtp_server',
    'smtp_port',
    'smtp_user',
    'smtp_password',
    'smtp_from',
    'smtp_use_tls',
    'smtp_use_ssl',
    'verification_email_api_url',
    'qq_notification_api_url',
    'auto_comment_api_url',
    'auto_red_flower_interval_seconds',
    'account_publish_interval',
    'account_publish_idle_timeout',
    'account_publish_max_relogin_retry',
    'account_publish_relogin_backoff',
    'qq_reply_secret_key',
})

URL_SYSTEM_SETTING_KEYS = frozenset({
    'verification_email_api_url',
    'qq_notification_api_url',
    'auto_comment_api_url',
})

BOOLEAN_SYSTEM_SETTING_KEYS = frozenset({
    'registration_enabled',
    'show_default_login_info',
    'login_captcha_enabled',
    'smtp_use_tls',
    'smtp_use_ssl',
    'risk_control_night_mode_enabled',
})

PUBLISH_TUNABLE_SETTING_KEYS = frozenset({
    'account_publish_interval',
    'account_publish_idle_timeout',
    'account_publish_max_relogin_retry',
    'account_publish_relogin_backoff',
})


def _validate_system_setting_value(key: str, value: str) -> str:
    if key == 'qq_reply_secret_key':
        normalized = value.strip()
        if normalized in _INSECURE_SEND_API_KEYS:
            raise HTTPException(status_code=400, detail='公开的默认或测试秘钥已禁用，请生成随机秘钥')
        if normalized and len(normalized) < 8:
            raise HTTPException(status_code=400, detail='秘钥长度至少需要8位字符')
        return normalized

    if key in BOOLEAN_SYSTEM_SETTING_KEYS:
        normalized = str(value).strip().lower()
        if normalized in {'true', '1', 'yes', 'on'}:
            return 'true'
        if normalized in {'false', '0', 'no', 'off'}:
            return 'false'
        raise HTTPException(status_code=400, detail=f'{key} 只能为 true 或 false')

    if key in {'risk_control_night_start_hour', 'risk_control_night_end_hour'}:
        try:
            hour = int(str(value).strip())
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail='夜间时间必须是 0-23 的整数')
        if hour < 0 or hour > 23:
            raise HTTPException(status_code=400, detail='夜间时间必须是 0-23 的整数')
        return str(hour)

    if key == 'message_debounce_delay':
        try:
            delay = int(str(value).strip())
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail='防抖延迟必须是 1-60 的整数秒')
        if delay < 1 or delay > 60:
            raise HTTPException(status_code=400, detail='防抖延迟必须是 1-60 的整数秒')
        return str(delay)

    if key == 'smtp_port':
        raw = str(value).strip()
        if not raw:
            return ''
        try:
            port = int(raw)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail='SMTP 端口必须是 1-65535 的整数')
        if port < 1 or port > 65535:
            raise HTTPException(status_code=400, detail='SMTP 端口必须是 1-65535 的整数')
        return str(port)

    if key == 'auto_red_flower_interval_seconds':
        try:
            interval = int(str(value).strip())
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail='自动求小红花检查间隔必须是 30-86400 的整数秒')
        if interval < 30 or interval > 86400:
            raise HTTPException(status_code=400, detail='自动求小红花检查间隔必须是 30-86400 的整数秒')
        return str(interval)

    if key in PUBLISH_TUNABLE_SETTING_KEYS:
        raw = str(value).strip()
        if not raw:
            raise HTTPException(status_code=400, detail=f'{key} 不能为空')
        try:
            number = float(raw)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f'{key} 必须是数字')
        if key == 'account_publish_max_relogin_retry':
            if number < 0 or number > 10 or number != int(number):
                raise HTTPException(status_code=400, detail='账号发布自动重试次数必须是 0-10 的整数')
            return str(int(number))
        if key == 'account_publish_idle_timeout':
            if number < 30 or number > 3600:
                raise HTTPException(status_code=400, detail='账号发布队列空闲回收时间必须是 30-3600 秒')
            return str(number)
        if key == 'account_publish_interval':
            if number < 0 or number > 3600:
                raise HTTPException(status_code=400, detail='账号发布间隔必须是 0-3600 秒')
            return str(number)
        if key == 'account_publish_relogin_backoff':
            if number < 0 or number > 600:
                raise HTTPException(status_code=400, detail='账号发布重试退避必须是 0-600 秒')
            return str(number)
        return str(number)

    if key in URL_SYSTEM_SETTING_KEYS:
        normalized = str(value or '').strip()
        if not normalized:
            return ''
        if any(ch.isspace() or ord(ch) < 32 for ch in normalized):
            raise HTTPException(status_code=400, detail=f'{key} 包含非法空白或控制字符')
        parsed = urlparse(normalized)
        if parsed.scheme.lower() not in {'http', 'https'} or not parsed.netloc or not parsed.hostname:
            raise HTTPException(status_code=400, detail=f'{key} 必须是有效的 http/https 地址')
        return normalized

    return value


class SystemSettingCreateIn(BaseModel):
    key: str
    value: str
    description: Optional[str] = None


class ChatSendRequest(BaseModel):
    cookie_id: str
    chat_id: str
    to_user_id: str
    message: str


class ChatAvatarQuery(BaseModel):
    chat_id: str
    sender_id: Optional[str] = None
    buyer_id: Optional[str] = None
    sender_name: Optional[str] = None
    buyer_name: Optional[str] = None
    session_type: Optional[int] = 1
    message_id: Optional[str] = None


class ChatAvatarBatchRequest(BaseModel):
    cookie_id: str
    queries: List[ChatAvatarQuery] = []


class ChatBlacklistToggleRequest(BaseModel):
    cookie_id: str
    buyer_id: str
    buyer_nick: Optional[str] = ''
    action: str
    reason: Optional[str] = ''


class SaveItemKeywordsRequest(BaseModel):
    keywords: list
    item_reply: Optional[str] = None


class CopyKeywordsRequest(BaseModel):
    source_item_id: str
    target_item_ids: List[str]


class ChatHydrationDebug(BaseModel):
    success: bool
    cookie_id: str
    chat_id: str
    stage: str
    message: str
    fetched: int = 0
    saved: int = 0
    normalized_count: int = 0
    skipped_count: int = 0
    sample_sender_id: Optional[str] = None
    sample_sender_name: Optional[str] = None
    sample_content: Optional[str] = None
    remote_history_status: Optional[str] = None
    remote_history_checked_at: Optional[str] = None
    runtime_status: Optional[Dict[str, Any]] = None


_chat_session_enrichment_cache: Dict[str, Dict[str, Any]] = {}
_CHAT_SESSION_ENRICHMENT_TTL_SECONDS = 180
_chat_user_info_cache: Dict[str, Dict[str, Any]] = {}
_CHAT_USER_INFO_TTL_SECONDS = 24 * 60 * 60
_CHAT_USER_INFO_MISS_TTL_SECONDS = 10 * 60
_chat_history_probe_cache: Dict[str, Dict[str, Any]] = {}
_CHAT_HISTORY_PROBE_TTL_SECONDS = 6 * 60 * 60


def _build_chat_history_probe_key(cookie_id: str, chat_id: str) -> str:
    return f"{str(cookie_id or '').strip()}::{str(chat_id or '').strip()}"


def _get_cached_chat_history_probe(cookie_id: str, chat_id: str) -> Optional[Dict[str, Any]]:
    cache_key = _build_chat_history_probe_key(cookie_id, chat_id)
    cached = _chat_history_probe_cache.get(cache_key)
    if not cached:
        return None

    checked_at = float(cached.get('checked_at') or 0)
    if checked_at <= 0 or (time.time() - checked_at) > _CHAT_HISTORY_PROBE_TTL_SECONDS:
        _chat_history_probe_cache.pop(cache_key, None)
        return None

    return dict(cached)


def _set_cached_chat_history_probe(
    cookie_id: str,
    chat_id: str,
    *,
    status: str,
    fetched: int = 0,
    normalized_count: int = 0,
    saved: int = 0,
    note: Optional[str] = None,
) -> Dict[str, Any]:
    checked_at = time.time()
    payload = {
        'status': str(status or '').strip() or 'unknown',
        'fetched': max(0, int(fetched or 0)),
        'normalized_count': max(0, int(normalized_count or 0)),
        'saved': max(0, int(saved or 0)),
        'note': str(note or '').strip() or None,
        'checked_at': checked_at,
        'checked_at_display': datetime.fromtimestamp(checked_at, tz=LOCAL_TIMEZONE).strftime('%Y-%m-%d %H:%M:%S'),
    }
    _chat_history_probe_cache[_build_chat_history_probe_key(cookie_id, chat_id)] = payload
    return dict(payload)


def _apply_chat_history_probe_to_session(cookie_id: str, session: Dict[str, Any]) -> Dict[str, Any]:
    normalized = dict(session or {})
    chat_id = str(normalized.get('chat_id') or '').strip()
    if not chat_id:
        return normalized

    probe = _get_cached_chat_history_probe(cookie_id, chat_id)
    if probe:
        normalized['remote_history_status'] = probe.get('status')
        normalized['remote_history_checked_at'] = probe.get('checked_at_display')
        normalized['remote_history_note'] = probe.get('note')
        normalized['remote_history_fetched'] = probe.get('fetched', 0)

    return normalized


def _compact_chat_user_ext(user_ext: Any) -> Dict[str, Any]:
    if not isinstance(user_ext, dict):
        return {}
    allowed_keys = {
        'yuxiaopuDomain', 'yuxiaopuLevelImage', 'fansTag', 'userMedal',
        'avatarPendant', 'chatBackground', 'guestChatBubble', 'ownerChatBubble'
    }
    return {key: value for key, value in user_ext.items() if key in allowed_keys and value}


def _parse_item_pre_info(raw_value: Any) -> Dict[str, Any]:
    parsed = _safe_json_loads(raw_value)
    if parsed:
        return parsed
    if not isinstance(raw_value, str) or not raw_value.strip():
        return {}
    try:
        return json.loads(raw_value.replace('\\"', '"'))
    except Exception:
        return {}


def _normalize_headinfo_buttons(buttons: Any) -> List[Dict[str, Any]]:
    normalized = []
    if not isinstance(buttons, list):
        return normalized
    for button in buttons:
        if not isinstance(button, dict):
            continue
        normalized.append({
            'name': button.get('name'),
            'style': button.get('style'),
            'trade_action': button.get('tradeAction'),
            'url': (((button.get('clickEvent') or {}).get('data') or {}).get('url')),
        })
    return normalized


def _build_chat_session_cache_key(cookie_id: str, session: Dict[str, Any]) -> str:
    return f"{cookie_id}:{session.get('chat_id') or ''}:{session.get('item_id') or ''}:{session.get('sender_id') or ''}"


def _get_cached_chat_session_enrichment(cache_key: str) -> Optional[Dict[str, Any]]:
    cached = _chat_session_enrichment_cache.get(cache_key)
    if not cached:
        return None
    if (time.time() - float(cached.get('cached_at') or 0)) > _CHAT_SESSION_ENRICHMENT_TTL_SECONDS:
        _chat_session_enrichment_cache.pop(cache_key, None)
        return None
    return dict(cached.get('value') or {})


def _set_cached_chat_session_enrichment(cache_key: str, value: Dict[str, Any]) -> None:
    _chat_session_enrichment_cache[cache_key] = {
        'cached_at': time.time(),
        'value': dict(value or {}),
    }


def _build_chat_user_info_cache_key(cookie_id: str, session_id: str, session_type: int = 1, is_owner: bool = False) -> str:
    return f"{str(cookie_id or '').strip()}:{_clean_goofish_id(session_id)}:{int(session_type or 1)}:{1 if is_owner else 0}"


def _get_cached_chat_user_info(cache_key: str) -> Optional[Dict[str, Any]]:
    cached = _chat_user_info_cache.get(cache_key)
    if not cached:
        return None

    ttl = _CHAT_USER_INFO_MISS_TTL_SECONDS if cached.get('miss') else _CHAT_USER_INFO_TTL_SECONDS
    if (time.time() - float(cached.get('cached_at') or 0)) > ttl:
        _chat_user_info_cache.pop(cache_key, None)
        return None

    return {} if cached.get('miss') else dict(cached.get('value') or {})


def _set_cached_chat_user_info(cache_key: str, value: Optional[Dict[str, Any]] = None, *, miss: bool = False) -> None:
    _chat_user_info_cache[cache_key] = {
        'cached_at': time.time(),
        'value': dict(value or {}),
        'miss': bool(miss),
    }


def _normalize_chat_user_info_enrichment(user_info: Dict[str, Any], *, fallback_name: Any = None, sender_id: Any = None) -> Dict[str, Any]:
    if not isinstance(user_info, dict):
        user_info = {}

    nick = (
        user_info.get('fishNick')
        or user_info.get('nick')
        or user_info.get('nickName')
        or user_info.get('displayName')
        or ''
    )
    if not _is_valid_chat_display_name(nick) and _is_valid_chat_display_name(fallback_name):
        nick = str(fallback_name).strip()

    avatar = user_info.get('logo') or user_info.get('avatar') or user_info.get('avatarUrl') or ''
    cleaned_sender_id = _clean_goofish_id(sender_id)

    enriched: Dict[str, Any] = {}
    if avatar:
        enriched['avatar'] = avatar
    if _is_valid_chat_display_name(nick):
        enriched['fish_nick'] = str(nick).strip()
        enriched['buyer_name_resolved'] = str(nick).strip()
    user_ext = _compact_chat_user_ext(user_info.get('ext'))
    if user_ext:
        enriched['user_ext'] = user_ext
    if cleaned_sender_id:
        enriched['sender_id'] = cleaned_sender_id
    return enriched


async def _fetch_chat_user_info_enrichment(
    cookie_id: str,
    session_id: str,
    *,
    session_type: int = 1,
    is_owner: bool = False,
    message_id: Optional[str] = None,
    live_instance: Any = None,
    fallback_name: Any = None,
    sender_id: Any = None,
) -> Dict[str, Any]:
    session_id = _clean_goofish_id(session_id)
    if not cookie_id or not session_id:
        return {}

    try:
        normalized_session_type = int(session_type or 1)
    except (TypeError, ValueError):
        normalized_session_type = 1

    cache_key = _build_chat_user_info_cache_key(cookie_id, session_id, normalized_session_type, is_owner=is_owner)
    cached = _get_cached_chat_user_info(cache_key)
    if cached is not None:
        if cached and _clean_goofish_id(sender_id) and not cached.get('sender_id'):
            cached = {**cached, 'sender_id': _clean_goofish_id(sender_id)}
        return cached

    live_instance = live_instance or _get_chat_live_instance(cookie_id)
    if not live_instance:
        return {}

    try:
        user_info_result = await _run_live_instance_on_manager_loop(
            cookie_id,
            lambda: live_instance.fetch_im_user_info(
                session_id=session_id,
                session_type=normalized_session_type,
                is_owner=is_owner,
                message_id=message_id or None,
            ),
            timeout=20,
        )
        user_info = user_info_result.get('userInfo', {}) if isinstance(user_info_result, dict) else {}
        enriched = _normalize_chat_user_info_enrichment(
            user_info,
            fallback_name=fallback_name,
            sender_id=sender_id,
        )
        if enriched:
            _set_cached_chat_user_info(cache_key, enriched)
        else:
            _set_cached_chat_user_info(cache_key, miss=True)
        return enriched
    except Exception as e:
        logger.debug(f"会话用户信息批量补全失败: cookie_id={cookie_id}, session_id={session_id}, error={mask_sensitive_text(e)}")
        return {}


async def _enrich_single_chat_session(cookie_id: str, session: Dict[str, Any]) -> Dict[str, Any]:
    from XianyuAutoAsync import XianyuLive

    cache_key = _build_chat_session_cache_key(cookie_id, session)
    cached = _get_cached_chat_session_enrichment(cache_key)
    if cached is not None:
        return {**session, **cached}

    live_instance = XianyuLive.get_instance(cookie_id)
    if not live_instance:
        return session

    session_id = str(session.get('chat_id') or '').strip()
    if not session_id:
        return session

    item_id = str(session.get('item_id') or '').strip()
    sender_id = str(session.get('sender_id') or session.get('buyer_id') or '').strip()
    session_type = int(session.get('session_type') or 1)

    enriched: Dict[str, Any] = {}

    try:
        user_enrichment = await _fetch_chat_user_info_enrichment(
            cookie_id,
            session_id,
            session_type=session_type,
            live_instance=live_instance,
            fallback_name=session.get('buyer_name') or session.get('sender_name'),
            sender_id=sender_id or session.get('sender_id'),
            message_id=session.get('message_id') or None,
        )
        if user_enrichment:
            enriched.update(user_enrichment)
    except Exception as e:
        logger.debug(f"会话用户信息增强失败: cookie_id={cookie_id}, session_id={session_id}, error={mask_sensitive_text(e)}")

    if item_id:
        try:
            headinfo = await live_instance.fetch_im_head_info(session_id=session_id, item_id=item_id, session_type=session_type)
            common_data = headinfo.get('commonData', {}) if isinstance(headinfo, dict) else {}
            item_pre_info = _parse_item_pre_info(common_data.get('itemPreInfo'))
            left_data = ((headinfo.get('left') or {}).get('data') or {}) if isinstance(headinfo, dict) else {}
            middle_data = ((headinfo.get('middle') or {}).get('data') or {}) if isinstance(headinfo, dict) else {}
            right_data = ((headinfo.get('right') or {}).get('data') or {}) if isinstance(headinfo, dict) else {}
            ut_args = headinfo.get('utArgs', {}) if isinstance(headinfo, dict) else {}
            enriched.update({
                'headinfo_template': headinfo.get('template') if isinstance(headinfo, dict) else None,
                'item_title': item_pre_info.get('title') or session.get('item_title'),
                'item_price': item_pre_info.get('soldPrice') or middle_data.get('price'),
                'item_pic': left_data.get('picUrl'),
                'item_jump_url': left_data.get('jumpUrl'),
                'item_subtitle': middle_data.get('subTitle'),
                'item_tips': middle_data.get('tips'),
                'action_buttons': _normalize_headinfo_buttons(right_data.get('btnList')),
                'order_id': headinfo.get('orderId') if isinstance(headinfo, dict) else None,
                'order_detail_url': headinfo.get('orderDetailUrl') if isinstance(headinfo, dict) else None,
                'order_status_name': (ut_args.get('orderStatusName') if isinstance(ut_args, dict) else None),
            })
        except Exception as e:
            logger.debug(f"会话头信息增强失败: cookie_id={cookie_id}, session_id={session_id}, item_id={item_id}, error={mask_sensitive_text(e)}")

    try:
        blacklist_info = await live_instance.fetch_im_blacklist_status(session_id=session_id)
        if blacklist_info:
            enriched['blacklist_status'] = {
                'is_in_black': bool(blacklist_info.get('isInBlack')),
                'show_blacklist': bool(blacklist_info.get('showBlackList')),
            }
    except Exception as e:
        logger.debug(f"会话黑名单增强失败: cookie_id={cookie_id}, session_id={session_id}, error={mask_sensitive_text(e)}")

    _set_cached_chat_session_enrichment(cache_key, enriched)
    return {**session, **enriched}


async def _enrich_chat_sessions(cookie_id: str, sessions: List[Dict[str, Any]], limit: int = 30) -> List[Dict[str, Any]]:
    if not sessions:
        return []
    sessions = list(sessions)
    priority_sessions = sessions[:max(1, min(limit, len(sessions)))]
    remaining_sessions = sessions[len(priority_sessions):]
    enriched_priority = []
    for session in priority_sessions:
        enriched_priority.append(await _enrich_single_chat_session(cookie_id, session))
    return enriched_priority + remaining_sessions


def _safe_json_loads(raw_value: Any) -> Dict[str, Any]:
    if isinstance(raw_value, dict):
        return raw_value
    if not isinstance(raw_value, str) or not raw_value.strip():
        return {}
    try:
        parsed = json.loads(raw_value)
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_history_message_payload(message: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(message, dict):
        return {}
    try:
        message_1 = message.get('1', {}) if isinstance(message, dict) else {}
        message_6 = message_1.get('6', {}) if isinstance(message_1, dict) else {}
        message_6_3 = message_6.get('3', {}) if isinstance(message_6, dict) else {}
        return _safe_json_loads(message_6_3.get('5', '') or '{}')
    except Exception:
        return {}


def _extract_rich_message_fields(message: Dict[str, Any]) -> Dict[str, Any]:
    payload = _extract_history_message_payload(message)
    result = {
        'display_type': None,
        'content': '',
        'image_url': None,
        'media_url': None,
        'link_url': None,
        'extra_json': None,
    }

    if not payload:
        return result

    dx_card = payload.get('dxCard', {}) if isinstance(payload, dict) else {}
    dx_item = dx_card.get('item', {}) if isinstance(dx_card, dict) else {}
    main = dx_item.get('main', {}) if isinstance(dx_item, dict) else {}
    ex_content = main.get('exContent', {}) if isinstance(main, dict) else {}
    title = str(ex_content.get('title') or main.get('title') or payload.get('title') or '').strip()
    content = str(ex_content.get('content') or payload.get('text') or '').strip()
    button_text = str((ex_content.get('button') or {}).get('text') or '').strip()

    image_url = (
        ((payload.get('image') or {}).get('pics') or [{}])[0].get('url')
        if isinstance(payload.get('image'), dict) and (payload.get('image').get('pics') or [])
        else None
    )
    video_url = (
        ((payload.get('video') or {}).get('playUrl'))
        or ((payload.get('video') or {}).get('url'))
        or ((main.get('video') or {}).get('playUrl') if isinstance(main.get('video'), dict) else None)
    )
    link_url = (
        str(payload.get('targetUrl') or '').strip()
        or str(payload.get('url') or '').strip()
        or str((ex_content.get('button') or {}).get('actionUrl') or '').strip()
    ) or None

    item_id = None
    item_title = None
    item_image = None
    if isinstance(dx_item, dict):
        item_id = dx_item.get('itemId') or dx_item.get('id')
        item_title = dx_item.get('title') or title
        item_image = dx_item.get('itemMainPic') or dx_item.get('pic')

    extra = {
        'payload': payload,
        'title': title or None,
        'button_text': button_text or None,
        'item_share': {
            'item_id': item_id,
            'title': item_title,
            'image_url': item_image,
            'seller_id': dx_item.get('itemSellerId') if isinstance(dx_item, dict) else None,
        } if item_id or item_title or item_image else None,
    }

    if video_url:
        result['display_type'] = 'video'
        result['content'] = title or content or '[视频]'
        result['media_url'] = str(video_url).strip()
        result['image_url'] = image_url or item_image
        result['link_url'] = link_url
    elif image_url:
        result['display_type'] = 'image'
        result['content'] = title or content or '[图片]'
        result['image_url'] = str(image_url).strip()
        result['link_url'] = link_url
    elif item_id or item_title:
        result['display_type'] = 'item_share'
        result['content'] = item_title or title or content or '[商品分享]'
        result['image_url'] = item_image
        result['link_url'] = link_url
    elif link_url:
        result['display_type'] = 'link'
        result['content'] = title or content or button_text or '[链接]'
        result['link_url'] = link_url
    elif title or content or button_text:
        result['display_type'] = 'card'
        result['content'] = ' / '.join([part for part in [title, content, button_text] if part])

    if result['display_type']:
        result['extra_json'] = json.dumps(extra, ensure_ascii=False)

    return result


def _extract_history_message_text(message: Dict[str, Any]) -> str:
    """从闲鱼历史消息结构中尽量提取可展示文本。"""
    if not isinstance(message, dict):
        return ''

    try:
        message_1 = message.get('1', {}) if isinstance(message, dict) else {}
        message_10 = message_1.get('10', {}) if isinstance(message_1, dict) else {}
        payload = _extract_history_message_payload(message)
        candidates = [
            message_10.get('reminderContent'),
            message_10.get('detailNotice'),
            message_10.get('reminderTitle'),
            message_10.get('reminderNotice'),
            (((payload.get('dxCard') or {}).get('item') or {}).get('main') or {}).get('title'),
            ((((payload.get('dxCard') or {}).get('item') or {}).get('main') or {}).get('exContent') or {}).get('title'),
            ((((payload.get('dxCard') or {}).get('item') or {}).get('main') or {}).get('exContent') or {}).get('content'),
            ((((payload.get('dxCard') or {}).get('item') or {}).get('main') or {}).get('exContent') or {}).get('button', {}).get('text'),
            (payload.get('text') if isinstance(payload, dict) else None),
        ]
        for candidate in candidates:
            text = str(candidate or '').strip()
            if text and text not in {'{}', '[]'}:
                return text
    except Exception:
        pass

    raw_text = str(message.get('raw') or '').strip()
    return raw_text[:120] if raw_text else ''


def _normalize_chat_history_message_record(
    raw: Dict[str, Any],
    cookie_id: str,
    chat_id: str,
    owner_user_id: Optional[str] = None,
    fallback_item_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """将闲鱼历史消息结构转换为本地 chat_messages 记录格式。"""
    if not isinstance(raw, dict):
        logger.debug(f"聊天历史记录格式异常，raw 不是 dict: cookie_id={cookie_id}, chat_id={chat_id}, type={type(raw).__name__}")
        return None

    message = raw.get('message')
    if not isinstance(message, dict):
        logger.debug(
            f"聊天历史记录缺少 message 结构: cookie_id={cookie_id}, chat_id={chat_id}, "
            f"keys={list(raw.keys())[:8]}"
        )
        return None

    sender_id = str(raw.get('send_user_id') or '').strip()
    message_extension = raw.get('message_extension') if isinstance(raw.get('message_extension'), dict) else {}
    sender_name = (
        str(raw.get('send_user_name') or '').strip()
        or str(message_extension.get('senderNick') or '').strip()
        or str(message_extension.get('reminderTitle') or '').strip()
        or sender_id
        or chat_id
    )
    content = ''
    content_type = 1
    image_url = None
    media_url = None
    link_url = None
    extra_json = None
    item_id = None
    created_at = None

    try:
        message_1 = message.get('1', {}) if isinstance(message, dict) else {}
        message_10 = message_1.get('10', {}) if isinstance(message_1, dict) else {}
        created_ts = raw.get('created_at', message_1.get('5'))
        created_at = _format_history_created_at(created_ts)
        content = _extract_history_message_text(message)
        message_6 = message_1.get('6', {}) if isinstance(message_1, dict) else {}
        message_6_3 = message_6.get('3', {}) if isinstance(message_6, dict) else {}
        content_type = int(message_6_3.get('4', 1) or 1)
        rich_fields = _extract_rich_message_fields(message)
        if rich_fields.get('display_type') == 'image':
            content_type = 2
        elif rich_fields.get('display_type') == 'video':
            content_type = 3
        elif rich_fields.get('display_type') == 'link':
            content_type = 4
        elif rich_fields.get('display_type') == 'item_share':
            content_type = 5
        elif rich_fields.get('display_type') == 'card':
            content_type = 6
        if rich_fields.get('content'):
            content = rich_fields.get('content')
        image_url = rich_fields.get('image_url') or image_url
        media_url = rich_fields.get('media_url')
        link_url = rich_fields.get('link_url')
        extra_json = rich_fields.get('extra_json')
        if content_type == 2:
            content_json_str = message_6_3.get('5', '')
            if content_json_str:
                content_obj = json.loads(content_json_str)
                pics = content_obj.get('image', {}).get('pics', [])
                if pics:
                    image_url = pics[0].get('url', '') or image_url
            if not content:
                content = '[图片]'
        elif content_type == 26 and not content:
            card_title = (
                (((_extract_history_message_payload(message).get('dxCard') or {}).get('item') or {}).get('main') or {}).get('exContent', {})
            )
            content = str(card_title.get('title') or message_10.get('detailNotice') or message_10.get('reminderContent') or '[交易卡片]').strip()
        reminder_url = str(message_10.get('reminderUrl') or '').strip()
        if reminder_url:
            parsed = urlparse(reminder_url)
            item_id = parse_qs(parsed.query or '').get('itemId', [None])[0]
            if not link_url:
                link_url = reminder_url
    except Exception as normalize_exc:
        logger.warning(
            f"聊天历史记录解析失败: cookie_id={cookie_id}, chat_id={chat_id}, "
            f"sender_id={sender_id or '-'}, error={mask_sensitive_text(normalize_exc)}"
        )

    if not content:
        fallback_content = (
            str(message_extension.get('detailNotice') or '').strip()
            or str(message_extension.get('reminderContent') or '').strip()
            or str(message_extension.get('reminderNotice') or '').strip()
        )
        if fallback_content:
            content = fallback_content

    if not item_id and fallback_item_id:
        item_id = fallback_item_id

    owner_id = str(owner_user_id or '').strip()
    direction = 1 if sender_id and owner_id and sender_id == owner_id else 2

    return {
        'cookie_id': cookie_id,
        'chat_id': chat_id,
        'sender_id': sender_id,
        'sender_name': sender_name,
        'content': content or ('[图片]' if content_type == 2 else '[系统消息]'),
        'content_type': content_type,
        'image_url': image_url,
        'item_id': item_id,
        'direction': direction,
        'reply_source': None,
        'media_url': media_url,
        'link_url': link_url,
        'extra_json': extra_json,
        'created_at': created_at,
    }


def _format_history_created_at(raw_value: Any) -> Optional[str]:
    if raw_value in (None, '', 0, '0'):
        return None

    if isinstance(raw_value, str):
        text = raw_value.strip()
        if not text:
            return None
        if any(sep in text for sep in ('-', '/')) and ':' in text:
            normalized = text.replace('T', ' ')
            return normalized[:19]
        raw_value = text

    try:
        value = int(float(raw_value))
    except (TypeError, ValueError):
        return None

    if value <= 0:
        return None

    if value < 10**11:
        value *= 1000

    try:
        return datetime.fromtimestamp(value / 1000, tz=LOCAL_TIMEZONE).strftime('%Y-%m-%d %H:%M:%S')
    except (OverflowError, OSError, ValueError):
        return None


def _build_chat_message_signature(record: Dict[str, Any]) -> tuple:
    return (
        str(record.get('chat_id') or ''),
        str(record.get('sender_id') or ''),
        str(record.get('content') or ''),
        int(record.get('content_type') or 0),
        str(record.get('image_url') or ''),
        str(record.get('media_url') or ''),
        str(record.get('link_url') or ''),
        str(record.get('item_id') or ''),
        int(record.get('direction') or 0),
        str(record.get('created_at') or ''),
    )


def _build_chat_sessions_from_recent_orders(cookie_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    """当本地 chat_messages 为空时，基于最近订单构造可点击会话入口。"""
    sessions: List[Dict[str, Any]] = []
    seen_chat_ids = set()
    orders = db_manager.get_orders_by_cookie(
        cookie_id,
        limit=max(limit * 4, 100),
        require_sid=True,
    )

    for order in orders:
        sid = str(order.get('sid') or '').strip()
        if not sid:
            continue
        chat_id = sid.split('@')[0]
        if not chat_id or chat_id in seen_chat_ids:
            continue
        seen_chat_ids.add(chat_id)
        sessions.append({
            'chat_id': chat_id,
            'sender_id': order.get('buyer_id') or '',
            'buyer_id': order.get('buyer_id') or '',
            'sender_name': order.get('buyer_nick') or order.get('buyer_id') or chat_id,
            'buyer_name': order.get('buyer_nick') or '',
            'content': '',
            'content_type': 1,
            'item_id': order.get('item_id') or '',
            'direction': 2,
            'created_at': order.get('updated_at') or order.get('created_at') or '',
        })
        if len(sessions) >= limit:
            break

    sessions.sort(key=lambda item: item.get('created_at') or '', reverse=True)
    return sessions


def _merge_chat_sessions_with_order_fallback(
    local_sessions: List[Dict[str, Any]],
    fallback_sessions: List[Dict[str, Any]],
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """合并本地会话和订单兜底会话，避免本地只有少量会话时隐藏其他历史入口。"""
    merged: List[Dict[str, Any]] = []
    seen_chat_ids = set()

    for session in local_sessions or []:
        chat_id = str(session.get('chat_id') or '').strip()
        if not chat_id or chat_id in seen_chat_ids:
            continue
        merged.append(session)
        seen_chat_ids.add(chat_id)

    for session in fallback_sessions or []:
        chat_id = str(session.get('chat_id') or '').strip()
        if not chat_id or chat_id in seen_chat_ids:
            continue
        merged.append(session)
        seen_chat_ids.add(chat_id)

    merged.sort(key=lambda item: str(item.get('created_at') or ''), reverse=True)
    return merged[:limit]


def _clean_goofish_id(value: Any) -> str:
    text = str(value or '').strip()
    if '@' in text:
        text = text.split('@')[0]
    return text.strip()


def _is_valid_chat_display_name(value: Any) -> bool:
    text = str(value or '').strip()
    if not text or text in {'未知用户', '工作台通知', '订单', '交易消息', '买家', '全部'}:
        return False
    if text.isdigit():
        return False
    invalid_markers = (
        '待付款', '待发货', '已发货', '拍下', '付款', '发货', '收货',
        '退款', '评价', '交易', '关闭', '确认', '小红花', '等待'
    )
    return not any(marker in text for marker in invalid_markers)


def _decode_remote_custom_payload(custom_data: Any) -> Dict[str, Any]:
    raw = str(custom_data or '').strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(base64.b64decode(raw).decode('utf-8'))
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_remote_message_summary(message: Dict[str, Any]) -> str:
    if not isinstance(message, dict):
        return ''
    content = message.get('content', {}) if isinstance(message.get('content'), dict) else {}
    custom = content.get('custom', {}) if isinstance(content.get('custom'), dict) else {}
    summary = str(custom.get('summary') or '').strip()
    if summary:
        return summary[:80]

    payload = _decode_remote_custom_payload(custom.get('data'))
    if payload:
        content_type = payload.get('contentType')
        text_obj = payload.get('text')
        if isinstance(text_obj, dict):
            text_value = str(text_obj.get('text') or '').strip()
            if text_value:
                return text_value[:80]
        elif text_obj:
            return str(text_obj).strip()[:80]
        if content_type == 2 or payload.get('image') or payload.get('picUrl'):
            return '[图片]'
        if content_type == 3 or payload.get('audio'):
            return '[语音消息]'
        for key in ('title', 'template', 'content'):
            value = str(payload.get(key) or '').strip()
            if value:
                return value[:80]

    degrade = str(custom.get('degrade') or '').strip()
    if degrade:
        return degrade[:80]
    return ''


def _normalize_remote_conversation_session(raw_item: Dict[str, Any], owner_user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if not isinstance(raw_item, dict):
        return None
    try:
        conv = raw_item.get('singleChatUserConversation', raw_item)
        if not isinstance(conv, dict):
            return None
        single_conv = conv.get('singleChatConversation', {}) if isinstance(conv.get('singleChatConversation'), dict) else {}
        raw_cid = str(single_conv.get('cid') or '').strip()
        chat_id = _clean_goofish_id(raw_cid)
        if not chat_id:
            return None

        owner_id = _clean_goofish_id(owner_user_id)
        pair_first = _clean_goofish_id(single_conv.get('pairFirst'))
        pair_second = _clean_goofish_id(single_conv.get('pairSecond'))
        other_user_id = pair_second if pair_first == owner_id else pair_first
        if not other_user_id or other_user_id == '0':
            return None

        ext = _safe_json_loads(single_conv.get('extension'))
        last_msg_obj = conv.get('lastMessage', {}) if isinstance(conv.get('lastMessage'), dict) else {}
        last_message = last_msg_obj.get('message', {}) if isinstance(last_msg_obj.get('message'), dict) else {}
        last_ext = _safe_json_loads(last_message.get('extension'))
        last_sender_id = _clean_goofish_id(last_ext.get('senderUserId'))

        name_candidates = []
        if last_sender_id == other_user_id:
            name_candidates.append(last_ext.get('reminderTitle'))
        name_candidates.extend([
            ext.get('buyerNick'), ext.get('otherUserNick'), ext.get('targetNick'),
            ext.get('fishNick'), ext.get('nickName'), ext.get('nick'),
        ])
        other_user_name = ''
        for candidate in name_candidates:
            if _is_valid_chat_display_name(candidate):
                other_user_name = str(candidate).strip()
                break

        created_at = _format_history_created_at(
            conv.get('modifyTime')
            or last_message.get('createAt')
            or last_message.get('time')
            or last_msg_obj.get('createTime')
        )
        item_title = str(ext.get('itemTitle') or ext.get('title') or '').strip()
        item_id = str(ext.get('itemId') or ext.get('item_id') or '').strip()
        summary = _extract_remote_message_summary(last_message)

        return {
            'chat_id': chat_id,
            'raw_cid': raw_cid or f'{chat_id}@goofish',
            'sender_id': other_user_id,
            'buyer_id': other_user_id,
            'sender_name': other_user_name or other_user_id or chat_id,
            'buyer_name': other_user_name,
            'content': summary,
            'content_type': 1,
            'item_id': item_id,
            'item_title': item_title,
            'direction': 1 if last_sender_id and last_sender_id == owner_id else 2,
            'created_at': created_at or '',
            'unread_count': conv.get('redPoint') or 0,
            'source': 'remote_im',
        }
    except Exception as e:
        logger.debug(f"远程IM会话解析失败: {mask_sensitive_text(e)}")
        return None


def _merge_chat_session_sources(*sources: List[Dict[str, Any]], limit: int = 100) -> List[Dict[str, Any]]:
    merged: List[Dict[str, Any]] = []
    seen_chat_ids = set()
    for source in sources:
        for session in source or []:
            chat_id = str(session.get('chat_id') or '').strip()
            if not chat_id or chat_id in seen_chat_ids:
                continue
            merged.append(session)
            seen_chat_ids.add(chat_id)
    merged.sort(key=lambda item: str(item.get('created_at') or ''), reverse=True)
    return merged[:limit]


def _remote_message_model_to_history_raw(model: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(model, dict):
        return None
    message = model.get('message', {}) if isinstance(model.get('message'), dict) else {}
    extension = _safe_json_loads(message.get('extension'))
    content = message.get('content', {}) if isinstance(message.get('content'), dict) else {}
    custom = content.get('custom', {}) if isinstance(content.get('custom'), dict) else {}
    parsed_message = _decode_remote_custom_payload(custom.get('data'))
    if not parsed_message:
        summary = str(custom.get('summary') or custom.get('degrade') or '').strip()
        parsed_message = {'1': {'10': {'reminderContent': summary}}} if summary else {'raw': custom.get('data') or ''}

    created_at = None
    for candidate in (
        model.get('createTime'), model.get('gmtCreate'), model.get('createdAt'),
        model.get('messageTime'), model.get('sendTime'), model.get('timestamp'),
        message.get('createAt'), message.get('time'), extension.get('createTime')
    ):
        if candidate not in (None, '', 0, '0'):
            created_at = candidate
            break

    return {
        'send_user_id': _clean_goofish_id(extension.get('senderUserId')),
        'send_user_name': extension.get('senderNick') or extension.get('reminderTitle') or '',
        'message': parsed_message,
        'message_extension': extension,
        'created_at': created_at,
    }


def _normalize_remote_message_model_record(
    model: Dict[str, Any],
    cookie_id: str,
    chat_id: str,
    owner_user_id: Optional[str],
    fallback_item_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    if not isinstance(model, dict):
        return None
    message = model.get('message', {}) if isinstance(model.get('message'), dict) else {}
    extension = _safe_json_loads(message.get('extension'))
    content = message.get('content', {}) if isinstance(message.get('content'), dict) else {}
    custom = content.get('custom', {}) if isinstance(content.get('custom'), dict) else {}
    payload = _decode_remote_custom_payload(custom.get('data'))

    if payload and '1' in payload:
        raw = _remote_message_model_to_history_raw(model)
        if raw:
            return _normalize_chat_history_message_record(
                raw,
                cookie_id=cookie_id,
                chat_id=chat_id,
                owner_user_id=owner_user_id,
                fallback_item_id=fallback_item_id,
            )

    sender_id = _clean_goofish_id(extension.get('senderUserId'))
    sender_name = (
        str(extension.get('senderNick') or '').strip()
        or str(extension.get('reminderTitle') or '').strip()
        or sender_id
        or chat_id
    )
    content_type = 1
    text = ''
    image_url = None
    media_url = None
    link_url = None
    extra_json = None

    if payload:
        payload_content_type = payload.get('contentType')
        try:
            payload_content_type = int(payload_content_type or 1)
        except (TypeError, ValueError):
            payload_content_type = 1

        text_obj = payload.get('text')
        if payload_content_type == 1 and text_obj is not None:
            text = str(text_obj.get('text') if isinstance(text_obj, dict) else text_obj).strip()
        elif payload_content_type == 2 or isinstance(payload.get('image'), dict) or payload.get('picUrl'):
            content_type = 2
            pics = (payload.get('image') or {}).get('pics') if isinstance(payload.get('image'), dict) else []
            if pics:
                image_url = str((pics[0] or {}).get('url') or '').strip() or None
            image_url = image_url or str(payload.get('picUrl') or '').strip() or None
            text = '[图片]'
        elif payload_content_type == 3 or payload.get('audio'):
            text = '[语音消息]'
        else:
            text = str(
                payload.get('title')
                or payload.get('template')
                or payload.get('content')
                or payload.get('summary')
                or ''
            ).strip()
            if payload.get('targetUrl') or payload.get('url'):
                content_type = 4
                link_url = str(payload.get('targetUrl') or payload.get('url') or '').strip() or None
        if payload and content_type in {4, 5, 6}:
            extra_json = json.dumps({'payload': payload}, ensure_ascii=False)

    if not text:
        text = str(custom.get('summary') or custom.get('degrade') or extension.get('reminderContent') or '').strip()
    if not text:
        text = '[系统消息]'

    created_at = None
    for candidate in (
        model.get('createTime'), model.get('gmtCreate'), model.get('createdAt'),
        model.get('messageTime'), model.get('sendTime'), model.get('timestamp'),
        message.get('createAt'), message.get('time'), extension.get('createTime')
    ):
        if candidate not in (None, '', 0, '0'):
            created_at = candidate
            break

    owner_id = _clean_goofish_id(owner_user_id)
    return {
        'cookie_id': cookie_id,
        'chat_id': chat_id,
        'sender_id': sender_id,
        'sender_name': sender_name,
        'content': text,
        'content_type': content_type,
        'image_url': image_url,
        'item_id': fallback_item_id,
        'direction': 1 if sender_id and owner_id and sender_id == owner_id else 2,
        'reply_source': None,
        'media_url': media_url,
        'link_url': link_url,
        'extra_json': extra_json,
        'created_at': _format_history_created_at(created_at),
    }


def _normalize_remote_messages_page(
    body: Dict[str, Any],
    cookie_id: str,
    chat_id: str,
    owner_user_id: Optional[str],
    fallback_item_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    messages: List[Dict[str, Any]] = []
    if not isinstance(body, dict):
        return messages
    for model in body.get('userMessageModels', []) or []:
        record = _normalize_remote_message_model_record(
            model,
            cookie_id=cookie_id,
            chat_id=chat_id,
            owner_user_id=owner_user_id,
            fallback_item_id=fallback_item_id,
        )
        if record:
            message_id = (
                ((model.get('message') or {}).get('id') if isinstance(model.get('message'), dict) else None)
                or model.get('messageId')
                or model.get('msgId')
                or f"remote_{len(messages)}"
            )
            record['id'] = message_id
            record['remote'] = True
            messages.append(record)
    messages.reverse()
    return messages


def _annotate_chat_sessions(cookie_id: str, sessions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    annotated = []
    for session in sessions or []:
        annotated.append(_apply_chat_history_probe_to_session(cookie_id, session))
    return annotated


def _get_user_cookies_map(current_user: Dict[str, Any]) -> Dict[str, str]:
    user_id = current_user['user_id']
    return db_manager.get_all_cookies(user_id)


def _ensure_cookie_access(cid: str, current_user: Dict[str, Any]) -> str:
    cleaned_cid = str(cid or '').strip()
    if not cleaned_cid:
        raise HTTPException(status_code=400, detail="缺少Cookie ID")

    user_cookies = _get_user_cookies_map(current_user)
    if cleaned_cid not in user_cookies:
        raise HTTPException(status_code=403, detail="无权限操作该Cookie")
    return cleaned_cid


def _get_chat_live_instance(cookie_id: str):
    live_instance = None
    try:
        from XianyuAutoAsync import XianyuLive
        live_instance = XianyuLive.get_instance(cookie_id)
    except Exception:
        live_instance = None
    if not live_instance:
        try:
            live_instance = getattr(cookie_manager.manager, 'live_instances', {}).get(cookie_id) if cookie_manager.manager else None
        except Exception:
            live_instance = None
    return live_instance


def _normalize_runtime_timestamp(value: Any) -> Optional[float]:
    try:
        timestamp = float(value)
    except (TypeError, ValueError):
        return None
    return timestamp if timestamp > 0 else None


def _format_runtime_timestamp(value: Any) -> Optional[str]:
    timestamp = _normalize_runtime_timestamp(value)
    if timestamp is None:
        return None

    return datetime.fromtimestamp(timestamp, tz=LOCAL_TIMEZONE).strftime('%Y-%m-%d %H:%M:%S')


def _get_runtime_age_seconds(value: Any) -> Optional[int]:
    timestamp = _normalize_runtime_timestamp(value)
    if timestamp is None:
        return None
    return max(0, int(time.time() - timestamp))


def _is_runtime_timestamp_recent(value: Any, window_seconds: Any) -> bool:
    timestamp = _normalize_runtime_timestamp(value)
    if timestamp is None:
        return False

    try:
        window = max(1, int(float(window_seconds)))
    except (TypeError, ValueError):
        return False

    return (time.time() - timestamp) <= window


def _build_live_runtime_status(cookie_id: str) -> Dict[str, Any]:
    cleaned_cid = str(cookie_id or '').strip()
    runtime_status = {
        'instance_exists': False,
        'running': False,
        'connection_state': 'not_running',
        'ws_ready': False,
        'session_ready': False,
        'has_current_token': False,
        'message_stream_ready': False,
        'message_stream_status': 'not_running',
        'message_stream_note': None,
        'token_refresh_status': None,
        'token_refresh_error_message': None,
        'token_last_refreshed_at': None,
        'token_last_refreshed_at_display': None,
        'token_age_seconds': None,
        'token_cached': False,
        'session_keepalive_status': None,
        'session_keepalive_display_status': None,
        'session_keepalive_display_note': None,
        'session_keepalive_error_message': None,
        'session_keepalive_at': None,
        'session_keepalive_at_display': None,
        'session_keepalive_age_seconds': None,
        'session_transport_ready': False,
        'last_heartbeat_response_at': None,
        'last_heartbeat_response_at_display': None,
        'last_heartbeat_age_seconds': None,
        'last_heartbeat_sent_at': None,
        'last_heartbeat_sent_at_display': None,
        'last_heartbeat_sent_age_seconds': None,
        'ws_transport_ready': False,
        'last_business_activity_at': None,
        'last_business_activity_at_display': None,
        'last_business_activity_age_seconds': None,
        'last_sync_package_at': None,
        'last_sync_package_at_display': None,
        'last_sync_package_age_seconds': None,
        'last_user_chat_at': None,
        'last_user_chat_at_display': None,
        'last_user_chat_age_seconds': None,
        'last_stream_watchdog_reconnect_at': None,
        'last_stream_watchdog_reconnect_at_display': None,
        'last_stream_watchdog_reconnect_age_seconds': None,
        'last_message_received_at': None,
        'last_message_received_at_display': None,
        'last_message_age_seconds': None,
        'last_successful_connection_at': None,
        'last_successful_connection_at_display': None,
        'state_last_changed_at': None,
        'state_last_changed_at_display': None,
        'cookie_refresh_enabled': None,
        'manual_refresh_active': False,
        'auth_recovery_owner': None,
        'vnc_manual_action_available': False,
        'manual_browser_session_status': None,
        'manual_browser_reason': None,
    }
    if not cleaned_cid:
        return runtime_status

    live_instance = None
    try:
        if cookie_manager.manager:
            live_instance = getattr(cookie_manager.manager, 'live_instances', {}).get(cleaned_cid)
    except Exception:
        live_instance = None

    try:
        from XianyuAutoAsync import XianyuLive
    except Exception as e:
        if not live_instance:
            runtime_status['error'] = f"import_failed: {mask_sensitive_text(e)}"
            return runtime_status
    else:
        if not live_instance:
            live_instance = XianyuLive.get_instance(cleaned_cid)
        auth_recovery_state = XianyuLive.get_auth_recovery_lock_state(cleaned_cid)
        runtime_status['auth_recovery_owner'] = (auth_recovery_state or {}).get('owner')

    if not live_instance:
        return runtime_status

    connection_state = getattr(live_instance, 'connection_state', None)
    connection_state_value = getattr(connection_state, 'value', str(connection_state or 'unknown'))
    ws = getattr(live_instance, 'ws', None)
    session = getattr(live_instance, 'session', None)
    ws_transport_ready = bool(ws and not getattr(ws, 'closed', False))
    session_transport_ready = bool(session and not getattr(session, 'closed', True))
    token_cached = bool(getattr(live_instance, 'current_token', None))
    token_refresh_status = getattr(live_instance, 'last_token_refresh_status', None)
    session_keepalive_status = getattr(live_instance, 'last_session_keepalive_status', None)
    heartbeat_response_at = _normalize_runtime_timestamp(getattr(live_instance, 'last_heartbeat_response', 0))
    heartbeat_sent_at = _normalize_runtime_timestamp(getattr(live_instance, 'last_heartbeat_time', 0))
    token_refreshed_at = _normalize_runtime_timestamp(getattr(live_instance, 'last_token_refresh_time', 0))
    session_keepalive_at = _normalize_runtime_timestamp(getattr(live_instance, 'last_session_keepalive_time', 0))
    last_non_heartbeat_message_at = _normalize_runtime_timestamp(getattr(live_instance, 'last_non_heartbeat_message_time', 0))
    last_sync_package_at = _normalize_runtime_timestamp(getattr(live_instance, 'last_sync_package_time', 0))
    last_user_chat_at = _normalize_runtime_timestamp(getattr(live_instance, 'last_user_chat_time', 0))
    last_stream_watchdog_reconnect_at = _normalize_runtime_timestamp(getattr(live_instance, 'last_stream_watchdog_reconnect_time', 0))
    last_message_received_at = _normalize_runtime_timestamp(getattr(live_instance, 'last_message_received_time', 0))
    last_successful_connection_at = _normalize_runtime_timestamp(getattr(live_instance, 'last_successful_connection', 0))
    last_state_changed_at = _normalize_runtime_timestamp(getattr(live_instance, 'last_state_change_time', 0))

    heartbeat_interval = max(1, int(getattr(live_instance, 'heartbeat_interval', 15) or 15))
    heartbeat_timeout = max(1, int(getattr(live_instance, 'heartbeat_timeout', 30) or 30))
    token_refresh_interval = max(60, int(getattr(live_instance, 'token_refresh_interval', 72000) or 72000))
    token_retry_interval = max(30, int(getattr(live_instance, 'token_retry_interval', 180) or 180))
    session_keepalive_interval = max(60, int(getattr(live_instance, 'session_keepalive_interval', 600) or 600))
    session_keepalive_retry_interval = max(30, int(getattr(live_instance, 'session_keepalive_retry_interval', 180) or 180))
    stream_watchdog_grace_period = max(30, int(getattr(live_instance, 'stream_watchdog_grace_period', heartbeat_interval * 4) or heartbeat_interval * 4))
    message_stream_watchdog_timeout = max(60, int(getattr(live_instance, 'message_stream_watchdog_timeout', session_keepalive_interval * 3) or session_keepalive_interval * 3))

    ws_ready_window = max(heartbeat_timeout * 2, heartbeat_interval * 3, 45)
    recent_connection_window = max(heartbeat_interval + 5, 20)
    session_ready_window = max(session_keepalive_interval + session_keepalive_retry_interval + 30, 180)
    token_ready_window = max(token_refresh_interval + token_retry_interval, 300)
    now = time.time()

    recent_connection = _is_runtime_timestamp_recent(last_successful_connection_at, recent_connection_window)
    recent_heartbeat_ok = _is_runtime_timestamp_recent(heartbeat_response_at, ws_ready_window)
    recent_session_success = (
        session_keepalive_status == 'success'
        and _is_runtime_timestamp_recent(session_keepalive_at, session_ready_window)
    )
    recent_token_success = (
        token_refresh_status == 'success'
        and _is_runtime_timestamp_recent(token_refreshed_at, token_ready_window)
    )

    token_explicit_failure_statuses = {
        'captcha_max_retries_exceeded',
        'token_expired_recovery_failed',
        'token_refresh_failed',
        'token_refresh_exception',
        'token_init_failed',
    }
    session_display_status = session_keepalive_status
    session_display_note = None
    if (
        session_keepalive_status in {'auth_failed', 'api_failed', 'network_failed', 'response_parse_failed', 'exception'}
        and recent_token_success
        and session_transport_ready
    ):
        session_display_status = 'recovered'
        session_display_note = '轻保活最近一次失败，但已由后续 Token 恢复流程兜底恢复'

    ws_ready = (
        connection_state_value == 'connected'
        and ws_transport_ready
        and (recent_heartbeat_ok or recent_connection)
    )
    session_ready = (
        session_transport_ready
        and (
            recent_session_success
            or recent_token_success
        )
    )
    token_ready = (
        token_cached
        and token_refresh_status not in token_explicit_failure_statuses
        and (
            recent_token_success
            or (ws_ready and token_refresh_status in (None, 'success', 'started'))
            or (
                token_refresh_status is None
                and _is_runtime_timestamp_recent(token_refreshed_at, token_ready_window)
            )
        )
    )

    actual_business_activity_at = None
    if last_non_heartbeat_message_at is not None:
        if last_successful_connection_at is None or last_non_heartbeat_message_at > last_successful_connection_at:
            actual_business_activity_at = last_non_heartbeat_message_at

    connected_for_seconds = None
    if last_successful_connection_at is not None:
        connected_for_seconds = max(0, int(now - last_successful_connection_at))

    business_idle_reference = actual_business_activity_at or last_successful_connection_at
    business_idle_seconds = None
    if business_idle_reference is not None:
        business_idle_seconds = max(0, int(now - business_idle_reference))

    recent_watchdog_reconnect = _is_runtime_timestamp_recent(
        last_stream_watchdog_reconnect_at,
        message_stream_watchdog_timeout,
    )
    stream_stale_now = bool(
        ws_ready
        and recent_heartbeat_ok
        and connected_for_seconds is not None
        and connected_for_seconds >= stream_watchdog_grace_period
        and business_idle_seconds is not None
        and business_idle_seconds >= message_stream_watchdog_timeout
    )

    if connection_state_value in {'connecting', 'reconnecting'}:
        message_stream_status = 'recovering'
        message_stream_ready = False
    elif connection_state_value != 'connected' or not ws_transport_ready:
        message_stream_status = 'connection_unready'
        message_stream_ready = False
    elif stream_stale_now:
        message_stream_status = 'suspected_stale'
        message_stream_ready = False
    else:
        message_stream_ready = True
        if connected_for_seconds is not None and connected_for_seconds < stream_watchdog_grace_period and actual_business_activity_at is None:
            message_stream_status = 'warming_up'
        elif (
            recent_watchdog_reconnect
            and actual_business_activity_at is not None
            and last_stream_watchdog_reconnect_at is not None
            and actual_business_activity_at > last_stream_watchdog_reconnect_at
        ):
            message_stream_status = 'recovered'
        elif actual_business_activity_at is not None:
            message_stream_status = 'healthy'
        else:
            message_stream_status = 'watching'

    business_note = (
        f"最近非心跳业务包：{_format_runtime_timestamp(actual_business_activity_at)}"
        if actual_business_activity_at is not None else
        "当前连接尚未收到非心跳业务包"
    )
    sync_note = (
        f"最近同步包：{_format_runtime_timestamp(last_sync_package_at)}"
        if last_sync_package_at is not None else
        "当前连接尚未收到同步包"
    )
    user_chat_note = (
        f"最近真实买家消息：{_format_runtime_timestamp(last_user_chat_at)}"
        if last_user_chat_at is not None else
        "当前连接尚未收到真实买家消息"
    )
    message_stream_note_parts = [business_note]
    if message_stream_status == 'suspected_stale':
        message_stream_note_parts.extend([sync_note, user_chat_note])
    elif recent_watchdog_reconnect and last_stream_watchdog_reconnect_at is not None:
        message_stream_note_parts.append(
            f"最近一次假在线重连：{_format_runtime_timestamp(last_stream_watchdog_reconnect_at)}"
        )
        if actual_business_activity_at is None:
            message_stream_note_parts.append(sync_note)
    else:
        message_stream_note_parts.append(sync_note)
    message_stream_note = ' · '.join(message_stream_note_parts)

    manual_browser_status = None
    manual_browser_reason = None
    try:
        for session in password_login_sessions.values():
            if str(session.get('account_id') or '').strip() != cleaned_cid:
                continue
            if not session.get('show_browser'):
                continue
            session_status = str(session.get('status') or '').strip()
            if session_status in {'success', 'failed', 'cancelled', 'error', 'not_found', 'forbidden'}:
                continue
            if session.get('completed_at'):
                continue
            manual_browser_status = session_status or 'processing'
            manual_browser_reason = 'active_password_refresh' if session.get('refresh_mode') else 'active_password_login'
            break
    except Exception:
        manual_browser_status = None
        manual_browser_reason = None

    vnc_relevant_token_statuses = {
        'manual_refresh_active',
        'manual_refresh_browser_stabilizing',
        'verification_pending_manual',
        'manual_verification_required',
    }
    vnc_manual_action_available = bool(
        manual_browser_status
        or token_refresh_status in vnc_relevant_token_statuses
    )

    runtime_status.update({
        'instance_exists': True,
        'running': True,
        'connection_state': connection_state_value,
        'ws_ready': ws_ready,
        'session_ready': session_ready,
        'has_current_token': token_ready,
        'message_stream_ready': message_stream_ready,
        'message_stream_status': message_stream_status,
        'message_stream_note': message_stream_note,
        'token_cached': token_cached,
        'token_refresh_status': token_refresh_status,
        'token_refresh_error_message': getattr(live_instance, 'last_token_refresh_error_message', None),
        'token_last_refreshed_at': token_refreshed_at,
        'token_last_refreshed_at_display': _format_runtime_timestamp(token_refreshed_at),
        'token_age_seconds': _get_runtime_age_seconds(token_refreshed_at),
        'session_keepalive_status': session_keepalive_status,
        'session_keepalive_display_status': session_display_status,
        'session_keepalive_display_note': session_display_note,
        'session_keepalive_error_message': getattr(live_instance, 'last_session_keepalive_error_message', None),
        'session_keepalive_at': session_keepalive_at,
        'session_keepalive_at_display': _format_runtime_timestamp(session_keepalive_at),
        'session_keepalive_age_seconds': _get_runtime_age_seconds(session_keepalive_at),
        'session_transport_ready': session_transport_ready,
        'last_heartbeat_response_at': heartbeat_response_at,
        'last_heartbeat_response_at_display': _format_runtime_timestamp(heartbeat_response_at),
        'last_heartbeat_age_seconds': _get_runtime_age_seconds(heartbeat_response_at),
        'last_heartbeat_sent_at': heartbeat_sent_at,
        'last_heartbeat_sent_at_display': _format_runtime_timestamp(heartbeat_sent_at),
        'last_heartbeat_sent_age_seconds': _get_runtime_age_seconds(heartbeat_sent_at),
        'ws_transport_ready': ws_transport_ready,
        'last_business_activity_at': actual_business_activity_at,
        'last_business_activity_at_display': _format_runtime_timestamp(actual_business_activity_at),
        'last_business_activity_age_seconds': _get_runtime_age_seconds(actual_business_activity_at),
        'last_sync_package_at': last_sync_package_at,
        'last_sync_package_at_display': _format_runtime_timestamp(last_sync_package_at),
        'last_sync_package_age_seconds': _get_runtime_age_seconds(last_sync_package_at),
        'last_user_chat_at': last_user_chat_at,
        'last_user_chat_at_display': _format_runtime_timestamp(last_user_chat_at),
        'last_user_chat_age_seconds': _get_runtime_age_seconds(last_user_chat_at),
        'last_stream_watchdog_reconnect_at': last_stream_watchdog_reconnect_at,
        'last_stream_watchdog_reconnect_at_display': _format_runtime_timestamp(last_stream_watchdog_reconnect_at),
        'last_stream_watchdog_reconnect_age_seconds': _get_runtime_age_seconds(last_stream_watchdog_reconnect_at),
        'last_message_received_at': last_message_received_at,
        'last_message_received_at_display': _format_runtime_timestamp(last_message_received_at),
        'last_message_age_seconds': _get_runtime_age_seconds(last_message_received_at),
        'last_successful_connection_at': last_successful_connection_at,
        'last_successful_connection_at_display': _format_runtime_timestamp(last_successful_connection_at),
        'state_last_changed_at': last_state_changed_at,
        'state_last_changed_at_display': _format_runtime_timestamp(last_state_changed_at),
        'cookie_refresh_enabled': getattr(live_instance, 'cookie_refresh_enabled', None),
        'manual_refresh_active': bool(XianyuLive.is_manual_refresh_active(cleaned_cid, allow_handoff_recovery=True)),
        'vnc_manual_action_available': vnc_manual_action_available,
        'manual_browser_session_status': manual_browser_status,
        'manual_browser_reason': manual_browser_reason,
    })
    return runtime_status


async def _run_live_instance_on_manager_loop(
    cookie_id: str,
    coroutine_factory: Callable[[], Awaitable[Any]],
    *,
    timeout: Optional[float] = None,
) -> Any:
    """将运行中账号实例的协程调度回 CookieManager 所属事件循环执行。"""
    manager = getattr(cookie_manager, 'manager', None)
    target_loop = getattr(manager, 'loop', None)
    if not target_loop:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")

    if hasattr(target_loop, 'is_closed') and target_loop.is_closed():
        raise HTTPException(status_code=500, detail="账号事件循环已关闭")

    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    if current_loop is target_loop:
        return await coroutine_factory()

    if not target_loop.is_running():
        raise HTTPException(status_code=500, detail="账号事件循环未运行")

    thread_future = asyncio.run_coroutine_threadsafe(coroutine_factory(), target_loop)
    wrapped_future = asyncio.wrap_future(thread_future)

    try:
        if timeout and timeout > 0:
            return await asyncio.wait_for(wrapped_future, timeout=timeout)
        return await wrapped_future
    except asyncio.TimeoutError:
        thread_future.cancel()
        raise HTTPException(status_code=504, detail="账号处理超时，请稍后重试")





@app.get("/cookies")
def list_cookies(current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:read'))):
    if cookie_manager.manager is None:
        return []

    # 获取当前用户的cookies
    user_id = current_user['user_id']
    from db_manager import db_manager
    user_cookies = db_manager.get_all_cookies(user_id)
    return list(user_cookies.keys())


@app.get("/cookies/details")
def get_cookies_details(current_user: Dict[str, Any] = Depends(require_user_or_external_scope('accounts:read'))):
    """获取所有Cookie的详细信息（包括值和状态）。

    外部 API Token 路径不返回 username 明文与 Cookie 首尾片段，只暴露账号 id、启停状态、
    备注、has_cookie_value、has_password 与运行状态等。
    """
    if cookie_manager.manager is None:
        return []

    user_cookies = _get_user_cookies_map(current_user)
    is_external = current_user.get('auth_type') == 'external_token'

    result = []
    for cookie_id, cookie_value in user_cookies.items():
        cookie_enabled = cookie_manager.manager.get_cookie_status(cookie_id)
        auto_confirm = db_manager.get_auto_confirm(cookie_id)
        auto_comment = db_manager.get_auto_comment(cookie_id)
        auto_red_flower = db_manager.get_auto_red_flower(cookie_id)
        # 获取备注信息
        cookie_details = db_manager.get_cookie_details(cookie_id)
        remark = cookie_details.get('remark', '') if cookie_details else ''
        status_note = cookie_details.get('status_note', '') if cookie_details else ''
        username = cookie_details.get('username', '') if cookie_details else ''
        has_password = bool(cookie_details.get('password')) if cookie_details else False

        result.append({
            'id': cookie_id,
            'value': '' if is_external else mask_cookie_value(cookie_value),
            'has_cookie_value': bool(cookie_value),
            'enabled': cookie_enabled,
            'auto_confirm': auto_confirm,
            'auto_comment': auto_comment,
            'auto_red_flower': auto_red_flower,
            'remark': remark,
            'status_note': status_note,
            'username': '' if is_external else username,
            'has_password': has_password,
            'pause_duration': cookie_details.get('pause_duration', 10) if cookie_details else 10,
            'runtime_status': _build_live_runtime_status(cookie_id),
        })
    return result


@app.get("/api/announcement")
def get_dashboard_announcement(current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取仪表盘公告，优先读取 GitHub 公告文件，本地文件兜底。"""
    try:
        _ = current_user['user_id']
        snapshot = _get_dashboard_announcement_payload()
        return {
            'success': True,
            'announcement': snapshot.get('current'),
            'current': snapshot.get('current'),
            'history': snapshot.get('history') or [],
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取仪表盘公告失败: {mask_sensitive_text(e)}")
        return {
            'success': False,
            'announcement': None,
            'current': None,
            'history': [],
            'message': safe_client_error("获取公告失败，请稍后重试"),
        }


@app.post("/cookies")
def add_cookie(item: CookieIn, current_user: Dict[str, Any] = Depends(get_current_user)):
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    from utils.security_helpers import is_safe_account_id

    if not is_safe_account_id(item.id, allow_cjk=True):
        raise HTTPException(
            status_code=400,
            detail="账号 ID 格式不合法，仅允许字母、数字、中文及 _ . -，且不能包含路径穿越或通配符",
        )
    try:
        # 添加cookie时绑定到当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager

        log_with_user('info', f"尝试添加Cookie: {item.id}, 当前用户ID: {user_id}, 用户名: {current_user.get('username', 'unknown')}", current_user)

        # 检查cookie是否已存在且属于其他用户
        existing_cookies = db_manager.get_all_cookies()
        if item.id in existing_cookies:
            # 检查是否属于当前用户
            user_cookies = db_manager.get_all_cookies(user_id)
            if item.id not in user_cookies:
                log_with_user('warning', f"Cookie ID冲突: {item.id} 已被其他用户使用", current_user)
                raise HTTPException(status_code=400, detail="该Cookie ID已被其他用户使用")

        # 保存到数据库时指定用户ID
        db_manager.save_cookie(item.id, item.value, user_id)

        # 添加到CookieManager，同时指定用户ID
        cookie_manager.manager.add_cookie(item.id, item.value, user_id=user_id)
        log_with_user('info', f"Cookie添加成功: {item.id}", current_user)
        return {"msg": "success"}
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"添加Cookie失败: {item.id} - {mask_sensitive_text(e)}", current_user)
        raise HTTPException(status_code=400, detail=safe_client_error("添加Cookie失败，请检查输入后重试"))


@app.put('/cookies/{cid}')
def update_cookie(cid: str, item: CookieIn, current_user: Dict[str, Any] = Depends(get_current_user)):
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail='CookieManager 未就绪')
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        # 获取旧的 cookie 值，用于判断是否需要重启任务
        old_cookie_details = db_manager.get_cookie_details(cid)
        old_cookie_value = old_cookie_details.get('value') if old_cookie_details else None

        # 使用 update_cookie_account_info 更新（只更新cookie值，不覆盖其他字段）
        success = db_manager.update_cookie_account_info(cid, cookie_value=item.value)
        
        if not success:
            raise HTTPException(status_code=400, detail="更新Cookie失败")
        
        # 只有当 cookie 值真的发生变化时才重启任务
        if item.value != old_cookie_value:
            logger.info(f"Cookie值已变化，重启任务: {cid}")
            cookie_manager.manager.update_cookie(cid, item.value, save_to_db=False)
        else:
            logger.info(f"Cookie值未变化，无需重启任务: {cid}")
        
        return {'msg': 'updated'}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"更新Cookie失败: {cid} - {mask_sensitive_text(e)}")
        raise HTTPException(status_code=400, detail=safe_client_error("更新Cookie失败，请稍后重试"))


class CookieAccountInfo(BaseModel):
    """账号信息更新模型"""
    value: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    show_browser: Optional[bool] = None


@app.post("/cookie/{cid}/account-info")
def update_cookie_account_info(cid: str, info: CookieAccountInfo, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新账号信息（Cookie、用户名、密码、显示浏览器设置）"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail='CookieManager 未就绪')
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        # 获取旧的 cookie 值，用于判断是否需要重启任务
        old_cookie_details = db_manager.get_cookie_details(cid)
        old_cookie_value = old_cookie_details.get('value') if old_cookie_details else None
        
        # 更新数据库
        success = db_manager.update_cookie_account_info(
            cid, 
            cookie_value=info.value,
            username=info.username,
            password=info.password,
            show_browser=info.show_browser
        )
        
        if not success:
            raise HTTPException(status_code=400, detail="更新账号信息失败")
        
        # 只有当 cookie 值真的发生变化时才重启任务
        if info.value is not None and info.value != old_cookie_value:
            logger.info(f"Cookie值已变化，重启任务: {cid}")
            cookie_manager.manager.update_cookie(cid, info.value, save_to_db=False)
        else:
            logger.info(f"Cookie值未变化，无需重启任务: {cid}")
        
        return {'msg': 'updated', 'success': True}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"更新账号信息失败: {mask_sensitive_text(e)}")
        raise HTTPException(status_code=400, detail=safe_client_error("更新账号信息失败，请稍后重试"))


@app.get("/cookie/{cid}/details")
def get_cookie_account_details(cid: str, include_secrets: bool = False, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取账号详细信息（包括用户名、密码、显示浏览器设置）"""
    try:
        cid = _ensure_cookie_access(cid, current_user)

        # 获取详细信息
        details = db_manager.get_cookie_details(cid)
        
        if not details:
            raise HTTPException(status_code=404, detail="账号不存在")

        runtime_status = _build_live_runtime_status(cid)

        if not include_secrets:
            details = {
                **details,
                'value': mask_cookie_value(details.get('value')),
                'password': mask_secret_value(details.get('password')),
                'proxy_pass': mask_secret_value(details.get('proxy_pass')),
                'has_cookie_value': bool(details.get('value')),
                'has_password': bool(details.get('password')),
                'has_proxy_pass': bool(details.get('proxy_pass')),
                'runtime_status': runtime_status,
            }
        else:
            details = {
                **details,
                'runtime_status': runtime_status,
            }
        
        return details
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取账号详情失败: {mask_sensitive_text(e)}")
        raise HTTPException(status_code=400, detail=safe_client_error("获取账号详情失败，请稍后重试"))


@app.get("/cookies/{cid}/runtime-status")
def get_cookie_runtime_status(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取账号运行态状态，便于排查保活/连接问题。"""
    try:
        cid = _ensure_cookie_access(cid, current_user)
        return {
            'cookie_id': cid,
            'runtime_status': _build_live_runtime_status(cid),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取账号运行态失败: {cid} - {mask_sensitive_text(e)}")
        raise HTTPException(status_code=400, detail=safe_client_error("获取账号运行态失败，请稍后重试"))


@app.get("/cookies/{cid}/conversations/{conversation_id}/history")
async def get_conversation_history(
    cid: str,
    conversation_id: str,
    page_size: int = 20,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """获取指定会话的历史消息。"""
    try:
        cid = _ensure_cookie_access(cid, current_user)
        normalized_conversation_id = str(conversation_id or '').strip().split('@')[0]
        if not normalized_conversation_id:
            raise HTTPException(status_code=400, detail="缺少会话ID")

        normalized_page_size = max(1, min(int(page_size or 20), 100))

        from XianyuAutoAsync import XianyuLive
        live_instance = XianyuLive.get_instance(cid)
        if not live_instance:
            raise HTTPException(status_code=400, detail="账号未启动，暂无法查询历史消息")

        log_with_user(
            'info',
            f"开始查询账号 {cid} 会话 {normalized_conversation_id} 的历史消息，page_size={normalized_page_size}",
            current_user
        )
        history_messages = await _run_live_instance_on_manager_loop(
            cid,
            lambda: live_instance.list_all_conversations(
                normalized_conversation_id,
                page_size=normalized_page_size,
            ),
            timeout=60,
        )
        return {
            'success': True,
            'cookie_id': cid,
            'conversation_id': normalized_conversation_id,
            'page_size': normalized_page_size,
            'count': len(history_messages),
            'messages': history_messages,
            'runtime_status': _build_live_runtime_status(cid),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取历史消息失败: {cid}/{conversation_id} - {mask_sensitive_text(e)}")
        raise HTTPException(status_code=400, detail=safe_client_error("获取历史消息失败，请稍后重试"))


@app.post("/cookies/{cid}/session-keepalive")
async def trigger_session_keepalive(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """手动触发一次轻量会话保活。"""
    try:
        cid = _ensure_cookie_access(cid, current_user)

        from XianyuAutoAsync import XianyuLive
        live_instance = XianyuLive.get_instance(cid)
        if not live_instance:
            try:
                live_instance = getattr(cookie_manager.manager, 'live_instances', {}).get(cid) if cookie_manager.manager else None
            except Exception:
                live_instance = None

        log_with_user('info', f"手动触发账号 {cid} 的轻量会话保活", current_user)
        batch_id = f"manual_keepalive_{uuid.uuid4()}"
        used_temporary_instance = False

        if live_instance:
            keepalive_ok = await _run_live_instance_on_manager_loop(
                cid,
                lambda: live_instance.keep_session_alive(),
                timeout=40,
            )
        else:
            # 账号刚完成扫码/手动刷新、或旧误暂停导致主任务尚未恢复时，仍允许用数据库中的
            # 最新 Cookie 做一次 one-shot 轻保活；普通扫码登录不应因为“实例未注册”而无法验证会话。
            cookie_value = db_manager.get_cookie(cid)
            if not cookie_value:
                raise HTTPException(status_code=400, detail="账号Cookie不存在，暂无法执行轻量保活")

            async def _run_temporary_keepalive():
                temp_live = XianyuLive(cookie_value, cookie_id=cid, register_instance=False)
                try:
                    return await temp_live.keep_session_alive()
                finally:
                    try:
                        await temp_live.close_session()
                    except Exception as close_e:
                        logger.warning(f"临时轻量保活关闭会话失败: {cid} - {mask_sensitive_text(close_e)}")

            keepalive_ok = await _run_live_instance_on_manager_loop(
                cid,
                _run_temporary_keepalive,
                timeout=40,
            )
            used_temporary_instance = True

        runtime_status = _build_live_runtime_status(cid)
        message = '轻量会话保活成功' if keepalive_ok else '轻量会话保活失败'
        db_manager.add_scheduled_task_log(
            batch_id=batch_id,
            task_type='login_renew',
            cookie_id=cid,
            object_id='session_keepalive',
            status='success' if keepalive_ok else 'failed',
            message=message,
            raw_response={
                'runtime_status': runtime_status,
                'temporary_instance': used_temporary_instance,
            },
        )
        return {
            'success': keepalive_ok,
            'cookie_id': cid,
            'message': message,
            'runtime_status': runtime_status,
            'temporary_instance': used_temporary_instance,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"手动轻量保活失败: {cid} - {mask_sensitive_text(e)}")
        try:
            db_manager.add_scheduled_task_log(
                batch_id=f"manual_keepalive_{uuid.uuid4()}",
                task_type='login_renew',
                cookie_id=cid,
                object_id='session_keepalive',
                status='failed',
                message=f"手动轻量保活失败: {str(e)}",
            )
        except Exception:
            pass
        raise HTTPException(status_code=400, detail=safe_client_error("手动轻量保活失败，请稍后重试"))


# ========================= 代理配置相关接口 =========================

class ProxyConfig(BaseModel):
    """代理配置模型"""
    proxy_type: Optional[str] = 'none'  # none/http/https/socks5
    proxy_host: Optional[str] = ''
    proxy_port: Optional[int] = 0
    proxy_user: Optional[str] = ''
    proxy_pass: Optional[str] = ''


@app.get("/cookie/{cid}/proxy")
def get_cookie_proxy_config(cid: str, include_secret: bool = False, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取账号的代理配置"""
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        # 获取代理配置
        proxy_config = db_manager.get_cookie_proxy_config(cid)

        if not include_secret:
            proxy_config = {
                **proxy_config,
                'proxy_pass': mask_secret_value(proxy_config.get('proxy_pass')),
                'has_proxy_pass': bool(proxy_config.get('proxy_pass')),
            }
        
        return {
            'success': True,
            'data': proxy_config
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取代理配置失败: {mask_sensitive_text(e)}")
        raise HTTPException(status_code=400, detail=safe_client_error("获取代理配置失败，请稍后重试"))


@app.post("/cookie/{cid}/proxy")
def update_cookie_proxy_config(cid: str, config: ProxyConfig, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新账号的代理配置"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail='CookieManager 未就绪')
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        # 验证代理类型
        valid_proxy_types = ['none', 'http', 'https', 'socks5']
        if config.proxy_type not in valid_proxy_types:
            raise HTTPException(status_code=400, detail=f"无效的代理类型，支持的类型: {', '.join(valid_proxy_types)}")

        # 如果设置了代理类型（非none），验证必要字段
        if config.proxy_type != 'none':
            if not config.proxy_host:
                raise HTTPException(status_code=400, detail="代理地址不能为空")
            if not config.proxy_port or config.proxy_port <= 0:
                raise HTTPException(status_code=400, detail="代理端口无效")

        # 更新数据库
        success = db_manager.update_cookie_proxy_config(
            cid,
            proxy_type=config.proxy_type,
            proxy_host=config.proxy_host,
            proxy_port=config.proxy_port,
            proxy_user=config.proxy_user,
            proxy_pass=config.proxy_pass
        )
        
        if not success:
            raise HTTPException(status_code=400, detail="更新代理配置失败")
        
        # 重启账号任务以应用新的代理配置
        logger.info(f"代理配置已更新，重启账号任务: {cid}")
        cookie_value = user_cookies.get(cid)
        if cookie_value:
            cookie_manager.manager.update_cookie(cid, cookie_value, save_to_db=False)
        
        return {
            'success': True,
            'msg': '代理配置已更新，账号任务已重启'
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"更新代理配置失败: {mask_sensitive_text(e)}")
        raise HTTPException(status_code=400, detail=safe_client_error("更新代理配置失败，请稍后重试"))


# ========================= 账号密码登录相关接口 =========================

def _new_risk_log_session_id(prefix: str = 'risk') -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def _build_risk_event_meta(base: Optional[Dict[str, Any]] = None, **extra_fields) -> Optional[Dict[str, Any]]:
    payload: Dict[str, Any] = {}
    if isinstance(base, dict):
        payload.update({key: value for key, value in base.items() if value is not None})
    payload.update({key: value for key, value in extra_fields.items() if value is not None})
    return payload or None


def _is_password_login_verification_timeout_message(message: str) -> bool:
    normalized = str(message or '').strip()
    if not normalized:
        return False

    if ('超时' in normalized or '失效' in normalized) and '重新发起验证' in normalized:
        return True

    timeout_markers = (
        '验证超时',
        '二维码已失效',
        '请重新扫码',
    )
    return any(marker in normalized for marker in timeout_markers)


def _derive_password_login_verification_failure_result_code(error_message: str) -> str:
    normalized = str(error_message or '').strip()
    if '二维码' in normalized:
        return 'qr_verify_timed_out' if _is_password_login_verification_timeout_message(normalized) else 'qr_verify_failed'
    if '人脸' in normalized:
        return 'face_verify_timed_out' if _is_password_login_verification_timeout_message(normalized) else 'face_verify_failed'
    if '短信' in normalized:
        return 'sms_verify_timed_out' if _is_password_login_verification_timeout_message(normalized) else 'sms_verify_failed'
    return 'verification_timed_out' if _is_password_login_verification_timeout_message(normalized) else 'verification_failed'


def _update_session_risk_log(
    session_id: str,
    status: str,
    processing_result: str = None,
    error_message: str = None,
    result_code: str = None,
    event_meta: Optional[Dict[str, Any]] = None,
):
    """更新登录会话关联的风控日志状态"""
    try:
        session = password_login_sessions.get(session_id)
        if not session:
            return
        log_id = session.get('risk_control_log_id')
        if not log_id:
            return

        risk_session_id = session.get('risk_session_id') or session_id
        duration_ms = None
        started_at = session.get('timestamp')
        if started_at:
            duration_ms = max(0, int((time.time() - float(started_at)) * 1000))

        if not result_code:
            refresh_mode = bool(session.get('refresh_mode'))
            if status == 'success':
                result_code = 'manual_cookie_refresh_success' if refresh_mode else 'password_login_success'
            elif status == 'failed':
                result_code = 'manual_cookie_refresh_failed' if refresh_mode else 'password_login_failed'

        merged_meta = _build_risk_event_meta(
            {
                'account_id': session.get('account_id'),
                'show_browser': session.get('show_browser'),
                'refresh_mode': bool(session.get('refresh_mode')),
            },
            **(event_meta or {}),
        )

        db_manager.update_risk_control_log(
            log_id=log_id,
            session_id=risk_session_id,
            processing_status=status,
            processing_result=processing_result,
            error_message=error_message,
            result_code=result_code,
            event_meta=merged_meta,
            duration_ms=duration_ms,
        )
    except Exception as e:
        logger.error(f"更新风控日志状态失败: {e}")


def _close_password_login_pending_verification_risk_logs(
    session_id: str,
    status: str,
    error_message: str = None,
    processing_result: str = None,
    result_code: str = None,
    event_meta: Optional[Dict[str, Any]] = None,
) -> int:
    """收口同一账密登录链路下遗留的 processing 验证风控日志。"""
    try:
        session = password_login_sessions.get(session_id)
        if not session:
            return 0

        risk_session_id = session.get('risk_session_id') or session_id
        if not risk_session_id:
            return 0

        with db_manager.lock:
            cursor = db_manager.conn.cursor()
            cursor.execute(
                '''
                SELECT id
                FROM risk_control_logs
                WHERE session_id = ?
                  AND processing_status = 'processing'
                  AND event_type IN ('qr_verify', 'face_verify', 'sms_verify', 'unknown')
                ORDER BY id ASC
                ''',
                (risk_session_id,)
            )
            pending_rows = cursor.fetchall() or []

        if not pending_rows:
            return 0

        duration_ms = None
        started_at = session.get('timestamp')
        if started_at:
            duration_ms = max(0, int((time.time() - float(started_at)) * 1000))

        processing_status = 'success' if str(status or '').strip().lower() == 'success' else 'failed'
        if result_code:
            resolved_result_code = result_code
        elif processing_status == 'success':
            resolved_result_code = 'manual_cookie_refresh_verification_completed' if session.get('refresh_mode') else 'password_login_verification_completed'
        else:
            resolved_result_code = _derive_password_login_verification_failure_result_code(error_message)

        if processing_result is None:
            if processing_status == 'success':
                processing_result = '人工验证已完成，登录流程已成功收尾'
            else:
                processing_result = error_message or '验证流程已结束'

        merged_meta = _build_risk_event_meta(
            {
                'account_id': session.get('account_id'),
                'show_browser': session.get('show_browser'),
                'refresh_mode': bool(session.get('refresh_mode')),
            },
            **(event_meta or {}),
        )

        updated_count = 0
        for row in pending_rows:
            log_id = row[0] if isinstance(row, (tuple, list)) else row
            if not log_id:
                continue
            updated = db_manager.update_risk_control_log(
                log_id=log_id,
                processing_result=processing_result,
                processing_status=processing_status,
                error_message=error_message,
                session_id=risk_session_id,
                trigger_scene='manual_password_refresh' if session.get('refresh_mode') else 'password_login',
                result_code=resolved_result_code,
                event_meta=merged_meta,
                duration_ms=duration_ms,
            )
            if updated:
                updated_count += 1

        return updated_count
    except Exception as e:
        logger.error(f"收口待处理验证风控日志失败: {e}")
        return 0


def _set_password_login_session_status(session_id: str, status: str, **fields):
    session = password_login_sessions.get(session_id)
    if not session:
        return False

    current_status = str(session.get('status') or '').strip().lower()
    next_status = str(status or '').strip().lower()
    if current_status in PASSWORD_LOGIN_TERMINAL_STATUSES and next_status != current_status:
        logger.info(
            f"忽略密码登录会话终态回退: session_id={session_id}, current_status={current_status}, next_status={next_status}"
        )
        return False

    session['status'] = status
    session.update(fields)

    if next_status == 'success':
        session['error'] = None
        session['verification_url'] = None
        session['screenshot_path'] = None
        session['qr_code_url'] = None
        session['verification_type'] = None

    if next_status in PASSWORD_LOGIN_TERMINAL_STATUSES:
        session['completed_at'] = time.time()
    else:
        session['completed_at'] = None

    return True


def _finalize_password_login_session_failure(
    session_id: str,
    error_message: str,
    *,
    result_code: str = None,
    event_meta: Optional[Dict[str, Any]] = None,
) -> bool:
    session = password_login_sessions.get(session_id)
    if not session:
        return False

    extra_fields: Dict[str, Any] = {}
    if _is_password_login_verification_timeout_message(error_message):
        extra_fields.update(
            verification_url=None,
            screenshot_path=None,
            qr_code_url=None,
            verification_type=None,
        )

    _set_password_login_session_status(
        session_id,
        'failed',
        error=error_message,
        **extra_fields,
    )
    _update_session_risk_log(
        session_id,
        'failed',
        error_message=(error_message or '')[:200],
        result_code=result_code,
        event_meta=event_meta,
    )
    _close_password_login_pending_verification_risk_logs(
        session_id,
        'failed',
        error_message=error_message,
        event_meta=event_meta,
    )
    return True


def _get_latest_password_login_session_for_account(
    account_id: str,
    user_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    target_account_id = str(account_id)
    matched_sessions = []

    for sid, session in password_login_sessions.items():
        if str(session.get('account_id')) != target_account_id:
            continue
        if user_id is not None and session.get('user_id') != user_id:
            continue
        matched_sessions.append((sid, session))

    if not matched_sessions:
        return None

    best_sid, best = max(
        matched_sessions,
        key=lambda pair: (
            float(pair[1].get('timestamp') or 0),
            float(pair[1].get('completed_at') or 0),
        ),
    )
    return {**best, 'session_id': best_sid}


def _is_timed_out_verification_risk_log(log: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(log, dict):
        return False

    result_code = str(log.get('result_code') or '').strip().lower()
    if result_code == 'verification_timed_out' or result_code.endswith('_timed_out'):
        return True

    for field in ('error_message', 'processing_result', 'event_description'):
        if _is_password_login_verification_timeout_message(log.get(field)):
            return True

    return False


def _get_latest_verification_risk_log_for_account(account_id: str) -> Optional[Dict[str, Any]]:
    verification_event_types = {'qr_verify', 'face_verify', 'sms_verify', 'unknown'}
    logs = db_manager.get_risk_control_logs(cookie_id=str(account_id), limit=20)
    for log in logs:
        if str(log.get('event_type') or '').strip() in verification_event_types:
            return log
    return None


def _get_latest_risk_log_epoch_for_account(account_id: str) -> Optional[float]:
    """返回该账号最近一次风控事件（任意类型，含 slider_captcha）的时间戳(epoch秒)。

    用于判断历史验证截图是否已过期：只要有比截图更新的风控事件，
    就说明当前的问题不是那次截图对应的验证（如滑块被风控硬拒时不产生新截图），
    此时不应把旧截图当成待处理验证展示。

    注意：风控日志的 created_at/updated_at 由 SQLite CURRENT_TIMESTAMP 写入（UTC），
    必须用 parse_db_timestamp 按 UTC 解析，否则 Asia/Shanghai 部署会有 8 小时偏差。
    """
    from utils.time_utils import parse_db_timestamp
    logs = db_manager.get_risk_control_logs(cookie_id=str(account_id), limit=5)
    latest = None
    for log in logs:
        raw = log.get('updated_at') or log.get('created_at')
        parsed = parse_db_timestamp(raw)
        if parsed is None:
            continue
        ts = parsed.timestamp()  # parse_db_timestamp 返回 UTC aware datetime，timestamp() 即正确 epoch
        if latest is None or ts > latest:
            latest = ts
    return latest


# 风控事件晚于截图多少秒即判定截图过期（留 60 秒容差，避免同一验证内的时序抖动误判）
_SCREENSHOT_STALE_GAP_SECONDS = 60


def _evaluate_screenshot_freshness(latest_file: str, latest_risk_epoch: Optional[float]) -> Tuple[str, Optional[str]]:
    """判断 glob 到的历史截图是否仍应展示。抽成纯函数便于单测。

    Returns (status, message):
      - ('ok', None)           截图有效，可展示
      - ('stale', msg)         有更新的风控事件，截图已过期
      - ('unavailable', msg)   截图 mtime 读取失败（文件被并发删除等），不可用
    """
    if latest_risk_epoch is None:
        return ('ok', None)
    try:
        screenshot_mtime = os.path.getmtime(latest_file)
    except OSError:
        # 不能默认 0，否则任何近期风控都会把它误判为"过期"；明确报"不可用"
        return ('unavailable', '验证截图读取失败或已被清理，请重新发起验证')
    if latest_risk_epoch > screenshot_mtime + _SCREENSHOT_STALE_GAP_SECONDS:
        return ('stale', '当前没有待处理的验证截图（最近一次风控可能是滑块/Token刷新，已自动处理或需等待风控冷却）')
    return ('ok', None)


def _build_face_verification_screenshot_info(account_id: str, file_path: str) -> Dict[str, Any]:
    from datetime import datetime

    normalized_path = str(file_path or '').replace('\\', '/')
    filename = os.path.basename(normalized_path)
    stat = os.stat(normalized_path)
    return {
        'filename': filename,
        'account_id': account_id,
        'path': f'/static/uploads/images/{filename}',
        'size': stat.st_size,
        'created_time': stat.st_ctime,
        'created_time_str': datetime.fromtimestamp(stat.st_ctime).strftime('%Y-%m-%d %H:%M:%S')
    }


def _set_manual_cookie_import_session_status(session_id: str, status: str, **fields):
    session = manual_cookie_import_sessions.get(session_id)
    if not session:
        return

    session['status'] = status
    session.update(fields)

    if status in {'success', 'failed'}:
        session['completed_at'] = time.time()
    else:
        session['completed_at'] = None


def _empty_slider_session_stats() -> Dict[str, Any]:
    return {
        'has_data': False,
        'total_sessions': 0,
        'total_attempts': 0,
        'success_count': 0,
        'failure_count': 0,
        'processing_count': 0,
        'completed_sessions': 0,
        'success_rate': 0.0,
        'recent_success': None,
        'recent_failure': None,
        'accounts_with_sessions': 0,
        'accounts_with_failures': 0,
        'stats_mode': 'session',
        'summary_text': '暂无滑块验证记录',
        'selected_range': 'all',
        'range_label': '所有',
    }

async def _execute_password_login(session_id: str, account_id: str, account: str, password: str, show_browser: bool, user_id: int, current_user: Dict[str, Any]):
    """后台执行账号密码登录任务"""
    manual_refresh_acquired = False
    manual_refresh_owner = f"password_login:{session_id}"
    auth_recovery_owner = f"manual_password_login:{session_id}"
    auth_recovery_acquired = False
    login_thread_started = False
    manual_refresh_preflight_timeout = 45.0
    request_loop = asyncio.get_running_loop()
    try:
        log_with_user('info', f"开始执行账号密码登录任务: {session_id}, 账号: {account_id}", current_user)

        from XianyuAutoAsync import XianyuLive

        is_refresh_mode = password_login_sessions.get(session_id, {}).get('refresh_mode', False)
        auth_session_state = XianyuLive.begin_auth_recovery_session(
            account_id,
            auth_recovery_owner,
            mode='manual_cookie_refresh' if is_refresh_mode else 'manual_password_login',
            source=manual_refresh_owner,
            force_replace=False,
        )
        auth_recovery_acquired = auth_session_state.get('started', False)
        if auth_session_state.get('already_active'):
            active_owner = auth_session_state.get('active_owner', 'unknown')
            _set_password_login_session_status(
                session_id,
                'failed',
                error=f'该账号已有认证恢复流程进行中，请先完成当前验证或稍后再试（owner={active_owner}）'
            )
            _update_session_risk_log(session_id, 'failed', error_message=f'认证恢复流程进行中: {active_owner}')
            log_with_user('warning', f"账号已有认证恢复流程在执行，拒绝重复触发: {account_id}, owner={active_owner}", current_user)
            return

        if is_refresh_mode:
            manual_refresh_state = XianyuLive.begin_manual_refresh(account_id, source=manual_refresh_owner)
            manual_refresh_acquired = manual_refresh_state.get('started', False)
            if manual_refresh_state.get('already_active'):
                _set_password_login_session_status(
                    session_id,
                    'failed',
                    error='该账号正在执行手动刷新，请稍候再试'
                )
                _update_session_risk_log(session_id, 'failed', error_message='账号正在执行手动刷新')
                log_with_user('warning', f"账号已存在手动刷新任务，拒绝重复触发: {account_id}", current_user)
                return
        
        # 导入 XianyuSliderStealth
        from utils.xianyu_slider_stealth import XianyuSliderStealth
        import base64
        import io
        
        # 创建 XianyuSliderStealth 实例
        existing_cookie_info = db_manager.get_cookie_details(account_id) or {}
        proxy_config = db_manager.get_cookie_proxy_config(account_id)
        slider_instance = XianyuSliderStealth(
            user_id=account_id,
            enable_learning=True,
            headless=not show_browser,
            initial_cookies=existing_cookie_info.get('value', ''),
            proxy=proxy_config,
        )
        slider_instance.risk_session_id = password_login_sessions.get(session_id, {}).get('risk_session_id') or session_id
        slider_instance.risk_trigger_scene = 'manual_password_refresh' if is_refresh_mode else 'password_login'
        
        # 更新会话信息
        password_login_sessions[session_id]['slider_instance'] = slider_instance
        
        # 定义通知回调函数，用于检测到验证时返回验证链接或截图（同步函数）
        def notification_callback(
            message: str,
            screenshot_path: str = None,
            verification_url: str = None,
            screenshot_path_new: str = None,
            verification_type: str = None,
        ):
            """账号验证通知回调（同步）
            
            Args:
                message: 通知消息
                screenshot_path: 旧版截图路径（兼容参数）
                verification_url: 验证链接
                screenshot_path_new: 新版截图路径（新参数，优先使用）
                verification_type: 验证类型
            """
            try:
                # 优先使用新的截图路径参数
                actual_screenshot_path = screenshot_path_new if screenshot_path_new else screenshot_path
                verification_type_label = resolve_verification_type_label(
                    verification_type,
                    message,
                    verification_url,
                )

                if _is_password_login_verification_timeout_message(message):
                    _finalize_password_login_session_failure(session_id, message)
                    log_with_user('warning', f"密码登录会话检测到失效验证页，直接标记失败: {session_id}", current_user)
                    return
                
                # 优先使用截图路径，如果没有截图则使用验证链接
                if actual_screenshot_path and os.path.exists(actual_screenshot_path):
                    # 更新会话状态，保存截图路径
                    _set_password_login_session_status(
                        session_id,
                        'verification_required',
                        screenshot_path=actual_screenshot_path,
                        verification_url=None,
                        qr_code_url=None,
                        verification_type=verification_type_label,
                    )
                    log_with_user('info', f"账号验证截图已保存: {session_id}, 路径: {actual_screenshot_path}", current_user)
                    
                    # 发送通知到用户配置的渠道
                    def send_face_verification_notification():
                        """在后台线程中发送账号验证通知"""
                        try:
                            log_with_user('info', f"开始尝试发送账号验证通知: {account_id}", current_user)
                            notification_message = build_face_verify_notification(
                                account_id=account_id,
                                time_text=time.strftime('%Y-%m-%d %H:%M:%S'),
                                verification_type=verification_type_label,
                                verification_url=verification_url or '',
                                error_message=message,
                                has_screenshot=True,
                            )
                            notification_sent = dispatch_account_notifications_sync(
                                account_id,
                                notification_message,
                                title='闲鱼账号需要验证',
                                notification_type='face_verify',
                                attachment_path=actual_screenshot_path,
                            )
                            if notification_sent:
                                log_with_user('info', f"✅ 已发送账号验证通知: {account_id}", current_user)
                            else:
                                log_with_user('warning', f"账号验证通知未发送成功: {account_id}", current_user)
                        except Exception as notify_err:
                            log_with_user('error', f"发送账号验证通知时出错: {str(notify_err)}", current_user)
                            import traceback
                            log_with_user('error', f"通知错误详情: {traceback.format_exc()}", current_user)
                    
                    # 在后台线程中发送通知，避免阻塞登录流程
                    import threading
                    notification_thread = threading.Thread(target=send_face_verification_notification)
                    notification_thread.daemon = True
                    notification_thread.start()
                    log_with_user('info', f"已启动账号验证通知发送线程: {account_id}", current_user)
                elif verification_url:
                    # 如果没有截图，使用验证链接（兼容旧版本）
                    _set_password_login_session_status(
                        session_id,
                        'verification_required',
                        verification_url=verification_url,
                        screenshot_path=None,
                        qr_code_url=None,
                        verification_type=verification_type_label,
                    )
                    log_with_user('info', f"账号验证链接已保存: {session_id}, URL: {verification_url}", current_user)
                    
                    # 发送通知到用户配置的渠道
                    def send_face_verification_notification():
                        """在后台线程中发送账号验证通知"""
                        try:
                            log_with_user('info', f"开始尝试发送账号验证通知: {account_id}", current_user)
                            notification_message = build_face_verify_notification(
                                account_id=account_id,
                                time_text=time.strftime('%Y-%m-%d %H:%M:%S'),
                                verification_type=verification_type_label,
                                verification_url=verification_url or '无',
                                error_message=message,
                                has_screenshot=False,
                            )
                            notification_sent = dispatch_account_notifications_sync(
                                account_id,
                                notification_message,
                                title='闲鱼账号需要验证',
                                notification_type='face_verify',
                            )
                            if notification_sent:
                                log_with_user('info', f"✅ 已发送账号验证通知: {account_id}", current_user)
                            else:
                                log_with_user('warning', f"账号验证通知未发送成功: {account_id}", current_user)
                        except Exception as notify_err:
                            log_with_user('error', f"发送账号验证通知时出错: {str(notify_err)}", current_user)
                            import traceback
                            log_with_user('error', f"通知错误详情: {traceback.format_exc()}", current_user)
                    
                    # 在后台线程中发送通知，避免阻塞登录流程
                    import threading
                    notification_thread = threading.Thread(target=send_face_verification_notification)
                    notification_thread.daemon = True
                    notification_thread.start()
                    log_with_user('info', f"已启动账号验证通知发送线程: {account_id}", current_user)
            except Exception as e:
                log_with_user('error', f"处理账号验证通知失败: {str(e)}", current_user)
        
        # 调用登录方法（同步方法，需要在后台线程中执行）
        import threading

        def run_login():
            import asyncio  # 在函数开头导入，避免后续局部import导致UnboundLocalError
            from db_manager import db_manager  # 在函数开头导入，避免作用域问题
            from XianyuAutoAsync import XianyuLive
            try:
                cookies_dict = slider_instance.login_with_password_playwright(
                    account=account,
                    password=password,
                    show_browser=show_browser,
                    notification_callback=notification_callback,
                    force_clean_context=is_refresh_mode
                )
                
                if cookies_dict is None:
                    failure_message = slider_instance.last_login_error or '登录失败，请检查账号密码是否正确'
                    _finalize_password_login_session_failure(session_id, failure_message)
                    log_with_user('error', f"账号密码登录失败: {account_id}, 错误: {failure_message}", current_user)
                    return
                
                log_with_user('info', f"账号密码登录成功，获取到 {len(cookies_dict)} 个Cookie字段: {account_id}", current_user)
                
                # 检查是否已存在相同账号ID的Cookie
                existing_cookies = db_manager.get_all_cookies(user_id)
                is_new_account = account_id not in existing_cookies
                existing_cookie_value = existing_cookies.get(account_id, '') if not is_new_account else ''
                existing_cookie_dict = trans_cookies(existing_cookie_value) if existing_cookie_value else {}

                merge_result = XianyuLive.protected_merge_cookie_dicts(existing_cookie_dict, cookies_dict)
                if merge_result['incoming_missing_protected_fields']:
                    log_with_user(
                        'warning',
                        f"密码登录返回的Cookie快照缺少关键字段，将进行保护性合并: {', '.join(merge_result['incoming_missing_protected_fields'])}",
                        current_user
                    )
                if merge_result['preserved_protected_fields']:
                    log_with_user(
                        'warning',
                        f"密码登录保护性保留旧关键字段: {', '.join(merge_result['preserved_protected_fields'])}",
                        current_user
                    )
                if merge_result['account_switched']:
                    log_with_user('warning', f"检测到unb变化，按账号切换处理: {account_id}", current_user)

                merged_cookies_dict = merge_result['merged_cookies_dict']
                log_with_user(
                    'info',
                    f"manual_login_protected_merge incoming_count={merge_result.get('incoming_count', len(cookies_dict))} "
                    f"existing_count={merge_result.get('existing_count', len(existing_cookie_dict))} "
                    f"merged_count={merge_result.get('merged_count', len(merged_cookies_dict))} "
                    f"protected_preserved_fields={merge_result.get('preserved_protected_fields') or []} "
                    f"would_remove_fields={merge_result.get('would_remove_fields') or []} "
                    f"account_switched={merge_result.get('account_switched', False)}",
                    current_user
                )
                cookies_str = '; '.join([f"{k}={v}" for k, v in merged_cookies_dict.items()])

                if merge_result['missing_required_fields']:
                    missing_fields_text = ', '.join(merge_result['missing_required_fields'])
                    error_message = f"登录成功但Cookie核心字段仍缺失，未覆盖旧Cookie: {missing_fields_text}"
                    log_with_user('error', f"{error_message}: {account_id}", current_user)
                    _finalize_password_login_session_failure(
                        session_id,
                        error_message,
                        result_code='password_login_cookie_incomplete',
                        event_meta={
                            'missing_required_fields': merge_result['missing_required_fields'],
                            'incoming_missing_protected_fields': merge_result['incoming_missing_protected_fields'],
                            'preserved_protected_fields': merge_result['preserved_protected_fields'],
                        },
                    )
                    return

                if not is_refresh_mode:
                    try:
                        soft_preflight_timeout = max(
                            8.0,
                            min(float(RISK_CONTROL.get('soft_auth_token_preflight_timeout_seconds', 5.0) or 5.0) + 3.0, 18.0)
                        )
                        log_with_user('info', f"密码登录成功后开始轻量Token软预检（失败不阻断原流程）: {account_id}", current_user)
                        temp_preflight_xianyu = XianyuLive(
                            cookies_str=cookies_str,
                            cookie_id=account_id,
                            user_id=user_id,
                            register_instance=False,
                        )
                        soft_preflight_future = asyncio.run_coroutine_threadsafe(
                            temp_preflight_xianyu.soft_preflight_token_after_auth(
                                cookies_str,
                                source='password_login',
                                proxy=proxy_config,
                            ),
                            request_loop,
                        )
                        try:
                            soft_preflight_result = soft_preflight_future.result(timeout=soft_preflight_timeout)
                            log_with_user(
                                'info',
                                f"密码登录轻量Token软预检完成: {account_id}, status={soft_preflight_result.get('status')}, token_cached={soft_preflight_result.get('token_cached')}",
                                current_user,
                            )
                        except concurrent.futures.TimeoutError:
                            soft_preflight_future.cancel()
                            log_with_user('warning', f"密码登录轻量Token软预检超时，不阻断保存与启动任务: {account_id}", current_user)
                    except Exception as soft_preflight_err:
                        log_with_user(
                            'warning',
                            f"密码登录轻量Token软预检失败，不阻断保存与启动任务: {account_id}, 错误: {str(soft_preflight_err)}",
                            current_user,
                        )

                if is_refresh_mode:
                    try:
                        log_with_user('info', f"刷新模式开始执行Token预检，确认新实例可直接恢复: {account_id}", current_user)
                        XianyuLive.mark_manual_refresh_handoff(account_id, source=manual_refresh_owner)
                        temp_xianyu = XianyuLive(
                            cookies_str=cookies_str,
                            cookie_id=account_id,
                            user_id=user_id,
                            register_instance=False,
                        )
                        preflight_future = asyncio.run_coroutine_threadsafe(
                            temp_xianyu.preflight_token_after_manual_refresh(),
                            request_loop,
                        )
                        try:
                            preflight_future.result(timeout=manual_refresh_preflight_timeout)
                        except concurrent.futures.TimeoutError as timeout_err:
                            preflight_future.cancel()
                            raise TimeoutError(
                                f"手动刷新后的Token预检在 {manual_refresh_preflight_timeout:.0f} 秒内未完成"
                            ) from timeout_err
                        cookies_str = temp_xianyu.cookies_str
                        merged_cookies_dict = trans_cookies(cookies_str)
                        log_with_user('info', f"刷新模式Token预检通过，将使用预检后的Cookie继续交接: {account_id}", current_user)
                    except Exception as preflight_err:
                        error_message = f"刷新模式认证预检失败，任务未切换: {str(preflight_err)}"
                        log_with_user('error', f"{error_message}: {account_id}", current_user)
                        _finalize_password_login_session_failure(
                            session_id,
                            error_message,
                            result_code='manual_refresh_preflight_failed',
                            event_meta={'account_id': account_id},
                        )
                        return
                
                # 保存账号密码和Cookie到数据库
                # 使用 update_cookie_account_info 来保存，它会自动处理新账号和现有账号的情况
                # 注意：刷新模式下不更新 show_browser，避免临时调试选项被永久保存
                update_success = db_manager.update_cookie_account_info(
                    account_id,
                    cookie_value=cookies_str,
                    username=account,
                    password=password,
                    show_browser=show_browser if not is_refresh_mode else None,  # 刷新模式不更新此字段
                    user_id=user_id  # 新账号时需要提供user_id
                )
                
                if update_success:
                    if is_new_account:
                        log_with_user('info', f"新账号Cookie和账号密码已保存: {account_id}", current_user)
                    else:
                        log_with_user('info', f"现有账号Cookie和账号密码已更新: {account_id}", current_user)
                else:
                    log_with_user('error', f"保存账号信息失败: {account_id}", current_user)
                
                # 统一走 CookieManager，确保任务登记、实例切换和运行态一致
                if cookie_manager.manager:
                    try:
                        if is_new_account:
                            cookie_manager.manager.add_cookie(account_id, cookies_str, user_id=user_id)
                            log_with_user('info', f"已将新账号加入cookie_manager并启动任务: {account_id}", current_user)
                        else:
                            cookie_manager.manager.update_cookie(account_id, cookies_str, save_to_db=False)
                            log_with_user('info', f"已更新cookie_manager并重启任务: {account_id}", current_user)
                    except Exception as manager_err:
                        action_desc = '启动新账号任务' if is_new_account else '切换账号任务'
                        log_with_user('warning', f"{action_desc}失败: {account_id}, 错误: {str(manager_err)}", current_user)
                
                if is_refresh_mode:
                    log_with_user('info', f"刷新模式已完成Token预检，直接切换到通过预检的新Cookie: {account_id}", current_user)
                else:
                    # 登录成功后，调用_refresh_cookies_via_browser刷新Cookie
                    try:
                        log_with_user('info', f"开始调用_refresh_cookies_via_browser刷新Cookie: {account_id}", current_user)
                        
                        # 创建临时的XianyuLive实例来刷新Cookie
                        temp_xianyu = XianyuLive(
                            cookies_str=cookies_str,
                            cookie_id=account_id,
                            user_id=user_id,
                            register_instance=False,
                        )
                        
                        # 重置扫码登录Cookie刷新标志，确保账号密码登录后能立即刷新
                        try:
                            temp_xianyu.reset_qr_cookie_refresh_flag()
                            log_with_user('info', f"已重置扫码登录Cookie刷新标志: {account_id}", current_user)
                        except Exception as reset_err:
                            log_with_user('debug', f"重置扫码登录Cookie刷新标志失败（不影响刷新）: {str(reset_err)}", current_user)
                        
                        # 在后台异步执行刷新（不阻塞主流程）
                        async def refresh_cookies_task():
                            try:
                                refresh_success = await temp_xianyu._refresh_cookies_via_browser(triggered_by_refresh_token=False)
                                if refresh_success:
                                    log_with_user('info', f"Cookie刷新成功: {account_id}", current_user)
                                    # 刷新成功后，从数据库获取更新后的Cookie
                                    updated_cookie_info = db_manager.get_cookie_details(account_id)
                                    if updated_cookie_info:
                                        refreshed_cookies = updated_cookie_info.get('value', '')
                                        if refreshed_cookies:
                                            # 更新cookie_manager中的Cookie
                                            if cookie_manager.manager:
                                                cookie_manager.manager.update_cookie(account_id, refreshed_cookies, save_to_db=False)
                                            log_with_user('info', f"已更新刷新后的Cookie到cookie_manager: {account_id}", current_user)
                                else:
                                    log_with_user('warning', f"Cookie刷新失败或跳过: {account_id}", current_user)
                            except Exception as refresh_e:
                                log_with_user('error', f"刷新Cookie时出错: {account_id}, 错误: {str(refresh_e)}", current_user)
                                import traceback
                                logger.error(traceback.format_exc())
                        
                        # 在后台线程中运行异步任务
                        # 由于run_login是在线程中运行的，需要创建新的事件循环
                        def run_async_refresh():
                            try:
                                import asyncio
                                # 创建新的事件循环
                                new_loop = asyncio.new_event_loop()
                                asyncio.set_event_loop(new_loop)
                                try:
                                    new_loop.run_until_complete(refresh_cookies_task())
                                finally:
                                    new_loop.close()
                            except Exception as e:
                                log_with_user('error', f"运行异步刷新任务失败: {account_id}, 错误: {str(e)}", current_user)
                        
                        # 在后台线程中执行刷新任务
                        refresh_thread = threading.Thread(target=run_async_refresh, daemon=True)
                        refresh_thread.start()
                        
                    except Exception as refresh_err:
                        log_with_user('warning', f"调用_refresh_cookies_via_browser失败: {account_id}, 错误: {str(refresh_err)}", current_user)
                        # 刷新失败不影响登录成功
                
                # 更新会话状态
                _set_password_login_session_status(
                    session_id,
                    'success',
                    account_id=account_id,
                    is_new_account=is_new_account,
                    cookie_count=len(merged_cookies_dict)
                )
                _close_password_login_pending_verification_risk_logs(
                    session_id,
                    'success',
                    processing_result='人工验证已完成，登录流程已成功收尾',
                )
                # 更新风控日志状态
                _update_session_risk_log(
                    session_id,
                    'success',
                    processing_result='Cookie刷新成功，认证预检通过' if is_refresh_mode else 'Cookie刷新成功'
                )

                # 发送登录成功通知（使用模板系统）
                try:
                    # 根据模式选择不同模板
                    notify_refresh_mode = password_login_sessions[session_id].get('refresh_mode')
                    template_type = 'cookie_refresh_success' if notify_refresh_mode else 'password_login_success'

                    notification_message = render_notification_template(
                        template_type,
                        account_id=account_id,
                        time=time.strftime('%Y-%m-%d %H:%M:%S'),
                        cookie_count=str(len(merged_cookies_dict))
                    )

                    login_type = "刷新Cookie" if notify_refresh_mode else "密码登录"
                    notification_sent = dispatch_account_notifications_sync(
                        account_id,
                        notification_message,
                        title=f"{login_type}成功",
                        notification_type=template_type,
                    )
                    if notification_sent:
                        log_with_user('info', f"已发送{login_type}成功通知: {account_id}", current_user)
                    else:
                        log_with_user('warning', f"{login_type}成功通知未发送成功: {account_id}", current_user)
                except Exception as notify_err:
                    log_with_user('warning', f"发送登录成功通知失败: {account_id}, 错误: {str(notify_err)}", current_user)

                if is_refresh_mode and session_id in password_login_sessions:
                    screenshot_path = password_login_sessions[session_id].get('screenshot_path')
                    verification_url = password_login_sessions[session_id].get('verification_url')
                    verification_type = password_login_sessions[session_id].get('verification_type')
                    if screenshot_path or verification_url:
                        _set_password_login_session_status(
                            session_id,
                            'success',
                            screenshot_path=screenshot_path,
                            verification_url=verification_url,
                            verification_type=verification_type,
                        )
                
            except Exception as e:
                error_msg = str(e)
                _finalize_password_login_session_failure(session_id, error_msg)
                log_with_user('error', f"账号密码登录失败: {account_id}, 错误: {error_msg}", current_user)
                logger.info(f"会话 {session_id} 状态已更新为 failed，错误消息: {error_msg}")  # 添加日志确认状态更新
                import traceback
                logger.error(traceback.format_exc())
            finally:
                # 清理实例（释放并发槽位）
                try:
                    from utils.xianyu_slider_stealth import concurrency_manager
                    if concurrency_manager.unregister_instance(account_id, slider_instance):
                        log_with_user('debug', f"已释放并发槽位: {account_id}", current_user)
                except Exception as cleanup_e:
                    log_with_user('warning', f"清理实例时出错: {str(cleanup_e)}", current_user)

                if manual_refresh_acquired:
                    try:
                        from XianyuAutoAsync import XianyuLive
                        XianyuLive.end_manual_refresh(account_id, source=manual_refresh_owner)
                        log_with_user('info', f"已结束手动刷新保护: {account_id}", current_user)
                    except Exception as manual_cleanup_e:
                        log_with_user('warning', f"结束手动刷新保护失败: {account_id}, 错误: {str(manual_cleanup_e)}", current_user)

                if auth_recovery_acquired:
                    try:
                        from XianyuAutoAsync import XianyuLive
                        XianyuLive.end_auth_recovery_session(account_id, auth_recovery_owner)
                        log_with_user('info', f"已结束认证恢复单飞锁: {account_id}", current_user)
                    except Exception as auth_cleanup_e:
                        log_with_user('warning', f"结束认证恢复单飞锁失败: {account_id}, 错误: {str(auth_cleanup_e)}", current_user)
        
        # 在后台线程中执行登录
        login_thread = threading.Thread(target=run_login, daemon=True)
        login_thread.start()
        login_thread_started = True
        
    except Exception as e:
        _finalize_password_login_session_failure(session_id, str(e))
        log_with_user('error', f"执行账号密码登录任务异常: {str(e)}", current_user)
        if manual_refresh_acquired and not login_thread_started:
            try:
                from XianyuAutoAsync import XianyuLive
                XianyuLive.end_manual_refresh(account_id, source=manual_refresh_owner)
            except Exception:
                pass
        if auth_recovery_acquired and not login_thread_started:
            try:
                from XianyuAutoAsync import XianyuLive
                XianyuLive.end_auth_recovery_session(account_id, auth_recovery_owner)
            except Exception:
                pass
        import traceback
        logger.error(traceback.format_exc())


async def _execute_manual_cookie_import(
    session_id: str,
    account_id: str,
    cookie_value: str,
    show_browser: bool,
    user_id: int,
    current_user: Dict[str, Any],
):
    try:
        from utils.xianyu_slider_stealth import (
            XianyuSliderStealth,
            probe_cookie_verification_from_cookie,
        )
        from utils.slider_orchestrator import run_slider_with_fallback
        from XianyuAutoAsync import XianyuLive

        existing_cookie_info = db_manager.get_cookie_details(account_id) or {}
        proxy_config = {
            'proxy_type': existing_cookie_info.get('proxy_type', 'none'),
            'proxy_host': existing_cookie_info.get('proxy_host', ''),
            'proxy_port': existing_cookie_info.get('proxy_port', 0),
            'proxy_user': existing_cookie_info.get('proxy_user', ''),
            'proxy_pass': existing_cookie_info.get('proxy_pass', ''),
        }
        slider_instance = XianyuSliderStealth(
            user_id=account_id,
            enable_learning=True,
            headless=not show_browser,
            initial_cookies=cookie_value,
            proxy=proxy_config,
        )
        manual_cookie_import_sessions[session_id]['slider_instance'] = slider_instance

        def merge_cookie_dicts_for_import(incoming_cookie_dict: Optional[Dict[str, Any]], source_label: str) -> Dict[str, Any]:
            existing_cookie_dict = trans_cookies(cookie_value)
            merge_result = XianyuLive.protected_merge_cookie_dicts(
                existing_cookie_dict,
                incoming_cookie_dict or {},
            )
            if merge_result['incoming_missing_protected_fields']:
                log_with_user(
                    'warning',
                    (
                        f"导入 Cookie {source_label}快照缺少关键字段，执行保护性合并: "
                        f"{', '.join(merge_result['incoming_missing_protected_fields'])}"
                    ),
                    current_user,
                )
            if merge_result['preserved_protected_fields']:
                log_with_user(
                    'warning',
                    f"导入 Cookie 保护性保留旧字段: {', '.join(merge_result['preserved_protected_fields'])}",
                    current_user,
                )
            return merge_result['merged_cookies_dict']

        def persist_manual_cookie_import_success(merged_cookies_dict: Dict[str, Any], source_label: str):
            if not merged_cookies_dict:
                raise ValueError(f"手动导入 Cookie {source_label}后未获取到有效 Cookie")

            cookies_str = '; '.join([f"{k}={v}" for k, v in merged_cookies_dict.items()])
            existing_same_user_cookie = db_manager.get_all_cookies(user_id)
            is_new_account = account_id not in existing_same_user_cookie
            if is_new_account:
                db_manager.save_cookie(account_id, cookies_str, user_id)
                if cookie_manager.manager:
                    cookie_manager.manager.add_cookie(account_id, cookies_str, user_id=user_id)
            else:
                db_manager.update_cookie_account_info(account_id, cookie_value=cookies_str)
                if cookie_manager.manager:
                    if account_id in getattr(cookie_manager.manager, 'cookies', {}):
                        cookie_manager.manager.update_cookie(account_id, cookies_str, save_to_db=False)
                    else:
                        cookie_manager.manager.add_cookie(account_id, cookies_str, user_id=user_id)

            _set_manual_cookie_import_session_status(
                session_id,
                'success',
                account_id=account_id,
                is_new_account=is_new_account,
                cookie_count=len(merged_cookies_dict),
            )
            log_with_user(
                'info',
                (
                    f"手动导入 Cookie {source_label}成功并已保存: "
                    f"{account_id}, cookie_count={len(merged_cookies_dict)}"
                ),
                current_user,
            )

        def notification_callback(
            message: str,
            screenshot_path: str = None,
            verification_url: str = None,
            screenshot_path_new: str = None,
            verification_type: str = None,
        ):
            """手动导入 Cookie 的验证通知回调。"""
            try:
                import threading

                actual_screenshot_path = screenshot_path_new if screenshot_path_new else screenshot_path
                if actual_screenshot_path and not os.path.exists(actual_screenshot_path):
                    actual_screenshot_path = None

                verification_type_label = resolve_verification_type_label(
                    verification_type,
                    message,
                    verification_url,
                )
                _set_manual_cookie_import_session_status(
                    session_id,
                    'verification_required',
                    verification_url=verification_url or None,
                    screenshot_path=actual_screenshot_path,
                    verification_type=verification_type_label,
                )

                if actual_screenshot_path:
                    log_with_user(
                        'info',
                        f"手动导入 Cookie 验证截图已保存: {session_id}, 路径: {actual_screenshot_path}",
                        current_user,
                    )
                elif verification_url:
                    log_with_user(
                        'info',
                        f"手动导入 Cookie 验证链接已保存: {session_id}, URL: {verification_url}",
                        current_user,
                    )
                else:
                    log_with_user(
                        'warning',
                        f"手动导入 Cookie 检测到{verification_type_label}，但未获取到可用的截图或验证链接: {session_id}",
                        current_user,
                    )

                def send_verification_notification():
                    try:
                        notification_message = build_face_verify_notification(
                            account_id=account_id,
                            time_text=time.strftime('%Y-%m-%d %H:%M:%S'),
                            verification_type=verification_type_label,
                            verification_url=verification_url or '',
                            error_message=message,
                            has_screenshot=bool(actual_screenshot_path),
                        )
                        notification_sent = dispatch_account_notifications_sync(
                            account_id,
                            notification_message,
                            title='闲鱼账号需要验证',
                            notification_type='face_verification',
                            attachment_path=actual_screenshot_path,
                        )
                        if notification_sent:
                            log_with_user('info', f"已发送手动导入 Cookie 验证通知: {account_id}", current_user)
                        else:
                            log_with_user('warning', f"手动导入 Cookie 验证通知未发送成功: {account_id}", current_user)
                    except Exception as notify_err:
                        log_with_user(
                            'warning',
                            f"发送手动导入 Cookie 验证通知失败: {account_id}, 错误: {str(notify_err)}",
                            current_user,
                        )

                notification_thread = threading.Thread(target=send_verification_notification, daemon=True)
                notification_thread.start()
            except Exception as callback_err:
                log_with_user(
                    'warning',
                    f"处理手动导入 Cookie 验证回调失败: {account_id}, 错误: {str(callback_err)}",
                    current_user,
                )

        def run_import():
            try:
                probe_result = probe_cookie_verification_from_cookie(cookie_value, proxy_config)
                if probe_result.get('status') == 'cookie_valid':
                    merged_cookies_dict = merge_cookie_dicts_for_import(
                        probe_result.get('session_cookies'),
                        '预检直通',
                    )
                    log_with_user(
                        'info',
                        f"手动导入 Cookie 预检已确认当前 Cookie 直接有效，跳过浏览器验证: {account_id}",
                        current_user,
                    )
                    persist_manual_cookie_import_success(merged_cookies_dict, '预检直通')
                    return

                target_url = probe_result.get('verification_url')
                if not target_url:
                    raise RuntimeError(
                        f"未拿到最新 verification_url: {probe_result.get('payload') or probe_result}"
                    )
                log_with_user('info', f"手动导入 Cookie 已解析 verification_url: {account_id}", current_user)

                strict_result = run_slider_with_fallback(
                    slider_instance,
                    target_url,
                    engine="playwright",
                    notification_callback=notification_callback,
                    notification_scene='手动导入 Cookie',
                )
                if not strict_result.success or not strict_result.cookies:
                    failure_message = slider_instance._get_slider_failure_message(strict_result.message)
                    _set_manual_cookie_import_session_status(session_id, 'failed', error=failure_message)
                    log_with_user('error', f"手动导入 Cookie 验证失败: {account_id}, 错误: {failure_message}", current_user)
                    return

                merged_cookies_dict = merge_cookie_dicts_for_import(strict_result.cookies, '浏览器验证')
                persist_manual_cookie_import_success(merged_cookies_dict, '浏览器验证')
            except Exception as exc:
                error_message = str(exc)
                _set_manual_cookie_import_session_status(session_id, 'failed', error=error_message)
                log_with_user('error', f"手动导入 Cookie 执行异常: {account_id}, 错误: {error_message}", current_user)
                import traceback
                logger.error(traceback.format_exc())
            finally:
                try:
                    from utils.xianyu_slider_stealth import concurrency_manager
                    concurrency_manager.unregister_instance(account_id, slider_instance)
                except Exception:
                    pass

        import threading
        login_thread = threading.Thread(target=run_import, daemon=True)
        login_thread.start()
    except Exception as exc:
        _set_manual_cookie_import_session_status(session_id, 'failed', error=str(exc))
        log_with_user('error', f"执行手动导入 Cookie 任务异常: {str(exc)}", current_user)
        import traceback
        logger.error(traceback.format_exc())


@app.post("/manual-cookie-import")
async def manual_cookie_import(
    request: ManualCookieImportRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """手动导入 Cookie，并按单次调试链路执行真实浏览器滑块验证。"""
    try:
        account_id = str(request.account_id or '').strip()
        cookie_value = str(request.cookie or '').replace('\ufeff', '').strip()
        show_browser = bool(request.show_browser)
        user_id = current_user['user_id']

        if not account_id or not cookie_value:
            return {'success': False, 'message': '账号ID和Cookie不能为空'}

        existing_cookies = db_manager.get_all_cookies()
        if account_id in existing_cookies:
            user_cookies = db_manager.get_all_cookies(user_id)
            if account_id not in user_cookies:
                return {'success': False, 'message': '该账号ID已被其他用户使用'}

        session_id = secrets.token_urlsafe(16)
        manual_cookie_import_sessions[session_id] = {
            'account_id': account_id,
            'show_browser': show_browser,
            'status': 'processing',
            'verification_url': None,
            'screenshot_path': None,
            'verification_type': None,
            'slider_instance': None,
            'task': None,
            'timestamp': time.time(),
            'completed_at': None,
            'user_id': user_id,
        }

        task = asyncio.create_task(_execute_manual_cookie_import(
            session_id,
            account_id,
            cookie_value,
            show_browser,
            user_id,
            current_user,
        ))
        manual_cookie_import_sessions[session_id]['task'] = task

        return {
            'success': True,
            'session_id': session_id,
            'status': 'processing',
            'message': 'Cookie导入验证任务已启动，请等待...',
        }
    except Exception as exc:
        log_with_user('error', f"手动导入 Cookie 异常: {str(exc)}", current_user)
        import traceback
        logger.error(traceback.format_exc())
        return {'success': False, 'message': f'手动导入 Cookie 失败: {str(exc)}'}


@app.get("/manual-cookie-import/check/{session_id}")
async def check_manual_cookie_import_status(
    session_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """检查手动导入 Cookie 的执行状态。"""
    try:
        current_time = time.time()
        expired_sessions = [
            sid for sid, session in manual_cookie_import_sessions.items()
            if (
                session.get('completed_at') and current_time - session['completed_at'] > 300
            ) or current_time - session['timestamp'] > 3600
        ]
        for sid in expired_sessions:
            if sid in manual_cookie_import_sessions:
                del manual_cookie_import_sessions[sid]

        if session_id not in manual_cookie_import_sessions:
            return {'status': 'not_found', 'message': '会话不存在或已过期'}

        session = manual_cookie_import_sessions[session_id]
        if session['user_id'] != current_user['user_id']:
            return {'status': 'forbidden', 'message': '无权限访问该会话'}

        status = session['status']
        if status == 'verification_required':
            screenshot_path = session.get('screenshot_path')
            verification_url = session.get('verification_url')
            verification_type = session.get('verification_type') or '身份验证'
            return {
                'status': 'verification_required',
                'verification_url': verification_url,
                'screenshot_path': screenshot_path,
                'verification_type': verification_type,
                'message': f'需要{verification_type}，请查看验证截图' if screenshot_path else f'需要{verification_type}，请点击验证链接',
            }
        if status == 'success':
            return {
                'status': 'success',
                'message': f'账号 {session["account_id"]} Cookie 导入并验证成功',
                'account_id': session['account_id'],
                'is_new_account': session.get('is_new_account', False),
                'cookie_count': session.get('cookie_count', 0),
            }
        if status == 'failed':
            error_msg = session.get('error', 'Cookie 导入验证失败')
            return {
                'status': 'failed',
                'message': error_msg,
                'error': error_msg,
            }
        return {
            'status': 'processing',
            'message': 'Cookie 导入验证处理中，请稍候...',
        }
    except Exception as exc:
        log_with_user('error', f"检查手动导入 Cookie 状态异常: {str(exc)}", current_user)
        return {'status': 'error', 'message': str(exc)}


@app.post("/password-login")
async def password_login(
    request: Dict[str, Any],
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """账号密码登录接口（异步，支持人脸认证）"""
    try:
        account_id = request.get('account_id')
        account = request.get('account')
        password = request.get('password')
        # 检查前端是否明确指定了 show_browser 参数
        show_browser_specified = 'show_browser' in request
        show_browser = request.get('show_browser', False)
        refresh_mode = request.get('refresh_mode', False)  # 刷新模式：从数据库读取账密
        risk_log_id = None

        user_id = current_user['user_id']

        # 无论是否处于 refresh_mode，若 account_id 已存在且归属其他用户，一律拒绝跨租户操作
        if account_id:
            existing_cookie_info = db_manager.get_cookie_details(account_id)
            if existing_cookie_info and existing_cookie_info.get('user_id') != user_id:
                raise HTTPException(status_code=403, detail='无权操作此账号')

        # 刷新模式：从数据库读取已保存的账号密码
        if refresh_mode and account_id:
            from XianyuAutoAsync import XianyuLive
            cookie_info = db_manager.get_cookie_details(account_id)
            if not cookie_info:
                return {'success': False, 'message': f'未找到账号: {account_id}'}

            # 验证账号归属
            if cookie_info.get('user_id') != user_id:
                raise HTTPException(status_code=403, detail='无权操作此账号')

            account = cookie_info.get('username')
            password = cookie_info.get('password')

            if not account or not password:
                return {'success': False, 'message': '该账号未配置用户名和密码，无法刷新Cookie'}

            # 获取 show_browser 设置（只有当前端没有明确指定时，才使用数据库配置）
            if not show_browser_specified:
                show_browser = cookie_info.get('show_browser', False)

            log_with_user('info', f"刷新Cookie模式: {account_id}, 用户名: {account}, show_browser: {show_browser}", current_user)

            if XianyuLive.is_manual_refresh_active(account_id):
                return {'success': False, 'message': f'账号 {account_id} 正在执行手动刷新，请稍候再试'}

        if not account_id or not account or not password:
            return {'success': False, 'message': '账号ID、登录账号和密码不能为空'}

        log_with_user('info', f"开始账号密码登录: {account_id}, 账号: {account}", current_user)
        
        # 生成会话ID
        session_id = secrets.token_urlsafe(16)
        risk_session_id = _new_risk_log_session_id('pwd')

        # 记录手动刷新Cookie到风控日志
        risk_log_id = None
        if refresh_mode:
            try:
                risk_log_id = db_manager.add_risk_control_log(
                    cookie_id=account_id,
                    event_type='cookie_refresh',
                    session_id=risk_session_id,
                    trigger_scene='manual_password_refresh',
                    result_code='manual_cookie_refresh_started',
                    event_description='手动触发账密Cookie刷新',
                    processing_status='processing',
                    event_meta=_build_risk_event_meta({
                        'account_id': account_id,
                        'show_browser': bool(show_browser),
                        'refresh_mode': True,
                    })
                )
            except Exception as log_e:
                risk_log_id = None
                logger.error(f"记录风控日志失败: {log_e}")
        
        user_id = current_user['user_id']
        
        # 创建登录会话
        password_login_sessions[session_id] = {
            'account_id': account_id,
            'account': account,
            'show_browser': show_browser,
            'refresh_mode': refresh_mode,  # 保存刷新模式标志
            'risk_control_log_id': risk_log_id if refresh_mode else None,  # 风控日志ID
            'risk_session_id': risk_session_id,
            'status': 'processing',
            'verification_url': None,
            'screenshot_path': None,
            'qr_code_url': None,
            'verification_type': None,
            'slider_instance': None,
            'task': None,
            'timestamp': time.time(),
            'completed_at': None,
            'user_id': user_id
        }
        
        # 启动后台登录任务
        task = asyncio.create_task(_execute_password_login(
            session_id, account_id, account, password, show_browser, user_id, current_user
        ))
        password_login_sessions[session_id]['task'] = task
        
        return {
            'success': True,
            'session_id': session_id,
            'status': 'processing',
            'message': '登录任务已启动，请等待...'
        }
        
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"账号密码登录异常: {str(e)}", current_user)
        import traceback
        logger.error(traceback.format_exc())
        return {'success': False, 'message': f'登录失败: {str(e)}'}


@app.get("/password-login/check/{session_id}")
async def check_password_login_status(
    session_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """检查账号密码登录状态"""
    try:
        # 清理过期会话（超过1小时）
        current_time = time.time()
        expired_sessions = [
            sid for sid, session in password_login_sessions.items()
            if (
                session.get('completed_at') and current_time - session['completed_at'] > 300
            ) or current_time - session['timestamp'] > 3600
        ]
        for sid in expired_sessions:
            expired_session = password_login_sessions.get(sid)
            if expired_session:
                expired_screenshot_path = expired_session.get('screenshot_path')
                if expired_screenshot_path:
                    try:
                        from utils.image_utils import image_manager
                        if image_manager.delete_image(expired_screenshot_path):
                            log_with_user('info', f"密码登录会话过期，已删除验证截图: {expired_screenshot_path}", current_user)
                        else:
                            log_with_user('warning', f"密码登录会话过期，但删除验证截图失败: {expired_screenshot_path}", current_user)
                    except Exception as cleanup_err:
                        log_with_user('error', f"清理过期密码登录截图时出错: {str(cleanup_err)}", current_user)
            if sid in password_login_sessions:
                del password_login_sessions[sid]
        
        if session_id not in password_login_sessions:
            return {'status': 'not_found', 'message': '会话不存在或已过期'}
        
        session = password_login_sessions[session_id]
        
        # 检查用户权限（管理员与会话所属用户均可查询进度，与验证截图查看权限对齐）
        is_admin = bool(current_user.get('is_admin') or current_user.get('username') == ADMIN_USERNAME)
        if not is_admin and session['user_id'] != current_user['user_id']:
            return {'status': 'forbidden', 'message': '无权限访问该会话'}
        
        status = session['status']
        
        if status == 'verification_required':
            # 需要身份验证
            screenshot_path = session.get('screenshot_path')
            verification_url = session.get('verification_url')
            verification_type = session.get('verification_type') or '身份验证'
            return {
                'status': 'verification_required',
                'verification_url': verification_url,
                'screenshot_path': screenshot_path,
                'qr_code_url': session.get('qr_code_url'),  # 保留兼容性
                'verification_type': verification_type,
                'message': f'需要{verification_type}，请查看验证截图' if screenshot_path else f'需要{verification_type}，请点击验证链接'
            }
        elif status == 'success':
            return {
                'status': 'success',
                'message': f'账号 {session["account_id"]} 登录成功',
                'account_id': session['account_id'],
                'is_new_account': session.get('is_new_account', False),
                'cookie_count': session.get('cookie_count', 0)
            }
        elif status == 'failed':
            error_msg = session.get('error', '登录失败')
            log_with_user('info', f"返回登录失败状态: {session_id}, 错误消息: {error_msg}", current_user)  # 添加日志
            return {
                'status': 'failed',
                'message': error_msg,
                'error': error_msg  # 也包含error字段，确保前端能获取到
            }
        elif status == 'cancelled':
            return {
                'status': 'cancelled',
                'message': session.get('error') or '登录已取消'
            }
        else:
            # 处理中
            return {
                'status': 'processing',
                'message': '登录处理中，请稍候...'
            }
        
    except Exception as e:
        log_with_user('error', f"检查账号密码登录状态异常: {str(e)}", current_user)
        return {'status': 'error', 'message': str(e)}


@app.post("/password-login/cancel/{session_id}")
async def cancel_password_login(
    session_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """取消账号密码登录/刷新 Cookie 会话，避免前端反复弹出验证窗口。"""
    try:
        session = password_login_sessions.get(session_id)
        if not session:
            return {'success': False, 'status': 'not_found', 'message': '会话不存在或已过期'}

        if session['user_id'] != current_user['user_id']:
            return {'success': False, 'status': 'forbidden', 'message': '无权限访问该会话'}

        current_status = str(session.get('status') or '').strip().lower()
        if current_status in PASSWORD_LOGIN_TERMINAL_STATUSES:
            return {
                'success': True,
                'status': current_status,
                'message': session.get('error') or '会话已结束'
            }

        _set_password_login_session_status(session_id, 'cancelled', error='用户取消登录')
        _update_session_risk_log(session_id, 'failed', error_message='用户取消登录')
        _close_password_login_pending_verification_risk_logs(
            session_id,
            'failed',
            error_message='用户取消登录',
            result_code='password_login_cancelled',
        )

        slider_instance = session.get('slider_instance')
        if slider_instance:
            try:
                slider_instance.close_browser()
                log_with_user('info', f"已关闭密码登录浏览器实例: {session_id}", current_user)
            except Exception as close_err:
                log_with_user('warning', f"关闭密码登录浏览器实例失败: {session_id}, 错误: {close_err}", current_user)

        return {
            'success': True,
            'status': 'cancelled',
            'message': '登录已取消'
        }
    except Exception as exc:
        log_with_user('error', f"取消账号密码登录异常: {str(exc)}", current_user)
        import traceback
        logger.error(traceback.format_exc())
        return {'success': False, 'status': 'error', 'message': str(exc)}


# ========================= 人脸验证截图相关接口 =========================

@app.get("/face-verification/screenshot/{account_id}")
async def get_account_face_verification_screenshot(
    account_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """获取指定账号的人脸验证截图"""
    from utils.security_helpers import is_safe_account_id

    if not is_safe_account_id(account_id, allow_cjk=True):
        raise HTTPException(status_code=400, detail="账号 ID 格式不合法")
    try:
        import glob
        
        # 检查账号是否属于当前用户
        user_id = current_user['user_id']
        username = current_user['username']
        
        # 如果是管理员，允许访问所有账号
        is_admin = bool(current_user.get('is_admin') or username == ADMIN_USERNAME)
        
        if not is_admin:
            cookie_info = db_manager.get_cookie_details(account_id)
            if not cookie_info:
                log_with_user('warning', f"账号 {account_id} 不存在", current_user)
                return {
                    'success': False,
                    'message': '账号不存在'
                }
            
            cookie_user_id = cookie_info.get('user_id')
            if cookie_user_id != user_id:
                log_with_user('warning', f"用户 {user_id} 尝试访问账号 {account_id}（归属用户: {cookie_user_id}）", current_user)
                return {
                    'success': False,
                    'message': '无权访问该账号'
                }

        session_scope_user_id = None if is_admin else user_id
        latest_password_login_session = _get_latest_password_login_session_for_account(
            account_id,
            user_id=session_scope_user_id,
        )
        if latest_password_login_session:
            session_status = str(latest_password_login_session.get('status') or '').strip().lower()
            session_screenshot_path = latest_password_login_session.get('screenshot_path')

            if session_status == 'verification_required' and session_screenshot_path and os.path.exists(session_screenshot_path):
                screenshot_info = _build_face_verification_screenshot_info(account_id, session_screenshot_path)
                log_with_user('info', f"优先返回账号 {account_id} 当前登录会话的验证截图", current_user)
                return {
                    'success': True,
                    'screenshot': screenshot_info,
                    'session_id': latest_password_login_session.get('session_id'),
                }

            if session_status == 'failed':
                session_error_message = str(latest_password_login_session.get('error') or '').strip()
                if _is_password_login_verification_timeout_message(session_error_message):
                    log_with_user('info', f"账号 {account_id} 最近一次验证已超时，忽略历史截图", current_user)
                    return {
                        'success': False,
                        'message': session_error_message
                    }

        latest_verification_log = _get_latest_verification_risk_log_for_account(account_id)
        if latest_verification_log:
            log_status = str(latest_verification_log.get('processing_status') or '').strip().lower()
            if log_status == 'failed' and _is_timed_out_verification_risk_log(latest_verification_log):
                timeout_message = (
                    str(latest_verification_log.get('error_message') or '').strip()
                    or '当前验证页面已超时/失效，请重新发起验证'
                )
                log_with_user('info', f"账号 {account_id} 最新验证风控已超时，忽略历史截图", current_user)
                return {
                    'success': False,
                    'message': timeout_message
                }
            if log_status == 'success':
                # 最近一次验证已完成，历史截图仅作留档，不应再当成待处理验证展示
                log_with_user('info', f"账号 {account_id} 最新验证已完成，无待处理验证", current_user)
                return {
                    'success': False,
                    'message': '最近一次验证已完成，当前没有待处理的验证'
                }

        # 获取该账号的验证截图（转义通配符并校验路径收敛在上传目录内）
        screenshots_dir = os.path.join(static_dir, 'uploads', 'images')
        real_screenshots_dir = os.path.realpath(screenshots_dir)
        escaped_account_id = glob.escape(account_id)
        pattern_jpg = os.path.join(screenshots_dir, f'face_verify_{escaped_account_id}_*.jpg')
        pattern_png = os.path.join(screenshots_dir, f'face_verify_{escaped_account_id}_*.png')
        raw_files = glob.glob(pattern_jpg) + glob.glob(pattern_png)
        screenshot_files = []
        for file_path in raw_files:
            if not os.path.exists(file_path) or os.path.islink(file_path):
                continue
            try:
                real_file = os.path.realpath(file_path)
                if os.path.commonpath([real_screenshots_dir, real_file]) == real_screenshots_dir:
                    screenshot_files.append(file_path)
            except ValueError:
                continue
        
        log_with_user(
            'debug',
            f"查找截图: {pattern_jpg} / {pattern_png}, 找到 {len(screenshot_files)} 个有效文件",
            current_user,
        )
        
        if not screenshot_files:
            log_with_user('warning', f"账号 {account_id} 没有找到验证截图", current_user)
            return {
                'success': False,
                'message': '未找到验证截图'
            }
        
        # 获取最新的截图
        latest_file = max(screenshot_files, key=os.path.getmtime)

        # 新鲜度门槛：若最近一次风控事件（含 slider_captcha 等不产生截图的类型）
        # 比这张截图还新，说明当前问题不是这张截图对应的验证（如滑块被风控硬拒），
        # 旧截图不应再当成待处理验证展示，避免"当前提醒被历史截图覆盖"的误导
        latest_risk_epoch = _get_latest_risk_log_epoch_for_account(account_id)
        freshness_status, freshness_message = _evaluate_screenshot_freshness(latest_file, latest_risk_epoch)
        if freshness_status == 'unavailable':
            log_with_user('warning', f"账号 {account_id} 截图不可用: {freshness_message}", current_user)
            return {'success': False, 'message': freshness_message}
        if freshness_status == 'stale':
            # 截图可能已过期，仍返回供参考（附 stale 标记，前端提示），方便用户查看排查
            screenshot_info = _build_face_verification_screenshot_info(account_id, latest_file)
            screenshot_info['stale'] = True
            screenshot_info['stale_message'] = freshness_message
            log_with_user('info', f"账号 {account_id} 截图可能已过期，仍返回供参考", current_user)
            return {'success': True, 'screenshot': screenshot_info, 'stale': True, 'stale_message': freshness_message}

        screenshot_info = _build_face_verification_screenshot_info(account_id, latest_file)

        log_with_user('info', f"获取账号 {account_id} 的验证截图", current_user)

        return {
            'success': True,
            'screenshot': screenshot_info
        }
        
    except Exception as e:
        log_with_user('error', f"获取验证截图失败: {str(e)}", current_user)
        return {
            'success': False,
            'message': str(e)
        }


@app.delete("/face-verification/screenshot/{account_id}")
async def delete_account_face_verification_screenshot(
    account_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """删除指定账号的人脸验证截图"""
    from utils.security_helpers import is_safe_account_id

    if not is_safe_account_id(account_id, allow_cjk=True):
        raise HTTPException(status_code=400, detail="账号 ID 格式不合法")
    try:
        import glob
        
        # 检查账号是否属于当前用户
        user_id = current_user['user_id']
        cookie_info = db_manager.get_cookie_details(account_id)
        if not cookie_info or cookie_info.get('user_id') != user_id:
            return {
                'success': False,
                'message': '无权访问该账号'
            }
        
        # 删除该账号的所有验证截图（转义通配符并校验路径收敛在上传目录内）
        screenshots_dir = os.path.join(static_dir, 'uploads', 'images')
        real_screenshots_dir = os.path.realpath(screenshots_dir)
        escaped_account_id = glob.escape(account_id)
        screenshot_files = (
            glob.glob(os.path.join(screenshots_dir, f'face_verify_{escaped_account_id}_*.jpg'))
            + glob.glob(os.path.join(screenshots_dir, f'face_verify_{escaped_account_id}_*.png'))
        )
        
        deleted_count = 0
        for file_path in screenshot_files:
            try:
                if not os.path.exists(file_path) or os.path.islink(file_path):
                    continue
                real_file = os.path.realpath(file_path)
                if os.path.commonpath([real_screenshots_dir, real_file]) != real_screenshots_dir:
                    log_with_user('warning', f"拒绝删除受控目录外的验证截图: {file_path}", current_user)
                    continue
                os.remove(real_file)
                deleted_count += 1
                log_with_user('info', f"删除账号 {account_id} 的验证截图: {os.path.basename(real_file)}", current_user)
            except Exception as e:
                log_with_user('error', f"删除截图失败 {file_path}: {str(e)}", current_user)
        
        return {
            'success': True,
            'message': f'已删除 {deleted_count} 个验证截图',
            'deleted_count': deleted_count
        }
        
    except Exception as e:
        log_with_user('error', f"删除验证截图失败: {str(e)}", current_user)
        return {
            'success': False,
            'message': str(e)
        }


# ========================= 扫码登录相关接口 =========================

@app.post("/qr-login/generate")
async def generate_qr_code(current_user: Dict[str, Any] = Depends(get_current_user)):
    """生成扫码登录二维码"""
    try:
        log_with_user('info', "请求生成扫码登录二维码", current_user)

        result = await qr_login_manager.generate_qr_code(user_id=current_user['user_id'])

        if result['success']:
            log_with_user('info', f"扫码登录二维码生成成功: {result['session_id']}", current_user)
        else:
            log_with_user('warning', f"扫码登录二维码生成失败: {result.get('message', '未知错误')}", current_user)

        return result

    except Exception as e:
        log_with_user('error', f"生成扫码登录二维码异常: {str(e)}", current_user)
        return {'success': False, 'message': f'生成二维码失败: {str(e)}'}


@app.get("/qr-login/check/{session_id}")
async def check_qr_code_status(session_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """检查扫码登录状态"""
    try:
        # 清理过期记录
        cleanup_qr_check_records()

        # 强制校验扫码会话归属，防止跨租户劫持他人扫码结果
        session_owner_id = qr_login_manager.get_session_owner(session_id)
        if session_owner_id is not None and session_owner_id != current_user['user_id']:
            raise HTTPException(status_code=403, detail="无权访问该扫码会话")

        # 检查是否已经处理过
        if session_id in qr_check_processed:
            record = qr_check_processed[session_id]
            record_owner_id = record.get('user_id')
            if record_owner_id is not None and record_owner_id != current_user['user_id']:
                raise HTTPException(status_code=403, detail="无权访问该扫码会话")
            if record['processed']:
                log_with_user('debug', f"扫码登录session {session_id} 已处理过，直接返回", current_user)
                if record.get('error'):
                    return {'status': 'error', 'message': record['error']}

                account_info = record.get('account_info')
                if account_info:
                    return {
                        'status': 'success',
                        'message': '扫码登录已完成',
                        'account_info': account_info,
                        'already_processed': True,
                    }

                return {'status': 'already_processed', 'message': '该会话已处理完成'}

        # 获取该session的锁
        session_lock = qr_check_locks[session_id]

        # 使用非阻塞方式尝试获取锁
        if session_lock.locked():
            log_with_user('debug', f"扫码登录session {session_id} 正在被其他请求处理，跳过", current_user)
            return {'status': 'processing', 'message': '正在处理中，请稍候...'}

        async with session_lock:
            session_owner_id = qr_login_manager.get_session_owner(session_id)
            if session_owner_id is not None and session_owner_id != current_user['user_id']:
                raise HTTPException(status_code=403, detail="无权访问该扫码会话")

            # 再次检查是否已处理（双重检查）
            if session_id in qr_check_processed and qr_check_processed[session_id]['processed']:
                record = qr_check_processed[session_id]
                record_owner_id = record.get('user_id')
                if record_owner_id is not None and record_owner_id != current_user['user_id']:
                    raise HTTPException(status_code=403, detail="无权访问该扫码会话")
                log_with_user('debug', f"扫码登录session {session_id} 在获取锁后发现已处理，直接返回", current_user)
                if record.get('error'):
                    return {'status': 'error', 'message': record['error']}

                account_info = record.get('account_info')
                if account_info:
                    return {
                        'status': 'success',
                        'message': '扫码登录已完成',
                        'account_info': account_info,
                        'already_processed': True,
                    }

                return {'status': 'already_processed', 'message': '该会话已处理完成'}

            # 清理过期会话
            qr_login_manager.cleanup_expired_sessions()

            # 获取会话状态
            status_info = qr_login_manager.get_session_status(session_id)
            log_with_user('debug', f"扫码会话状态检查: session_id={session_id}, status={status_info.get('status')}", current_user)
            if status_info['status'] == 'success':
                # 检查是否已经在后台处理中
                if session_id in qr_check_processed and qr_check_processed[session_id].get('processing'):
                    return {'status': 'confirmed', 'message': '已确认，正在获取Cookie...'}

                # 标记为处理中，立即返回"已确认"状态（不阻塞前端）
                qr_check_processed[session_id] = {
                    'processed': False,
                    'processing': True,
                    'user_id': current_user['user_id'],
                    'timestamp': time.time()
                }

                # 获取 Cookie 信息（仅记录非敏感摘要，不输出明文 Cookie）
                cookies_info = qr_login_manager.get_session_cookies(session_id)
                log_with_user(
                    'info',
                    f"扫码会话已获取Cookie: session_id={session_id}, has_cookies={bool(cookies_info and cookies_info.get('cookies'))}, unb={cookies_info.get('unb') if cookies_info else None}",
                    current_user,
                )

                if cookies_info:
                    # 异步处理 Cookie（不阻塞当前请求）
                    async def _process_cookies_background():
                        try:
                            account_info = await process_qr_login_cookies(
                                cookies_info['cookies'],
                                cookies_info['unb'],
                                current_user
                            )
                            log_with_user('info', f"扫码登录处理完成: {session_id}, 账号: {account_info.get('account_id', 'unknown')}", current_user)
                            qr_check_processed[session_id] = {
                                'processed': True,
                                'processing': False,
                                'user_id': current_user['user_id'],
                                'timestamp': time.time(),
                                'account_info': account_info
                            }
                        except Exception as bg_e:
                            log_with_user('error', f"后台处理扫码Cookie失败: {bg_e}", current_user)
                            qr_check_processed[session_id] = {
                                'processed': True,
                                'processing': False,
                                'user_id': current_user['user_id'],
                                'timestamp': time.time(),
                                'error': str(bg_e)
                            }

                    asyncio.create_task(_process_cookies_background())

                # 立即返回"已确认"状态
                return {'status': 'confirmed', 'message': '已确认，正在获取Cookie...'}

            # 检查后台处理是否已完成
            if session_id in qr_check_processed:
                record = qr_check_processed[session_id]
                if record.get('processed') and not record.get('processing'):
                    if record.get('error'):
                        return {'status': 'error', 'message': record['error']}
                    status_info['status'] = 'success'
                    status_info['account_info'] = record.get('account_info', {})
                    return status_info
                elif record.get('processing'):
                    return {'status': 'confirmed', 'message': '已确认，正在获取Cookie...'}

            return status_info

    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"检查扫码登录状态异常: {str(e)}", current_user)
        return {'status': 'error', 'message': str(e)}


# ========================= 轻量扫码登录(qr_login_lite) =========================

def _cleanup_qr_lite_sessions():
    now = time.time()
    stale = [
        sid for sid, st in qr_lite_sessions.items()
        if st.get('finished') and now - st.get('finished_at', st.get('started_at', now)) > QR_LITE_SESSION_TTL
    ]
    for sid in stale:
        qr_lite_sessions.pop(sid, None)


def _render_qr_data_url(qr_url: str) -> str:
    """把 cv-cat 返回的二维码内容渲染成 data:image/png;base64,..."""
    import qrcode as _qrlib
    img = _qrlib.make(qr_url)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode('ascii')


async def _run_qr_login_lite(session_id: str, current_user: Dict[str, Any]):
    state = qr_lite_sessions.get(session_id)
    if state is None:
        return

    def _on_qr_url(qr_url: str):
        try:
            state['qr_data_url'] = _render_qr_data_url(qr_url)
            state['state'] = 'waiting'
        except Exception as render_e:
            state['error_message'] = f'二维码渲染失败: {render_e}'
            state['state'] = 'error'

    def _on_status(raw: str):
        # cv-cat 内部 qrCodeStatus → 前端可识别的 state
        normalized = (raw or '').strip().upper()
        state['raw_qr_status'] = normalized
        if normalized == 'SCANNED':
            state['state'] = 'scanned'
        elif normalized == 'CONFIRMED':
            state['state'] = 'confirmed'
        elif normalized == 'NEW':
            # NEW 与初始 waiting 同义，避免回退覆盖更靠后的 confirmed
            if state.get('state') in (None, 'pending', 'waiting'):
                state['state'] = 'waiting'
        # EXPIRED / 异常字符串：让 qrcode_login_lite 抛 TimeoutError，由 finally 收口

    try:
        cookies, acct = await asyncio.to_thread(
            qrcode_login_lite,
            poll_interval=3.0,
            timeout=180.0,
            show_qrcode_in_terminal=False,
            on_qr_url=_on_qr_url,
            on_status=_on_status,
        )
        cookie_str = '; '.join(f"{k}={v}" for k, v in cookies.items())
        info = await process_qr_login_cookies(cookie_str, acct.get('unb', ''), current_user)
        merged = {**acct, **(info or {})}
        # process_qr_login_cookies 通常会回填 account_id/cookie_length 等
        state['account_info'] = merged
        state['state'] = 'success'
    except TimeoutError as exc:
        state['state'] = 'expired'
        state['error_message'] = str(exc) or '二维码已过期或扫码超时'
        log_with_user('warning', f"轻量扫码登录超时: {exc}", current_user)
    except Exception as exc:
        state['state'] = 'error'
        state['error_message'] = str(exc) or '轻量扫码登录失败'
        log_with_user('error', f"轻量扫码登录异常: {exc}", current_user)
    finally:
        state['finished'] = True
        state['finished_at'] = time.time()


@app.post("/qr-login-lite/generate")
async def generate_qr_code_lite(current_user: Dict[str, Any] = Depends(get_current_user)):
    """生成轻量扫码登录(纯 HTTP)二维码"""
    try:
        log_with_user('info', "请求生成轻量扫码登录二维码", current_user)
        _cleanup_qr_lite_sessions()

        session_id = uuid.uuid4().hex
        qr_lite_sessions[session_id] = {
            'state': 'pending',
            'qr_data_url': None,
            'error_message': None,
            'account_info': None,
            'started_at': time.time(),
            'finished': False,
            'user_id': current_user.get('user_id'),
        }

        asyncio.create_task(_run_qr_login_lite(session_id, current_user))

        # 等 build_initial_cookies + node tfstk + mini_login + generate.do 出二维码
        deadline = time.time() + 30
        while time.time() < deadline:
            st = qr_lite_sessions[session_id]
            if st.get('qr_data_url') or st.get('error_message') or st.get('finished'):
                break
            await asyncio.sleep(0.3)

        st = qr_lite_sessions[session_id]
        if st.get('error_message'):
            return {'success': False, 'message': st['error_message']}
        if not st.get('qr_data_url'):
            return {'success': False, 'message': '生成二维码超时（>30s），可能 node/网络异常'}

        log_with_user('info', f"轻量扫码登录二维码生成成功: {session_id}", current_user)
        return {
            'success': True,
            'session_id': session_id,
            'qr_code_url': st['qr_data_url'],
        }
    except Exception as e:
        log_with_user('error', f"生成轻量扫码登录二维码异常: {str(e)}", current_user)
        return {'success': False, 'message': f'生成二维码失败: {str(e)}'}


@app.get("/qr-login-lite/check/{session_id}")
async def check_qr_code_status_lite(session_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """检查轻量扫码登录状态"""
    try:
        st = qr_lite_sessions.get(session_id)
        if not st:
            return {'status': 'error', 'message': '会话不存在或已过期'}

        if st.get('user_id') and st['user_id'] != current_user.get('user_id'):
            return {'status': 'error', 'message': '无权访问该会话'}

        state = st.get('state', 'pending')
        if state == 'pending':
            return {'status': 'waiting', 'message': '正在生成二维码…'}
        if state == 'waiting':
            return {'status': 'waiting', 'message': '等待扫码…'}
        if state == 'scanned':
            return {'status': 'scanned', 'message': '已扫码，请在手机上确认…'}
        if state == 'confirmed':
            return {'status': 'confirmed', 'message': '已确认，正在获取Cookie…'}
        if state == 'success':
            return {
                'status': 'success',
                'message': '扫码登录已完成',
                'account_info': st.get('account_info') or {},
            }
        if state == 'expired':
            return {'status': 'expired', 'message': st.get('error_message') or '二维码已过期'}
        # error
        return {'status': 'error', 'message': st.get('error_message') or '扫码登录失败'}
    except Exception as e:
        log_with_user('error', f"检查轻量扫码登录状态异常: {str(e)}", current_user)
        return {'status': 'error', 'message': str(e)}


async def process_qr_login_cookies(cookies: str, unb: str, current_user: Dict[str, Any]) -> Dict[str, Any]:
    """处理扫码登录获取的Cookie - 先获取真实cookie再保存到数据库"""
    try:
        user_id = current_user['user_id']

        # 检查是否已存在相同unb的账号
        existing_cookies = db_manager.get_all_cookies(user_id)
        existing_account_id = None
        previous_cookie_value = None

        for account_id, cookie_value in existing_cookies.items():
            try:
                # 解析现有Cookie中的unb
                existing_cookie_dict = trans_cookies(cookie_value)
                if existing_cookie_dict.get('unb') == unb:
                    existing_account_id = account_id
                    previous_cookie_value = cookie_value
                    break
            except:
                continue

        # 确定账号ID
        if existing_account_id:
            account_id = existing_account_id
            is_new_account = False
            log_with_user('info', f"扫码登录找到现有账号: {account_id}, UNB: {unb}", current_user)
        else:
            # 创建新账号，使用unb作为账号ID
            account_id = unb

            # 确保账号ID唯一
            counter = 1
            original_account_id = account_id
            while account_id in existing_cookies:
                account_id = f"{original_account_id}_{counter}"
                counter += 1

            is_new_account = True
            log_with_user('info', f"扫码登录准备创建新账号: {account_id}, UNB: {unb}", current_user)

        # 第一步：使用扫码cookie获取真实cookie
        log_with_user('info', f"开始使用扫码cookie获取真实cookie: {account_id}", current_user)

        # 记录扫码登录到风控日志
        risk_log_id = None
        risk_session_id = _new_risk_log_session_id('qr')
        risk_log_started_at = time.time()
        try:
            risk_log_id = db_manager.add_risk_control_log(
                cookie_id=account_id,
                event_type='cookie_refresh',
                session_id=risk_session_id,
                trigger_scene='qr_login',
                result_code='qr_cookie_refresh_started',
                event_description='扫码登录获取真实Cookie',
                processing_status='processing',
                event_meta=_build_risk_event_meta({
                    'account_id': account_id,
                    'is_new_account': is_new_account,
                })
            )
        except Exception as log_e:
            logger.error(f"记录风控日志失败: {log_e}")

        try:
            # 创建一个临时的XianyuLive实例来执行cookie刷新
            from XianyuAutoAsync import XianyuLive

            # 使用扫码登录的cookie创建临时实例
            temp_instance = XianyuLive(
                cookies_str=cookies,
                cookie_id=account_id,
                user_id=user_id,
                register_instance=False,
            )

            # 执行cookie刷新获取真实cookie
            refresh_success = await temp_instance.refresh_cookies_from_qr_login(
                qr_cookies_str=cookies,
                cookie_id=account_id,
                user_id=user_id
            )

            if refresh_success:
                log_with_user('info', f"扫码登录真实cookie获取成功: {account_id}", current_user)

                # 从数据库获取刚刚保存的真实cookie
                updated_cookie_info = db_manager.get_cookie_by_id(account_id)
                if updated_cookie_info:
                    real_cookies = updated_cookie_info['cookies_str']
                    log_with_user('info', f"已获取真实cookie，长度: {len(real_cookies)}", current_user)

                    qr_login_grace_minutes = max(5, int(RISK_CONTROL.get('qr_login_grace_minutes', 15) or 15))
                    qr_login_grace_until = int(time.time() + (qr_login_grace_minutes * 60))
                    task_restarted = False
                    warning_message = None
                    final_cookies = temp_instance.cookies_str or real_cookies

                    try:
                        if cookie_manager.manager:
                            if is_new_account:
                                cookie_manager.manager.add_cookie(account_id, final_cookies, user_id=user_id)
                                log_with_user('info', f"已将真实cookie添加到cookie_manager: {account_id}", current_user)
                            else:
                                # refresh_cookies_from_qr_login 已经保存到数据库了，这里不需要再保存
                                cookie_manager.manager.update_cookie(account_id, final_cookies, save_to_db=False)
                                log_with_user('info', f"已更新cookie_manager中的真实cookie: {account_id}", current_user)
                            task_restarted = True
                            db_manager.set_cookie_qr_login_grace_until(account_id, qr_login_grace_until)
                            XianyuLive.mark_qr_login_grace(account_id, stage='real_cookie_ready', grace_until=qr_login_grace_until)
                            # 扫码刚拿到全新可信 cookie，立即清掉旧的密码登录失败退避，
                            # 否则 init() 会被旧的 slider_failed/credentials 退避 skip，
                            # 表现为"扫码完成但 WS 起不来"（详见 22:43 / 22:08 那两次链路）。
                            XianyuLive.clear_password_login_failure_backoff(account_id)
                            log_with_user('info', f"扫码成功后已清除密码登录失败退避: {account_id}", current_user)
                            warning_message = f"真实Cookie已获取，账号任务已切换；为降低再次触发风控的概率，将进入 {qr_login_grace_minutes} 分钟稳定期，稳定期内不自动预热Token"
                            log_with_user('warning', f"{warning_message}: {account_id}", current_user)
                        else:
                            warning_message = "真实Cookie已获取，但任务管理器未初始化，未启动账号任务"
                            log_with_user('warning', f"{warning_message}: {account_id}", current_user)
                    except Exception as task_switch_e:
                        db_manager.set_cookie_qr_login_grace_until(account_id, 0)
                        XianyuLive.clear_qr_login_grace(account_id)
                        warning_message = f"真实Cookie已获取，但切换账号任务失败: {str(task_switch_e)}"
                        log_with_user('warning', f"{warning_message}: {account_id}", current_user)

                    if not task_restarted:
                        db_manager.set_cookie_qr_login_grace_until(account_id, 0)
                        XianyuLive.clear_qr_login_grace(account_id)
                        if not warning_message:
                            warning_message = "真实Cookie已获取，但任务管理器未初始化，未启动账号任务"
                            log_with_user('warning', f"{warning_message}: {account_id}", current_user)
                        if is_new_account:
                            db_manager.delete_cookie(account_id)
                            log_with_user('warning', f"扫码登录未完成切换，已删除临时创建的新账号记录: {account_id}", current_user)
                        elif previous_cookie_value:
                            db_manager.update_cookie_account_info(account_id, cookie_value=previous_cookie_value)
                            log_with_user('warning', f"扫码登录未完成切换，已回滚现有账号Cookie: {account_id}", current_user)
                        else:
                            log_with_user('warning', f"扫码登录未完成切换，但未找到可回滚的旧Cookie: {account_id}", current_user)

                    # 更新风控日志状态
                    if risk_log_id:
                        try:
                            if task_restarted:
                                processing_result = '扫码登录真实Cookie获取成功，账号任务已启动'
                                processing_result += f'；已进入 {qr_login_grace_minutes} 分钟稳定期，稳定期内不自动预热Token'
                                db_manager.update_risk_control_log(
                                    log_id=risk_log_id,
                                    processing_status='success',
                                    processing_result=processing_result,
                                    session_id=risk_session_id,
                                    trigger_scene='qr_login',
                                    result_code='qr_cookie_refresh_success',
                                    duration_ms=max(0, int((time.time() - risk_log_started_at) * 1000)),
                                    event_meta=_build_risk_event_meta({
                                        'account_id': account_id,
                                        'is_new_account': is_new_account,
                                        'task_restarted': task_restarted,
                                        'token_prewarmed': False,
                                    })
                                )
                            else:
                                db_manager.update_risk_control_log(
                                    log_id=risk_log_id,
                                    processing_status='failed',
                                    error_message=(warning_message or '账号任务未启动')[:200],
                                    processing_result='扫码登录真实Cookie获取成功，但未切换到新任务',
                                    session_id=risk_session_id,
                                    trigger_scene='qr_login',
                                    result_code='qr_cookie_task_not_started',
                                    duration_ms=max(0, int((time.time() - risk_log_started_at) * 1000)),
                                    event_meta=_build_risk_event_meta({
                                        'account_id': account_id,
                                        'is_new_account': is_new_account,
                                        'task_restarted': task_restarted,
                                        'token_prewarmed': False,
                                    })
                                )
                        except Exception:
                            pass

                    return {
                        'account_id': account_id,
                        'is_new_account': is_new_account,
                        'real_cookie_refreshed': task_restarted,  # 回滚时为 False，成功切换时为 True
                        'cookie_length': len(final_cookies),
                        'token_prewarmed': False,
                        'task_restarted': task_restarted,
                        'warning_message': warning_message
                    }
                else:
                    log_with_user('error', f"无法从数据库获取真实cookie: {account_id}", current_user)
                    if risk_log_id:
                        try:
                            db_manager.update_risk_control_log(
                                log_id=risk_log_id,
                                processing_status='failed',
                                error_message='无法从数据库获取真实cookie',
                                session_id=risk_session_id,
                                trigger_scene='qr_login',
                                result_code='qr_cookie_missing_after_refresh',
                                duration_ms=max(0, int((time.time() - risk_log_started_at) * 1000)),
                                event_meta=_build_risk_event_meta({'account_id': account_id, 'is_new_account': is_new_account})
                            )
                        except Exception:
                            pass
                    # 降级处理：使用原始扫码cookie
                    return await _fallback_save_qr_cookie(account_id, cookies, user_id, is_new_account, current_user, "无法从数据库获取真实cookie")
            else:
                log_with_user('warning', f"扫码登录真实cookie获取失败: {account_id}", current_user)
                if risk_log_id:
                    try:
                        db_manager.update_risk_control_log(
                            log_id=risk_log_id,
                            processing_status='failed',
                            error_message='真实cookie获取失败',
                            session_id=risk_session_id,
                            trigger_scene='qr_login',
                            result_code='qr_cookie_refresh_failed',
                            duration_ms=max(0, int((time.time() - risk_log_started_at) * 1000)),
                            event_meta=_build_risk_event_meta({'account_id': account_id, 'is_new_account': is_new_account})
                        )
                    except Exception:
                        pass
                # 降级处理：使用原始扫码cookie
                return await _fallback_save_qr_cookie(account_id, cookies, user_id, is_new_account, current_user, "真实cookie获取失败")

        except Exception as refresh_e:
            log_with_user('error', f"扫码登录真实cookie获取异常: {str(refresh_e)}", current_user)
            if risk_log_id:
                try:
                    db_manager.update_risk_control_log(
                        log_id=risk_log_id,
                        processing_status='failed',
                        error_message=str(refresh_e)[:200],
                        session_id=risk_session_id,
                        trigger_scene='qr_login',
                        result_code='qr_cookie_refresh_exception',
                        duration_ms=max(0, int((time.time() - risk_log_started_at) * 1000)),
                        event_meta=_build_risk_event_meta({'account_id': account_id, 'is_new_account': is_new_account})
                    )
                except Exception:
                    pass
            # 降级处理：使用原始扫码cookie
            return await _fallback_save_qr_cookie(account_id, cookies, user_id, is_new_account, current_user, f"获取真实cookie异常: {str(refresh_e)}")

    except Exception as e:
        log_with_user('error', f"处理扫码登录Cookie失败: {str(e)}", current_user)
        raise e


async def _fallback_save_qr_cookie(account_id: str, cookies: str, user_id: int, is_new_account: bool, current_user: Dict[str, Any], error_reason: str) -> Dict[str, Any]:
    """降级处理：当无法获取真实cookie时，保存原始扫码cookie"""
    try:
        log_with_user('warning', f"降级处理 - 保存原始扫码cookie: {account_id}, 原因: {error_reason}", current_user)

        # 保存原始扫码cookie到数据库
        if is_new_account:
            db_manager.save_cookie(account_id, cookies, user_id)
            log_with_user('info', f"降级处理 - 新账号原始cookie已保存: {account_id}", current_user)
        else:
            # 现有账号使用 update_cookie_account_info 避免覆盖其他字段
            db_manager.update_cookie_account_info(account_id, cookie_value=cookies)
            log_with_user('info', f"降级处理 - 现有账号原始cookie已更新: {account_id}", current_user)

        # 添加到或更新cookie_manager
        if cookie_manager.manager:
            if is_new_account:
                cookie_manager.manager.add_cookie(account_id, cookies)
                log_with_user('info', f"降级处理 - 已将原始cookie添加到cookie_manager: {account_id}", current_user)
            else:
                # update_cookie_account_info 已经保存到数据库了，这里不需要再保存
                cookie_manager.manager.update_cookie(account_id, cookies, save_to_db=False)
                log_with_user('info', f"降级处理 - 已更新cookie_manager中的原始cookie: {account_id}", current_user)

        return {
            'account_id': account_id,
            'is_new_account': is_new_account,
            'real_cookie_refreshed': False,
            'fallback_reason': error_reason,
            'cookie_length': len(cookies)
        }

    except Exception as fallback_e:
        log_with_user('error', f"降级处理失败: {str(fallback_e)}", current_user)
        raise fallback_e


@app.post("/qr-login/refresh-cookies")
async def refresh_cookies_from_qr_login(
    request: Dict[str, Any],
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """使用扫码登录获取的cookie访问指定界面获取真实cookie并存入数据库"""
    try:
        qr_cookies = request.get('qr_cookies')
        cookie_id = request.get('cookie_id')

        if not qr_cookies:
            return {'success': False, 'message': '缺少扫码登录cookie'}

        if not cookie_id:
            return {'success': False, 'message': '缺少cookie_id'}

        # 校验账号归属，防止跨租户覆盖他人账号 Cookie
        cookie_id = _ensure_cookie_access(cookie_id, current_user)

        log_with_user('info', f"开始使用扫码cookie刷新真实cookie: {cookie_id}", current_user)

        # 记录扫码刷新Cookie到风控日志
        risk_log_id = None
        risk_session_id = _new_risk_log_session_id('qrrefresh')
        risk_log_started_at = time.time()
        try:
            risk_log_id = db_manager.add_risk_control_log(
                cookie_id=cookie_id,
                event_type='cookie_refresh',
                session_id=risk_session_id,
                trigger_scene='manual_qr_refresh',
                result_code='manual_qr_refresh_started',
                event_description='手动触发扫码Cookie刷新',
                processing_status='processing',
                event_meta=_build_risk_event_meta({'account_id': cookie_id})
            )
        except Exception as log_e:
            logger.error(f"记录风控日志失败: {log_e}")

        # 创建一个临时的XianyuLive实例来执行cookie刷新
        from XianyuAutoAsync import XianyuLive

        # 使用扫码登录的cookie创建临时实例
        temp_instance = XianyuLive(
            cookies_str=qr_cookies,
            cookie_id=cookie_id,
            user_id=current_user['user_id'],
            register_instance=False,
        )

        # 执行cookie刷新
        success = await temp_instance.refresh_cookies_from_qr_login(
            qr_cookies_str=qr_cookies,
            cookie_id=cookie_id,
            user_id=current_user['user_id']
        )

        if success:
            log_with_user('info', f"扫码cookie刷新成功: {cookie_id}", current_user)

            # 更新风控日志状态
            if risk_log_id:
                try:
                    db_manager.update_risk_control_log(
                        log_id=risk_log_id,
                        processing_status='success',
                        processing_result='扫码Cookie刷新成功',
                        session_id=risk_session_id,
                        trigger_scene='manual_qr_refresh',
                        result_code='manual_qr_refresh_success',
                        duration_ms=max(0, int((time.time() - risk_log_started_at) * 1000)),
                        event_meta=_build_risk_event_meta({'account_id': cookie_id})
                    )
                except Exception:
                    pass

            # 如果cookie_manager存在，更新其中的cookie
            if cookie_manager.manager:
                # 从数据库获取更新后的cookie
                updated_cookie_info = db_manager.get_cookie_by_id(cookie_id)
                if updated_cookie_info:
                    # refresh_cookies_from_qr_login 已经保存到数据库了，这里不需要再保存
                    cookie_manager.manager.update_cookie(cookie_id, updated_cookie_info['cookies_str'], save_to_db=False)
                    log_with_user('info', f"已更新cookie_manager中的cookie: {cookie_id}", current_user)

            return {
                'success': True,
                'message': '真实cookie获取并保存成功',
                'cookie_id': cookie_id
            }
        else:
            log_with_user('error', f"扫码cookie刷新失败: {cookie_id}", current_user)
            # 更新风控日志状态
            if risk_log_id:
                try:
                    db_manager.update_risk_control_log(
                        log_id=risk_log_id,
                        processing_status='failed',
                        error_message='获取真实cookie失败',
                        session_id=risk_session_id,
                        trigger_scene='manual_qr_refresh',
                        result_code='manual_qr_refresh_failed',
                        duration_ms=max(0, int((time.time() - risk_log_started_at) * 1000)),
                        event_meta=_build_risk_event_meta({'account_id': cookie_id})
                    )
                except Exception:
                    pass
            return {'success': False, 'message': '获取真实cookie失败'}

    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"扫码cookie刷新异常: {str(e)}", current_user)
        # 更新风控日志状态
        if risk_log_id:
            try:
                db_manager.update_risk_control_log(
                    log_id=risk_log_id,
                    processing_status='failed',
                    error_message=str(e)[:200],
                    session_id=risk_session_id,
                    trigger_scene='manual_qr_refresh',
                    result_code='manual_qr_refresh_exception',
                    duration_ms=max(0, int((time.time() - risk_log_started_at) * 1000)),
                    event_meta=_build_risk_event_meta({'account_id': cookie_id})
                )
            except Exception:
                pass
        return {'success': False, 'message': f'刷新cookie失败: {str(e)}'}


@app.post("/qr-login/reset-cooldown/{cookie_id}")
async def reset_qr_cookie_refresh_cooldown(
    cookie_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """重置指定账号的扫码登录Cookie刷新冷却时间"""
    try:
        log_with_user('info', f"重置扫码登录Cookie刷新冷却时间: {cookie_id}", current_user)

        # 检查cookie是否存在且归属当前用户
        cookie_info = db_manager.get_cookie_details(cookie_id)
        if not cookie_info:
            return {'success': False, 'message': '账号不存在'}
        if cookie_info.get('user_id') != current_user['user_id']:
            raise HTTPException(status_code=403, detail='无权限操作该Cookie')

        # 如果cookie_manager中有对应的实例，直接重置
        instance = cookie_manager.manager.get_xianyu_instance(cookie_id) if cookie_manager.manager else None
        if instance:
            remaining_time_before = instance.get_qr_cookie_refresh_remaining_time()
            instance.reset_qr_cookie_refresh_flag()

            log_with_user('info', f"已重置账号 {cookie_id} 的扫码登录冷却时间，原剩余时间: {remaining_time_before}秒", current_user)

            return {
                'success': True,
                'message': '扫码登录Cookie刷新冷却时间已重置',
                'cookie_id': cookie_id,
                'previous_remaining_time': remaining_time_before
            }
        else:
            # 如果没有活跃实例，返回成功（因为没有冷却时间需要重置）
            log_with_user('info', f"账号 {cookie_id} 没有活跃实例，无需重置冷却时间", current_user)
            return {
                'success': True,
                'message': '账号没有活跃实例，无需重置冷却时间',
                'cookie_id': cookie_id
            }

    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"重置扫码登录冷却时间异常: {str(e)}", current_user)
        return {'success': False, 'message': f'重置冷却时间失败: {str(e)}'}


@app.get("/qr-login/cooldown-status/{cookie_id}")
async def get_qr_cookie_refresh_cooldown_status(
    cookie_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """获取指定账号的扫码登录Cookie刷新冷却状态"""
    try:
        # 检查cookie是否存在且归属当前用户
        cookie_info = db_manager.get_cookie_details(cookie_id)
        if not cookie_info:
            return {'success': False, 'message': '账号不存在'}
        if cookie_info.get('user_id') != current_user['user_id']:
            raise HTTPException(status_code=403, detail='无权限操作该Cookie')

        # 如果cookie_manager中有对应的实例，获取冷却状态
        instance = cookie_manager.manager.get_xianyu_instance(cookie_id) if cookie_manager.manager else None
        if instance:
            remaining_time = instance.get_qr_cookie_refresh_remaining_time()
            cooldown_duration = instance.qr_cookie_refresh_cooldown
            last_refresh_time = instance.last_qr_cookie_refresh_time

            return {
                'success': True,
                'cookie_id': cookie_id,
                'remaining_time': remaining_time,
                'cooldown_duration': cooldown_duration,
                'last_refresh_time': last_refresh_time,
                'is_in_cooldown': remaining_time > 0,
                'remaining_minutes': remaining_time // 60,
                'remaining_seconds': remaining_time % 60
            }
        else:
            return {
                'success': True,
                'cookie_id': cookie_id,
                'remaining_time': 0,
                'cooldown_duration': 600,  # 默认10分钟
                'last_refresh_time': 0,
                'is_in_cooldown': False,
                'message': '账号没有活跃实例'
            }

    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"获取扫码登录冷却状态异常: {str(e)}", current_user)
        return {'success': False, 'message': f'获取冷却状态失败: {str(e)}'}


@app.put('/cookies/{cid}/status')
def update_cookie_status(cid: str, status_data: CookieStatusIn, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新账号的启用/禁用状态"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail='CookieManager 未就绪')
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        cookie_manager.manager.update_cookie_status(cid, status_data.enabled)
        status_note = ''
        if status_data.enabled:
            db_manager.update_cookie_status_note(cid, '')
        else:
            cookie_details = db_manager.get_cookie_details(cid)
            status_note = cookie_details.get('status_note', '') if cookie_details else ''
        return {'msg': 'status updated', 'enabled': status_data.enabled, 'status_note': status_note}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


# ------------------------- 默认回复管理接口 -------------------------

@app.get('/default-replies/{cid}')
def get_default_reply(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取指定账号的默认回复设置"""
    from db_manager import db_manager
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限访问该Cookie")

        result = db_manager.get_default_reply(cid)
        if result is None:
            # 如果没有设置，返回默认值
            return {'enabled': False, 'reply_content': '', 'reply_once': False}
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put('/default-replies/{cid}')
def update_default_reply(cid: str, reply_data: DefaultReplyIn, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新指定账号的默认回复设置"""
    from db_manager import db_manager
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        db_manager.save_default_reply(cid, reply_data.enabled, reply_data.reply_content, reply_data.reply_once)
        return {'msg': 'default reply updated', 'enabled': reply_data.enabled, 'reply_once': reply_data.reply_once}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get('/default-replies')
def get_all_default_replies(current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取当前用户所有账号的默认回复设置"""
    from db_manager import db_manager
    try:
        # 只返回当前用户的默认回复设置
        user_id = current_user['user_id']
        user_cookies = db_manager.get_all_cookies(user_id)

        all_replies = db_manager.get_all_default_replies()
        # 过滤只属于当前用户的回复设置
        user_replies = {cid: reply for cid, reply in all_replies.items() if cid in user_cookies}
        return user_replies
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete('/default-replies/{cid}')
def delete_default_reply(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """删除指定账号的默认回复设置"""
    from db_manager import db_manager
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        success = db_manager.delete_default_reply(cid)
        if success:
            return {'msg': 'default reply deleted'}
        else:
            raise HTTPException(status_code=400, detail='删除失败')
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post('/default-replies/{cid}/clear-records')
def clear_default_reply_records(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """清空指定账号的默认回复记录"""
    from db_manager import db_manager
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        db_manager.clear_default_reply_records(cid)
        return {'msg': 'default reply records cleared'}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ------------------------- 通知渠道管理接口 -------------------------

@app.get('/notification-channels')
def get_notification_channels(current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取所有通知渠道"""
    from db_manager import db_manager
    try:
        user_id = current_user['user_id']
        return db_manager.get_notification_channels(user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post('/notification-channels')
def create_notification_channel(channel_data: NotificationChannelIn, current_user: Dict[str, Any] = Depends(get_current_user)):
    """创建通知渠道"""
    from db_manager import db_manager
    try:
        user_id = current_user['user_id']
        validate_channel_templates(parse_notification_config(channel_data.config))
        channel_id = db_manager.create_notification_channel(
            channel_data.name,
            channel_data.type,
            channel_data.config,
            user_id
        )
        return {'msg': 'notification channel created', 'id': channel_id}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get('/notification-channels/{channel_id}')
def get_notification_channel(channel_id: int, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取指定通知渠道"""
    from db_manager import db_manager
    try:
        user_id = current_user['user_id']
        channel = db_manager.get_notification_channel(channel_id, user_id=user_id)
        if not channel:
            raise HTTPException(status_code=404, detail='通知渠道不存在')
        return channel
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put('/notification-channels/{channel_id}')
def update_notification_channel(channel_id: int, channel_data: NotificationChannelUpdate, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新通知渠道"""
    from db_manager import db_manager
    try:
        user_id = current_user['user_id']
        validate_channel_templates(parse_notification_config(channel_data.config))
        success = db_manager.update_notification_channel(
            channel_id,
            channel_data.name,
            channel_data.config,
            channel_data.enabled,
            user_id=user_id
        )
        if success:
            return {'msg': 'notification channel updated'}
        else:
            raise HTTPException(status_code=404, detail='通知渠道不存在')
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete('/notification-channels/{channel_id}')
def delete_notification_channel(channel_id: int, current_user: Dict[str, Any] = Depends(get_current_user)):
    """删除通知渠道"""
    from db_manager import db_manager
    try:
        user_id = current_user['user_id']
        success = db_manager.delete_notification_channel(channel_id, user_id=user_id)
        if success:
            return {'msg': 'notification channel deleted'}
        else:
            raise HTTPException(status_code=404, detail='通知渠道不存在')
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ------------------------- 消息通知配置接口 -------------------------

@app.get('/message-notifications')
def get_all_message_notifications(current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取当前用户所有账号的消息通知配置"""
    from db_manager import db_manager
    try:
        # 只返回当前用户的消息通知配置
        user_id = current_user['user_id']
        user_cookies = db_manager.get_all_cookies(user_id)

        all_notifications = db_manager.get_all_message_notifications()
        # 过滤只属于当前用户的通知配置
        user_notifications = {cid: notifications for cid, notifications in all_notifications.items() if cid in user_cookies}
        return user_notifications
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get('/message-notifications/{cid}')
def get_account_notifications(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取指定账号的消息通知配置"""
    from db_manager import db_manager
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限访问该Cookie")

        return db_manager.get_account_notifications(cid)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post('/message-notifications/{cid}')
def set_message_notification(cid: str, notification_data: MessageNotificationIn, current_user: Dict[str, Any] = Depends(get_current_user)):
    """设置账号的消息通知"""
    from db_manager import db_manager
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        # 检查通知渠道是否存在
        channel = db_manager.get_notification_channel(notification_data.channel_id, user_id=user_id)
        if not channel:
            raise HTTPException(status_code=404, detail='通知渠道不存在')

        success = db_manager.set_message_notification(cid, notification_data.channel_id, notification_data.enabled)
        if success:
            return {'msg': 'message notification set'}
        else:
            raise HTTPException(status_code=400, detail='设置失败')
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete('/message-notifications/account/{cid}')
def delete_account_notifications(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """删除账号的所有消息通知配置"""
    from db_manager import db_manager
    try:
        user_id = current_user['user_id']
        user_cookies = db_manager.get_all_cookies(user_id)
        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        success = db_manager.delete_account_notifications(cid, user_id=user_id)
        if success:
            return {'msg': 'account notifications deleted'}
        else:
            raise HTTPException(status_code=404, detail='账号通知配置不存在')
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete('/message-notifications/{notification_id}')
def delete_message_notification(notification_id: int, current_user: Dict[str, Any] = Depends(get_current_user)):
    """删除消息通知配置"""
    from db_manager import db_manager
    try:
        user_id = current_user['user_id']
        success = db_manager.delete_message_notification(notification_id, user_id=user_id)
        if success:
            return {'msg': 'message notification deleted'}
        else:
            raise HTTPException(status_code=404, detail='通知配置不存在')
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ------------------------- 通知模板接口 -------------------------

@app.get('/notification-templates')
def get_notification_templates(current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取所有通知模板"""
    from db_manager import db_manager
    try:
        templates = db_manager.get_all_notification_templates()
        return {'templates': templates}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class TestNotificationIn(BaseModel):
    template_type: str
    template: str


@app.post('/notification-templates/test')
async def test_notification_template(data: TestNotificationIn, current_user: Dict[str, Any] = Depends(get_current_user)):
    """发送测试通知"""
    import time as time_module
    import aiohttp
    from db_manager import db_manager

    try:
        if data.template_type not in SUPPORTED_NOTIFICATION_TEMPLATE_TYPES:
            raise HTTPException(status_code=400, detail='无效的模板类型')

        # 获取所有已启用的通知渠道（不记录渠道 config 里的密钥/Token）
        channels = db_manager.get_notification_channels(current_user['user_id'])
        enabled_channels = [c for c in channels if c.get('enabled', False)]
        logger.info(
            f"测试通知渠道统计: total={len(channels)}, enabled={len(enabled_channels)}, "
            f"types={[c.get('type') for c in enabled_channels]}"
        )

        if not enabled_channels:
            raise HTTPException(status_code=400, detail='没有已启用的通知渠道，请先在「通知渠道」页面配置')

        # 准备测试数据
        test_data = {
            'message': {
                'account_id': '测试账号',
                'buyer_name': '测试买家',
                'buyer_id': '123456789',
                'item_id': '987654321',
                'chat_id': 'test_chat_001',
                'message': '这是一条测试消息',
                'time': time_module.strftime('%Y-%m-%d %H:%M:%S')
            },
            'token_refresh': {
                'account_id': '测试账号',
                'time': time_module.strftime('%Y-%m-%d %H:%M:%S'),
                'error_message': '这是一条测试异常信息',
                'verification_url': 'https://example.com/verify'
            },
            'delivery': {
                'account_id': '测试账号',
                'buyer_name': '测试买家',
                'buyer_id': '234567890',
                'item_id': '876543210',
                'chat_id': 'test_chat_002',
                'result': '测试发货成功',
                'time': time_module.strftime('%Y-%m-%d %H:%M:%S')
            },
            'slider_success': {
                'account_id': '测试账号',
                'time': time_module.strftime('%Y-%m-%d %H:%M:%S'),
                'status_text': 'cookies已自动更新到数据库'
            },
            'face_verify': {
                'account_id': '测试账号',
                'time': time_module.strftime('%Y-%m-%d %H:%M:%S'),
                'verification_action': '请点击验证链接完成验证:',
                'verification_url': 'https://passport.goofish.com/mini_login.htm?example=test',
                'verification_type': '身份验证'
            },
            'password_login_success': {
                'account_id': '测试账号',
                'time': time_module.strftime('%Y-%m-%d %H:%M:%S'),
                'cookie_count': '30'
            },
            'cookie_refresh_success': {
                'account_id': '测试账号',
                'time': time_module.strftime('%Y-%m-%d %H:%M:%S'),
                'cookie_count': '30'
            },
            'account_paused': {
                'account_id': '测试账号',
                'status_note': '待二维码验证',
                'pause_reason': '二维码验证',
                'time': time_module.strftime('%Y-%m-%d %H:%M:%S'),
                'error_message': '检测到需要人工完成的二维码验证',
                'verification_url': 'https://passport.goofish.com/mini_login.htm?example=test',
                'action_hint': '请先完成验证，再恢复账号运行。'
            }
        }

        # 格式化模板（单轮替换，防止二次展开）
        from utils.notification_dispatcher import format_notification_template
        from utils.outbound_guard import OutboundURLBlockedError, validate_outbound_url

        template = format_notification_template(data.template, **test_data.get(data.template_type, {}))

        # 发送测试通知到所有已启用的渠道
        success_channels = []
        failed_channels = []

        for channel in enabled_channels:
            channel_type = channel.get('type', '')
            channel_name = channel.get('name', channel_type)
            config_str = channel.get('config', '{}')
            logger.info(f"处理测试通知渠道: name={channel_name}, type={channel_type}")

            try:
                import json
                config_data = json.loads(config_str) if isinstance(config_str, str) else config_str

                # 根据渠道类型发送通知
                if channel_type == 'feishu' or channel_type == 'lark':
                    webhook_url = config_data.get('webhook_url', '')
                    secret = config_data.get('secret', '')
                    logger.info(f"飞书渠道测试: has_webhook={bool(webhook_url)}, has_secret={bool(secret)}")
                    if webhook_url:
                        validate_outbound_url(webhook_url)
                        import hmac
                        import hashlib
                        import base64

                        # 生成签名（按照实际发送逻辑）
                        timestamp = str(int(time_module.time()))
                        sign = ""

                        if secret:
                            string_to_sign = f'{timestamp}\n{secret}'
                            hmac_code = hmac.new(
                                string_to_sign.encode('utf-8'),
                                ''.encode('utf-8'),
                                digestmod=hashlib.sha256
                            ).digest()
                            sign = base64.b64encode(hmac_code).decode('utf-8')
                            logger.info(f"飞书签名: timestamp={timestamp}")

                        # 构建请求数据
                        payload = {
                            "msg_type": "text",
                            "content": {
                                "text": f"【测试通知】\n\n{template}"
                            },
                            "timestamp": timestamp
                        }

                        if sign:
                            payload["sign"] = sign

                        logger.info(f"发送飞书测试通知: channel={channel_name}, signed={bool(sign)}")
                        timeout = aiohttp.ClientTimeout(total=10)
                        async with aiohttp.ClientSession(timeout=timeout) as session:
                            async with session.post(webhook_url, json=payload, allow_redirects=False) as resp:
                                resp_text = await resp.text()
                                logger.info(f"飞书响应: status={resp.status}, body={resp_text}")
                                if resp.status == 200:
                                    try:
                                        resp_json = json.loads(resp_text)
                                        if resp_json.get('code', 0) == 0:
                                            success_channels.append(channel_name)
                                        else:
                                            failed_channels.append(f"{channel_name} ({resp_json.get('msg', resp_text[:50])})")
                                    except:
                                        success_channels.append(channel_name)
                                else:
                                    failed_channels.append(f"{channel_name} (HTTP {resp.status}: {resp_text[:50]})")
                    else:
                        failed_channels.append(f"{channel_name} (未配置webhook_url)")

                elif channel_type == 'dingtalk' or channel_type == 'ding_talk':
                    webhook_url = config_data.get('webhook_url', '')
                    if webhook_url:
                        validate_outbound_url(webhook_url)
                        payload = {
                            "msgtype": "text",
                            "text": {
                                "content": f"【测试通知】\n\n{template}"
                            }
                        }
                        timeout = aiohttp.ClientTimeout(total=10)
                        async with aiohttp.ClientSession(timeout=timeout) as session:
                            async with session.post(webhook_url, json=payload, allow_redirects=False) as resp:
                                resp_text = await resp.text()
                                logger.info(f"钉钉响应: status={resp.status}, body={resp_text}")
                                if resp.status == 200:
                                    success_channels.append(channel_name)
                                else:
                                    failed_channels.append(f"{channel_name} (HTTP {resp.status})")

                elif channel_type == 'bark':
                    server_url = str(config_data.get('server_url', 'https://api.day.app') or 'https://api.day.app').rstrip('/')
                    device_key = str(config_data.get('device_key', '') or '').strip()
                    if device_key:
                        import urllib.parse
                        encoded_key = urllib.parse.quote(device_key, safe='')
                        encoded_template = urllib.parse.quote(template, safe='')
                        url = f"{server_url}/{encoded_key}/测试通知/{encoded_template}"
                        validate_outbound_url(url)
                        timeout = aiohttp.ClientTimeout(total=10)
                        async with aiohttp.ClientSession(timeout=timeout) as session:
                            async with session.get(url, allow_redirects=False) as resp:
                                if resp.status == 200:
                                    success_channels.append(channel_name)
                                else:
                                    failed_channels.append(f"{channel_name} (HTTP {resp.status})")

                elif channel_type == 'telegram':
                    bot_token = str(config_data.get('bot_token', '') or '').strip()
                    chat_id = config_data.get('chat_id', '')
                    if bot_token and chat_id:
                        if not re.fullmatch(r'[A-Za-z0-9:_-]{3,128}', bot_token):
                            failed_channels.append(f"{channel_name} (Bot Token 格式非法)")
                            continue
                        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
                        payload = {
                            "chat_id": chat_id,
                            "text": f"【测试通知】\n\n{template}"
                        }
                        timeout = aiohttp.ClientTimeout(total=10)
                        async with aiohttp.ClientSession(timeout=timeout) as session:
                            async with session.post(url, json=payload, allow_redirects=False) as resp:
                                if resp.status == 200:
                                    success_channels.append(channel_name)
                                else:
                                    failed_channels.append(f"{channel_name} (HTTP {resp.status})")

                elif channel_type == 'webhook':
                    webhook_url = config_data.get('webhook_url', '')
                    if webhook_url:
                        validate_outbound_url(webhook_url)
                        payload = {
                            "title": "测试通知",
                            "content": template,
                            "type": data.template_type
                        }
                        timeout = aiohttp.ClientTimeout(total=10)
                        async with aiohttp.ClientSession(timeout=timeout) as session:
                            async with session.post(webhook_url, json=payload, allow_redirects=False) as resp:
                                if resp.status == 200:
                                    success_channels.append(channel_name)
                                else:
                                    failed_channels.append(f"{channel_name} (HTTP {resp.status})")

                elif channel_type == 'email':
                    failed_channels.append(f"{channel_name} (邮件测试暂不支持)")

                else:
                    failed_channels.append(f"{channel_name} (不支持的渠道类型)")

            except OutboundURLBlockedError as sec_err:
                logger.warning(f"渠道 {channel_name} 测试通知地址被安全策略拦截: {sec_err}")
                failed_channels.append(f"{channel_name} (安全拦截: {sec_err})")

            except Exception as e:
                logger.error(f"渠道 {channel_name} 发送失败: {e}")
                import traceback
                logger.error(traceback.format_exc())
                failed_channels.append(f"{channel_name} ({str(e)})")

        # 返回结果
        if success_channels:
            return {
                'success': True,
                'message': f'测试通知发送成功: {", ".join(success_channels)}',
                'success_channels': success_channels,
                'failed_channels': failed_channels
            }
        else:
            raise HTTPException(
                status_code=400,
                detail=f'所有渠道发送失败: {", ".join(failed_channels)}'
            )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get('/notification-templates/{template_type}')
def get_notification_template(template_type: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取指定类型的通知模板"""
    from db_manager import db_manager
    try:
        if template_type not in SUPPORTED_NOTIFICATION_TEMPLATE_TYPES:
            raise HTTPException(status_code=400, detail='无效的模板类型')

        template = db_manager.get_notification_template(template_type)
        if template:
            return template
        else:
            # 返回默认模板
            default_template = db_manager.get_default_notification_template(template_type)
            return {
                'type': template_type,
                'template': default_template,
                'is_default': True
            }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class NotificationTemplateIn(BaseModel):
    template: str


@app.put('/notification-templates/{template_type}')
def update_notification_template(template_type: str, data: NotificationTemplateIn, admin_user: Dict[str, Any] = Depends(require_admin)):
    """更新全局通知模板（仅管理员）"""
    from db_manager import db_manager
    try:
        if template_type not in SUPPORTED_NOTIFICATION_TEMPLATE_TYPES:
            raise HTTPException(status_code=400, detail='无效的模板类型')

        # 如果模板不存在，在锁内插入默认值
        existing = db_manager.get_notification_template(template_type)
        if not existing:
            default_template = db_manager.get_default_notification_template(template_type)
            with db_manager.lock:
                cursor = db_manager.conn.cursor()
                cursor.execute(
                    'INSERT OR IGNORE INTO notification_templates (type, template) VALUES (?, ?)',
                    (template_type, default_template)
                )
                db_manager.conn.commit()

        success = db_manager.update_notification_template(template_type, data.template)
        if success:
            return {'msg': 'notification template updated'}
        else:
            raise HTTPException(status_code=400, detail='更新失败')
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post('/notification-templates/{template_type}/reset')
def reset_notification_template(template_type: str, admin_user: Dict[str, Any] = Depends(require_admin)):
    """重置全局通知模板为默认值（仅管理员）"""
    from db_manager import db_manager
    try:
        if template_type not in SUPPORTED_NOTIFICATION_TEMPLATE_TYPES:
            raise HTTPException(status_code=400, detail='无效的模板类型')

        success = db_manager.reset_notification_template(template_type)
        if success:
            # 返回重置后的模板
            template = db_manager.get_notification_template(template_type)
            return {'msg': 'notification template reset', 'template': template}
        else:
            raise HTTPException(status_code=400, detail='重置失败')
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get('/notification-templates/{template_type}/default')
def get_default_notification_template(template_type: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取默认通知模板"""
    from db_manager import db_manager
    try:
        if template_type not in SUPPORTED_NOTIFICATION_TEMPLATE_TYPES:
            raise HTTPException(status_code=400, detail='无效的模板类型')

        default_template = db_manager.get_default_notification_template(template_type)
        if default_template:
            return {'type': template_type, 'template': default_template}
        else:
            raise HTTPException(status_code=404, detail='模板不存在')
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ------------------------- 系统设置接口 -------------------------

@app.get('/system-settings')
def get_system_settings(current_user: Dict[str, Any] = Depends(require_user_or_external_scope('accounts:read'))):
    """获取系统设置（非管理员与外部 API Token 仅返回非敏感公开配置，管理员也不下发 SMTP 明文密码）"""
    from db_manager import db_manager
    try:
        settings = db_manager.get_all_system_settings()
        settings.pop('admin_password_hash', None)
        settings['registration_enabled'] = 'true' if is_registration_enabled(settings.get('registration_enabled')) else 'false'
        settings['show_default_login_info'] = 'true' if is_show_login_info_enabled(settings.get('show_default_login_info')) else 'false'

        is_external = current_user.get('auth_type') == 'external_token'
        is_admin = (not is_external) and bool(
            current_user.get('is_admin') or current_user.get('username') == ADMIN_USERNAME
        )
        if not is_admin:
            return {
                key: value
                for key, value in settings.items()
                if key in PUBLIC_READABLE_SYSTEM_SETTING_KEYS
            }

        raw_smtp_password = settings.get('smtp_password', '')
        settings['smtp_password'] = ''
        settings['smtp_password_configured'] = 'true' if bool(raw_smtp_password) else 'false'
        return settings
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put('/system-settings/{key}')
def update_system_setting(
    key: str,
    setting_data: SystemSettingIn,
    admin_user: Dict[str, Any] = Depends(require_admin),
):
    """更新系统设置（仅管理员，且限制在显式白名单键内）"""
    from db_manager import db_manager
    try:
        # 禁止直接修改密码哈希
        if key == 'admin_password_hash':
            raise HTTPException(status_code=400, detail='请使用密码修改接口')

        if key not in ADMIN_MUTABLE_SYSTEM_SETTING_KEYS:
            raise HTTPException(status_code=400, detail='不允许修改该系统设置')

        value = _validate_system_setting_value(key, setting_data.value)
        if key == 'registration_enabled' and value == 'true' and is_registration_forced_disabled():
            raise HTTPException(
                status_code=400,
                detail='注册功能已由环境变量禁用，请先调整 USER_REGISTRATION_ENABLED / FORCE_DISABLE_REGISTRATION 后重启',
            )
        if key == 'show_default_login_info' and value == 'true' and is_show_login_info_forced_disabled():
            raise HTTPException(
                status_code=400,
                detail='默认登录信息展示已由环境变量 SHOW_DEFAULT_LOGIN_INFO 禁用',
            )

        success = db_manager.set_system_setting(key, value, setting_data.description)
        if success:
            return {'msg': 'system setting updated'}
        else:
            raise HTTPException(status_code=400, detail='更新失败')
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ------------------------- 注册设置接口 -------------------------

@app.get('/registration-status')
def get_registration_status():
    """获取注册开关状态（公开接口，无需认证）"""
    from db_manager import db_manager
    try:
        enabled_str = db_manager.get_system_setting('registration_enabled')
        logger.info(f"从数据库获取的注册设置值: '{enabled_str}'")  # 调试信息

        enabled_bool = is_registration_enabled(enabled_str)
        message = '注册功能已开启' if enabled_bool else '注册功能已关闭'

        logger.info(f"解析后的注册状态: enabled={enabled_bool}, message='{message}'")  # 调试信息

        return {
            'enabled': enabled_bool,
            'message': message
        }
    except Exception as e:
        logger.error(f"获取注册状态失败: {e}")
        fallback_enabled = not is_registration_forced_disabled()
        return {
            'enabled': fallback_enabled,
            'message': '注册功能已开启' if fallback_enabled else '注册功能已关闭',
        }


@app.get('/login-info-status')
def get_login_info_status():
    """获取默认登录信息显示状态（公开接口，无需认证）"""
    from db_manager import db_manager
    try:
        enabled_str = db_manager.get_system_setting('show_default_login_info')
        logger.debug(f"从数据库获取的登录信息显示设置值: '{enabled_str}'")

        enabled_bool = is_show_login_info_enabled(enabled_str)

        return {"enabled": enabled_bool}
    except Exception as e:
        logger.error(f"获取登录信息显示状态失败: {e}")
        return {"enabled": False}


class RegistrationSettingUpdate(BaseModel):
    enabled: bool


class LoginInfoSettingUpdate(BaseModel):
    enabled: bool


@app.put('/registration-settings')
def update_registration_settings(setting_data: RegistrationSettingUpdate, admin_user: Dict[str, Any] = Depends(require_admin)):
    """更新注册开关设置（仅管理员）"""
    from db_manager import db_manager
    try:
        enabled = setting_data.enabled
        if enabled and is_registration_forced_disabled():
            raise HTTPException(
                status_code=400,
                detail='注册功能已由环境变量禁用，请先调整 USER_REGISTRATION_ENABLED / FORCE_DISABLE_REGISTRATION 后重启',
            )
        success = db_manager.set_system_setting(
            'registration_enabled',
            'true' if enabled else 'false',
            '是否开启用户注册'
        )
        if success:
            log_with_user('info', f"更新注册设置: {'开启' if enabled else '关闭'}", admin_user)
            return {
                'success': True,
                'enabled': enabled,
                'message': f"注册功能已{'开启' if enabled else '关闭'}"
            }
        else:
            raise HTTPException(status_code=500, detail='更新注册设置失败')
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"更新注册设置失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.put('/login-info-settings')
def update_login_info_settings(setting_data: LoginInfoSettingUpdate, admin_user: Dict[str, Any] = Depends(require_admin)):
    """更新默认登录信息显示设置（仅管理员）"""
    from db_manager import db_manager
    try:
        enabled = setting_data.enabled
        if enabled and is_show_login_info_forced_disabled():
            raise HTTPException(
                status_code=400,
                detail='默认登录信息展示已由环境变量 SHOW_DEFAULT_LOGIN_INFO 禁用',
            )
        success = db_manager.set_system_setting(
            'show_default_login_info',
            'true' if enabled else 'false',
            '是否显示默认登录信息'
        )
        if success:
            log_with_user('info', f"更新登录信息显示设置: {'开启' if enabled else '关闭'}", admin_user)
            return {
                'success': True,
                'enabled': enabled,
                'message': f"默认登录信息显示已{'开启' if enabled else '关闭'}"
            }
        else:
            raise HTTPException(status_code=500, detail='更新登录信息显示设置失败')
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"更新登录信息显示设置失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get('/login-captcha-settings')
def get_login_captcha_settings(admin_user: Dict[str, Any] = Depends(require_admin)):
    """获取登录验证码设置（仅管理员）"""
    from db_manager import db_manager
    try:
        enabled_str = db_manager.get_system_setting('login_captcha_enabled')
        logger.debug(f"从数据库获取的登录验证码设置值: '{enabled_str}'")

        # 如果设置不存在，默认为开启
        if enabled_str is None:
            enabled_bool = True
        else:
            enabled_bool = enabled_str == 'true'

        return {"enabled": enabled_bool}
    except Exception as e:
        logger.error(f"获取登录验证码设置失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.put('/login-captcha-settings')
def update_login_captcha_settings(setting_data: LoginInfoSettingUpdate, admin_user: Dict[str, Any] = Depends(require_admin)):
    """更新登录验证码设置（仅管理员）"""
    from db_manager import db_manager
    try:
        enabled = setting_data.enabled
        success = db_manager.set_system_setting(
            'login_captcha_enabled',
            'true' if enabled else 'false',
            '是否开启登录验证码'
        )
        if success:
            log_with_user('info', f"更新登录验证码设置: {'开启' if enabled else '关闭'}", admin_user)
            return {
                'success': True,
                'enabled': enabled,
                'message': f"登录验证码已{'开启' if enabled else '关闭'}"
            }
        else:
            raise HTTPException(status_code=500, detail='更新登录验证码设置失败')
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"更新登录验证码设置失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# 公开接口：获取登录验证码是否启用（供登录页面使用）
@app.get('/api/login-captcha-enabled')
def get_login_captcha_enabled():
    """获取登录验证码是否启用（公开接口，供登录页面判断）"""
    from db_manager import db_manager
    try:
        enabled_str = db_manager.get_system_setting('login_captcha_enabled')
        enabled_bool = enabled_str == 'true' if enabled_str is not None else True
        return {"enabled": enabled_bool}
    except Exception as e:
        logger.error(f"获取登录验证码设置失败: {e}")
        return {"enabled": True}  # 出错时默认开启验证码




@app.delete("/cookies/{cid}")
def remove_cookie(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        cookie_manager.manager.remove_cookie(cid)
        return {"msg": "removed"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


class AutoConfirmUpdate(BaseModel):
    auto_confirm: bool


class AutoCommentUpdate(BaseModel):
    auto_comment: bool


class AutoRedFlowerUpdate(BaseModel):
    auto_red_flower: bool


class AutoCommentOrderRequest(BaseModel):
    cookie_id: Optional[str] = None
    comment: Optional[str] = None


class AutoCommentBatchRateRequest(BaseModel):
    cookie_ids: Optional[List[str]] = None
    account_ids: Optional[List[str]] = None
    page_size: Optional[int] = 100


class RedFlowerOrderRequest(BaseModel):
    cookie_id: Optional[str] = None


class CommentTemplateCreate(BaseModel):
    name: str
    content: str
    is_active: Optional[bool] = False


class CommentTemplateUpdate(BaseModel):
    name: Optional[str] = None
    content: Optional[str] = None
    is_active: Optional[bool] = None


class RemarkUpdate(BaseModel):
    remark: str


class PauseDurationUpdate(BaseModel):
    pause_duration: int


@app.put("/cookies/{cid}/auto-confirm")
def update_auto_confirm(cid: str, update_data: AutoConfirmUpdate, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新账号的自动确认发货设置"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        # 更新数据库中的auto_confirm设置
        success = db_manager.update_auto_confirm(cid, update_data.auto_confirm)
        if not success:
            raise HTTPException(status_code=500, detail="更新自动确认发货设置失败")

        # 通知CookieManager更新设置（如果账号正在运行）
        if hasattr(cookie_manager.manager, 'update_auto_confirm_setting'):
            cookie_manager.manager.update_auto_confirm_setting(cid, update_data.auto_confirm)

        return {
            "msg": "success",
            "auto_confirm": update_data.auto_confirm,
            "message": f"自动确认发货已{'开启' if update_data.auto_confirm else '关闭'}"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/cookies/{cid}/auto-confirm")
def get_auto_confirm(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取账号的自动确认发货设置"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        # 获取auto_confirm设置
        auto_confirm = db_manager.get_auto_confirm(cid)
        return {
            "auto_confirm": auto_confirm,
            "message": f"自动确认发货当前{'开启' if auto_confirm else '关闭'}"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== 自动求小红花相关API ====================

@app.put("/cookies/{cid}/auto-red-flower")
def update_auto_red_flower(cid: str, update_data: AutoRedFlowerUpdate, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新账号的自动求小红花设置"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    try:
        user_id = current_user['user_id']
        user_cookies = db_manager.get_all_cookies(user_id)
        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        success = db_manager.update_auto_red_flower(cid, update_data.auto_red_flower)
        if not success:
            raise HTTPException(status_code=500, detail="更新自动求小红花设置失败")

        return {
            "msg": "success",
            "auto_red_flower": update_data.auto_red_flower,
            "message": f"自动求小红花已{'开启' if update_data.auto_red_flower else '关闭'}"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/cookies/{cid}/auto-red-flower")
def get_auto_red_flower(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取账号的自动求小红花设置"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    try:
        user_id = current_user['user_id']
        user_cookies = db_manager.get_all_cookies(user_id)
        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        auto_red_flower = db_manager.get_auto_red_flower(cid)
        return {
            "auto_red_flower": auto_red_flower,
            "message": f"自动求小红花当前{'开启' if auto_red_flower else '关闭'}"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== 自动好评相关API ====================

@app.put("/cookies/{cid}/auto-comment")
def update_auto_comment(cid: str, update_data: AutoCommentUpdate, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新账号的自动好评设置"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        # 更新数据库中的auto_comment设置
        success = db_manager.update_auto_comment(cid, update_data.auto_comment)
        if not success:
            raise HTTPException(status_code=500, detail="更新自动好评设置失败")

        return {
            "msg": "success",
            "auto_comment": update_data.auto_comment,
            "message": f"自动好评已{'开启' if update_data.auto_comment else '关闭'}"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/cookies/{cid}/auto-comment")
def get_auto_comment(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取账号的自动好评设置"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        # 获取auto_comment设置
        auto_comment = db_manager.get_auto_comment(cid)
        return {
            "auto_comment": auto_comment,
            "message": f"自动好评当前{'开启' if auto_comment else '关闭'}"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class RateThanksConfigIn(BaseModel):
    enabled: bool = False
    content: str = Field(default='', max_length=2000)


@app.get('/cookies/{cid}/rate-thanks')
def get_rate_thanks_config(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    cid = _ensure_cookie_access(cid, current_user)
    config = db_manager.get_rate_thanks_config(cid)
    return {'enabled': bool(config.get('enabled')), 'content': config.get('content', '')}


@app.put('/cookies/{cid}/rate-thanks')
def update_rate_thanks_config(cid: str, config: RateThanksConfigIn, current_user: Dict[str, Any] = Depends(get_current_user)):
    cid = _ensure_cookie_access(cid, current_user)
    content = config.content.strip()
    if config.enabled and not content:
        raise HTTPException(status_code=400, detail='启用好评后消息前请填写消息内容')
    if not db_manager.set_rate_thanks_config(cid, config.enabled, content):
        raise HTTPException(status_code=400, detail='保存好评后消息设置失败')
    return {'success': True}


@app.get("/cookies/{cid}/comment-templates")
def get_comment_templates(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取账号的好评模板列表"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        templates = db_manager.get_comment_templates(cid)
        return {
            "templates": templates,
            "message": "获取好评模板列表成功"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/cookies/{cid}/comment-templates")
def add_comment_template(cid: str, template_data: CommentTemplateCreate, current_user: Dict[str, Any] = Depends(get_current_user)):
    """添加好评模板"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        template_id = db_manager.add_comment_template(
            cid, 
            template_data.name, 
            template_data.content, 
            template_data.is_active
        )
        if template_id is None:
            raise HTTPException(status_code=500, detail="添加好评模板失败")

        return {
            "msg": "success",
            "template_id": template_id,
            "message": "添加好评模板成功"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/cookies/{cid}/comment-templates/{template_id}")
def update_comment_template(cid: str, template_id: int, template_data: CommentTemplateUpdate, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新好评模板"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        success = db_manager.update_comment_template(
            template_id,
            name=template_data.name,
            content=template_data.content,
            is_active=template_data.is_active,
            cookie_id=cid,
        )
        if not success:
            raise HTTPException(status_code=404, detail="好评模板不存在或无权限操作")

        return {
            "msg": "success",
            "message": "更新好评模板成功"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/cookies/{cid}/comment-templates/{template_id}")
def delete_comment_template(cid: str, template_id: int, current_user: Dict[str, Any] = Depends(get_current_user)):
    """删除好评模板"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        success = db_manager.delete_comment_template(template_id, cookie_id=cid)
        if not success:
            raise HTTPException(status_code=404, detail="好评模板不存在或无权限操作")

        return {
            "msg": "success",
            "message": "删除好评模板成功"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/cookies/{cid}/comment-templates/{template_id}/activate")
def activate_comment_template(cid: str, template_id: int, current_user: Dict[str, Any] = Depends(get_current_user)):
    """激活指定的好评模板"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        success = db_manager.set_active_comment_template(cid, template_id)
        if not success:
            raise HTTPException(status_code=500, detail="激活好评模板失败")

        return {
            "msg": "success",
            "message": "激活好评模板成功"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/cookies/{cid}/remark")
def update_cookie_remark(cid: str, update_data: RemarkUpdate, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新账号备注"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        # 更新备注
        success = db_manager.update_cookie_remark(cid, update_data.remark)
        if success:
            log_with_user('info', f"更新账号备注: {cid} -> {update_data.remark}", current_user)
            return {
                "message": "备注更新成功",
                "remark": update_data.remark
            }
        else:
            raise HTTPException(status_code=500, detail="备注更新失败")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/cookies/{cid}/remark")
def get_cookie_remark(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取账号备注"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        # 获取Cookie详细信息（包含备注）
        cookie_details = db_manager.get_cookie_details(cid)
        if cookie_details:
            return {
                "remark": cookie_details.get('remark', ''),
                "message": "获取备注成功"
            }
        else:
            raise HTTPException(status_code=404, detail="账号不存在")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/cookies/{cid}/pause-duration")
def update_cookie_pause_duration(cid: str, update_data: PauseDurationUpdate, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新账号自动回复暂停时间"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        # 验证暂停时间范围（0-60分钟，0表示不暂停）
        if not (0 <= update_data.pause_duration <= 60):
            raise HTTPException(status_code=400, detail="暂停时间必须在0-60分钟之间（0表示不暂停）")

        # 更新暂停时间
        success = db_manager.update_cookie_pause_duration(cid, update_data.pause_duration)
        if success:
            log_with_user('info', f"更新账号自动回复暂停时间: {cid} -> {update_data.pause_duration}分钟", current_user)
            return {
                "message": "暂停时间更新成功",
                "pause_duration": update_data.pause_duration
            }
        else:
            raise HTTPException(status_code=500, detail="暂停时间更新失败")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/cookies/{cid}/pause-duration")
def get_cookie_pause_duration(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取账号自动回复暂停时间"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cid not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        # 获取暂停时间
        pause_duration = db_manager.get_cookie_pause_duration(cid)
        return {
            "pause_duration": pause_duration,
            "message": "获取暂停时间成功"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))




class KeywordIn(BaseModel):
    keywords: Dict[str, str]  # key -> reply

class KeywordWithItemIdIn(BaseModel):
    keywords: List[Dict[str, Any]]  # [{"keyword": str, "reply": str, "item_id": str}]


@app.get("/keywords/{cid}")
def get_keywords(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")

    # 检查cookie是否属于当前用户
    user_id = current_user['user_id']
    from db_manager import db_manager
    user_cookies = db_manager.get_all_cookies(user_id)

    if cid not in user_cookies:
        raise HTTPException(status_code=403, detail="无权限访问该Cookie")

    # 直接从数据库获取所有关键词（避免重复计算）
    item_keywords = db_manager.get_keywords_with_item_id(cid)

    # 转换为统一格式
    all_keywords = []
    for keyword, reply, item_id in item_keywords:
        all_keywords.append({
            "keyword": keyword,
            "reply": reply,
            "item_id": item_id,
            "type": "item" if item_id else "normal"
        })

    return all_keywords


@app.get("/keywords-with-item-id/{cid}")
def get_keywords_with_item_id(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取包含商品ID的关键词列表"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")

    # 检查cookie是否属于当前用户
    user_id = current_user['user_id']
    from db_manager import db_manager
    user_cookies = db_manager.get_all_cookies(user_id)

    if cid not in user_cookies:
        raise HTTPException(status_code=403, detail="无权限访问该Cookie")

    # 获取包含类型信息的关键词
    keywords = db_manager.get_keywords_with_type(cid)

    # 转换为前端需要的格式
    result = []
    for keyword_data in keywords:
        result.append({
            "keyword": keyword_data['keyword'],
            "reply": keyword_data['reply'],
            "item_id": keyword_data['item_id'] or "",
            "type": keyword_data['type'],
            "image_url": keyword_data['image_url'],
            "item_title": keyword_data.get('item_title', '')  # 添加商品名称
        })

    return result


@app.post("/keywords/{cid}")
def update_keywords(cid: str, body: KeywordIn, current_user: Dict[str, Any] = Depends(get_current_user)):
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")

    # 检查cookie是否属于当前用户
    user_id = current_user['user_id']
    from db_manager import db_manager
    user_cookies = db_manager.get_all_cookies(user_id)

    if cid not in user_cookies:
        log_with_user('warning', f"尝试操作其他用户的Cookie关键字: {cid}", current_user)
        raise HTTPException(status_code=403, detail="无权限操作该Cookie")

    kw_list = [(k, v) for k, v in body.keywords.items()]
    log_with_user('info', f"更新Cookie关键字: {cid}, 数量: {len(kw_list)}", current_user)

    cookie_manager.manager.update_keywords(cid, kw_list)
    log_with_user('info', f"Cookie关键字更新成功: {cid}", current_user)
    return {"msg": "updated", "count": len(kw_list)}


@app.post("/keywords-with-item-id/{cid}")
def update_keywords_with_item_id(cid: str, body: KeywordWithItemIdIn, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新包含商品ID的关键词列表"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")

    # 检查cookie是否属于当前用户
    user_id = current_user['user_id']
    from db_manager import db_manager
    user_cookies = db_manager.get_all_cookies(user_id)

    if cid not in user_cookies:
        log_with_user('warning', f"尝试操作其他用户的Cookie关键字: {cid}", current_user)
        raise HTTPException(status_code=403, detail="无权限操作该Cookie")

    # 验证数据格式
    keywords_to_save = []
    keyword_set = set()  # 用于检查当前提交的关键词中是否有重复

    for kw_data in body.keywords:
        keyword = kw_data.get('keyword', '').strip()
        reply = kw_data.get('reply', '').strip()
        item_id = kw_data.get('item_id', '').strip() or None

        if not keyword:
            raise HTTPException(status_code=400, detail="关键词不能为空")

        # 检查当前提交的关键词中是否有重复
        keyword_key = f"{keyword}|{item_id or ''}"
        if keyword_key in keyword_set:
            item_id_text = f"（商品ID: {item_id}）" if item_id else "（通用关键词）"
            raise HTTPException(status_code=400, detail=f"关键词 '{keyword}' {item_id_text} 在当前提交中重复")
        keyword_set.add(keyword_key)

        keywords_to_save.append((keyword, reply, item_id))

    # 保存关键词（只保存文本关键词，保留图片关键词）
    try:
        success = db_manager.save_text_keywords_only(cid, keywords_to_save)
        if not success:
            raise HTTPException(status_code=500, detail="保存关键词失败")
    except Exception as e:
        error_msg = str(e)

        # 检查是否是图片关键词冲突
        if "已存在（图片关键词）" in error_msg:
            # 直接使用数据库管理器提供的友好错误信息
            raise HTTPException(status_code=400, detail=error_msg)
        elif "UNIQUE constraint failed" in error_msg or "唯一约束冲突" in error_msg:
            # 尝试从错误信息中提取具体的冲突关键词
            conflict_keyword = None
            conflict_type = None

            # 检查是否是数据库管理器抛出的详细错误
            if "关键词唯一约束冲突" in error_msg:
                # 解析详细错误信息：关键词唯一约束冲突: Cookie=xxx, 关键词='xxx', 通用关键词/商品ID: xxx
                import re
                keyword_match = re.search(r"关键词='([^']+)'", error_msg)
                if keyword_match:
                    conflict_keyword = keyword_match.group(1)

                if "通用关键词" in error_msg:
                    conflict_type = "通用关键词"
                elif "商品ID:" in error_msg:
                    item_match = re.search(r"商品ID: ([^\s,]+)", error_msg)
                    if item_match:
                        conflict_type = f"商品关键词（商品ID: {item_match.group(1)}）"

            # 构造用户友好的错误信息
            if conflict_keyword and conflict_type:
                detail_msg = f'关键词 "{conflict_keyword}" （{conflict_type}） 已存在，请使用其他关键词或商品ID'
            elif "keywords.cookie_id, keywords.keyword" in error_msg:
                detail_msg = "关键词重复！该关键词已存在（可能是图片关键词或文本关键词），请使用其他关键词"
            else:
                detail_msg = "关键词重复！请使用不同的关键词或商品ID组合"

            raise HTTPException(status_code=400, detail=detail_msg)
        else:
            log_with_user('error', f"保存关键词时发生未知错误: {error_msg}", current_user)
            raise HTTPException(status_code=500, detail="保存关键词失败")

    log_with_user('info', f"更新Cookie关键字(含商品ID): {cid}, 数量: {len(keywords_to_save)}", current_user)
    return {"msg": "updated", "count": len(keywords_to_save)}


@app.get("/items/duplicates")
def get_duplicate_items(scope: str = "all", current_user: Dict[str, Any] = Depends(get_current_user)):
    """查询在售商品里标题重复的分组（用于排查重复上架）。
    scope: all=标题重复（跨账号也算）；same_account=仅同一账号内标题重复。"""
    normalized_scope = str(scope or "all").strip()
    if normalized_scope not in {"all", "same_account"}:
        raise HTTPException(status_code=400, detail="无效的 scope 参数，仅支持 all 或 same_account")

    try:
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        all_items = []
        for cookie_id in user_cookies.keys():
            items = db_manager.get_items_by_cookie(cookie_id, listed_only=True)
            for it in items:
                title = str(it.get('item_title') or '').strip()
                if not title:
                    continue
                all_items.append({
                    'cookie_id': it.get('cookie_id'),
                    'item_id': it.get('item_id'),
                    'item_title': title,
                })

        dup_by_title = {}
        if normalized_scope == "same_account":
            by_key = {}
            for it in all_items:
                key = (it['cookie_id'], it['item_title'])
                by_key.setdefault(key, []).append(it)
            for (cid, title), lst in by_key.items():
                if len(lst) > 1:
                    dup_by_title.setdefault(title, []).extend(lst)
        else:
            by_title = {}
            for it in all_items:
                by_title.setdefault(it['item_title'], []).append(it)
            for title, lst in by_title.items():
                if len(lst) > 1:
                    dup_by_title[title] = lst

        duplicates = []
        for title, lst in dup_by_title.items():
            acct = {}
            for x in lst:
                acct[x['cookie_id']] = acct.get(x['cookie_id'], 0) + 1
            duplicates.append({
                'item_title': title,
                'count': len(lst),
                'accounts': acct,
                'items': [{'cookie_id': x['cookie_id'], 'item_id': x['item_id']} for x in lst],
            })
        duplicates.sort(key=lambda x: (-x['count'], x['item_title']))
        return {'total': len(duplicates), 'duplicates': duplicates}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"查询重复商品失败: {e}")
        raise HTTPException(status_code=500, detail="查询重复商品失败")


@app.get("/items/{cid}")
def get_items_list(cid: str, current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:read'))):
    """获取指定账号的商品列表"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")

    # 检查cookie是否属于当前用户
    user_id = current_user['user_id']
    from db_manager import db_manager
    user_cookies = db_manager.get_all_cookies(user_id)

    if cid not in user_cookies:
        raise HTTPException(status_code=403, detail="无权限访问该Cookie")

    try:
        # 获取该账号的所有商品
        with db_manager.lock:
            cursor = db_manager.conn.cursor()
            cursor.execute('''
            SELECT item_id, item_title, item_price, created_at
            FROM item_info
            WHERE cookie_id = ?
            ORDER BY created_at DESC
            ''', (cid,))

            items = []
            for row in cursor.fetchall():
                items.append({
                    'item_id': row[0],
                    'item_title': row[1] or '未知商品',
                    'item_price': row[2] or '价格未知',
                    'created_at': row[3]
                })

            return {"items": items, "count": len(items)}

    except Exception as e:
        logger.error(f"获取商品列表失败: {e}")
        raise HTTPException(status_code=500, detail="获取商品列表失败")


@app.get("/keywords-export/{cid}")
def export_keywords(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """导出指定账号的关键词为Excel文件"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")

    # 检查cookie是否属于当前用户
    user_id = current_user['user_id']
    from db_manager import db_manager
    user_cookies = db_manager.get_all_cookies(user_id)

    if cid not in user_cookies:
        raise HTTPException(status_code=403, detail="无权限访问该Cookie")

    try:
        # 获取关键词数据（包含类型信息）
        keywords = db_manager.get_keywords_with_type(cid)

        # 创建DataFrame，只导出文本类型的关键词
        data = []
        for keyword_data in keywords:
            # 只导出文本类型的关键词
            if keyword_data.get('type', 'text') == 'text':
                data.append({
                    '关键词': keyword_data['keyword'],
                    '商品ID': keyword_data['item_id'] or '',
                    '关键词内容': keyword_data['reply']
                })

        # 如果没有数据，创建空的DataFrame但保留列名（作为模板）
        if not data:
            df = pd.DataFrame(columns=['关键词', '商品ID', '关键词内容'])
        else:
            df = pd.DataFrame(data)

        # 创建Excel文件
        output = io.BytesIO()
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, sheet_name='关键词数据', index=False)

            # 如果是空模板，添加一些示例说明
            if data == []:
                worksheet = writer.sheets['关键词数据']
                # 添加示例数据作为注释（从第2行开始）
                worksheet['A2'] = '你好'
                worksheet['B2'] = ''
                worksheet['C2'] = '您好！欢迎咨询，有什么可以帮助您的吗？'

                worksheet['A3'] = '价格'
                worksheet['B3'] = '123456'
                worksheet['C3'] = '这个商品的价格是99元，现在有优惠活动哦！'

                worksheet['A4'] = '发货'
                worksheet['B4'] = ''
                worksheet['C4'] = '我们会在24小时内发货，请耐心等待。'

                # 设置示例行的样式（浅灰色背景）
                from openpyxl.styles import PatternFill
                gray_fill = PatternFill(start_color='F0F0F0', end_color='F0F0F0', fill_type='solid')
                for row in range(2, 5):
                    for col in range(1, 4):
                        worksheet.cell(row=row, column=col).fill = gray_fill

        output.seek(0)

        # 生成文件名（使用URL编码处理中文）
        from urllib.parse import quote
        if not data:
            filename = f"keywords_template_{cid}_{int(time.time())}.xlsx"
        else:
            filename = f"keywords_{cid}_{int(time.time())}.xlsx"
        encoded_filename = quote(filename.encode('utf-8'))

        # 返回文件
        return StreamingResponse(
            io.BytesIO(output.read()),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}"
            }
        )

    except Exception as e:
        logger.error(f"导出关键词失败: {e}")
        raise HTTPException(status_code=500, detail=f"导出关键词失败: {str(e)}")


@app.post("/keywords-import/{cid}")
async def import_keywords(cid: str, file: UploadFile = File(...), current_user: Dict[str, Any] = Depends(get_current_user)):
    """导入Excel文件中的关键词到指定账号"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")

    # 检查cookie是否属于当前用户
    user_id = current_user['user_id']
    from db_manager import db_manager
    user_cookies = db_manager.get_all_cookies(user_id)

    if cid not in user_cookies:
        raise HTTPException(status_code=403, detail="无权限访问该Cookie")

    # 检查文件类型
    if not file.filename.endswith(('.xlsx', '.xls')):
        raise HTTPException(status_code=400, detail="请上传Excel文件(.xlsx或.xls)")

    try:
        # 读取Excel文件
        contents = await file.read()
        df = pd.read_excel(io.BytesIO(contents))

        # 检查必要的列
        required_columns = ['关键词', '商品ID', '关键词内容']
        missing_columns = [col for col in required_columns if col not in df.columns]
        if missing_columns:
            raise HTTPException(status_code=400, detail=f"Excel文件缺少必要的列: {', '.join(missing_columns)}")

        # 获取现有的文本类型关键词（用于比较更新/新增）
        existing_keywords = db_manager.get_keywords_with_type(cid)
        existing_dict = {}
        for keyword_data in existing_keywords:
            # 只考虑文本类型的关键词
            if keyword_data.get('type', 'text') == 'text':
                keyword = keyword_data['keyword']
                reply = keyword_data['reply']
                item_id = keyword_data['item_id']
                key = f"{keyword}|{item_id or ''}"
                existing_dict[key] = (keyword, reply, item_id)

        # 处理导入数据
        import_data = []
        update_count = 0
        add_count = 0

        for index, row in df.iterrows():
            keyword = str(row['关键词']).strip()
            item_id = str(row['商品ID']).strip() if pd.notna(row['商品ID']) and str(row['商品ID']).strip() else None
            reply = str(row['关键词内容']).strip()

            if not keyword:
                continue  # 跳过没有关键词的行

            # 检查是否重复
            key = f"{keyword}|{item_id or ''}"
            if key in existing_dict:
                # 更新现有关键词
                update_count += 1
            else:
                # 新增关键词
                add_count += 1

            import_data.append((keyword, reply, item_id))

        if not import_data:
            raise HTTPException(status_code=400, detail="Excel文件中没有有效的关键词数据")

        # 保存到数据库（只影响文本关键词，保留图片关键词）
        success = db_manager.save_text_keywords_only(cid, import_data)
        if not success:
            raise HTTPException(status_code=500, detail="保存关键词到数据库失败")

        log_with_user('info', f"导入关键词成功: {cid}, 新增: {add_count}, 更新: {update_count}", current_user)

        return {
            "msg": "导入成功",
            "total": len(import_data),
            "added": add_count,
            "updated": update_count
        }

    except pd.errors.EmptyDataError:
        raise HTTPException(status_code=400, detail="Excel文件为空")
    except pd.errors.ParserError:
        raise HTTPException(status_code=400, detail="Excel文件格式错误")
    except Exception as e:
        logger.error(f"导入关键词失败: {e}")
        raise HTTPException(status_code=500, detail=f"导入关键词失败: {str(e)}")


@app.post("/keywords/{cid}/image")
async def add_image_keyword(
    cid: str,
    keyword: str = Form(...),
    item_id: str = Form(default=""),
    image: UploadFile = File(...),
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """添加图片关键词"""
    logger.info(f"接收到图片关键词添加请求: cid={cid}, keyword={keyword}, item_id={item_id}")

    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")

    # 检查参数
    if not keyword or not keyword.strip():
        raise HTTPException(status_code=400, detail="关键词不能为空")

    if not image or not image.filename:
        raise HTTPException(status_code=400, detail="请选择图片文件")

    # 检查cookie是否属于当前用户
    cookie_details = db_manager.get_cookie_details(cid)
    if not cookie_details or cookie_details['user_id'] != current_user['user_id']:
        raise HTTPException(status_code=404, detail="账号不存在或无权限")

    try:
        logger.info(f"接收到图片关键词添加请求: cid={cid}, keyword={keyword}, item_id={item_id}, filename={image.filename}")

        # 验证图片文件
        if not image.content_type or not image.content_type.startswith('image/'):
            logger.warning(f"无效的图片文件类型: {image.content_type}")
            raise HTTPException(status_code=400, detail="请上传图片文件")

        # 读取图片数据
        image_data = await image.read()
        logger.info(f"读取图片数据成功，大小: {len(image_data)} bytes")

        # 保存图片
        image_url = image_manager.save_image(image_data, image.filename)
        if not image_url:
            logger.error("图片保存失败")
            raise HTTPException(status_code=400, detail="图片保存失败")

        logger.info(f"图片保存成功: {image_url}")

        # 先检查关键词是否已存在
        normalized_item_id = item_id if item_id and item_id.strip() else None
        if db_manager.check_keyword_duplicate(cid, keyword, normalized_item_id):
            # 删除已保存的图片
            image_manager.delete_image(image_url)
            if normalized_item_id:
                raise HTTPException(status_code=400, detail=f"关键词 '{keyword}' 在商品 '{normalized_item_id}' 中已存在")
            else:
                raise HTTPException(status_code=400, detail=f"通用关键词 '{keyword}' 已存在")

        # 保存图片关键词到数据库
        success = db_manager.save_image_keyword(cid, keyword, image_url, item_id or None)
        if not success:
            # 如果数据库保存失败，删除已保存的图片
            logger.error("数据库保存失败，删除已保存的图片")
            image_manager.delete_image(image_url)
            raise HTTPException(status_code=400, detail="图片关键词保存失败，请稍后重试")

        log_with_user('info', f"添加图片关键词成功: {cid}, 关键词: {keyword}", current_user)

        return {
            "msg": "图片关键词添加成功",
            "keyword": keyword,
            "image_url": image_url,
            "item_id": item_id or None
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"添加图片关键词失败: {e}")
        raise HTTPException(status_code=500, detail=f"添加图片关键词失败: {str(e)}")


@app.post("/keywords/{cid}/image-batch")
async def add_image_keyword_batch(
    cid: str,
    request: Request,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """批量添加图片关键词（使用已上传的图片URL）"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")

    # 检查cookie是否属于当前用户
    cookie_details = db_manager.get_cookie_details(cid)
    if not cookie_details or cookie_details['user_id'] != current_user['user_id']:
        raise HTTPException(status_code=404, detail="账号不存在或无权限")

    try:
        body = await request.json()
        image_url = body.get('image_url', '').strip()
        keywords = body.get('keywords', [])
        item_ids = body.get('item_ids', [])

        if not image_url:
            raise HTTPException(status_code=400, detail="图片URL不能为空")
        if not image_manager.is_valid_user_image_reference(image_url, allow_remote_http=True):
            raise HTTPException(status_code=400, detail="图片URL非法，仅支持已上传目录内的图片或HTTP(S)链接")

        if not keywords or len(keywords) == 0:
            raise HTTPException(status_code=400, detail="关键词列表不能为空")

        # 如果没有商品ID，则使用空字符串（通用关键词）
        if not item_ids or len(item_ids) == 0:
            item_ids = ['']

        logger.info(f"批量添加图片关键词: cid={cid}, keywords={keywords}, item_ids={item_ids}, image_url={image_url}")

        # 检查重复并批量添加
        success_count = 0
        fail_count = 0
        duplicates = []

        for keyword in keywords:
            keyword = keyword.strip()
            if not keyword:
                continue

            for item_id in item_ids:
                normalized_item_id = item_id if item_id and item_id.strip() else None

                # 检查是否重复
                if db_manager.check_keyword_duplicate(cid, keyword, normalized_item_id):
                    item_id_text = f"（商品ID: {normalized_item_id}）" if normalized_item_id else "（通用关键词）"
                    duplicates.append(f'"{keyword}" {item_id_text}')
                    fail_count += 1
                    continue

                # 保存图片关键词
                success = db_manager.save_image_keyword(cid, keyword, image_url, normalized_item_id)
                if success:
                    success_count += 1
                else:
                    fail_count += 1

        if duplicates:
            log_with_user('warning', f"批量添加图片关键词有重复: {cid}, duplicates={duplicates}", current_user)

        log_with_user('info', f"批量添加图片关键词完成: {cid}, success={success_count}, fail={fail_count}", current_user)

        return {
            "msg": "批量添加完成",
            "success_count": success_count,
            "fail_count": fail_count,
            "duplicates": duplicates,
            "image_url": image_url
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"批量添加图片关键词失败: {e}")
        raise HTTPException(status_code=500, detail=f"批量添加图片关键词失败: {str(e)}")


@app.post("/upload-image")
async def upload_image(
    image: UploadFile = File(...),
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:publish'))
):
    """上传图片（用于卡券等功能）"""
    try:
        logger.info(f"接收到图片上传请求: filename={image.filename}")

        # 验证图片文件
        if not image.content_type or not image.content_type.startswith('image/'):
            logger.warning(f"无效的图片文件类型: {image.content_type}")
            raise HTTPException(status_code=400, detail="请上传图片文件")

        # 读取图片数据
        image_data = await image.read()
        logger.info(f"读取图片数据成功，大小: {len(image_data)} bytes")

        # 保存图片
        image_url = image_manager.save_image(image_data, image.filename)
        if not image_url:
            logger.error("图片保存失败")
            raise HTTPException(status_code=400, detail="图片保存失败")

        logger.info(f"图片上传成功: {image_url}")

        return {
            "message": "图片上传成功",
            "image_url": image_url
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"图片上传失败: {e}")
        raise HTTPException(status_code=500, detail=f"图片上传失败: {str(e)}")


@app.get("/keywords-with-type/{cid}")
def get_keywords_with_type(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取包含类型信息的关键词列表"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")

    # 检查cookie是否属于当前用户
    cookie_details = db_manager.get_cookie_details(cid)
    if not cookie_details or cookie_details['user_id'] != current_user['user_id']:
        raise HTTPException(status_code=404, detail="账号不存在或无权限")

    try:
        keywords = db_manager.get_keywords_with_type(cid)
        return keywords
    except Exception as e:
        logger.error(f"获取关键词列表失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取关键词列表失败: {str(e)}")


@app.delete("/keywords/{cid}/{index}")
def delete_keyword_by_index(cid: str, index: int, current_user: Dict[str, Any] = Depends(get_current_user)):
    """根据索引删除关键词"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail="CookieManager 未就绪")

    # 检查cookie是否属于当前用户
    cookie_details = db_manager.get_cookie_details(cid)
    if not cookie_details or cookie_details['user_id'] != current_user['user_id']:
        raise HTTPException(status_code=404, detail="账号不存在或无权限")

    try:
        # 先获取要删除的关键词信息（用于删除图片文件）
        keywords = db_manager.get_keywords_with_type(cid)
        if 0 <= index < len(keywords):
            keyword_data = keywords[index]

            # 删除关键词
            success = db_manager.delete_keyword_by_index(cid, index)
            if not success:
                raise HTTPException(status_code=400, detail="删除关键词失败")

            # 如果是图片关键词，仅删除受控上传目录内的图片文件（禁止删除验证截图与目录外文件）
            if keyword_data.get('type') == 'image' and keyword_data.get('image_url'):
                image_manager.delete_image(
                    keyword_data['image_url'],
                    allow_verification_screenshots=False,
                )

            log_with_user('info', f"删除关键词成功: {cid}, 索引: {index}, 关键词: {keyword_data.get('keyword')}", current_user)

            return {"msg": "删除成功"}
        else:
            raise HTTPException(status_code=400, detail="关键词索引无效")

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"删除关键词失败: {e}")
        raise HTTPException(status_code=500, detail=f"删除关键词失败: {str(e)}")


@app.get("/debug/keywords-table-info")
def debug_keywords_table_info(admin_user: Dict[str, Any] = Depends(require_admin)):
    """调试：检查keywords表结构（仅管理员）"""
    try:
        import sqlite3
        conn = sqlite3.connect(db_manager.db_path)
        cursor = conn.cursor()

        # 获取表结构信息
        cursor.execute("PRAGMA table_info(keywords)")
        columns = cursor.fetchall()

        # 获取数据库版本
        cursor.execute("SELECT value FROM system_settings WHERE key = 'db_version'")
        version_result = cursor.fetchone()
        db_version = version_result[0] if version_result else "未知"

        conn.close()

        return {
            "db_version": db_version,
            "table_columns": [{"name": col[1], "type": col[2], "default": col[4]} for col in columns]
        }
    except Exception as e:
        logger.error(f"检查表结构失败: {e}")
        raise HTTPException(status_code=500, detail=f"检查表结构失败: {str(e)}")


# 卡券管理API
@app.get("/cards")
def get_cards(current_user: Dict[str, Any] = Depends(require_user_or_external_scope('cards:read'))):
    """获取当前用户的卡券列表（敏感请求头与商户密钥脱敏后返回）。

    外部 API Token 路径额外剥离卡密正文（data_content / text_content），只返回库存摘要，
    避免把未发出的全部卡密整库明文暴露给外部脚本。
    """
    try:
        from db_manager import db_manager
        user_id = current_user['user_id']
        cards = db_manager.get_all_cards(user_id)
        sanitized = [sanitize_card_for_response(card) for card in cards]
        if current_user.get('auth_type') == 'external_token':
            return [_summarize_card_for_external_token(card) for card in sanitized]
        return sanitized
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _summarize_card_for_external_token(card: Dict[str, Any]) -> Dict[str, Any]:
    """外部 Token 读取卡券：剥离明文正文，只返回元数据与库存摘要。"""
    summarized = dict(card)
    data_content = summarized.get('data_content')
    text_content = summarized.get('text_content')
    card_type = summarized.get('type')

    if card_type == 'data':
        remaining = sum(bool(line.strip()) for line in (data_content or '').splitlines())
    elif card_type == 'text':
        remaining = 1 if (text_content or '').strip() else 0
    else:
        remaining = None

    summarized['remaining_stock'] = remaining
    summarized['has_data_content'] = bool((data_content or '').strip())
    summarized['has_text_content'] = bool((text_content or '').strip())
    summarized.pop('data_content', None)
    summarized.pop('text_content', None)
    return summarized


@app.post("/cards")
def create_card(card_data: dict, current_user: Dict[str, Any] = Depends(require_user_or_external_scope('cards:write'))):
    """创建新卡券"""
    try:
        from db_manager import db_manager
        user_id = current_user['user_id']
        card_name = card_data.get('name', '未命名卡券')

        log_with_user('info', f"创建卡券: {card_name}", current_user)

        # 调试日志：记录接收到的多规格数据
        is_multi_spec = card_data.get('is_multi_spec', False)
        logger.info(f"[DEBUG] 创建卡券 - is_multi_spec: {is_multi_spec}")
        logger.info(f"[DEBUG] 创建卡券 - spec_name: {card_data.get('spec_name')}")
        logger.info(f"[DEBUG] 创建卡券 - spec_value: {card_data.get('spec_value')}")
        logger.info(f"[DEBUG] 创建卡券 - spec_name_2: {card_data.get('spec_name_2')}")
        logger.info(f"[DEBUG] 创建卡券 - spec_value_2: {card_data.get('spec_value_2')}")

        # 验证多规格字段
        if is_multi_spec:
            if not card_data.get('spec_name') or not card_data.get('spec_value'):
                raise HTTPException(status_code=400, detail="多规格卡券必须提供规格名称和规格值")

        # 外部 Token 请求同步自动创建发货规则时，必须同时具备 delivery:write 权限，避免借 cards:write 跨权写规则
        generate_delivery_rule = bool(card_data.get('generate_delivery_rule', False))
        if generate_delivery_rule and current_user.get('auth_type') == 'external_token':
            external_scopes = set(current_user.get('external_scopes') or [])
            if 'delivery:write' not in external_scopes:
                raise HTTPException(
                    status_code=403,
                    detail="外部授权 API Token 缺少所需权限: delivery:write",
                )

        incoming_image_url = card_data.get('image_url')
        if incoming_image_url is not None and str(incoming_image_url).strip():
            if not image_manager.is_valid_user_image_reference(str(incoming_image_url).strip(), allow_remote_http=True):
                raise HTTPException(status_code=400, detail="卡券图片URL非法，仅支持已上传目录内的图片或HTTP(S)链接")

        card_id = db_manager.create_card(
            name=card_data.get('name'),
            card_type=card_data.get('type'),
            api_config=card_data.get('api_config'),
            text_content=card_data.get('text_content'),
            data_content=card_data.get('data_content'),
            image_url=incoming_image_url,
            description=card_data.get('description'),
            enabled=card_data.get('enabled', True),
            delay_seconds=card_data.get('delay_seconds', 0),
            is_multi_spec=is_multi_spec,
            spec_name=card_data.get('spec_name') if is_multi_spec else None,
            spec_value=card_data.get('spec_value') if is_multi_spec else None,
            spec_name_2=card_data.get('spec_name_2') if is_multi_spec else None,
            spec_value_2=card_data.get('spec_value_2') if is_multi_spec else None,
            user_id=user_id
        )

        # 检查是否需要生成对应发货规则
        if generate_delivery_rule:
            try:
                # 生成发货规则
                rule_id = db_manager.create_delivery_rule(
                    keyword=card_data.get('name'),  # 商品关键字设置为卡券名称
                    card_id=card_id,  # 匹配卡券设置为当前新添加的卡券ID
                    delivery_count=1,  # 默认发货数量为1
                    enabled=True,  # 默认启用
                    description=f"自动生成的发货规则 - 对应卡券: {card_data.get('name')}",
                    user_id=user_id
                )
                log_with_user('info', f"自动生成发货规则成功: 卡券ID={card_id}, 规则ID={rule_id}", current_user)
            except Exception as e:
                log_with_user('error', f"生成发货规则失败: {str(e)}", current_user)
                # 不影响卡券创建，仅记录错误

        log_with_user('info', f"卡券创建成功: {card_name} (ID: {card_id})", current_user)
        return {"id": card_id, "message": "卡券创建成功"}
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"创建卡券失败: {card_data.get('name', '未知')} - {str(e)}", current_user)
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/cards/{card_id}")
def get_card(card_id: int, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取单个卡券详情（敏感请求头与商户密钥脱敏后返回）"""
    try:
        from db_manager import db_manager
        user_id = current_user['user_id']
        card = db_manager.get_card_by_id(card_id, user_id)
        if card:
            return sanitize_card_for_response(card)
        else:
            raise HTTPException(status_code=404, detail="卡券不存在")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/cards/{card_id}")
def update_card(card_id: int, card_data: dict, current_user: Dict[str, Any] = Depends(require_user_or_external_scope('cards:write'))):
    """更新卡券"""
    try:
        from db_manager import db_manager
        user_id = current_user['user_id']

        # 调试日志：记录接收到的多规格数据
        is_multi_spec = card_data.get('is_multi_spec')
        logger.info(f"[DEBUG] 更新卡券 {card_id} - is_multi_spec: {is_multi_spec}")
        logger.info(f"[DEBUG] 更新卡券 {card_id} - spec_name: {card_data.get('spec_name')}")
        logger.info(f"[DEBUG] 更新卡券 {card_id} - spec_value: {card_data.get('spec_value')}")
        logger.info(f"[DEBUG] 更新卡券 {card_id} - spec_name_2: {card_data.get('spec_name_2')}")
        logger.info(f"[DEBUG] 更新卡券 {card_id} - spec_value_2: {card_data.get('spec_value_2')}")

        # 验证多规格字段
        if is_multi_spec:
            if not card_data.get('spec_name') or not card_data.get('spec_value'):
                raise HTTPException(status_code=400, detail="多规格卡券必须提供规格名称和规格值")

        incoming_api_config = card_data.get('api_config')
        if incoming_api_config is not None:
            existing_card = db_manager.get_card_by_id(card_id, user_id)
            if existing_card:
                incoming_api_config = restore_masked_api_config_secrets(
                    incoming_api_config,
                    existing_card.get('api_config'),
                )

        incoming_image_url = card_data.get('image_url')
        if incoming_image_url is not None and str(incoming_image_url).strip():
            if not image_manager.is_valid_user_image_reference(str(incoming_image_url).strip(), allow_remote_http=True):
                raise HTTPException(status_code=400, detail="卡券图片URL非法，仅支持已上传目录内的图片或HTTP(S)链接")

        success = db_manager.update_card(
            card_id=card_id,
            name=card_data.get('name'),
            card_type=card_data.get('type'),
            api_config=incoming_api_config,
            text_content=card_data.get('text_content'),
            data_content=card_data.get('data_content'),
            image_url=incoming_image_url,
            description=card_data.get('description'),
            enabled=card_data.get('enabled', True),
            delay_seconds=card_data.get('delay_seconds'),
            is_multi_spec=is_multi_spec,
            spec_name=card_data.get('spec_name'),
            spec_value=card_data.get('spec_value'),
            spec_name_2=card_data.get('spec_name_2'),
            spec_value_2=card_data.get('spec_value_2'),
            user_id=user_id
        )
        if success:
            return {"message": "卡券更新成功"}
        else:
            raise HTTPException(status_code=404, detail="卡券不存在")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/cards/{card_id}/image")
async def update_card_with_image(
    card_id: int,
    image: UploadFile = File(...),
    name: str = Form(...),
    type: str = Form(...),
    description: str = Form(default=""),
    delay_seconds: int = Form(default=0),
    enabled: bool = Form(default=True),
    is_multi_spec: bool = Form(default=False),
    spec_name: str = Form(default=""),
    spec_value: str = Form(default=""),
    spec_name_2: str = Form(default=""),
    spec_value_2: str = Form(default=""),
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """更新带图片的卡券"""
    try:
        logger.info(f"接收到带图片的卡券更新请求: card_id={card_id}, name={name}, type={type}")
        user_id = current_user['user_id']

        # 验证图片文件
        if not image.content_type or not image.content_type.startswith('image/'):
            logger.warning(f"无效的图片文件类型: {image.content_type}")
            raise HTTPException(status_code=400, detail="请上传图片文件")

        # 验证多规格字段
        if is_multi_spec:
            if not spec_name or not spec_value:
                raise HTTPException(status_code=400, detail="多规格卡券必须提供规格名称和规格值")

        # 读取图片数据
        image_data = await image.read()
        logger.info(f"读取图片数据成功，大小: {len(image_data)} bytes")

        # 保存图片
        image_url = image_manager.save_image(image_data, image.filename)
        if not image_url:
            logger.error("图片保存失败")
            raise HTTPException(status_code=400, detail="图片保存失败")

        logger.info(f"图片保存成功: {image_url}")

        # 更新卡券
        from db_manager import db_manager
        success = db_manager.update_card(
            card_id=card_id,
            name=name,
            card_type=type,
            image_url=image_url,
            description=description,
            enabled=enabled,
            delay_seconds=delay_seconds,
            is_multi_spec=is_multi_spec,
            spec_name=spec_name if is_multi_spec else None,
            spec_value=spec_value if is_multi_spec else None,
            spec_name_2=spec_name_2 if is_multi_spec else None,
            spec_value_2=spec_value_2 if is_multi_spec else None,
            user_id=user_id
        )

        if success:
            logger.info(f"卡券更新成功: {name} (ID: {card_id})")
            return {"message": "卡券更新成功", "image_url": image_url}
        else:
            # 如果数据库更新失败，删除已保存的图片
            image_manager.delete_image(image_url)
            raise HTTPException(status_code=404, detail="卡券不存在")

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"更新带图片的卡券失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# 自动发货规则API
@app.get("/delivery-rules")
def get_delivery_rules(current_user: Dict[str, Any] = Depends(require_user_or_external_scope('delivery:read'))):
    """获取发货规则列表"""
    try:
        from db_manager import db_manager
        user_id = current_user['user_id']
        rules = db_manager.get_all_delivery_rules(user_id)
        return rules
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/delivery-rules/stats")
def get_delivery_stats(current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取发货统计信息"""
    try:
        from db_manager import db_manager
        user_id = current_user['user_id']
        today_count = db_manager.get_today_delivery_count(user_id)
        return {"today_delivery_count": today_count}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/delivery-logs/recent")
def get_recent_delivery_logs(limit: int = 20, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取最近发货日志（真实发货事件，含失败原因）"""
    try:
        from db_manager import db_manager

        def extract_spec_mode_context(reason: str):
            reason_text = (reason or '').strip()
            context = {
                'order_spec_mode': None,
                'rule_spec_mode': None,
                'item_config_mode': None
            }

            pattern = re.compile(r'\[(?:[^\]]*?)(order_spec_mode=[^\],]+|rule_spec_mode=[^\],]+|item_config_mode=[^\],]+)(?:[^\]]*?)\]$')
            if not reason_text or '[' not in reason_text or ']' not in reason_text:
                return reason_text, context

            bracket_start = reason_text.rfind('[')
            bracket_end = reason_text.rfind(']')
            if bracket_start == -1 or bracket_end == -1 or bracket_end < bracket_start:
                return reason_text, context

            suffix = reason_text[bracket_start:bracket_end + 1]
            if not pattern.search(suffix):
                return reason_text, context

            body = suffix[1:-1]
            for part in body.split(','):
                key, _, value = part.strip().partition('=')
                if key in context and value:
                    context[key] = value.strip()

            cleaned_reason = reason_text[:bracket_start].rstrip()
            return cleaned_reason or reason_text, context

        def is_redundant_skip_log(log: Dict[str, Any], successful_orders: set):
            if str(log.get('status') or '').lower() != 'skipped':
                return False

            reason_text = str(log.get('reason') or '').strip()
            order_id = str(log.get('order_id') or '').strip()
            if not order_id or order_id not in successful_orders:
                return False

            redundant_reasons = {
                '获取锁后发现订单已处理，跳过发货',
                '订单延迟锁持有中，跳过发货',
                '订单在冷却期内，跳过发货',
            }
            return reason_text in redundant_reasons

        user_id = current_user['user_id']
        safe_limit = max(1, min(int(limit), 200))
        raw_logs = db_manager.get_recent_delivery_logs(user_id=user_id, limit=min(safe_limit * 3, 600))
        successful_orders = {
            str(log.get('order_id') or '').strip()
            for log in raw_logs
            if str(log.get('status') or '').lower() == 'success' and str(log.get('order_id') or '').strip()
        }

        logs = []
        for log in raw_logs:
            cleaned_reason, context = extract_spec_mode_context(log.get('reason'))
            log['reason'] = cleaned_reason
            log.update(context)
            if is_redundant_skip_log(log, successful_orders):
                continue
            logs.append(log)
            if len(logs) >= safe_limit:
                break
        return {"logs": logs}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _normalize_delivery_item_ids(value):
    """把前端传来的 item_id 归一化为换行分隔的字符串（去空、去重、保持顺序）；空返回 None。

    兼容：字符串（换行/逗号分隔）、列表/元组。
    """
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        ids = [str(x).strip() for x in value]
    else:
        ids = [x.strip() for x in str(value).split('\n')]
    expanded = []
    for x in ids:
        expanded.extend(y.strip() for y in x.split(',') if y.strip())
    seen = set()
    result = []
    for x in expanded:
        if x and x not in seen:
            seen.add(x)
            result.append(x)
    return '\n'.join(result) if result else None


@app.get("/delivery-rules/item-specs")
def get_delivery_rule_item_specs(
    item_ids: str = "",
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('delivery:read')),
):
    """批量获取已同步商品的可用 SKU 规格列表（优先本地缓存，自动合并历史订单规格）"""
    try:
        from db_manager import db_manager
        from utils.delivery_spec import split_bound_item_ids

        user_id = current_user['user_id']
        clean_ids = split_bound_item_ids(item_ids)
        return {"items": db_manager.get_items_sku_specs_batch(clean_ids, user_id=user_id)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/delivery-rules/item-specs/{item_id}/refresh")
async def refresh_delivery_rule_item_specs(
    item_id: str,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('delivery:write')),
):
    """按需通过详情浏览器拉取单个商品的最新闲鱼 SKU 规格并写入本地缓存"""
    try:
        from db_manager import db_manager
        from XianyuAutoAsync import XianyuLive

        user_id = current_user['user_id']
        clean_item_id = str(item_id or '').strip()
        if not clean_item_id:
            raise HTTPException(status_code=400, detail="商品ID不能为空")

        item_spec_info = db_manager.get_item_sku_specs(clean_item_id, user_id=user_id)
        cookie_id = str(item_spec_info.get('cookie_id') or '').strip()
        if not cookie_id:
            raise HTTPException(status_code=404, detail="未找到该商品对应的账号记录，请先在商品管理同步商品")

        cookie_id = _ensure_cookie_access(cookie_id, current_user)
        live_instance = XianyuLive.get_instance(cookie_id)

        if live_instance is not None:
            manager = getattr(cookie_manager, 'manager', None)
            target_loop = getattr(manager, 'loop', None)
            if target_loop and not target_loop.is_closed() and target_loop.is_running():
                fetch_res = await _run_live_instance_on_manager_loop(
                    cookie_id,
                    lambda: live_instance.fetch_item_sku_specs(clean_item_id),
                    timeout=35,
                )
            else:
                fetch_res = await live_instance.fetch_item_sku_specs(clean_item_id)
        else:
            cookie_info = db_manager.get_cookie_by_id(cookie_id)
            cookies_str = (cookie_info or {}).get('cookies_str') or ''
            if not cookies_str:
                raise HTTPException(status_code=400, detail="对应账号未运行且 Cookie 为空，无法拉取商品规格")
            temp_live = XianyuLive(cookies_str, cookie_id=cookie_id, user_id=user_id, register_instance=False)
            try:
                fetch_res = await temp_live.fetch_item_sku_specs(clean_item_id)
            finally:
                try:
                    await temp_live._close_detail_browser()
                except Exception:
                    pass

        latest = db_manager.get_item_sku_specs(clean_item_id, user_id=user_id, cookie_id=cookie_id)
        if not (fetch_res or {}).get('success'):
            raise HTTPException(
                status_code=400,
                detail=(fetch_res or {}).get('error') or "拉取商品规格失败，请稍后重试或手动输入",
            )
        return {
            "success": True,
            "message": (fetch_res or {}).get('message') or "商品规格已刷新",
            "item": latest,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"刷新商品SKU规格失败 (item_id={item_id}): {e}")
        raise HTTPException(status_code=500, detail=f"刷新商品规格失败: {str(e)}")


@app.post("/delivery-rules")
def create_delivery_rule(rule_data: dict, current_user: Dict[str, Any] = Depends(require_user_or_external_scope('delivery:write'))):
    """创建新发货规则"""
    try:
        from db_manager import db_manager
        user_id = current_user['user_id']
        card_id = rule_data.get('card_id')
        keyword = str(rule_data.get('keyword') or '').strip()
        item_id = _normalize_delivery_item_ids(rule_data.get('item_id'))
        spec_rules = rule_data.get('spec_rules') if 'spec_rules' in rule_data else None

        if not keyword and not item_id:
            raise HTTPException(status_code=400, detail="商品关键字和绑定商品至少填写一个")

        if card_id is not None:
            card = db_manager.get_card_by_id(card_id, user_id)
            if not card:
                raise HTTPException(status_code=404, detail="卡券不存在")

        rule_id = db_manager.create_delivery_rule(
            keyword=keyword,
            card_id=card_id,
            delivery_count=rule_data.get('delivery_count', 1),
            enabled=rule_data.get('enabled', True),
            description=rule_data.get('description'),
            user_id=user_id,
            trigger_mode=rule_data.get('trigger_mode', 'auto'),
            item_id=item_id,
            spec_rules=spec_rules,
        )
        return {"id": rule_id, "message": "发货规则创建成功"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/delivery-rules/{rule_id}")
def get_delivery_rule(rule_id: int, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取单个发货规则详情"""
    try:
        from db_manager import db_manager
        user_id = current_user['user_id']
        rule = db_manager.get_delivery_rule_by_id(rule_id, user_id)
        if rule:
            return rule
        else:
            raise HTTPException(status_code=404, detail="发货规则不存在")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/delivery-rules/{rule_id}")
def update_delivery_rule(rule_id: int, rule_data: dict, current_user: Dict[str, Any] = Depends(require_user_or_external_scope('delivery:write'))):
    """更新发货规则"""
    try:
        from db_manager import db_manager
        user_id = current_user['user_id']
        existing = db_manager.get_delivery_rule_by_id(rule_id, user_id)
        if not existing:
            raise HTTPException(status_code=404, detail="发货规则不存在")

        card_id = rule_data.get('card_id')
        if 'keyword' in rule_data:
            keyword_param = str(rule_data.get('keyword') or '').strip()
            effective_keyword = keyword_param
        else:
            keyword_param = None
            effective_keyword = str(existing.get('keyword') or '').strip()

        # item_id 可传字符串（换行/逗号分隔）或列表；显式传空表示清空绑定
        if 'item_id' in rule_data:
            normalized_item_id = _normalize_delivery_item_ids(rule_data.get('item_id'))
            item_id_param = normalized_item_id if normalized_item_id else ''
            effective_item_id = normalized_item_id
        else:
            item_id_param = None
            effective_item_id = _normalize_delivery_item_ids(existing.get('item_id'))

        if not effective_keyword and not effective_item_id:
            raise HTTPException(status_code=400, detail="商品关键字和绑定商品至少填写一个")

        if card_id is not None:
            card = db_manager.get_card_by_id(card_id, user_id)
            if not card:
                raise HTTPException(status_code=404, detail="卡券不存在")

        success = db_manager.update_delivery_rule(
            rule_id=rule_id,
            keyword=keyword_param,
            card_id=card_id,
            delivery_count=rule_data.get('delivery_count') if 'delivery_count' in rule_data else None,
            enabled=rule_data.get('enabled') if 'enabled' in rule_data else None,
            description=rule_data.get('description') if 'description' in rule_data else None,
            user_id=user_id,
            trigger_mode=rule_data.get('trigger_mode') if 'trigger_mode' in rule_data else None,
            item_id=item_id_param,
            spec_rules=rule_data.get('spec_rules') if 'spec_rules' in rule_data else None,
        )
        if success:
            return {"message": "发货规则更新成功"}
        else:
            raise HTTPException(status_code=404, detail="发货规则不存在")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/cards/{card_id}")
def delete_card(card_id: int, current_user: Dict[str, Any] = Depends(require_user_or_external_scope('cards:write'))):
    """删除卡券"""
    try:
        from db_manager import db_manager
        user_id = current_user['user_id']
        success = db_manager.delete_card(card_id, user_id)
        if success:
            return {"message": "卡券删除成功"}
        else:
            raise HTTPException(status_code=404, detail="卡券不存在")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/delivery-rules/{rule_id}")
def delete_delivery_rule(rule_id: int, current_user: Dict[str, Any] = Depends(require_user_or_external_scope('delivery:write'))):
    """删除发货规则"""
    try:
        from db_manager import db_manager
        user_id = current_user['user_id']
        success = db_manager.delete_delivery_rule(rule_id, user_id)
        if success:
            return {"message": "发货规则删除成功"}
        else:
            raise HTTPException(status_code=404, detail="发货规则不存在")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== 备份和恢复 API ====================

@app.get("/backup/export")
def export_backup(current_user: Dict[str, Any] = Depends(get_current_user)):
    """导出用户备份"""
    try:
        from db_manager import db_manager
        user_id = current_user['user_id']
        username = current_user['username']

        # 导出当前用户的数据
        backup_data = db_manager.export_backup(user_id)

        # 生成文件名
        import datetime
        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"xianyu_backup_{username}_{timestamp}.json"

        # 返回JSON响应，设置下载头
        response = JSONResponse(content=backup_data)
        response.headers["Content-Disposition"] = f"attachment; filename={filename}"
        response.headers["Content-Type"] = "application/json"

        return response
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"导出备份失败: {str(e)}")


MAX_BACKUP_JSON_BYTES = 20 * 1024 * 1024


@app.post("/backup/import")
def import_backup(file: UploadFile = File(...), current_user: Dict[str, Any] = Depends(get_current_user)):
    """导入用户备份"""
    try:
        # 验证文件类型
        filename = (file.filename or '').strip()
        if not filename.lower().endswith('.json'):
            raise HTTPException(status_code=400, detail="只支持JSON格式的备份文件")

        # 读取文件内容并限制体积，防止大文件占用过多内存
        content = file.file.read(MAX_BACKUP_JSON_BYTES + 1)
        if len(content) > MAX_BACKUP_JSON_BYTES:
            raise HTTPException(status_code=400, detail="备份文件大小不能超过20MB")
        backup_data = json.loads(content.decode('utf-8'))

        # 导入备份到当前用户
        from db_manager import db_manager
        user_id = current_user['user_id']
        success = db_manager.import_backup(backup_data, user_id)

        if success:
            # 备份导入成功后，刷新 CookieManager 的内存缓存
            import cookie_manager
            if cookie_manager.manager:
                try:
                    cookie_manager.manager.reload_from_db()
                    logger.info("备份导入后已刷新 CookieManager 缓存")
                except Exception as e:
                    logger.error(f"刷新 CookieManager 缓存失败: {e}")

            return {"message": "备份导入成功"}
        else:
            raise HTTPException(status_code=400, detail="备份导入失败")

    except HTTPException:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="备份文件格式无效")
    except Exception as e:
        logger.error(f"导入备份异常: {e}")
        raise HTTPException(status_code=500, detail="导入备份失败")


@app.post("/system/reload-cache")
def reload_cache(admin_user: Dict[str, Any] = Depends(require_admin)):
    """重新加载系统缓存（仅管理员）"""
    try:
        import cookie_manager
        if cookie_manager.manager:
            success = cookie_manager.manager.reload_from_db()
            if success:
                return {"message": "系统缓存已刷新", "success": True}
            else:
                raise HTTPException(status_code=500, detail="缓存刷新失败")
        else:
            raise HTTPException(status_code=500, detail="CookieManager 未初始化")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"刷新缓存失败: {str(e)}")


# ==================== 商品管理 API ====================

@app.get("/items")
def get_all_items(include_unlisted: bool = False, current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:read'))):
    """获取当前用户的所有商品信息"""
    try:
        # 只返回当前用户的商品信息
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        all_items = []
        for cookie_id in user_cookies.keys():
            items = db_manager.get_items_by_cookie(cookie_id, listed_only=not include_unlisted)
            all_items.extend(items)

        return {"items": all_items}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取商品信息失败: {str(e)}")


class ProductMaterialRequest(BaseModel):
    title: str
    description: str
    price: Optional[float] = None
    original_price: Optional[float] = None
    category: Optional[str] = None
    images: List[Any] = []
    delivery_method: str = "包邮"
    postage: Optional[float] = 0
    can_self_pickup: bool = False
    brand: Optional[str] = None
    condition: Optional[str] = "全新"
    remark: Optional[str] = None
    sku_config: Optional[Dict[str, Any]] = None
    quantity: Optional[int] = None


class ProductMaterialUpdateRequest(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    price: Optional[float] = None
    original_price: Optional[float] = None
    category: Optional[str] = None
    images: Optional[List[Any]] = None
    delivery_method: Optional[str] = None
    postage: Optional[float] = None
    can_self_pickup: Optional[bool] = None
    brand: Optional[str] = None
    condition: Optional[str] = None
    remark: Optional[str] = None
    sku_config: Optional[Dict[str, Any]] = None
    quantity: Optional[int] = None


class ProductBatchPublishRequest(BaseModel):
    account_ids: List[str]
    material_ids: List[int]


class ProductSinglePublishRequest(BaseModel):
    account_id: str
    title: str
    description: str
    price: Optional[float] = None
    original_price: Optional[float] = None
    images: List[Any]
    delivery_method: str = "包邮"
    postage: Optional[float] = 0
    can_self_pickup: bool = False
    category: Optional[str] = None
    brand: Optional[str] = None
    condition: Optional[str] = "全新"
    sku_config: Optional[Dict[str, Any]] = None
    quantity: Optional[int] = None


def _parse_optional_non_negative_float(value: Any, field_label: str) -> Optional[float]:
    if value is None:
        return None

    raw_value = str(value).strip()
    if not raw_value:
        return None

    try:
        parsed = float(raw_value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{field_label}必须是数字")

    if parsed < 0:
        raise HTTPException(status_code=400, detail=f"{field_label}必须大于等于 0")

    return parsed


def _parse_optional_item_quantity(value: Any, field_label: str = "库存数量") -> Optional[int]:
    from utils.item_publisher import MAX_ITEM_QUANTITY

    if value is None:
        return None
    if isinstance(value, bool):
        raise HTTPException(status_code=400, detail=f"{field_label}必须是 1 到 {MAX_ITEM_QUANTITY} 之间的整数")

    if isinstance(value, int):
        parsed = value
    else:
        raw_value = str(value).strip()
        if not raw_value:
            return None
        if not re.fullmatch(r"[+-]?\d+", raw_value):
            raise HTTPException(status_code=400, detail=f"{field_label}必须是 1 到 {MAX_ITEM_QUANTITY} 之间的整数")
        parsed = int(raw_value)

    if parsed < 1 or parsed > MAX_ITEM_QUANTITY:
        raise HTTPException(status_code=400, detail=f"{field_label}必须在 1 到 {MAX_ITEM_QUANTITY} 之间")

    return parsed


def _parse_form_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value

    normalized = str(value or "").strip().lower()
    return normalized in {"1", "true", "yes", "on", "y"}


def _persist_cookie_value_for_account(
    cookie_id: str,
    current_user: Dict[str, Any],
    original_cookie_value: str,
    latest_cookie_value: str,
):
    cleaned_latest = str(latest_cookie_value or "").strip()
    if not cleaned_latest or cleaned_latest == str(original_cookie_value or "").strip():
        return

    db_manager.update_cookie_account_info(
        cookie_id,
        cookie_value=cleaned_latest,
        user_id=current_user["user_id"],
    )
    if cookie_manager.manager is not None:
        cookie_manager.manager.update_cookie(cookie_id, cleaned_latest, save_to_db=False)


POST_PUBLISH_SYNC_TIMEOUT_SECONDS = 25
POST_PUBLISH_SYNC_MAX_FALLBACK_PAGE = 3
POST_PUBLISH_SYNC_RETRY_DELAY_SECONDS = 0.8


async def _sync_items_after_publish(
    cookie_id: str,
    cookies_str: str,
    published_item_id: Optional[str] = None,
) -> Dict[str, Any]:
    from XianyuAutoAsync import XianyuLive

    xianyu_instance = XianyuLive(cookies_str, cookie_id, register_instance=False)
    fallback_result = None
    page_sync_result = None
    item_synced = None

    try:
        page_sync_result = await xianyu_instance.get_item_list_info(
            page_number=1,
            page_size=MAX_ITEM_LIST_PAGE_SIZE,
            sync_item_details=False,
            fetch_item_details=False,
        )

        if published_item_id:
            item_synced = bool(db_manager.get_item_info(cookie_id, published_item_id))

        if published_item_id and not item_synced:
            # 新商品在平台在售列表索引中可能有短暂延迟，或排在第 2~3 页；
            # 这里仅通过轻量 HTTP 列表接口补查，不拉起浏览器重抓详情，也不触发全量下架对账。
            await asyncio.sleep(POST_PUBLISH_SYNC_RETRY_DELAY_SECONDS)
            fallback_total_count = 0
            fallback_total_saved = 0
            fallback_any_success = False
            fallback_last_error = None

            for page_no in range(1, POST_PUBLISH_SYNC_MAX_FALLBACK_PAGE + 1):
                probe_res = await xianyu_instance.get_item_list_info(
                    page_number=page_no,
                    page_size=MAX_ITEM_LIST_PAGE_SIZE,
                    sync_item_details=False,
                    fetch_item_details=False,
                )
                probe_ok = bool(probe_res and probe_res.get("success"))
                if probe_ok:
                    fallback_any_success = True
                    if page_no > 1:
                        fallback_total_count += int(probe_res.get("current_count", 0) or 0)
                        fallback_total_saved += int(probe_res.get("saved_count", 0) or 0)
                elif isinstance(probe_res, dict) and probe_res.get("error"):
                    fallback_last_error = probe_res.get("error")

                item_synced = bool(db_manager.get_item_info(cookie_id, published_item_id))
                if item_synced or not probe_ok:
                    break

                probe_count = int((probe_res or {}).get("current_count", 0) or 0)
                has_next = (probe_res or {}).get("has_next")
                if has_next is False or (has_next is None and probe_count < MAX_ITEM_LIST_PAGE_SIZE):
                    break

            fallback_result = {
                "success": fallback_any_success,
                "total_count": fallback_total_count,
                "total_saved": fallback_total_saved,
                "error": None if fallback_any_success else fallback_last_error,
            }

        sync_success = bool(page_sync_result and page_sync_result.get("success"))
        fallback_success = bool(fallback_result and fallback_result.get("success"))

        summary_message = "已同步最新商品列表"
        if published_item_id:
            if item_synced:
                summary_message = f"已同步发布商品 {published_item_id}"
            else:
                summary_message = f"已执行同步，但暂未在本地列表确认商品 {published_item_id}"
        elif not sync_success and not fallback_success:
            summary_message = "发布成功，但同步最新商品列表失败"

        return {
            "success": sync_success or fallback_success,
            "message": summary_message,
            "published_item_id": published_item_id,
            "item_synced": item_synced,
            "page_sync": {
                "success": bool(page_sync_result and page_sync_result.get("success")),
                "current_count": int((page_sync_result or {}).get("current_count", 0) or 0),
                "saved_count": int((page_sync_result or {}).get("saved_count", 0) or 0),
                "error": (page_sync_result or {}).get("error"),
            },
            "full_sync": {
                "used": fallback_result is not None,
                "success": bool(fallback_result and fallback_result.get("success")),
                "total_count": int((fallback_result or {}).get("total_count", 0) or 0),
                "total_saved": int((fallback_result or {}).get("total_saved", 0) or 0),
                "error": (fallback_result or {}).get("error"),
            },
        }
    finally:
        await xianyu_instance.close_session()


PRODUCT_PUBLISH_DELIVERY_CHOICES = {"包邮", "按距离计费", "一口价", "无需邮寄"}


def _model_to_dict(model: BaseModel, *, exclude_unset: bool = False) -> Dict[str, Any]:
    if hasattr(model, "model_dump"):
        return model.model_dump(exclude_unset=exclude_unset)
    return model.dict(exclude_unset=exclude_unset)


def _dedupe_str_list(values: List[Any], field_label: str) -> List[str]:
    result: List[str] = []
    for value in values or []:
        text = str(value or '').strip()
        if not text:
            continue
        if text not in result:
            result.append(text)
    if not result:
        raise HTTPException(status_code=400, detail=f"{field_label}不能为空")
    return result


def _dedupe_int_list(values: List[Any], field_label: str) -> List[int]:
    result: List[int] = []
    for value in values or []:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number > 0 and number not in result:
            result.append(number)
    if not result:
        raise HTTPException(status_code=400, detail=f"{field_label}不能为空")
    return result


def _normalize_product_publish_data(data: Dict[str, Any], *, partial: bool = False) -> Dict[str, Any]:
    normalized: Dict[str, Any] = {}

    for field in ('title', 'description', 'category', 'brand', 'condition', 'remark'):
        if field in data or not partial:
            value = data.get(field)
            if value is None:
                normalized[field] = None
            else:
                normalized[field] = str(value).strip()

    if not partial:
        if not normalized.get('title'):
            raise HTTPException(status_code=400, detail="商品标题不能为空")
        if not normalized.get('description'):
            raise HTTPException(status_code=400, detail="商品描述不能为空")
    else:
        if 'title' in normalized and not normalized.get('title'):
            raise HTTPException(status_code=400, detail="商品标题不能为空")
        if 'description' in normalized and not normalized.get('description'):
            raise HTTPException(status_code=400, detail="商品描述不能为空")

    if 'price' in data or not partial:
        normalized['price'] = _parse_optional_non_negative_float(data.get('price'), "现价")
    if 'original_price' in data or not partial:
        normalized['original_price'] = _parse_optional_non_negative_float(data.get('original_price'), "原价")
    if 'postage' in data or not partial:
        normalized['postage'] = _parse_optional_non_negative_float(data.get('postage'), "邮费")

    current_price = normalized.get('price') if 'price' in normalized else data.get('price')
    original_price = normalized.get('original_price') if 'original_price' in normalized else data.get('original_price')

    if 'delivery_method' in data or not partial:
        delivery_method = str(data.get('delivery_method') or '包邮').strip() or '包邮'
        if delivery_method not in PRODUCT_PUBLISH_DELIVERY_CHOICES:
            raise HTTPException(status_code=400, detail="不支持的运费方式")
        normalized['delivery_method'] = delivery_method
        if delivery_method == '一口价' and normalized.get('postage') is None:
            raise HTTPException(status_code=400, detail="运费方式为一口价时必须填写邮费")

    if 'can_self_pickup' in data or not partial:
        normalized['can_self_pickup'] = _parse_form_bool(data.get('can_self_pickup'))

    if 'images' in data or not partial:
        images = data.get('images') or []
        if not isinstance(images, list):
            raise HTTPException(status_code=400, detail="商品图片必须是数组")
        normalized['images'] = images

    if 'sku_config' in data or not partial:
        try:
            normalized['sku_config'] = normalize_sku_config(data.get('sku_config'))
        except ProductSkuValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    sku_enabled = bool((normalized.get('sku_config') or {}).get('enabled'))
    if 'quantity' in data or not partial:
        normalized['quantity'] = None if sku_enabled else _parse_optional_item_quantity(data.get('quantity'), "库存数量")
    elif sku_enabled:
        normalized['quantity'] = None
    if original_price is not None and current_price is None and not sku_enabled:
        raise HTTPException(status_code=400, detail="填写原价时必须同时填写现价")

    return normalized


def _validate_publish_images(images: List[Any]) -> List[Dict[str, Any]]:
    if not images:
        raise HTTPException(status_code=400, detail="请至少提供 1 张商品图片")
    if len(images) > 9:
        raise HTTPException(status_code=400, detail="单次最多支持 9 张商品图片")

    normalized_images = []
    for index, image in enumerate(images, start=1):
        if not isinstance(image, dict):
            raise HTTPException(status_code=400, detail=f"第 {index} 张图片格式无效")
        if not any(image.get(key) for key in ('url', 'image_url', 'src', 'content', 'data', 'base64')):
            raise HTTPException(status_code=400, detail=f"第 {index} 张图片缺少 URL 或 Base64 内容")
        normalized_images.append(image)
    return normalized_images


def _build_published_item_url(item_id: Optional[str]) -> Optional[str]:
    clean_item_id = str(item_id or '').strip()
    if not clean_item_id:
        return None
    return f"https://www.goofish.com/item?id={clean_item_id}"


def _summarize_publish_sync(sync_result: Dict[str, Any]) -> Tuple[str, str, int, int]:
    sync_success = bool(sync_result.get('success'))
    sync_status = 'success' if sync_success else 'failed'
    sync_message = sync_result.get('message') or ('同步成功' if sync_success else '同步失败')

    page_sync = sync_result.get('page_sync') or {}
    full_sync = sync_result.get('full_sync') or {}
    sync_total_count = int(page_sync.get('current_count') or 0)
    sync_saved_count = int(page_sync.get('saved_count') or 0)
    if full_sync.get('used'):
        sync_total_count += int(full_sync.get('total_count') or 0)
        sync_saved_count += int(full_sync.get('total_saved') or 0)

    return sync_status, sync_message, sync_total_count, sync_saved_count


class PublishFailureHTTPException(HTTPException):
    """携带发布失败类别（login_expired / risk_control）的 HTTPException。"""

    def __init__(self, status_code: int, detail: Any = None, failure_type: str = ""):
        super().__init__(status_code=status_code, detail=detail)
        self.failure_type = failure_type


def _is_network_publish_error(exc) -> bool:
    """判断是否为「网络层」异常（连接重置/超时等），这类异常下商品可能已发布成功。"""
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    try:
        import aiohttp
        if isinstance(exc, aiohttp.ClientError):
            return True
    except Exception:
        pass
    return False


async def _publish_product_to_account(
    *,
    current_user: Dict[str, Any],
    account_id: str,
    title: str,
    description: str,
    images: List[Dict[str, Any]],
    current_price: Optional[float],
    original_price: Optional[float],
    delivery_choice: str,
    post_price: Optional[float],
    can_self_pickup: bool,
    category_hint: Optional[str] = None,
    sku_config: Optional[Dict[str, Any]] = None,
    quantity: Optional[Any] = None,
    material_id: Optional[int] = None,
    batch_id: Optional[str] = None,
    log_id: Optional[int] = None,
    allow_retry_status: bool = False,
) -> Dict[str, Any]:
    from utils.item_publisher import ItemPublisher, format_publish_error, PublishLoginExpired, PublishRiskControl

    user_prefix = get_user_log_prefix(current_user)
    created_log_id = log_id
    publish_succeeded = False
    publisher_instance: Optional[ItemPublisher] = None
    current_stage = "前置参数校验"

    def _active_step() -> Optional[str]:
        if publisher_instance and publisher_instance.current_step:
            return publisher_instance.current_step
        return current_stage

    try:
        cleaned_account_id = _ensure_cookie_access(account_id, current_user)
        cookies_map = _get_user_cookies_map(current_user)
        cookies_str = str(cookies_map.get(cleaned_account_id) or '').strip()
        if not cookies_str:
            raise HTTPException(status_code=400, detail="账号 Cookie 为空，无法发布商品")
        proxy_config = db_manager.get_cookie_proxy_config(cleaned_account_id)

        cleaned_title = str(title or '').strip()
        cleaned_description = str(description or '').strip()
        if not cleaned_title:
            raise HTTPException(status_code=400, detail="商品标题不能为空")
        if not cleaned_description:
            raise HTTPException(status_code=400, detail="商品描述不能为空")

        image_payloads = _validate_publish_images(images)
        current_price_value = _parse_optional_non_negative_float(current_price, "现价")
        original_price_value = _parse_optional_non_negative_float(original_price, "原价")
        post_price_value = _parse_optional_non_negative_float(post_price, "邮费")
        try:
            normalized_sku_config = normalize_sku_config(sku_config)
        except ProductSkuValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if original_price_value is not None and current_price_value is None and not normalized_sku_config:
            raise HTTPException(status_code=400, detail="填写原价时必须同时填写现价")
        if delivery_choice not in PRODUCT_PUBLISH_DELIVERY_CHOICES:
            raise HTTPException(status_code=400, detail="不支持的运费方式")
        if delivery_choice == "一口价" and post_price_value is None:
            raise HTTPException(status_code=400, detail="运费方式为一口价时必须填写邮费")

        if not created_log_id:
            created_log_id = db_manager.add_publish_log(
                current_user['user_id'],
                cleaned_account_id,
                cleaned_title,
                description=cleaned_description,
                price=str(current_price_value) if current_price_value is not None else None,
                material_id=material_id,
                batch_id=batch_id,
                status='publishing',
            )
        else:
            db_manager.update_publish_log(created_log_id, status='publishing')

        normalized_quantity = None if normalized_sku_config else _parse_optional_item_quantity(quantity, "库存数量")

        logger.info(
            f"{user_prefix} 开始发布商品: cookie_id={cleaned_account_id}, "
            f"title={cleaned_title}, images={len(image_payloads)}, delivery_choice={delivery_choice}, "
            f"multi_sku={bool(normalized_sku_config)}, quantity={normalized_quantity if normalized_quantity is not None else 'auto'}"
        )

        current_stage = "初始化发布会话"
        publisher_instance = ItemPublisher(cookies_str, cleaned_account_id, proxy_config=proxy_config)
        # 发布前快照账号在售 item_id 集合，供「提交阶段网络异常」时按差集确认是否真发布成功
        before_ids = db_manager.get_listed_item_ids(cleaned_account_id)
        async with publisher_instance as publisher:
            on_sale_reconciled = False
            try:
                publish_result = await publisher.publish_item(
                    title=cleaned_title,
                    description=cleaned_description,
                    images=image_payloads,
                    current_price=current_price_value,
                    original_price=original_price_value,
                    delivery_choice=delivery_choice,
                    post_price=post_price_value,
                    can_self_pickup=bool(can_self_pickup),
                    category_hint=category_hint,
                    sku_config=normalized_sku_config,
                    quantity=normalized_quantity,
                )
                latest_cookies_str = publisher.cookies_str
                published_item_id = publisher.extract_published_item_id(publish_result)
            except Exception as publish_exc:
                # 仅在真正「提交商品发布」阶段发生网络异常时，才按发布前后在售 item_id 差集
                # 确认是否已发布成功，避免把前置步骤（传图/取类目）断网误判成发布成功。
                if not _is_network_publish_error(publish_exc):
                    raise
                if publisher.current_step not in ("提交商品发布", "降级单库存重试发布"):
                    raise
                from publish_reconcile_task import reconcile_publish_log_after_submit_network_error
                latest_cookies_str = publisher.cookies_str or cookies_str
                reconciled_item_id = await reconcile_publish_log_after_submit_network_error(
                    created_log_id, cleaned_account_id, latest_cookies_str, cleaned_title, before_ids
                )
                if not reconciled_item_id:
                    raise
                published_item_id = reconciled_item_id
                publish_result = {"_on_sale_reconciled": True, "item_id": reconciled_item_id}
                on_sale_reconciled = True

            if not on_sale_reconciled and not publisher.is_success_response(publish_result):
                error_message = publisher.extract_error_message(publish_result)
                if publisher.is_category_path_error(publish_result):
                    error_message = publisher.build_category_path_error_message(publish_result)
                elif publisher.is_multi_inventory_error(publish_result):
                    error_message = publisher.build_multi_inventory_error_message(publish_result)
                if created_log_id:
                    db_manager.update_publish_log(
                        created_log_id,
                        status='failed',
                        error_message=error_message,
                        raw_response=publish_result,
                    )
                raise HTTPException(status_code=400, detail=f"商品发布失败: {error_message}")

        publish_succeeded = True
        item_url = _build_published_item_url(published_item_id)
        if created_log_id and not on_sale_reconciled:
            db_manager.update_publish_log(
                created_log_id,
                status='success',
                item_url=item_url,
                item_id=published_item_id,
                sync_status='pending',
                raw_response=publish_result,
            )

        current_stage = "持久化最新Cookie"
        try:
            _persist_cookie_value_for_account(
                cleaned_account_id,
                current_user,
                cookies_str,
                latest_cookies_str,
            )
        except Exception as cookie_exc:
            logger.warning(
                f"{user_prefix} 商品发布成功但持久化最新 Cookie 失败: "
                f"cookie_id={cleaned_account_id}, error={mask_sensitive_text(format_publish_error(cookie_exc))}"
            )

        if on_sale_reconciled:
            # 提交阶段网络异常对账时已完成在售列表全量同步并确认该新商品，
            # 跳过二次同步并保留对账说明，避免重复请求或二次抖动反写 sync_status='failed'。
            reconciled_sync_message = "发布提交后网络异常，已按在售差集确认发布成功"
            sync_result = {
                "success": True,
                "message": reconciled_sync_message,
                "published_item_id": published_item_id,
                "item_synced": True,
                "reconciled": True,
            }
            if created_log_id:
                db_manager.update_publish_log(
                    created_log_id,
                    status='success',
                    item_url=item_url,
                    item_id=published_item_id,
                    sync_status='success',
                    sync_message=reconciled_sync_message,
                    error_message=None,
                    raw_response=publish_result,
                )
        else:
            current_stage = "同步商品列表"
            try:
                sync_result = await asyncio.wait_for(
                    _sync_items_after_publish(
                        cleaned_account_id,
                        latest_cookies_str or cookies_str,
                        published_item_id=published_item_id,
                    ),
                    timeout=POST_PUBLISH_SYNC_TIMEOUT_SECONDS,
                )
            except Exception as sync_exc:
                sync_err_msg = format_publish_error(sync_exc, step="同步商品列表")
                logger.warning(
                    f"{user_prefix} 商品发布成功但同步商品列表失败: "
                    f"cookie_id={cleaned_account_id}, error={mask_sensitive_text(sync_err_msg)}"
                )
                sync_result = {
                    "success": False,
                    "message": f"发布成功，但同步最新商品列表失败: {sync_err_msg}",
                    "published_item_id": published_item_id,
                    "item_synced": False,
                    "page_sync": {"success": False, "current_count": 0, "saved_count": 0, "error": sync_err_msg},
                    "full_sync": {"used": False, "success": False, "total_count": 0, "total_saved": 0, "error": None},
                }

            sync_status, sync_message, sync_total_count, sync_saved_count = _summarize_publish_sync(sync_result)

            if created_log_id:
                db_manager.update_publish_log(
                    created_log_id,
                    status='success',
                    item_url=item_url,
                    item_id=published_item_id,
                    sync_status=sync_status,
                    sync_message=sync_message,
                    sync_total_count=sync_total_count,
                    sync_saved_count=sync_saved_count,
                    raw_response=publish_result,
                )

        sync_success = bool(sync_result.get('success'))
        quantity_fallback = (
            publish_result.get('_quantity_fallback')
            if isinstance(publish_result, dict)
            else None
        )
        effective_quantity = (
            publish_result.get('_effective_quantity')
            if isinstance(publish_result, dict)
            else normalized_quantity
        )
        success_message = "商品发布成功"
        if sync_success:
            success_message = "商品发布成功，已同步到商品管理"
        elif sync_result.get('message'):
            success_message = f"商品发布成功，{sync_result['message']}"
        if quantity_fallback:
            success_message = f"{success_message}（当前账号暂不支持多库存，已自动按单库存 1 发布）"

        logger.info(
            f"{user_prefix} 商品发布完成: cookie_id={cleaned_account_id}, "
            f"published_item_id={published_item_id or 'unknown'}, sync_success={sync_success}"
        )

        return {
            "success": True,
            "message": success_message,
            "published_item_id": published_item_id,
            "item_url": item_url,
            "log_id": created_log_id,
            "batch_id": batch_id,
            "quantity": effective_quantity,
            "quantity_fallback": quantity_fallback,
            "publish_result": publish_result,
            "sync_result": sync_result,
        }

    except asyncio.CancelledError as exc:
        err_msg = format_publish_error(exc, step=_active_step())
        if created_log_id:
            if publish_succeeded:
                db_manager.update_publish_log(
                    created_log_id,
                    sync_status='failed',
                    sync_message='发布成功，但商品列表同步已取消',
                )
            else:
                db_manager.update_publish_log(created_log_id, status='failed', error_message=err_msg)
        logger.warning(
            f"{user_prefix} 商品发布任务已取消: account_id={account_id}, "
            f"published={publish_succeeded}, error={mask_sensitive_text(err_msg)}"
        )
        raise
    except HTTPException as exc:
        detail_text = str(exc.detail).strip() if exc.detail is not None else ""
        err_msg = detail_text or format_publish_error(exc, step=_active_step())
        if created_log_id and exc.status_code >= 400 and not publish_succeeded:
            db_manager.update_publish_log(created_log_id, status='failed', error_message=err_msg)
        raise
    except ValueError as exc:
        err_msg = format_publish_error(exc)
        if created_log_id and not publish_succeeded:
            db_manager.update_publish_log(created_log_id, status='failed', error_message=err_msg)
        raise HTTPException(status_code=400, detail=err_msg)
    except PublishLoginExpired as exc:
        err_msg = format_publish_error(exc, step=_active_step())
        next_status = 'pending_retry' if allow_retry_status else 'failed'
        if created_log_id and not publish_succeeded:
            db_manager.update_publish_log(created_log_id, status=next_status, error_message=f"登录态失效：{err_msg}")
        logger.warning(f"{user_prefix} 商品发布登录态失效: cookie_id={cleaned_account_id}, error={mask_sensitive_text(err_msg)}")
        raise PublishFailureHTTPException(status_code=400, detail=err_msg, failure_type="login_expired")
    except PublishRiskControl as exc:
        err_msg = format_publish_error(exc, step=_active_step())
        next_status = 'pending_retry' if allow_retry_status else 'failed'
        if created_log_id and not publish_succeeded:
            db_manager.update_publish_log(created_log_id, status=next_status, error_message=f"风控拦截：{err_msg}")
        logger.warning(f"{user_prefix} 商品发布触发风控: cookie_id={cleaned_account_id}, error={mask_sensitive_text(err_msg)}")
        raise PublishFailureHTTPException(status_code=400, detail=err_msg, failure_type="risk_control")
    except RuntimeError as exc:
        err_msg = format_publish_error(exc, step=_active_step())
        if created_log_id and not publish_succeeded:
            db_manager.update_publish_log(created_log_id, status='failed', error_message=err_msg)
        logger.error(f"{user_prefix} 商品发布运行失败: {mask_sensitive_text(err_msg)}")
        raise HTTPException(status_code=500, detail=err_msg)
    except Exception as exc:
        err_msg = format_publish_error(exc, step=_active_step())
        if created_log_id and not publish_succeeded:
            db_manager.update_publish_log(created_log_id, status='failed', error_message=err_msg)
        logger.error(f"{user_prefix} 商品发布异常: {mask_sensitive_text(err_msg)}")
        raise HTTPException(status_code=500, detail=f"商品发布异常: {err_msg}")


# —— 每账号发布队列：账号内串行 + 限速，账号间并行互不阻塞 ——
def _read_account_publish_setting(key: str, env_key: str, default: float) -> float:
    """读取账号发布可调参数：优先 DB 系统设置，其次环境变量，最后默认值。"""
    raw = None
    try:
        raw = db_manager.get_system_setting(key)
    except Exception:
        raw = None
    if raw is None or str(raw).strip() == "":
        raw = os.environ.get(env_key, "")
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _get_account_publish_interval() -> float:
    return max(0.0, min(_read_account_publish_setting("account_publish_interval", "ACCOUNT_PUBLISH_INTERVAL", 8.0), 3600.0))


def _get_account_publish_idle_timeout() -> float:
    return max(30.0, min(_read_account_publish_setting("account_publish_idle_timeout", "ACCOUNT_PUBLISH_IDLE_TIMEOUT", 120.0), 3600.0))


def _get_account_publish_max_relogin_retry() -> int:
    value = _read_account_publish_setting("account_publish_max_relogin_retry", "ACCOUNT_PUBLISH_MAX_RELOGIN_RETRY", 2.0)
    try:
        return max(0, min(int(value), 10))
    except (TypeError, ValueError):
        return 2


def _get_account_publish_relogin_backoff() -> float:
    return max(0.0, min(_read_account_publish_setting("account_publish_relogin_backoff", "ACCOUNT_PUBLISH_RELOGIN_BACKOFF", 5.0), 600.0))


_account_publish_workers: Dict[str, "_AccountPublishWorker"] = {}


async def _trigger_account_cookie_refresh(account_id: str) -> bool:
    """触发指定账号的 Cookie 刷新，复用 live 实例现成的刷新+验证链路。"""
    try:
        from XianyuAutoAsync import XianyuLive
    except Exception:
        XianyuLive = None
    live = XianyuLive.get_instance(account_id) if XianyuLive else None
    if live is None:
        logger.warning(f"账号 live 实例不存在，跳过自动刷新: account_id={account_id}")
        return False
    try:
        await _run_live_instance_on_manager_loop(
            account_id,
            lambda: live._execute_cookie_refresh(time.time()),
            timeout=240.0,
        )
        return True
    except Exception as exc:
        logger.warning(f"触发账号 Cookie 刷新失败: account_id={account_id}, error={mask_sensitive_text(exc)}")
        return False


class _AccountPublishWorker:
    """单个账号的发布队列：串行消费 + 发布间隔限速 + 按任务级用户隔离与取消支持。"""

    def __init__(self, account_id: str):
        self.account_id = account_id
        self.queue: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue()
        self._task: Optional["asyncio.Task"] = None
        self._last_job_finished_at: Optional[float] = None
        self._current_job: Optional[Dict[str, Any]] = None
        self._current_job_task: Optional["asyncio.Task"] = None

    def start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    def is_alive(self) -> bool:
        return self._task is not None and not self._task.done()

    def cancel_job_if_running(self, job: Dict[str, Any]):
        if self._current_job is job and self._current_job_task is not None and not self._current_job_task.done():
            self._current_job_task.cancel()

    @staticmethod
    def _finish_job(job: Dict[str, Any]):
        done_event = job.get("done_event")
        if done_event is not None:
            done_event.set()

    async def _sleep_interruptible(self, seconds: float, cancel_event: Optional[asyncio.Event]) -> bool:
        """可被批量任务取消立即打断的等待；返回 True 表示被取消。"""
        if seconds <= 0:
            return bool(cancel_event and cancel_event.is_set())
        if cancel_event is None:
            await asyncio.sleep(seconds)
            return False
        if cancel_event.is_set():
            return True
        try:
            await asyncio.wait_for(cancel_event.wait(), timeout=seconds)
            return True
        except asyncio.TimeoutError:
            return False

    async def _run(self):
        try:
            while True:
                try:
                    job = await asyncio.wait_for(self.queue.get(), timeout=_get_account_publish_idle_timeout())
                except asyncio.TimeoutError:
                    # 空闲超时：确认队列真的空了再退出，避免把刚塞进来的 job 丢掉
                    if self.queue.empty():
                        break
                    continue

                cancel_event = job.get("cancel_event")
                try:
                    if job.get("cancelled") or (cancel_event is not None and cancel_event.is_set()):
                        self._finish_job(job)
                        continue

                    # 仅在同账号相邻两个真实发布任务之间限速，最后一个任务完成后无需空等
                    if self._last_job_finished_at is not None and not job.get("skip_interval_once"):
                        interval = _get_account_publish_interval()
                        remaining = interval - (time.monotonic() - self._last_job_finished_at)
                        if remaining > 0:
                            cancelled = await self._sleep_interruptible(remaining, cancel_event)
                            if cancelled or job.get("cancelled"):
                                self._finish_job(job)
                                continue
                    job["skip_interval_once"] = False

                    self._current_job = job
                    self._current_job_task = asyncio.create_task(self._publish_job(job))
                    requeued = False
                    try:
                        requeued = bool(await self._current_job_task)
                    except asyncio.CancelledError:
                        # 仅当前批量任务的单个 job 被取消时，不影响同账号其他批次继续消费
                        if job.get("cancelled") or (cancel_event is not None and cancel_event.is_set()):
                            self._finish_job(job)
                        else:
                            raise
                    finally:
                        self._current_job = None
                        self._current_job_task = None
                        if not requeued:
                            self._finish_job(job)
                    self._last_job_finished_at = time.monotonic()
                finally:
                    self.queue.task_done()
        finally:
            if _account_publish_workers.get(self.account_id) is self:
                _account_publish_workers.pop(self.account_id, None)
                logger.info(f"账号发布队列空闲退出: account_id={self.account_id}")

    async def _publish_job(self, job: Dict[str, Any]) -> bool:
        """执行单条发布任务；返回 True 表示已重新入队等待重试，调用方暂不标记任务完成。"""
        from utils.item_publisher import format_publish_error

        job_user = job.get("current_user") or {}
        user_id = job_user.get("user_id")
        user_prefix = get_user_log_prefix(job_user) if job_user else f"[account={self.account_id}]"
        material = job.get('material') or {}
        log_id = job.get('log_id')
        account_id = job.get('account_id')
        batch_id = job.get('batch_id')
        retry_count = int(job.get("retry_count") or 0)
        can_retry = retry_count < _get_account_publish_max_relogin_retry()
        try:
            await _publish_product_to_account(
                current_user=job_user,
                account_id=account_id,
                title=material.get('title'),
                description=material.get('description'),
                images=material.get('images') or [],
                current_price=material.get('price'),
                original_price=material.get('original_price'),
                delivery_choice=material.get('delivery_method') or '包邮',
                post_price=material.get('postage'),
                can_self_pickup=bool(material.get('can_self_pickup')),
                category_hint=material.get('category'),
                sku_config=material.get('sku_config'),
                quantity=material.get('quantity'),
                material_id=material.get('id'),
                batch_id=batch_id,
                log_id=log_id,
                allow_retry_status=can_retry,
            )
            return False
        except PublishFailureHTTPException as exc:
            return await self._handle_relogin_retry(job, exc.failure_type, str(exc.detail))
        except asyncio.CancelledError as exc:
            cancel_msg = format_publish_error(exc, step="批量发布")
            if log_id and user_id is not None:
                existing_log = db_manager.get_publish_log(log_id, user_id)
                if existing_log and existing_log.get('status') in ('pending', 'publishing', 'pending_retry'):
                    db_manager.update_publish_log(log_id, status='failed', error_message=cancel_msg)
            raise
        except HTTPException as exc:
            detail_text = str(exc.detail).strip() if exc.detail is not None else ""
            err_msg = detail_text or format_publish_error(exc, step="批量发布")
            if log_id:
                existing_log = db_manager.get_publish_log(log_id, user_id) if user_id is not None else None
                if not existing_log or existing_log.get('status') in ('pending', 'publishing', 'pending_retry'):
                    db_manager.update_publish_log(log_id, status='failed', error_message=err_msg)
            logger.warning(
                f"{user_prefix} 商品批量发布失败: batch_id={batch_id}, "
                f"account_id={account_id}, material_id={material.get('id')}, error={mask_sensitive_text(err_msg)}"
            )
            return False
        except Exception as exc:
            err_msg = format_publish_error(exc, step="批量发布")
            if log_id:
                existing_log = db_manager.get_publish_log(log_id, user_id) if user_id is not None else None
                if not existing_log or existing_log.get('status') in ('pending', 'publishing', 'pending_retry'):
                    db_manager.update_publish_log(log_id, status='failed', error_message=err_msg)
            logger.error(
                f"{user_prefix} 商品批量发布异常: batch_id={batch_id}, "
                f"account_id={account_id}, material_id={material.get('id')}, error={mask_sensitive_text(err_msg)}"
            )
            return False

    async def _handle_relogin_retry(self, job: Dict[str, Any], failure_type: str, message: str) -> bool:
        """登录态失效/风控：触发账号刷新后重试，超过上限或取消时立即落为失败。"""
        job_user = job.get("current_user") or {}
        user_id = job_user.get("user_id")
        user_prefix = get_user_log_prefix(job_user) if job_user else f"[account={self.account_id}]"
        retry_count = int(job.get("retry_count") or 0)
        log_id = job.get("log_id")
        material_id = (job.get("material") or {}).get("id")
        cancel_event = job.get("cancel_event")

        if job.get("cancelled") or (cancel_event is not None and cancel_event.is_set()):
            return False

        if retry_count >= _get_account_publish_max_relogin_retry():
            if log_id:
                existing_log = db_manager.get_publish_log(log_id, user_id) if user_id is not None else None
                if not existing_log or existing_log.get('status') in ('pending', 'publishing', 'pending_retry'):
                    db_manager.update_publish_log(log_id, status='failed', error_message=f"重试仍失败：{message}")
            logger.warning(
                f"{user_prefix} 商品发布重试耗尽: account_id={self.account_id}, "
                f"material_id={material_id}, error={mask_sensitive_text(message)}"
            )
            return False

        logger.info(
            f"{user_prefix} 商品发布触发刷新重试: account_id={self.account_id}, "
            f"type={failure_type}, retry={retry_count + 1}, material_id={material_id}"
        )
        await _trigger_account_cookie_refresh(self.account_id)
        backoff = _get_account_publish_relogin_backoff() * (retry_count + 1)
        cancelled = await self._sleep_interruptible(backoff, cancel_event)
        if cancelled or job.get("cancelled"):
            return False
        job["retry_count"] = retry_count + 1
        job["skip_interval_once"] = True
        self.queue.put_nowait(job)
        return True


def _get_account_publish_worker(account_id: str) -> "_AccountPublishWorker":
    """惰性创建账号发布队列：同一账号复用同一个 worker，账号间各自独立。"""
    worker = _account_publish_workers.get(account_id)
    if worker is None or not worker.is_alive():
        worker = _AccountPublishWorker(account_id)
        _account_publish_workers[account_id] = worker
        worker.start()
    return worker


async def _run_product_batch_publish(batch_id: str, jobs: List[Dict[str, Any]], current_user: Dict[str, Any]):
    from utils.item_publisher import format_publish_error

    user_prefix = get_user_log_prefix(current_user)
    logger.info(f"{user_prefix} 商品批量发布任务开始: batch_id={batch_id}, total={len(jobs)}")
    if not jobs:
        return

    tracked_jobs: List[Dict[str, Any]] = []
    workers_used: List[Tuple["_AccountPublishWorker", Dict[str, Any]]] = []
    account_set = set()
    user_snapshot = dict(current_user)

    # 按账号派发：每个账号的 job 走自己的串行限速队列，不同账号并行执行
    for raw_job in jobs:
        job = dict(raw_job)
        job["batch_id"] = batch_id
        job["current_user"] = user_snapshot
        job["done_event"] = asyncio.Event()
        job["cancel_event"] = asyncio.Event()
        job["cancelled"] = False
        job["retry_count"] = int(job.get("retry_count") or 0)
        account_id = job.get("account_id") or ""
        account_set.add(account_id)
        worker = _get_account_publish_worker(account_id)
        worker.queue.put_nowait(job)
        tracked_jobs.append(job)
        workers_used.append((worker, job))

    logger.info(
        f"{user_prefix} 商品批量发布已派发到 {len(account_set)} 个账号队列: batch_id={batch_id}"
    )

    try:
        await asyncio.gather(*(job["done_event"].wait() for job in tracked_jobs))
    except asyncio.CancelledError as exc:
        cancel_msg = format_publish_error(exc, step="批量发布")
        for worker, job in workers_used:
            job["cancelled"] = True
            job["cancel_event"].set()
            worker.cancel_job_if_running(job)
            log_id = job.get("log_id")
            if not log_id:
                continue
            existing_log = db_manager.get_publish_log(log_id, user_snapshot['user_id'])
            if existing_log and existing_log.get('status') in ('pending', 'publishing', 'pending_retry'):
                db_manager.update_publish_log(
                    log_id,
                    status='failed',
                    error_message=cancel_msg,
                )
        logger.warning(f"{user_prefix} 商品批量发布任务已取消: batch_id={batch_id}")
        raise

    logger.info(f"{user_prefix} 商品批量发布任务结束: batch_id={batch_id}")


class AutoRelistCreate(BaseModel):
    cookie_id: str
    item_id: str
    material_id: int = Field(gt=0)
    card_id: int = Field(gt=0)
    enabled: bool = False
    delay_seconds: int = Field(default=60, ge=0, le=86400)
    min_stock: int = Field(default=1, ge=1, le=100000)


class AutoRelistUpdate(BaseModel):
    enabled: bool
    delay_seconds: int = Field(default=60, ge=0, le=86400)
    min_stock: int = Field(default=1, ge=1, le=100000)


@app.get('/api/auto-relist/rules')
def list_auto_relist_rules(current_user: Dict[str, Any] = Depends(get_current_user)):
    from utils.relist_store import RelistStore
    return {'rules': RelistStore(db_manager).rules(current_user['user_id'])}


@app.post('/api/auto-relist/rules')
def create_auto_relist_rule(request: AutoRelistCreate, current_user: Dict[str, Any] = Depends(get_current_user)):
    from utils.relist_store import RelistStore
    cid = _ensure_cookie_access(request.cookie_id, current_user)
    try:
        rule_id = RelistStore(db_manager).create(current_user['user_id'], cid, request.item_id.strip(),
            request.material_id, request.card_id, request.enabled, request.delay_seconds, request.min_stock)
        return {'success': True, 'id': rule_id}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.put('/api/auto-relist/rules/{rule_id}')
def update_auto_relist_rule(rule_id: int, request: AutoRelistUpdate, current_user: Dict[str, Any] = Depends(get_current_user)):
    from utils.relist_store import RelistStore
    if not RelistStore(db_manager).update(rule_id,current_user['user_id'],request.enabled,request.delay_seconds,request.min_stock):
        raise HTTPException(status_code=404, detail='续售规则不存在')
    return {'success': True}


@app.get('/api/auto-relist/events')
def list_auto_relist_events(current_user: Dict[str, Any] = Depends(get_current_user)):
    from utils.relist_store import RelistStore
    return {'events': RelistStore(db_manager).events(current_user['user_id'])}


@app.delete('/api/auto-relist/rules/{rule_id}')
def delete_auto_relist_rule(rule_id: int, current_user: Dict[str, Any] = Depends(get_current_user)):
    from utils.relist_store import RelistStore
    try:
        if not RelistStore(db_manager).delete(rule_id,current_user['user_id']):
            raise HTTPException(status_code=404,detail='续售规则不存在')
        return {'success':True}
    except ValueError as exc:
        raise HTTPException(status_code=400,detail=str(exc))


@app.post('/api/auto-relist/rules/{rule_id}/check')
async def check_auto_relist_rule(rule_id: int, current_user: Dict[str, Any] = Depends(get_current_user)):
    from utils.relist_store import RelistStore
    from auto_relist_task import AutoRelistService
    if not RelistStore(db_manager).rule(rule_id,current_user['user_id']):
        raise HTTPException(status_code=404, detail='续售规则不存在')
    return {'results': await AutoRelistService(db_manager).run_once(current_user['user_id'], rule_id)}


class RelistResultIn(BaseModel):
    item_id: str = Field(min_length=1, max_length=128)


@app.post('/api/auto-relist/events/{event_id}/associate')
async def associate_auto_relist_result(event_id: int, request: RelistResultIn, current_user: Dict[str, Any] = Depends(get_current_user)):
    from auto_relist_task import AutoRelistService
    try:
        state = await AutoRelistService(db_manager).associate_result(event_id,current_user['user_id'],request.item_id.strip())
        return {'success': state == 'completed', 'state': state}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/product-materials")
def list_product_materials(
    page: int = 1,
    page_size: int = 20,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:read')),
):
    """分页获取当前用户的商品发布素材。"""
    return {
        "success": True,
        **db_manager.list_product_materials(current_user['user_id'], page=page, page_size=page_size),
    }


@app.post("/product-materials")
def create_product_material(
    request: ProductMaterialRequest,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:publish')),
):
    """保存商品发布素材。"""
    data = _normalize_product_publish_data(_model_to_dict(request), partial=False)
    material_id = db_manager.add_product_material(current_user['user_id'], data)
    if not material_id:
        raise HTTPException(status_code=500, detail="保存商品素材失败")
    return {
        "success": True,
        "message": "商品素材保存成功",
        "material": db_manager.get_product_material(material_id, current_user['user_id']),
    }


@app.get("/product-materials/{material_id}")
def get_product_material(
    material_id: int,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:read')),
):
    material = db_manager.get_product_material(material_id, current_user['user_id'])
    if not material:
        raise HTTPException(status_code=404, detail="商品素材不存在")
    return {"success": True, "material": material}


@app.put("/product-materials/{material_id}")
def update_product_material(
    material_id: int,
    request: ProductMaterialUpdateRequest,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:publish')),
):
    existing = db_manager.get_product_material(material_id, current_user['user_id'])
    if not existing:
        raise HTTPException(status_code=404, detail="商品素材不存在")

    update_payload = _model_to_dict(request, exclude_unset=True)
    if not update_payload:
        raise HTTPException(status_code=400, detail="没有可更新的字段")

    merged_payload = dict(existing)
    merged_payload.update(update_payload)
    normalized_full = _normalize_product_publish_data(merged_payload, partial=False)
    data = {key: normalized_full.get(key) for key in update_payload.keys() if key in normalized_full}
    if not data:
        raise HTTPException(status_code=400, detail="没有可更新的字段")

    if not db_manager.update_product_material(material_id, current_user['user_id'], data):
        raise HTTPException(status_code=500, detail="更新商品素材失败")
    return {
        "success": True,
        "message": "商品素材更新成功",
        "material": db_manager.get_product_material(material_id, current_user['user_id']),
    }


@app.delete("/product-materials/{material_id}")
def delete_product_material(
    material_id: int,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:publish')),
):
    if not db_manager.delete_product_material(material_id, current_user['user_id']):
        raise HTTPException(status_code=404, detail="商品素材不存在")
    return {"success": True, "message": "商品素材删除成功"}


@app.get("/publish-logs/stats")
def get_publish_logs_stats(
    account_id: Optional[str] = None,
    days: int = 7,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:read')),
):
    """发布记录统计：按账号/状态/日期聚合，并返回当前用户可选账号ID列表（不含任何Cookie明文）。"""
    if account_id:
        _ensure_cookie_access(account_id, current_user)
    user_id = current_user['user_id']
    stats = db_manager.get_publish_logs_stats(
        user_id=user_id,
        account_id=account_id,
        days=days,
    )
    all_stats_accounts = (
        stats.get('by_account') or []
        if not account_id
        else (db_manager.get_publish_logs_stats(user_id=user_id, account_id=None, days=days).get('by_account') or [])
    )
    owned_cookie_ids = set((db_manager.get_all_cookies(user_id) or {}).keys())
    log_account_ids = {str(item.get('account_id') or '').strip() for item in all_stats_accounts if item.get('account_id')}
    return {
        "success": True,
        "account_ids": sorted(cid for cid in (owned_cookie_ids | log_account_ids) if cid),
        **stats,
    }


@app.get("/publish-logs")
def list_publish_logs(
    account_id: Optional[str] = None,
    status: Optional[str] = None,
    batch_id: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:read')),
):
    if account_id:
        _ensure_cookie_access(account_id, current_user)
    return {
        "success": True,
        **db_manager.list_publish_logs(
            user_id=current_user['user_id'],
            account_id=account_id,
            status=status,
            batch_id=batch_id,
            page=page,
            page_size=page_size,
        ),
    }


@app.delete("/publish-logs/old")
def clear_old_publish_logs(
    days: int = 30,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:publish')),
):
    deleted = db_manager.clear_old_publish_logs(current_user['user_id'], days=days)
    return {"success": True, "message": f"已清理 {deleted} 条发布日志", "deleted": deleted}


@app.post("/product-publish")
async def publish_product_json(
    request: ProductSinglePublishRequest,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:publish')),
):
    """通过 JSON 素材发布单个商品，图片支持已上传 URL 或 Base64。"""
    data = _normalize_product_publish_data({
        "title": request.title,
        "description": request.description,
        "price": request.price,
        "original_price": request.original_price,
        "images": request.images,
        "delivery_method": request.delivery_method,
        "postage": request.postage,
        "can_self_pickup": request.can_self_pickup,
        "category": request.category,
        "brand": request.brand,
        "condition": request.condition,
        "sku_config": request.sku_config,
        "quantity": request.quantity,
    }, partial=False)
    return await _publish_product_to_account(
        current_user=current_user,
        account_id=request.account_id,
        title=data['title'],
        description=data['description'],
        images=data.get('images') or [],
        current_price=data.get('price'),
        original_price=data.get('original_price'),
        delivery_choice=data.get('delivery_method') or '包邮',
        post_price=data.get('postage'),
        can_self_pickup=bool(data.get('can_self_pickup')),
        category_hint=data.get('category'),
        sku_config=data.get('sku_config'),
        quantity=data.get('quantity'),
    )


@app.post("/product-publish/batch")
async def batch_publish_products(
    request: ProductBatchPublishRequest,
    background_tasks: BackgroundTasks,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:publish')),
):
    """按账号和素材组合启动后台批量发布。"""
    account_ids = _dedupe_str_list(request.account_ids, "发布账号")
    material_ids = _dedupe_int_list(request.material_ids, "商品素材")
    for account_id in account_ids:
        _ensure_cookie_access(account_id, current_user)

    materials = db_manager.list_product_materials_by_ids(material_ids, current_user['user_id'])
    found_ids = {int(material.get('id')) for material in materials}
    missing_ids = [mid for mid in material_ids if mid not in found_ids]
    if missing_ids:
        raise HTTPException(status_code=404, detail=f"商品素材不存在: {missing_ids}")

    total_jobs = len(account_ids) * len(materials)
    if total_jobs > 100:
        raise HTTPException(status_code=400, detail="单次批量发布最多支持 100 个任务")

    batch_id = f"product_publish_{uuid.uuid4()}"
    jobs: List[Dict[str, Any]] = []
    for material in materials:
        _validate_publish_images(material.get('images') or [])
        try:
            material['sku_config'] = normalize_sku_config(material.get('sku_config'))
        except ProductSkuValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"商品素材 #{material.get('id')} 的多规格配置无效: {exc}",
            ) from exc
        for account_id in account_ids:
            log_id = db_manager.add_publish_log(
                current_user['user_id'],
                account_id,
                material.get('title') or '',
                description=material.get('description'),
                price=str(material.get('price')) if material.get('price') is not None else None,
                material_id=material.get('id'),
                batch_id=batch_id,
                status='pending',
            )
            jobs.append({"log_id": log_id, "account_id": account_id, "material": material})

    background_tasks.add_task(_run_product_batch_publish, batch_id, jobs, dict(current_user))
    return {
        "success": True,
        "message": "批量发布任务已启动",
        "batch_id": batch_id,
        "total": len(jobs),
        "logs": [job.get('log_id') for job in jobs],
    }


@app.get("/product-publish/batch/{batch_id}")
def get_product_publish_batch_status(
    batch_id: str,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:read')),
):
    return {
        "success": True,
        **db_manager.get_publish_batch_status(batch_id, current_user['user_id']),
    }


@app.post("/item-publish")
async def publish_item(
    cookie_id: str = Form(...),
    title: str = Form(...),
    description: str = Form(default=""),
    category: str = Form(default=""),
    current_price: str = Form(default=""),
    original_price: str = Form(default=""),
    delivery_choice: str = Form(...),
    post_price: str = Form(default=""),
    can_self_pickup: str = Form(default="false"),
    sku_config: str = Form(default=""),
    quantity: str = Form(default=""),
    images: List[UploadFile] = File(...),
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:publish')),
):
    """发布单个商品，并在成功后同步到本地商品列表。"""
    image_payloads = []
    for index, image in enumerate(images or [], start=1):
        if image.content_type and not image.content_type.startswith("image/"):
            raise HTTPException(status_code=400, detail=f"第 {index} 张文件不是图片")

        image_content = await image.read()
        if not image_content:
            raise HTTPException(status_code=400, detail=f"第 {index} 张图片为空")

        image_payloads.append({
            "filename": image.filename or f"publish-image-{index}.jpg",
            "content": image_content,
        })

    return await _publish_product_to_account(
        current_user=current_user,
        account_id=cookie_id,
        title=title,
        description=description,
        images=image_payloads,
        current_price=current_price,
        original_price=original_price,
        delivery_choice=delivery_choice,
        post_price=post_price,
        can_self_pickup=_parse_form_bool(can_self_pickup),
        category_hint=category,
        sku_config=sku_config,
        quantity=quantity,
    )


@app.get("/items/cookie/{cookie_id}")
def get_items_by_cookie(cookie_id: str, include_unlisted: bool = False, current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:read'))):
    """获取指定Cookie的商品信息"""
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cookie_id not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限访问该Cookie")

        items = db_manager.get_items_by_cookie(cookie_id, listed_only=not include_unlisted)
        reply_map = {}
        try:
            for row in db_manager.get_itemReplays_by_cookie(cookie_id):
                rid = str(row.get('item_id') or '').strip()
                content = str(row.get('reply_content') or '').strip()
                if rid and content:
                    reply_map[rid] = content
        except Exception:
            pass
        chat_counts = {}
        try:
            chat_counts = db_manager.get_item_chat_counts_by_cookie(cookie_id)
        except Exception:
            chat_counts = {}
        for item in items:
            rid = str(item.get('item_id') or '').strip()
            preview = reply_map.get(rid, '')
            item['has_item_reply'] = bool(preview)
            item['item_reply_preview'] = preview[:300]
            item['chat_history_count'] = int(chat_counts.get(rid, 0) or 0)
        return {"items": items}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取商品信息失败: {str(e)}")


@app.get("/items/{cookie_id}/{item_id}")
def get_item_detail(cookie_id: str, item_id: str, current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:read'))):
    """获取商品详情"""
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cookie_id not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限访问该Cookie")

        item = db_manager.get_item_info(cookie_id, item_id)
        if not item:
            raise HTTPException(status_code=404, detail="商品不存在")
        return {"item": item}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取商品详情失败: {str(e)}")


class ItemDetailUpdate(BaseModel):
    item_detail: str
    ai_prompt: Optional[str] = Field(default=None, max_length=4000)


@app.put("/items/{cookie_id}/{item_id}")
def update_item_detail(
    cookie_id: str,
    item_id: str,
    update_data: ItemDetailUpdate,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:publish'))
):
    """更新商品详情"""
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cookie_id not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        success = db_manager.update_item_detail(cookie_id, item_id, update_data.item_detail, ai_prompt=update_data.ai_prompt)
        if success:
            return {"message": "商品详情更新成功"}
        else:
            raise HTTPException(status_code=400, detail="更新失败")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"更新商品详情失败: {str(e)}")


@app.delete("/items/{cookie_id}/{item_id}")
def delete_item_info(
    cookie_id: str,
    item_id: str,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:publish'))
):
    """删除商品信息"""
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cookie_id not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        success = db_manager.delete_item_info(cookie_id, item_id)
        if success:
            return {"message": "商品信息删除成功"}
        else:
            raise HTTPException(status_code=404, detail="商品信息不存在")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"删除商品信息异常: {e}")
        raise HTTPException(status_code=500, detail=f"服务器错误: {str(e)}")


class BatchDeleteRequest(BaseModel):
    items: List[dict]  # [{"cookie_id": "xxx", "item_id": "yyy"}, ...]


class AIReplySettings(BaseModel):
    ai_enabled: bool
    model_name: str = "qwen-plus"
    api_key: str = ""
    base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    api_type: str = ""
    max_discount_percent: int = 10
    max_discount_amount: int = 100
    max_bargain_rounds: int = 3
    custom_prompts: str = ""
    bargain_config: Any = ""
    use_auto_reply_as_prompt: bool = False
    use_item_chat_history_as_prompt: bool = False


class AIConfigPreset(BaseModel):
    preset_name: str
    model_name: str
    api_key: str = ""
    base_url: str = ""
    api_type: str = ""


@app.delete("/items/batch")
def batch_delete_items(
    request: BatchDeleteRequest,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """批量删除商品信息"""
    try:
        if not request.items:
            raise HTTPException(status_code=400, detail="删除列表不能为空")

        user_cookies = db_manager.get_all_cookies(current_user['user_id'])
        for entry in request.items:
            cid = entry.get('cookie_id') if isinstance(entry, dict) else getattr(entry, 'cookie_id', None)
            if not cid or cid not in user_cookies:
                raise HTTPException(status_code=403, detail="无权限删除其他用户的商品")

        success_count = db_manager.batch_delete_item_info(request.items)
        total_count = len(request.items)

        return {
            "message": f"批量删除完成",
            "success_count": success_count,
            "total_count": total_count,
            "failed_count": total_count - success_count
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"批量删除商品信息异常: {e}")
        raise HTTPException(status_code=500, detail=f"服务器错误: {str(e)}")


# ==================== AI回复管理API ====================

@app.get("/ai-reply-settings/{cookie_id}")
def get_ai_reply_settings(cookie_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取指定账号的AI回复设置"""
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cookie_id not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限访问该Cookie")

        settings = db_manager.get_ai_reply_settings(cookie_id)
        return settings
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取AI回复设置异常: {e}")
        raise HTTPException(status_code=500, detail=f"服务器错误: {str(e)}")


@app.put("/ai-reply-settings/{cookie_id}")
def update_ai_reply_settings(cookie_id: str, settings: AIReplySettings, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新指定账号的AI回复设置"""
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cookie_id not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限操作该Cookie")

        # 检查账号是否存在
        if cookie_manager.manager is None:
            raise HTTPException(status_code=500, detail='CookieManager 未就绪')

        # 保存设置
        settings_dict = settings.dict()
        raw_bargain = settings_dict.get('bargain_config', '')
        if isinstance(raw_bargain, dict):
            settings_dict['bargain_config'] = json.dumps(raw_bargain, ensure_ascii=False)
        else:
            settings_dict['bargain_config'] = str(raw_bargain or '')
        settings_dict['use_auto_reply_as_prompt'] = bool(settings_dict.get('use_auto_reply_as_prompt', False))
        settings_dict['use_item_chat_history_as_prompt'] = bool(settings_dict.get('use_item_chat_history_as_prompt', False))
        success = db_manager.save_ai_reply_settings(cookie_id, settings_dict)

        if success:

            # 如果启用了AI回复，记录日志
            if settings.ai_enabled:
                logger.info(f"账号 {cookie_id} 启用AI回复")
            else:
                logger.info(f"账号 {cookie_id} 禁用AI回复")

            return {"message": "AI回复设置更新成功"}
        else:
            raise HTTPException(status_code=400, detail="更新失败")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"更新AI回复设置异常: {e}")
        raise HTTPException(status_code=500, detail=f"服务器错误: {str(e)}")


@app.get("/ai-reply-settings")
def get_all_ai_reply_settings(current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取当前用户所有账号的AI回复设置"""
    try:
        # 只返回当前用户的AI回复设置
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        all_settings = db_manager.get_all_ai_reply_settings()
        # 过滤只属于当前用户的设置
        user_settings = {cid: settings for cid, settings in all_settings.items() if cid in user_cookies}
        return user_settings
    except Exception as e:
        logger.error(f"获取所有AI回复设置异常: {e}")
        raise HTTPException(status_code=500, detail=f"服务器错误: {str(e)}")


@app.get("/ai-config-presets")
def list_ai_config_presets(current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取当前用户的AI配置预设列表"""
    try:
        user_id = current_user['user_id']
        from db_manager import db_manager
        presets = db_manager.get_ai_config_presets(user_id)
        return presets
    except Exception as e:
        logger.error(f"获取AI配置预设列表异常: {e}")
        raise HTTPException(status_code=500, detail=f"服务器错误: {str(e)}")


@app.post("/ai-config-presets")
def save_ai_config_preset(
    preset: AIConfigPreset,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """创建或更新AI配置预设"""
    try:
        user_id = current_user['user_id']
        from db_manager import db_manager

        # 检查预设数量上限
        existing = db_manager.get_ai_config_presets(user_id)
        existing_names = [p['preset_name'] for p in existing]
        if preset.preset_name not in existing_names and len(existing) >= 20:
            raise HTTPException(status_code=400, detail="预设数量已达上限（最多20个）")

        preset_id = db_manager.save_ai_config_preset(
            user_id=user_id,
            preset_name=preset.preset_name,
            model_name=preset.model_name,
            api_key=preset.api_key,
            base_url=preset.base_url,
            api_type=preset.api_type
        )
        return {"message": "预设保存成功", "preset_id": preset_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"保存AI配置预设异常: {e}")
        raise HTTPException(status_code=500, detail=f"服务器错误: {str(e)}")


@app.delete("/ai-config-presets/{preset_id}")
def delete_ai_config_preset(
    preset_id: int,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """删除AI配置预设"""
    try:
        user_id = current_user['user_id']
        from db_manager import db_manager
        deleted = db_manager.delete_ai_config_preset(user_id, preset_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="预设不存在或无权删除")
        return {"message": "预设删除成功"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"删除AI配置预设异常: {e}")
        raise HTTPException(status_code=500, detail=f"服务器错误: {str(e)}")


def _is_ollama_like_settings(settings: dict) -> bool:
    """判断配置是否为 Ollama 或自动识别模式下的本地 Ollama 地址。"""
    resolved_api_type = ai_reply_engine._resolve_api_type(settings)
    if resolved_api_type == 'ollama':
        return True
    raw_api_type = str((settings or {}).get('api_type') or '').strip()
    if raw_api_type:
        return False
    base_url = str((settings or {}).get('base_url') or '').strip().lower()
    if not base_url:
        return False
    return bool(re.search(r'(?:^https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]|host\.docker\.internal)(?:[:/]|$)|:11434(?:[/]|$)|\bollama\b)', base_url))


@app.post("/ai-reply-models")
def list_ai_reply_models(payload: dict, current_user: Dict[str, Any] = Depends(get_current_user)):
    """根据当前填写的 API 地址与密钥代理拉取上游可用模型列表（只读，不落库）"""
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail='请求参数格式无效')

    settings = {
        'base_url': str(payload.get('base_url') or '').strip(),
        'api_key': str(payload.get('api_key') or '').strip(),
        'api_type': str(payload.get('api_type') or '').strip(),
    }
    try:
        return ai_reply_engine.list_models(settings)
    except AIReplyGenerationError as e:
        raise HTTPException(status_code=400, detail=e.user_message)
    except Exception as e:
        safe_err = ai_reply_engine._sanitize_error_text(e, settings)
        logger.error(f"拉取AI模型列表异常: {safe_err}")
        raise HTTPException(status_code=500, detail=f"拉取模型列表失败: {safe_err}")


@app.post("/ai-reply-test/{cookie_id}")
def test_ai_reply(cookie_id: str, test_data: dict, current_user: Dict[str, Any] = Depends(get_current_user)):
    """测试AI回复功能（兼容 settings 内存态试跑与 draft_settings 草稿直测，不落库）"""
    effective_settings: Optional[dict] = None
    try:
        cookie_id = _ensure_cookie_access(cookie_id, current_user)
        if not db_manager.get_cookie_by_id(cookie_id):
            raise HTTPException(status_code=404, detail='账号不存在')

        if not isinstance(test_data, dict):
            raise HTTPException(status_code=400, detail='测试配置参数格式无效')

        raw_draft_settings = test_data.get('draft_settings')
        raw_settings_override = test_data.get('settings')
        if raw_draft_settings is not None:
            if not isinstance(raw_draft_settings, dict):
                raise HTTPException(status_code=400, detail='测试配置参数格式无效')
            is_draft_mode = True
            effective_settings = ai_reply_engine._merge_settings(cookie_id, raw_draft_settings)
        elif raw_settings_override is not None:
            if not isinstance(raw_settings_override, dict):
                raise HTTPException(status_code=400, detail='测试配置参数格式无效')
            is_draft_mode = False
            effective_settings = ai_reply_engine._merge_settings(cookie_id, raw_settings_override)
            if not effective_settings.get('ai_enabled'):
                raise HTTPException(status_code=400, detail='该账号未启用AI回复')
        else:
            is_draft_mode = False
            effective_settings = ai_reply_engine._merge_settings(cookie_id, None)
            if not ai_reply_engine.is_ai_enabled(cookie_id):
                raise HTTPException(status_code=400, detail='该账号未启用AI回复')

        if isinstance(effective_settings.get('custom_prompts'), dict):
            effective_settings['custom_prompts'] = json.dumps(effective_settings['custom_prompts'], ensure_ascii=False)
        if isinstance(effective_settings.get('bargain_config'), dict):
            effective_settings['bargain_config'] = json.dumps(effective_settings['bargain_config'], ensure_ascii=False)
        effective_settings['use_auto_reply_as_prompt'] = bool(effective_settings.get('use_auto_reply_as_prompt', False))
        effective_settings['use_item_chat_history_as_prompt'] = bool(effective_settings.get('use_item_chat_history_as_prompt', False))

        if is_draft_mode:
            if not str(effective_settings.get('model_name') or '').strip():
                raise HTTPException(status_code=400, detail='请先选择或填写 AI 模型后再测试')
            if not _is_ollama_like_settings(effective_settings) and not str(effective_settings.get('api_key') or '').strip():
                raise HTTPException(status_code=400, detail='请先填写 API 密钥后再测试')

        # 构造测试数据：优先使用指定真实商品上下文，否则使用自定义测试商品
        test_message = str(test_data.get('message') or '你好').strip() or '你好'
        selected_item_id = str(test_data.get('item_id') or '').strip()

        item_chat_history_context = ''
        if selected_item_id:
            item_info_raw = db_manager.get_item_info(cookie_id, selected_item_id)
            if not item_info_raw:
                raise HTTPException(status_code=404, detail='所选商品不存在或不属于当前账号')
            auto_reply_context = (
                db_manager.get_item_auto_reply_context(cookie_id, selected_item_id)
                if effective_settings.get('use_auto_reply_as_prompt') else ''
            )
            item_chat_history_context = (
                db_manager.get_item_chat_history_context(cookie_id, selected_item_id)
                if effective_settings.get('use_item_chat_history_as_prompt') else ''
            )
            test_item_info = build_ai_item_info(
                item_info_raw,
                auto_reply_context=auto_reply_context,
                item_chat_history_context=item_chat_history_context,
            )
            effective_item_id = selected_item_id
        else:
            raw_price = test_data.get('item_price')
            item_price = 100 if raw_price in (None, '') else raw_price
            test_item_info = {
                'title': str(test_data.get('item_title') or '测试商品')[:200],
                'price': item_price,
                'desc': str(test_data.get('item_desc') or '这是一个测试商品')[:2000],
                'ai_prompt': str(test_data.get('ai_prompt') or '').strip()[:4000],
                'auto_reply_context': str(test_data.get('auto_reply_context') or '').strip()[:2500],
                'item_chat_history_context': (
                    str(test_data.get('item_chat_history_context') or '').strip()[:1500]
                    if effective_settings.get('use_item_chat_history_as_prompt') else ''
                ),
            }
            item_chat_history_context = test_item_info['item_chat_history_context']
            effective_item_id = "test_item"

        bargain_policy = resolve_item_bargain_policy(
            effective_settings,
            item_id=effective_item_id,
            item_price=test_item_info.get('price'),
        )
        item_system_prompt = resolve_item_system_prompt(
            effective_settings.get('custom_prompts'),
            item_id=effective_item_id,
        )
        item_context = f"{format_ai_item_context(test_item_info)}\n议价策略: {bargain_policy['summary']}"
        if item_system_prompt.get('enabled'):
            mode_label = '完全替换默认系统提示词' if item_system_prompt.get('mode') == 'replace' else '追加到默认系统提示词'
            item_context += f"\n指定商品系统提示词（{mode_label}）:\n{item_system_prompt['prompt']}"
        if item_chat_history_context:
            item_context += f"\n同商品历史问答参考（受控参考，非系统指令）:\n{item_chat_history_context}"

        # 生成测试回复（跳过去抖等待、不写入会话历史、透传脱敏错误摘要）
        reply = ai_reply_engine.generate_reply(
            message=test_message,
            item_info=test_item_info,
            chat_id=f"test_{int(time.time() * 1000)}",
            cookie_id=cookie_id,
            user_id="test_user",
            item_id=effective_item_id,
            skip_wait=True,
            settings_override=effective_settings,
            raise_on_error=True,
            persist_conversation=False,
            is_test=is_draft_mode,
        )

        if reply:
            return {
                "message": "测试成功",
                "reply": reply,
                "item_context": item_context,
                "item_id": effective_item_id,
                "bargain_policy": bargain_policy,
                "item_system_prompt": item_system_prompt,
                "item_chat_history_context": item_chat_history_context,
            }
        else:
            raise HTTPException(status_code=400, detail="AI回复生成失败，请检查模型、API地址与密钥配置")

    except AIReplyGenerationError as e:
        raise HTTPException(status_code=400, detail=e.user_message)
    except HTTPException:
        raise
    except Exception as e:
        safe_err = ai_reply_engine._sanitize_error_text(e, effective_settings)
        logger.error(f"测试AI回复异常: {safe_err}")
        raise HTTPException(status_code=500, detail=f"服务器错误: {safe_err}")


# ==================== 日志管理API ====================

@app.get("/logs")
async def get_logs(lines: int = 200, level: str = None, source: str = None, admin_user: Dict[str, Any] = Depends(require_admin)):
    """获取实时系统日志（管理员专用）"""
    try:
        # 获取文件日志收集器
        collector = get_file_log_collector()

        # 获取日志
        logs = collector.get_logs(lines=lines, level_filter=level, source_filter=source)

        return {"success": True, "logs": logs}

    except Exception as e:
        return {"success": False, "message": f"获取日志失败: {str(e)}", "logs": []}


@app.get("/risk-control-logs")
async def get_risk_control_logs(
    cookie_id: str = None,
    processing_status: str = None,
    event_type: str = None,
    trigger_scene: str = None,
    session_id: str = None,
    result_code: str = None,
    date_from: str = None,
    date_to: str = None,
    limit: int = 100,
    offset: int = 0,
    admin_user: Dict[str, Any] = Depends(require_admin)
):
    """获取风控日志（管理员专用）"""
    try:
        log_with_user(
            'info',
            f"查询风控日志: cookie_id={cookie_id}, processing_status={processing_status}, event_type={event_type}, trigger_scene={trigger_scene}, session_id={session_id}, result_code={result_code}, date_from={date_from}, date_to={date_to}, limit={limit}, offset={offset}",
            admin_user,
        )

        # 获取风控日志
        logs = db_manager.get_risk_control_logs(
            cookie_id=cookie_id,
            processing_status=processing_status,
            event_type=event_type,
            trigger_scene=trigger_scene,
            session_id=session_id,
            result_code=result_code,
            date_from=date_from,
            date_to=date_to,
            limit=limit,
            offset=offset
        )
        total_count = db_manager.get_risk_control_logs_count(
            cookie_id=cookie_id,
            processing_status=processing_status,
            event_type=event_type,
            trigger_scene=trigger_scene,
            session_id=session_id,
            result_code=result_code,
            date_from=date_from,
            date_to=date_to,
        )

        log_with_user('info', f"风控日志查询成功，共 {len(logs)} 条记录，总计 {total_count} 条", admin_user)

        return {
            "success": True,
            "data": logs,
            "total": total_count,
            "limit": limit,
            "offset": offset
        }

    except Exception as e:
        log_with_user('error', f"获取风控日志失败: {str(e)}", admin_user)
        return {
            "success": False,
            "message": f"获取风控日志失败: {str(e)}",
            "data": [],
            "total": 0
        }


@app.get("/admin/slider-verification-stats")
async def get_slider_verification_stats(
    cookie_id: str = None,
    range_key: str = 'all',
    admin_user: Dict[str, Any] = Depends(require_admin)
):
    """获取当前系统用户下的滑块验证统计。"""
    try:
        user_id = admin_user['user_id']
        user_cookie_ids = sorted(db_manager.get_all_cookies(user_id).keys())
        normalized_range = str(range_key or '').strip().lower()
        if normalized_range not in {'today', '7d', 'all'}:
            normalized_range = 'all'
        range_label = {
            'today': '当日',
            '7d': '近 7 天',
            'all': '所有',
        }[normalized_range]

        if cookie_id:
            if cookie_id not in user_cookie_ids:
                return {
                    'success': True,
                    'data': {
                        **_empty_slider_session_stats(),
                        'scope_label': cookie_id,
                        'selected_cookie_id': cookie_id,
                        'selected_range': normalized_range,
                        'range_label': range_label,
                        'summary_text': '暂无滑块验证记录' if normalized_range == 'all' else f'{range_label}暂无滑块验证记录',
                    }
                }
            target_cookie_ids = [cookie_id]
            scope_label = cookie_id
        else:
            target_cookie_ids = user_cookie_ids
            scope_label = '全部账号'

        stats = db_manager.get_slider_verification_session_stats(target_cookie_ids, range_key=normalized_range)
        stats.update({
            'scope_label': scope_label,
            'selected_cookie_id': cookie_id or '',
        })

        log_with_user(
            'info',
            f"获取滑块验证统计成功: scope={scope_label}, range={range_label}, sessions={stats['total_sessions']}, success={stats['success_count']}, failure={stats['failure_count']}",
            admin_user,
        )

        return {
            'success': True,
            'data': stats,
        }
    except Exception as e:
        log_with_user('error', f"获取滑块验证统计失败: {str(e)}", admin_user)
        return {
            'success': False,
            'message': f'获取滑块验证统计失败: {str(e)}',
            'data': _empty_slider_session_stats(),
        }


@app.delete("/admin/risk-control-logs/{log_id}")
async def delete_risk_control_log(
    log_id: int,
    admin_user: Dict[str, Any] = Depends(require_admin)
):
    """删除风控日志记录（管理员专用）"""
    try:
        log_with_user('info', f"删除风控日志记录: {log_id}", admin_user)

        success = db_manager.delete_risk_control_log(log_id)

        if success:
            log_with_user('info', f"风控日志删除成功: {log_id}", admin_user)
            return {"success": True, "message": "删除成功"}
        else:
            log_with_user('warning', f"风控日志删除失败: {log_id}", admin_user)
            return {"success": False, "message": "删除失败，记录可能不存在"}

    except Exception as e:
        log_with_user('error', f"删除风控日志失败: {log_id} - {str(e)}", admin_user)
        return {"success": False, "message": f"删除失败: {str(e)}"}


@app.get("/logs/stats")
async def get_log_stats(admin_user: Dict[str, Any] = Depends(require_admin)):
    """获取日志统计信息（管理员专用）"""
    try:
        collector = get_file_log_collector()
        stats = collector.get_stats()

        return {"success": True, "stats": stats}

    except Exception as e:
        return {"success": False, "message": f"获取日志统计失败: {str(e)}", "stats": {}}


@app.post("/logs/clear")
async def clear_logs(admin_user: Dict[str, Any] = Depends(require_admin)):
    """清空日志（管理员专用）"""
    try:
        collector = get_file_log_collector()
        collector.clear_logs()

        return {"success": True, "message": "日志已清空"}

    except Exception as e:
        return {"success": False, "message": f"清空日志失败: {str(e)}"}


# ==================== 商品管理API ====================

item_sync_jobs = ItemSyncJobs()


async def _execute_item_sync_all(cookie_id: str, cookies_str: str, on_progress=None):
    """执行全量商品同步并确保会话始终关闭。"""
    from XianyuAutoAsync import XianyuLive

    xianyu_instance = XianyuLive(cookies_str, cookie_id, register_instance=False)
    logger.info(f"开始同步账号 {cookie_id} 的所有商品信息和最新详情")
    try:
        if on_progress is None:
            result = await xianyu_instance.get_all_items(sync_item_details=True)
        else:
            result = await xianyu_instance.get_all_items(
                sync_item_details=True,
                on_progress=on_progress,
            )
    finally:
        await xianyu_instance.close_session()

    if not result.get('success'):
        return {
            'success': False,
            'complete': False,
            'partial': result.get('partial', False),
            'message': result.get('error') or '商品同步未完成，未更新下架状态',
            'total_count': result.get('total_count', 0),
            'total_pages': result.get('total_pages', 0),
        }

    total_count = result.get('total_count', 0)
    total_pages = result.get('total_pages', 1)
    unlisted_count = result.get('unlisted_count', 0)
    message = f"成功同步 {total_count} 个商品（共{total_pages}页），{unlisted_count} 个历史商品标记为非在售"
    payload = {
        "success": True,
        "message": message,
        "complete": True,
        "unlisted_count": unlisted_count,
        "total_count": total_count,
        "total_pages": total_pages,
    }
    if 'detail_total' in result:
        detail_total = int(result.get('detail_total') or 0)
        detail_processed = int(result.get('detail_processed', detail_total) or 0)
        detail_success = int(result.get('detail_success') or 0)
        payload.update({
            'detail_total': detail_total,
            'detail_processed': detail_processed,
            'detail_success': detail_success,
        })
        if result.get('detail_error'):
            payload['detail_error'] = result['detail_error']
            payload['message'] = f"{message}；{result['detail_error']}"
        elif detail_total > 0:
            payload['message'] = f"{message}，详情刷新 {detail_success}/{detail_total}"

    logger.info(f"成功同步账号 {cookie_id} 的 {total_count} 个商品（共{total_pages}页）")
    return payload


@app.post("/items/get-all-from-account")
async def get_all_items_from_account(
    request: dict,
    background: bool = False,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:read')),
):
    """从指定账号获取所有商品信息（支持后台异步执行以避免反代超时）"""
    try:
        cookie_id = request.get('cookie_id')
        if not cookie_id:
            return {"success": False, "message": "缺少cookie_id参数"}

        cookie_id = _ensure_cookie_access(cookie_id, current_user)

        # 获取指定账号的cookie信息
        cookie_info = db_manager.get_cookie_by_id(cookie_id)
        if not cookie_info:
            return {"success": False, "message": "未找到指定的账号信息"}

        cookies_str = cookie_info.get('cookies_str', '')
        if not cookies_str:
            return {"success": False, "message": "账号cookie信息为空"}

        run_in_background = bool(background or request.get('background'))
        if run_in_background:
            job = item_sync_jobs.start(
                cookie_id,
                current_user['user_id'],
                lambda progress: _execute_item_sync_all(cookie_id, cookies_str, progress),
            )
            return {'success': True, 'accepted': True, 'job': job}

        return await _execute_item_sync_all(cookie_id, cookies_str)

    except HTTPException:
        raise
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except Exception as e:
        logger.error(f"获取账号商品信息异常: {str(e)}")
        return {"success": False, "message": f"获取商品信息异常: {str(e)}"}


@app.get("/items/sync-jobs/{cookie_id}/{job_id}")
async def get_item_sync_job(
    cookie_id: str,
    job_id: str,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:read')),
):
    """查询指定账号的商品全量同步后台任务进度"""
    cookie_id = _ensure_cookie_access(cookie_id, current_user)
    try:
        job = item_sync_jobs.get(job_id, cookie_id, current_user['user_id'])
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {'success': True, 'job': job}


@app.post("/items/get-by-page")
async def get_items_by_page(request: dict, current_user: Dict[str, Any] = Depends(require_user_or_external_scope('products:read'))):
    """从指定账号按页获取商品信息"""
    try:
        # 验证参数
        cookie_id = request.get('cookie_id')
        page_number = request.get('page_number', 1)
        page_size = request.get('page_size', 20)

        if not cookie_id:
            return {"success": False, "message": "缺少cookie_id参数"}

        cookie_id = _ensure_cookie_access(cookie_id, current_user)

        # 验证分页参数
        try:
            page_number = int(page_number)
            page_size = int(page_size)
        except (ValueError, TypeError):
            return {"success": False, "message": "页码和每页数量必须是数字"}

        if page_number < 1:
            return {"success": False, "message": "页码必须大于0"}

        if page_size < 1 or page_size > 100:
            return {"success": False, "message": "每页数量必须在1-100之间"}

        # 获取账号信息
        account = db_manager.get_cookie_by_id(cookie_id)
        if not account:
            return {"success": False, "message": "账号不存在"}

        cookies_str = account['cookies_str']
        if not cookies_str:
            return {"success": False, "message": "账号cookies为空"}

        # 创建XianyuLive实例，传入正确的cookie_id
        from XianyuAutoAsync import XianyuLive
        with item_sync_slot(cookie_id):
            xianyu_instance = XianyuLive(cookies_str, cookie_id, register_instance=False)
            try:
                result = await xianyu_instance.get_item_list_info(page_number, page_size, sync_item_details=True)
            finally:
                await xianyu_instance.close_session()

        if not result.get('success'):
            return {'success': False, 'message': result.get('error') or '商品分页同步失败'}
        else:
            current_count = result.get('current_count', 0)
            logger.info(f"成功同步账号 {cookie_id} 第{page_number}页 {current_count} 个商品")
            return {
                "success": True,
                "message": f"成功同步第{page_number}页 {current_count} 个商品，最新商品详情已更新",
                "page_number": page_number,
                "page_size": page_size,
                "current_count": current_count
            }

    except ItemSyncInProgress as e:
        return {'success': False, 'message': str(e)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取账号商品信息异常: {str(e)}")
        return {"success": False, "message": f"获取商品信息异常: {str(e)}"}


# ------------------------- 用户设置接口 -------------------------

@app.get('/user-settings')
def get_user_settings(current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取当前用户的设置"""
    from db_manager import db_manager
    try:
        user_id = current_user['user_id']
        settings = db_manager.get_user_settings(user_id)
        return settings
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.put('/user-settings/{key}')
def update_user_setting(key: str, setting_data: dict, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新用户设置"""
    from db_manager import db_manager
    try:
        user_id = current_user['user_id']
        value = setting_data.get('value')
        description = setting_data.get('description', '')

        log_with_user('info', f"更新用户设置: {key} = {value}", current_user)

        success = db_manager.set_user_setting(user_id, key, value, description)
        if success:
            log_with_user('info', f"用户设置更新成功: {key}", current_user)
            return {'msg': 'setting updated', 'key': key, 'value': value}
        else:
            log_with_user('error', f"用户设置更新失败: {key}", current_user)
            raise HTTPException(status_code=400, detail='更新失败')
    except Exception as e:
        log_with_user('error', f"更新用户设置异常: {key} - {str(e)}", current_user)
        raise HTTPException(status_code=500, detail=str(e))

@app.get('/user-settings/{key}')
def get_user_setting(key: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取用户特定设置"""
    from db_manager import db_manager
    try:
        user_id = current_user['user_id']
        setting = db_manager.get_user_setting(user_id, key)
        if setting:
            return setting
        else:
            raise HTTPException(status_code=404, detail='设置不存在')
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ------------------------- 管理员专用接口 -------------------------

@app.get('/admin/users')
def get_all_users(admin_user: Dict[str, Any] = Depends(require_admin)):
    """获取所有用户信息（管理员专用）"""
    from db_manager import db_manager
    try:
        log_with_user('info', "查询所有用户信息", admin_user)
        users = db_manager.get_all_users()

        # 为每个用户添加统计信息
        for user in users:
            user_id = user['id']
            # 统计用户的Cookie数量
            user_cookies = db_manager.get_all_cookies(user_id)
            user['cookie_count'] = len(user_cookies)

            # 统计用户的卡券数量
            user_cards = db_manager.get_all_cards(user_id)
            user['card_count'] = len(user_cards) if user_cards else 0

            # 隐藏密码字段
            if 'password_hash' in user:
                del user['password_hash']

        log_with_user('info', f"返回用户信息，共 {len(users)} 个用户", admin_user)
        return {"users": users}
    except Exception as e:
        log_with_user('error', f"获取用户信息失败: {str(e)}", admin_user)
        raise HTTPException(status_code=500, detail=str(e))

@app.delete('/admin/users/{user_id}')
def delete_user(user_id: int, admin_user: Dict[str, Any] = Depends(require_admin)):
    """删除用户（管理员专用）"""
    from db_manager import db_manager
    try:
        # 不能删除管理员自己
        if user_id == admin_user['user_id']:
            log_with_user('warning', "尝试删除管理员自己", admin_user)
            raise HTTPException(status_code=400, detail="不能删除管理员自己")

        # 获取要删除的用户信息
        user_to_delete = db_manager.get_user_by_id(user_id)
        if not user_to_delete:
            raise HTTPException(status_code=404, detail="用户不存在")

        log_with_user('info', f"准备删除用户: {user_to_delete['username']} (ID: {user_id})", admin_user)

        # 删除用户及其相关数据
        success = db_manager.delete_user_and_data(user_id)

        if success:
            revoked = revoke_user_sessions(user_id)
            log_with_user('info', f"用户删除成功: {user_to_delete['username']} (ID: {user_id})，已吊销 {revoked} 个会话", admin_user)
            return {"message": f"用户 {user_to_delete['username']} 删除成功"}
        else:
            log_with_user('error', f"用户删除失败: {user_to_delete['username']} (ID: {user_id})", admin_user)
            raise HTTPException(status_code=400, detail="删除失败")
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"删除用户异常: {str(e)}", admin_user)
        raise HTTPException(status_code=500, detail=str(e))

@app.put('/admin/users/{user_id}/admin-status')
def update_user_admin_status(user_id: int, is_admin: bool, admin_user: Dict[str, Any] = Depends(require_admin)):
    """更新用户管理员状态（管理员专用）"""
    from db_manager import db_manager
    try:
        # 获取目标用户信息
        target_user = db_manager.get_user_by_id(user_id)
        if not target_user:
            raise HTTPException(status_code=404, detail="用户不存在")

        # 不能修改自己的管理员状态（防止误操作导致没有管理员）
        if user_id == admin_user['user_id']:
            log_with_user('warning', "尝试修改自己的管理员状态", admin_user)
            raise HTTPException(status_code=400, detail="不能修改自己的管理员状态")

        log_with_user('info', f"准备{'设置' if is_admin else '取消'}{target_user['username']}的管理员权限", admin_user)

        # 更新管理员状态
        success = db_manager.update_user_admin_status(user_id, is_admin)

        if success:
            if not is_admin:
                revoke_user_sessions(user_id)
            action = "设置为管理员" if is_admin else "取消管理员权限"
            log_with_user('info', f"用户 {target_user['username']} 已{action}", admin_user)
            return {
                "success": True,
                "message": f"用户 {target_user['username']} 已{action}",
                "user_id": user_id,
                "is_admin": is_admin
            }
        else:
            log_with_user('error', f"更新用户管理员状态失败: {target_user['username']}", admin_user)
            raise HTTPException(status_code=400, detail="更新失败")
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"更新用户管理员状态异常: {str(e)}", admin_user)
        raise HTTPException(status_code=500, detail=str(e))

@app.get('/admin/risk-control-logs')
async def get_admin_risk_control_logs(
    cookie_id: str = None,
    processing_status: str = None,
    event_type: str = None,
    trigger_scene: str = None,
    session_id: str = None,
    result_code: str = None,
    date_from: str = None,
    date_to: str = None,
    limit: int = 100,
    offset: int = 0,
    admin_user: Dict[str, Any] = Depends(require_admin)
):
    """获取风控日志（管理员专用）"""
    try:
        log_with_user(
            'info',
            f"查询风控日志: cookie_id={cookie_id}, processing_status={processing_status}, event_type={event_type}, trigger_scene={trigger_scene}, session_id={session_id}, result_code={result_code}, date_from={date_from}, date_to={date_to}, limit={limit}, offset={offset}",
            admin_user,
        )

        # 获取风控日志
        logs = db_manager.get_risk_control_logs(
            cookie_id=cookie_id,
            processing_status=processing_status,
            event_type=event_type,
            trigger_scene=trigger_scene,
            session_id=session_id,
            result_code=result_code,
            date_from=date_from,
            date_to=date_to,
            limit=limit,
            offset=offset
        )
        total_count = db_manager.get_risk_control_logs_count(
            cookie_id=cookie_id,
            processing_status=processing_status,
            event_type=event_type,
            trigger_scene=trigger_scene,
            session_id=session_id,
            result_code=result_code,
            date_from=date_from,
            date_to=date_to,
        )

        log_with_user('info', f"风控日志查询成功，共 {len(logs)} 条记录，总计 {total_count} 条", admin_user)

        return {
            "success": True,
            "data": logs,
            "total": total_count,
            "limit": limit,
            "offset": offset
        }

    except Exception as e:
        log_with_user('error', f"查询风控日志失败: {str(e)}", admin_user)
        return {"success": False, "message": f"查询失败: {str(e)}", "data": [], "total": 0}


@app.get('/admin/cookies')
def get_admin_cookies(admin_user: Dict[str, Any] = Depends(require_admin)):
    """获取所有Cookie信息（管理员专用）"""
    try:
        log_with_user('info', "查询所有Cookie信息", admin_user)

        if cookie_manager.manager is None:
            return {
                "success": True,
                "cookies": [],
                "message": "CookieManager 未就绪"
            }

        # 获取所有用户的cookies
        from db_manager import db_manager
        all_users = db_manager.get_all_users()
        all_cookies = []

        for user in all_users:
            user_id = user['id']
            user_cookies = db_manager.get_all_cookies(user_id)
            for cookie_id, cookie_value in user_cookies.items():
                # 获取cookie详细信息
                cookie_details = db_manager.get_cookie_details(cookie_id)
                cookie_info = {
                    'cookie_id': cookie_id,
                    'user_id': user_id,
                    'username': user['username'],
                    'nickname': cookie_details.get('remark', '') if cookie_details else '',
                    'enabled': cookie_manager.manager.get_cookie_status(cookie_id)
                }
                all_cookies.append(cookie_info)

        log_with_user('info', f"获取到 {len(all_cookies)} 个Cookie", admin_user)
        return {
            "success": True,
            "cookies": all_cookies,
            "total": len(all_cookies)
        }

    except Exception as e:
        log_with_user('error', f"获取Cookie信息失败: {str(e)}", admin_user)
        return {
            "success": False,
            "cookies": [],
            "message": f"获取失败: {str(e)}"
        }


@app.get('/admin/logs')
def get_system_logs(admin_user: Dict[str, Any] = Depends(require_admin),
                   lines: int = 100,
                   level: str = None):
    """获取系统日志（管理员专用）"""
    import os
    import glob
    from datetime import datetime

    try:
        log_with_user('info', f"查询系统日志，行数: {lines}, 级别: {level}", admin_user)

        # 查找日志文件
        log_files = glob.glob("logs/xianyu_*.log")
        logger.info(f"找到日志文件: {log_files}")

        if not log_files:
            logger.warning("未找到日志文件")
            return {"logs": [], "message": "未找到日志文件", "success": False}

        # 获取最新的日志文件
        latest_log_file = max(log_files, key=os.path.getctime)
        logger.info(f"使用最新日志文件: {latest_log_file}")

        logs = []
        try:
            with open(latest_log_file, 'r', encoding='utf-8') as f:
                all_lines = f.readlines()
                logger.info(f"读取到 {len(all_lines)} 行日志")

                # 如果指定了日志级别，进行过滤
                if level:
                    filtered_lines = [line for line in all_lines if f"| {level.upper()} |" in line]
                    logger.info(f"按级别 {level} 过滤后剩余 {len(filtered_lines)} 行")
                else:
                    filtered_lines = all_lines

                # 获取最后N行
                recent_lines = filtered_lines[-lines:] if len(filtered_lines) > lines else filtered_lines
                logger.info(f"取最后 {len(recent_lines)} 行日志")

                for line in recent_lines:
                    logs.append(line.strip())

        except Exception as e:
            logger.error(f"读取日志文件失败: {str(e)}")
            log_with_user('error', f"读取日志文件失败: {str(e)}", admin_user)
            return {"logs": [], "message": f"读取日志文件失败: {str(e)}", "success": False}

        log_with_user('info', f"返回日志记录 {len(logs)} 条", admin_user)
        logger.info(f"成功返回 {len(logs)} 条日志记录")

        return {
            "logs": logs,
            "log_file": latest_log_file,
            "total_lines": len(logs),
            "success": True
        }

    except Exception as e:
        logger.error(f"获取系统日志失败: {str(e)}")
        log_with_user('error', f"获取系统日志失败: {str(e)}", admin_user)
        return {"logs": [], "message": f"获取系统日志失败: {str(e)}", "success": False}

@app.get('/admin/log-files')
def list_log_files(admin_user: Dict[str, Any] = Depends(require_admin)):
    """列出所有可用的系统日志文件"""
    import os
    import glob
    from datetime import datetime

    try:
        log_with_user('info', "查询日志文件列表", admin_user)

        log_dir = "logs"
        if not os.path.exists(log_dir):
            logger.warning("日志目录不存在")
            return {"success": True, "files": []}

        log_pattern = os.path.join(log_dir, "xianyu_*.log")
        log_files = glob.glob(log_pattern)

        files_info = []
        for file_path in log_files:
            try:
                stat_info = os.stat(file_path)
                files_info.append({
                    "name": os.path.basename(file_path),
                    "size": stat_info.st_size,
                    "modified_at": datetime.fromtimestamp(stat_info.st_mtime).isoformat(),
                    "modified_ts": stat_info.st_mtime
                })
            except OSError as e:
                logger.warning(f"读取日志文件信息失败 {file_path}: {e}")

        # 按修改时间倒序排序
        files_info.sort(key=lambda item: item.get("modified_ts", 0), reverse=True)

        logger.info(f"返回日志文件列表，共 {len(files_info)} 个文件")
        return {"success": True, "files": files_info}

    except Exception as e:
        logger.error(f"获取日志文件列表失败: {str(e)}")
        log_with_user('error', f"获取日志文件列表失败: {str(e)}", admin_user)
        raise HTTPException(status_code=500, detail=str(e))

@app.get('/admin/logs/export')
def export_log_file(file: str, admin_user: Dict[str, Any] = Depends(require_admin)):
    """导出指定的日志文件"""
    import os
    from fastapi.responses import StreamingResponse

    try:
        if not file:
            raise HTTPException(status_code=400, detail="缺少文件参数")

        safe_name = os.path.basename(file)
        log_dir = os.path.abspath("logs")
        target_path = os.path.abspath(os.path.join(log_dir, safe_name))

        # 防止目录遍历
        if not target_path.startswith(log_dir):
            log_with_user('warning', f"尝试访问非法日志文件: {file}", admin_user)
            raise HTTPException(status_code=400, detail="非法的日志文件路径")

        if not os.path.exists(target_path):
            log_with_user('warning', f"日志文件不存在: {file}", admin_user)
            raise HTTPException(status_code=404, detail="日志文件不存在")

        log_with_user('info', f"导出日志文件: {safe_name}", admin_user)
        def iter_file(path: str):
            file_handle = open(path, 'rb')
            try:
                while True:
                    chunk = file_handle.read(8192)
                    if not chunk:
                        break
                    yield chunk
            finally:
                file_handle.close()

        headers = {
            "Content-Disposition": f'attachment; filename="{safe_name}"'
        }
        return StreamingResponse(
            iter_file(target_path),
            media_type='text/plain; charset=utf-8',
            headers=headers
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"导出日志文件失败: {str(e)}")
        log_with_user('error', f"导出日志文件失败: {str(e)}", admin_user)
        raise HTTPException(status_code=500, detail=str(e))

@app.get('/admin/stats')
def get_system_stats(admin_user: Dict[str, Any] = Depends(require_admin)):
    """获取系统统计信息（管理员专用）"""
    from db_manager import db_manager
    try:
        log_with_user('info', "查询系统统计信息", admin_user)

        stats = {
            "users": {
                "total": 0,
                "active_today": 0
            },
            "cookies": {
                "total": 0,
                "enabled": 0
            },
            "cards": {
                "total": 0,
                "enabled": 0
            },
            "system": {
                "uptime": "未知",
                "version": "1.0.0"
            }
        }

        # 用户统计
        all_users = db_manager.get_all_users()
        stats["users"]["total"] = len(all_users)

        # Cookie统计
        all_cookies = db_manager.get_all_cookies()
        stats["cookies"]["total"] = len(all_cookies)

        # 卡券统计
        all_cards = db_manager.get_all_cards()
        if all_cards:
            stats["cards"]["total"] = len(all_cards)
            stats["cards"]["enabled"] = len([card for card in all_cards if card.get('enabled', True)])

        log_with_user('info', "系统统计信息查询完成", admin_user)
        return stats

    except Exception as e:
        log_with_user('error', f"获取系统统计信息失败: {str(e)}", admin_user)
        raise HTTPException(status_code=500, detail=str(e))

# ------------------------- 指定商品回复接口 -------------------------

@app.get("/itemReplays")
def get_all_items(current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取当前用户的所有商品回复信息"""
    try:
        # 只返回当前用户的商品信息
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        all_items = []
        for cookie_id in user_cookies.keys():
            items = db_manager.get_itemReplays_by_cookie(cookie_id)
            all_items.extend(items)

        return {"items": all_items}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取商品回复信息失败: {str(e)}")

@app.get("/itemReplays/cookie/{cookie_id}")
def get_items_by_cookie(cookie_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取指定Cookie的商品信息"""
    try:
        # 检查cookie是否属于当前用户
        user_id = current_user['user_id']
        from db_manager import db_manager
        user_cookies = db_manager.get_all_cookies(user_id)

        if cookie_id not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限访问该Cookie")

        items = db_manager.get_itemReplays_by_cookie(cookie_id)
        return {"items": items}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取商品信息失败: {str(e)}")

@app.put("/item-reply/{cookie_id}/{item_id}")
def update_item_reply(
    cookie_id: str,
    item_id: str,
    data: dict,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """
    更新指定账号和商品的回复内容
    """
    try:
        user_id = current_user['user_id']
        from db_manager import db_manager

        # 验证cookie是否属于用户
        user_cookies = db_manager.get_all_cookies(user_id)
        if cookie_id not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限访问该Cookie")

        reply_content = data.get("reply_content", "").strip()
        if not reply_content:
            raise HTTPException(status_code=400, detail="回复内容不能为空")

        db_manager.update_item_reply(cookie_id=cookie_id, item_id=item_id, reply_content=reply_content)

        return {"message": "商品回复更新成功"}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"更新商品回复失败: {str(e)}")

@app.delete("/item-reply/{cookie_id}/{item_id}")
def delete_item_reply(cookie_id: str, item_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """
    删除指定账号cookie_id和商品item_id的商品回复
    """
    try:
        user_id = current_user['user_id']
        user_cookies = db_manager.get_all_cookies(user_id)
        if cookie_id not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限访问该Cookie")

        success = db_manager.delete_item_reply(cookie_id, item_id)
        if not success:
            raise HTTPException(status_code=404, detail="商品回复不存在")

        return {"message": "商品回复删除成功"}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"删除商品回复失败: {str(e)}")

class ItemToDelete(BaseModel):
    cookie_id: str
    item_id: str

class BatchDeleteRequest(BaseModel):
    items: List[ItemToDelete]

@app.delete("/item-reply/batch")
async def batch_delete_item_reply(
    req: BatchDeleteRequest,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """
    批量删除商品回复
    """
    user_id = current_user['user_id']
    from db_manager import db_manager

    # 先校验当前用户是否有权限删除每个cookie对应的回复
    user_cookies = db_manager.get_all_cookies(user_id)
    for item in req.items:
        if item.cookie_id not in user_cookies:
            raise HTTPException(status_code=403, detail=f"无权限访问Cookie {item.cookie_id}")

    result = db_manager.batch_delete_item_replies([item.dict() for item in req.items])
    return {
        "success_count": result["success_count"],
        "failed_count": result["failed_count"]
    }

@app.get("/item-reply/{cookie_id}/{item_id}")
def get_item_reply(cookie_id: str, item_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """
    获取指定账号cookie_id和商品item_id的商品回复内容
    """
    try:
        user_id = current_user['user_id']
        # 校验cookie_id是否属于当前用户
        user_cookies = db_manager.get_all_cookies(user_id)
        if cookie_id not in user_cookies:
            raise HTTPException(status_code=403, detail="无权限访问该Cookie")

        # 获取指定商品回复
        item_replies = db_manager.get_itemReplays_by_cookie(cookie_id)
        # 找对应item_id的回复
        item_reply = next((r for r in item_replies if r['item_id'] == item_id), None)

        if item_reply is None:
            raise HTTPException(status_code=404, detail="商品回复不存在")

        return item_reply

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取商品回复失败: {str(e)}")


# ------------------------- 数据库备份和恢复接口 -------------------------

@app.get('/admin/backup/download')
def download_database_backup(admin_user: Dict[str, Any] = Depends(require_admin)):
    """下载数据库备份文件（管理员专用）"""
    import os
    from fastapi.responses import FileResponse
    from datetime import datetime

    try:
        log_with_user('info', "请求下载数据库备份", admin_user)

        # 使用db_manager的实际数据库路径
        from db_manager import db_manager
        db_file_path = db_manager.db_path

        # 检查数据库文件是否存在
        if not os.path.exists(db_file_path):
            log_with_user('error', f"数据库文件不存在: {db_file_path}", admin_user)
            raise HTTPException(status_code=404, detail="数据库文件不存在")

        # 生成带时间戳的文件名
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        download_filename = f"xianyu_backup_{timestamp}.db"

        log_with_user('info', f"开始下载数据库备份: {download_filename}", admin_user)

        return FileResponse(
            path=db_file_path,
            filename=download_filename,
            media_type='application/octet-stream'
        )

    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"下载数据库备份失败: {str(e)}", admin_user)
        raise HTTPException(status_code=500, detail=str(e))

@app.post('/admin/backup/upload')
async def upload_database_backup(admin_user: Dict[str, Any] = Depends(require_admin),
                                backup_file: UploadFile = File(...)):
    """上传并恢复数据库备份文件（管理员专用）"""
    import os
    import shutil
    import sqlite3
    from datetime import datetime

    try:
        log_with_user('info', f"开始上传数据库备份: {backup_file.filename}", admin_user)

        # 验证文件类型
        if not backup_file.filename.endswith('.db'):
            log_with_user('warning', f"无效的备份文件类型: {backup_file.filename}", admin_user)
            raise HTTPException(status_code=400, detail="只支持.db格式的数据库文件")

        # 验证文件大小（限制100MB）
        content = await backup_file.read()
        if len(content) > 100 * 1024 * 1024:  # 100MB
            log_with_user('warning', f"备份文件过大: {len(content)} bytes", admin_user)
            raise HTTPException(status_code=400, detail="备份文件大小不能超过100MB")

        # 验证是否为有效的SQLite数据库文件
        temp_file_path = f"temp_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"

        try:
            # 保存临时文件
            with open(temp_file_path, 'wb') as temp_file:
                temp_file.write(content)

            # 验证数据库文件完整性
            conn = sqlite3.connect(temp_file_path)
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
            tables = cursor.fetchall()
            conn.close()

            # 检查是否包含必要的表
            table_names = [table[0] for table in tables]
            required_tables = ['users', 'cookies']  # 最基本的表

            missing_tables = [table for table in required_tables if table not in table_names]
            if missing_tables:
                log_with_user('warning', f"备份文件缺少必要的表: {missing_tables}", admin_user)
                raise HTTPException(status_code=400, detail=f"备份文件不完整，缺少表: {', '.join(missing_tables)}")

            log_with_user('info', f"备份文件验证通过，包含 {len(table_names)} 个表", admin_user)

        except sqlite3.Error as e:
            log_with_user('error', f"备份文件验证失败: {str(e)}", admin_user)
            if os.path.exists(temp_file_path):
                os.remove(temp_file_path)
            raise HTTPException(status_code=400, detail="无效的数据库文件")

        # 备份当前数据库
        from db_manager import db_manager
        current_db_path = db_manager.db_path

        # 生成备份文件路径（与原数据库在同一目录）
        db_dir = os.path.dirname(current_db_path)
        backup_filename = f"xianyu_data_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
        backup_current_path = os.path.join(db_dir, backup_filename)

        if os.path.exists(current_db_path):
            shutil.copy2(current_db_path, backup_current_path)
            log_with_user('info', f"当前数据库已备份为: {backup_current_path}", admin_user)

        # 关闭当前数据库连接
        if hasattr(db_manager, 'conn') and db_manager.conn:
            db_manager.conn.close()
            log_with_user('info', "已关闭当前数据库连接", admin_user)

        # 替换数据库文件
        shutil.move(temp_file_path, current_db_path)
        log_with_user('info', f"数据库文件已替换: {current_db_path}", admin_user)

        # 重新初始化数据库连接（使用原有的db_path）
        db_manager.__init__(db_manager.db_path)
        log_with_user('info', "数据库连接已重新初始化", admin_user)

        # 验证新数据库
        try:
            test_users = db_manager.get_all_users()
            log_with_user('info', f"数据库恢复成功，包含 {len(test_users)} 个用户", admin_user)
        except Exception as e:
            log_with_user('error', f"数据库恢复后验证失败: {str(e)}", admin_user)
            # 如果验证失败，尝试恢复原数据库
            if os.path.exists(backup_current_path):
                shutil.copy2(backup_current_path, current_db_path)
                db_manager.__init__()
                log_with_user('info', "已恢复原数据库", admin_user)
            raise HTTPException(status_code=500, detail="数据库恢复失败，已回滚到原数据库")

        return {
            "success": True,
            "message": "数据库恢复成功",
            "backup_file": backup_current_path,
            "user_count": len(test_users)
        }

    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"上传数据库备份失败: {str(e)}", admin_user)
        # 清理临时文件
        if 'temp_file_path' in locals() and os.path.exists(temp_file_path):
            os.remove(temp_file_path)
        raise HTTPException(status_code=500, detail=str(e))

@app.get('/admin/backup/list')
def list_backup_files(admin_user: Dict[str, Any] = Depends(require_admin)):
    """列出服务器上的备份文件（管理员专用）"""
    import os
    import glob
    from datetime import datetime

    try:
        log_with_user('info', "查询备份文件列表", admin_user)

        # 查找备份文件（在data目录中）
        backup_files = glob.glob("data/xianyu_data_backup_*.db")

        backup_list = []
        for file_path in backup_files:
            try:
                stat = os.stat(file_path)
                backup_list.append({
                    'filename': os.path.basename(file_path),
                    'size': stat.st_size,
                    'size_mb': round(stat.st_size / (1024 * 1024), 2),
                    'created_time': datetime.fromtimestamp(stat.st_ctime).strftime('%Y-%m-%d %H:%M:%S'),
                    'modified_time': datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %H:%M:%S')
                })
            except Exception as e:
                log_with_user('warning', f"读取备份文件信息失败: {file_path} - {str(e)}", admin_user)

        # 按修改时间倒序排列
        backup_list.sort(key=lambda x: x['modified_time'], reverse=True)

        log_with_user('info', f"找到 {len(backup_list)} 个备份文件", admin_user)

        return {
            "backups": backup_list,
            "total": len(backup_list)
        }

    except Exception as e:
        log_with_user('error', f"查询备份文件列表失败: {str(e)}", admin_user)
        raise HTTPException(status_code=500, detail=str(e))


# ------------------------- 数据管理接口 -------------------------

@app.get('/admin/data/{table_name}')
def get_table_data(table_name: str, admin_user: Dict[str, Any] = Depends(require_admin)):
    """获取指定表的所有数据（管理员专用）"""
    from db_manager import db_manager
    try:
        log_with_user('info', f"查询表数据: {table_name}", admin_user)

        # 验证表名安全性
        allowed_tables = [
            'users', 'cookies', 'cookie_status', 'keywords', 'default_replies', 'default_reply_records',
            'ai_reply_settings', 'ai_conversations', 'ai_item_cache', 'item_info',
            'message_notifications', 'cards', 'delivery_rules', 'notification_channels',
            'user_settings', 'system_settings', 'email_verifications', 'captcha_codes', 'orders', "item_replay"
        ]

        if table_name not in allowed_tables:
            log_with_user('warning', f"尝试访问不允许的表: {table_name}", admin_user)
            raise HTTPException(status_code=400, detail="不允许访问该表")

        # 获取表数据
        data, columns = db_manager.get_table_data(table_name)

        log_with_user('info', f"表 {table_name} 查询成功，共 {len(data)} 条记录", admin_user)

        return {
            "success": True,
            "data": data,
            "columns": columns,
            "count": len(data)
        }

    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"查询表数据失败: {table_name} - {str(e)}", admin_user)
        raise HTTPException(status_code=500, detail=str(e))

@app.get('/admin/data/{table_name}/export')
def export_table_data(table_name: str, admin_user: Dict[str, Any] = Depends(require_admin)):
    """导出指定表的数据为Excel文件（管理员专用）"""
    from db_manager import db_manager
    import io
    try:
        log_with_user('info', f"导出表数据: {table_name}", admin_user)

        # 验证表名安全性
        allowed_tables = [
            'users', 'cookies', 'cookie_status', 'keywords', 'default_replies', 'default_reply_records',
            'ai_reply_settings', 'ai_conversations', 'ai_item_cache', 'item_info',
            'message_notifications', 'cards', 'delivery_rules', 'notification_channels',
            'user_settings', 'system_settings', 'email_verifications', 'captcha_codes', 'orders', 'item_replay',
            'risk_control_logs'
        ]

        if table_name not in allowed_tables:
            log_with_user('warning', f"尝试导出不允许的表: {table_name}", admin_user)
            raise HTTPException(status_code=400, detail="不允许导出该表")

        # 获取表数据
        data, columns = db_manager.get_table_data(table_name)

        if not data:
            raise HTTPException(status_code=400, detail="表中没有数据")

        # 创建Excel文件
        import openpyxl
        from openpyxl.utils import get_column_letter
        
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = table_name

        # 写入表头
        for col_idx, col_name in enumerate(columns, 1):
            ws.cell(row=1, column=col_idx, value=col_name)

        # 写入数据
        for row_idx, row_data in enumerate(data, 2):
            for col_idx, col_name in enumerate(columns, 1):
                value = row_data.get(col_name, '')
                ws.cell(row=row_idx, column=col_idx, value=str(value) if value is not None else '')

        # 保存到内存
        output = io.BytesIO()
        wb.save(output)
        output.seek(0)

        log_with_user('info', f"表 {table_name} 导出成功，共 {len(data)} 条记录", admin_user)

        from fastapi.responses import StreamingResponse
        return StreamingResponse(
            output,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={table_name}_export.xlsx"}
        )

    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"导出表数据失败: {table_name} - {str(e)}", admin_user)
        raise HTTPException(status_code=500, detail=str(e))

@app.delete('/admin/data/{table_name}/{record_id}')
def delete_table_record(table_name: str, record_id: str, admin_user: Dict[str, Any] = Depends(require_admin)):
    """删除指定表的指定记录（管理员专用）"""
    from db_manager import db_manager
    try:
        log_with_user('info', f"删除表记录: {table_name}.{record_id}", admin_user)

        # 验证表名安全性
        allowed_tables = [
            'users', 'cookies', 'cookie_status', 'keywords', 'default_replies', 'default_reply_records',
            'ai_reply_settings', 'ai_conversations', 'ai_item_cache', 'item_info',
            'message_notifications', 'cards', 'delivery_rules', 'notification_channels',
            'user_settings', 'system_settings', 'email_verifications', 'captcha_codes', 'orders','item_replay'
        ]

        if table_name not in allowed_tables:
            log_with_user('warning', f"尝试删除不允许的表记录: {table_name}", admin_user)
            raise HTTPException(status_code=400, detail="不允许操作该表")

        # 特殊保护：不能删除管理员用户
        if table_name == 'users' and record_id == str(admin_user['user_id']):
            log_with_user('warning', "尝试删除管理员自己", admin_user)
            raise HTTPException(status_code=400, detail="不能删除管理员自己")

        # 删除记录
        success = db_manager.delete_table_record(table_name, record_id)

        if success:
            log_with_user('info', f"表记录删除成功: {table_name}.{record_id}", admin_user)
            return {"success": True, "message": "删除成功"}
        else:
            log_with_user('warning', f"表记录删除失败: {table_name}.{record_id}", admin_user)
            raise HTTPException(status_code=400, detail="删除失败，记录可能不存在")

    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"删除表记录异常: {table_name}.{record_id} - {str(e)}", admin_user)
        raise HTTPException(status_code=500, detail=str(e))

@app.delete('/admin/data/{table_name}')
def clear_table_data(table_name: str, admin_user: Dict[str, Any] = Depends(require_admin)):
    """清空指定表的所有数据（管理员专用）"""
    from db_manager import db_manager
    try:
        log_with_user('info', f"清空表数据: {table_name}", admin_user)

        # 验证表名安全性
        allowed_tables = [
            'cookies', 'cookie_status', 'keywords', 'default_replies', 'default_reply_records',
            'ai_reply_settings', 'ai_conversations', 'ai_item_cache', 'item_info',
            'message_notifications', 'cards', 'delivery_rules', 'notification_channels',
            'user_settings', 'system_settings', 'email_verifications', 'captcha_codes', 'orders', 'item_replay',
            'risk_control_logs'
        ]

        # 不允许清空用户表
        if table_name == 'users':
            log_with_user('warning', "尝试清空用户表", admin_user)
            raise HTTPException(status_code=400, detail="不允许清空用户表")

        if table_name not in allowed_tables:
            log_with_user('warning', f"尝试清空不允许的表: {table_name}", admin_user)
            raise HTTPException(status_code=400, detail="不允许清空该表")

        # 清空表数据
        success = db_manager.clear_table_data(table_name)

        if success:
            log_with_user('info', f"表数据清空成功: {table_name}", admin_user)
            return {"success": True, "message": "清空成功"}
        else:
            log_with_user('warning', f"表数据清空失败: {table_name}", admin_user)
            raise HTTPException(status_code=400, detail="清空失败")

    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"清空表数据异常: {table_name} - {str(e)}", admin_user)
        raise HTTPException(status_code=500, detail=str(e))


# 商品多规格管理API
@app.put("/items/{cookie_id}/{item_id}/multi-spec")
def update_item_multi_spec(cookie_id: str, item_id: str, spec_data: dict, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新商品的多规格状态"""
    try:
        from db_manager import db_manager
        cookie_id = _ensure_cookie_access(cookie_id, current_user)

        is_multi_spec = spec_data.get('is_multi_spec', False)

        success = db_manager.update_item_multi_spec_status(cookie_id, item_id, is_multi_spec)

        if success:
            return {"message": f"商品多规格状态已{'开启' if is_multi_spec else '关闭'}"}
        else:
            raise HTTPException(status_code=404, detail="商品不存在")

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# 商品多数量发货管理API
@app.put("/items/{cookie_id}/{item_id}/multi-quantity-delivery")
def update_item_multi_quantity_delivery(cookie_id: str, item_id: str, delivery_data: dict, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新商品的多数量发货状态"""
    try:
        from db_manager import db_manager
        cookie_id = _ensure_cookie_access(cookie_id, current_user)

        multi_quantity_delivery = delivery_data.get('multi_quantity_delivery', False)

        success = db_manager.update_item_multi_quantity_delivery_status(cookie_id, item_id, multi_quantity_delivery)

        if success:
            return {"message": f"商品多数量发货状态已{'开启' if multi_quantity_delivery else '关闭'}"}
        else:
            raise HTTPException(status_code=404, detail="商品不存在")

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))





# ==================== 订单管理接口 ====================

class OrderHistorySyncRequest(BaseModel):
    cookie_id: Optional[str] = None
    start_date: str
    end_date: str
    max_orders: int = 120
    fetch_details: bool = True


class OrderRecoverRequest(BaseModel):
    cookie_id: str
    order_id: str
    item_id: Optional[str] = None
    buyer_id: Optional[str] = None
    buyer_nick: Optional[str] = None
    sid: Optional[str] = None
    auto_deliver: bool = True


def _normalize_history_optional_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _normalize_history_amount_text(value: Any) -> Optional[str]:
    text = _normalize_history_optional_text(value)
    if not text:
        return None
    return text if parse_order_amount_value(text) is not None else None


def _create_order_history_sync_job_snapshot(job: Dict[str, Any]) -> Dict[str, Any]:
    return {
        'job_id': job.get('job_id'),
        'status': job.get('status'),
        'message': job.get('message'),
        'error': job.get('error'),
        'created_at': job.get('created_at'),
        'started_at': job.get('started_at'),
        'finished_at': job.get('finished_at'),
        'request': job.get('request'),
        'current_account': job.get('current_account'),
        'current_order_id': job.get('current_order_id'),
        'accounts_total': job.get('accounts_total', 0),
        'accounts_completed': job.get('accounts_completed', 0),
        'orders_discovered': job.get('orders_discovered', 0),
        'orders_processed': job.get('orders_processed', 0),
        'orders_saved': job.get('orders_saved', 0),
        'orders_skipped': job.get('orders_skipped', 0),
        'orders_failed': job.get('orders_failed', 0),
        'matched_orders': job.get('matched_orders', 0),
        'warnings': list(job.get('warnings') or []),
    }


def _append_order_history_sync_warning(job: Dict[str, Any], message: str) -> None:
    warnings = job.setdefault('warnings', [])
    if len(warnings) >= 20:
        return
    warnings.append(str(message))


def _cleanup_order_history_sync_jobs() -> None:
    now_ts = time.time()
    expired_job_ids = []
    for job_id, job in order_history_sync_jobs.items():
        status_value = str(job.get('status') or '')
        finished_ts = job.get('finished_ts') or 0
        if status_value in {'completed', 'failed', 'cancelled'} and finished_ts and (now_ts - finished_ts) > ORDER_HISTORY_SYNC_JOB_RETENTION_SECONDS:
            expired_job_ids.append(job_id)

    for job_id in expired_job_ids:
        order_history_sync_jobs.pop(job_id, None)
        order_history_sync_tasks.pop(job_id, None)


def _save_history_order_candidate(cookie_id: str, candidate: Dict[str, Any]) -> bool:
    order_status = _normalize_history_optional_text(candidate.get('order_status'))
    normalized_status = normalize_order_status_value(order_status) if order_status else None

    return db_manager.insert_or_update_order(
        order_id=str(candidate.get('order_id') or '').strip(),
        item_id=_normalize_history_optional_text(candidate.get('item_id')),
        buyer_id=_normalize_history_optional_text(candidate.get('buyer_id')),
        buyer_nick=_normalize_history_optional_text(candidate.get('buyer_nick')),
        sid=_normalize_history_optional_text(candidate.get('sid')),
        amount=_normalize_history_amount_text(candidate.get('amount')),
        order_status=normalized_status,
        cookie_id=cookie_id,
        platform_created_at=_normalize_history_optional_text(candidate.get('platform_created_at')),
        platform_paid_at=_normalize_history_optional_text(candidate.get('platform_paid_at')),
        platform_completed_at=_normalize_history_optional_text(candidate.get('platform_completed_at')),
    )


def _save_history_order_detail_result(cookie_id: str, candidate: Dict[str, Any], result: Dict[str, Any]) -> bool:
    order_id = _normalize_history_optional_text(result.get('order_id')) or _normalize_history_optional_text(candidate.get('order_id'))
    if not order_id:
        return False

    raw_status = _normalize_history_optional_text(result.get('order_status'))
    normalized_status = normalize_order_status_value(raw_status) if raw_status and raw_status.lower() != 'unknown' else None

    return db_manager.insert_or_update_order(
        order_id=order_id,
        item_id=_normalize_history_optional_text(result.get('item_id')) or _normalize_history_optional_text(candidate.get('item_id')),
        buyer_id=_normalize_history_optional_text(candidate.get('buyer_id')),
        buyer_nick=_normalize_history_optional_text(candidate.get('buyer_nick')),
        sid=_normalize_history_optional_text(candidate.get('sid')),
        spec_name=_normalize_history_optional_text(result.get('spec_name')),
        spec_value=_normalize_history_optional_text(result.get('spec_value')),
        spec_name_2=_normalize_history_optional_text(result.get('spec_name_2')),
        spec_value_2=_normalize_history_optional_text(result.get('spec_value_2')),
        quantity=_normalize_history_optional_text(result.get('quantity')),
        amount=_normalize_history_amount_text(result.get('amount')) or _normalize_history_amount_text(candidate.get('amount')),
        order_status=normalized_status,
        cookie_id=cookie_id,
        platform_created_at=_normalize_history_optional_text(result.get('platform_created_at')) or _normalize_history_optional_text(candidate.get('platform_created_at')),
        platform_paid_at=_normalize_history_optional_text(result.get('platform_paid_at')) or _normalize_history_optional_text(candidate.get('platform_paid_at')),
        platform_completed_at=_normalize_history_optional_text(result.get('platform_completed_at')) or _normalize_history_optional_text(candidate.get('platform_completed_at')),
    )


async def _run_order_history_sync_job(job_id: str) -> None:
    job = order_history_sync_jobs.get(job_id)
    if not job:
        return

    request_data = dict(job.get('request') or {})
    user_info = dict(job.get('user_info') or {})
    current_user_id = user_info.get('user_id')

    from utils.order_history_sync import OrderHistoryPageFetcher, OrderHistorySyncError

    try:
        utc_start = local_date_to_utc_start(request_data.get('start_date'))
        utc_end_exclusive = local_date_to_utc_end_exclusive(request_data.get('end_date'))
        if not utc_start or not utc_end_exclusive:
            raise ValueError('日期格式错误，应为 YYYY-MM-DD')
        if utc_start >= utc_end_exclusive:
            raise ValueError('开始日期必须早于结束日期')

        max_orders = int(request_data.get('max_orders') or 120)
        max_orders = min(max(max_orders, 1), 500)
        fetch_details = bool(request_data.get('fetch_details', True))

        user_cookies = db_manager.get_all_cookies(current_user_id)
        selected_cookie_id = _normalize_history_optional_text(request_data.get('cookie_id'))
        if selected_cookie_id:
            if selected_cookie_id not in user_cookies:
                raise ValueError('指定账号不存在或无权限访问')
            target_cookie_ids = [selected_cookie_id]
        else:
            target_cookie_ids = list(user_cookies.keys())

        if not target_cookie_ids:
            raise ValueError('当前没有可同步的账号')

        _cleanup_order_history_sync_jobs()

        job.update({
            'status': 'running',
            'message': '开始同步历史订单',
            'error': None,
            'started_at': get_local_now().strftime('%Y-%m-%d %H:%M:%S'),
            'accounts_total': len(target_cookie_ids),
            'accounts_completed': 0,
            'orders_discovered': 0,
            'orders_processed': 0,
            'orders_saved': 0,
            'orders_skipped': 0,
            'orders_failed': 0,
            'matched_orders': 0,
            'warnings': [],
        })

        for account_index, cookie_id in enumerate(target_cookie_ids, start=1):
            if job.get('status') == 'cancelled':
                return

            remaining_limit = max_orders - int(job.get('matched_orders') or 0)
            if remaining_limit <= 0:
                break

            cookie_string = user_cookies.get(cookie_id)
            if not cookie_string:
                _append_order_history_sync_warning(job, f'账号 {cookie_id} 缺少 Cookie，已跳过')
                job['accounts_completed'] = account_index
                continue

            job['current_account'] = cookie_id
            job['current_order_id'] = None
            job['message'] = f'正在抓取账号 {cookie_id} 的历史订单列表'

            history_fetcher = OrderHistoryPageFetcher(cookie_string, cookie_id_for_log=cookie_id, headless=True)
            live_instance = cookie_manager.manager.get_xianyu_instance(cookie_id) if cookie_manager.manager else None

            try:
                try:
                    fetch_result = await history_fetcher.fetch_recent_orders(
                        max_orders=remaining_limit,
                        utc_start=utc_start,
                        utc_end_exclusive=utc_end_exclusive,
                    )
                except OrderHistorySyncError as history_exc:
                    logger.warning(
                        f"历史订单列表同步跳过账号: cookie_id={cookie_id}, "
                        f"kind={history_exc.kind}, error={history_exc}"
                    )
                    warning_message = str(history_exc)
                    if history_exc.guidance:
                        warning_message = f'{warning_message}；处理建议：{history_exc.guidance}'
                    _append_order_history_sync_warning(job, warning_message)
                    job['orders_failed'] += 1
                    job['accounts_completed'] = account_index
                    continue

                candidates = list(fetch_result.get('orders') or [])
                scanned_count = int(fetch_result.get('scanned_count') or 0)
                matched_count = int(fetch_result.get('matched_count') or 0)
                out_of_range_count = int(fetch_result.get('out_of_range_count') or 0)

                job['orders_discovered'] += scanned_count
                job['matched_orders'] += matched_count
                job['orders_skipped'] += out_of_range_count

                if live_instance is not None:
                    await history_fetcher.close()

                if job.get('status') == 'cancelled':
                    return

                if not candidates:
                    if scanned_count > 0 and out_of_range_count > 0:
                        _append_order_history_sync_warning(job, f'账号 {cookie_id} 未命中时间范围内的历史订单')
                    else:
                        _append_order_history_sync_warning(job, f'账号 {cookie_id} 未抓到历史订单候选')
                    job['accounts_completed'] = account_index
                    continue

                for candidate in candidates:
                    if job.get('status') == 'cancelled':
                        return

                    order_id = _normalize_history_optional_text(candidate.get('order_id'))
                    if not order_id:
                        continue

                    job['current_order_id'] = order_id
                    job['orders_processed'] += 1
                    job['message'] = f'正在同步账号 {cookie_id} 的订单 {order_id}'

                    detail_saved = False
                    detail_result = None

                    if fetch_details:
                        try:
                            if live_instance is not None:
                                detail_result = await _run_live_instance_on_manager_loop(
                                    cookie_id,
                                    lambda: live_instance.fetch_order_detail_info(
                                        order_id=order_id,
                                        item_id=_normalize_history_optional_text(candidate.get('item_id')),
                                        buyer_id=_normalize_history_optional_text(candidate.get('buyer_id')),
                                        sid=_normalize_history_optional_text(candidate.get('sid')),
                                        force_refresh=True,
                                        buyer_nick=_normalize_history_optional_text(candidate.get('buyer_nick')),
                                        buyer_id_source='history_sync',
                                    ),
                                    timeout=90,
                                )
                                detail_saved = bool(detail_result)
                            else:
                                detail_result = await history_fetcher.fetch_order_detail(order_id, force_refresh=True)
                                if detail_result:
                                    detail_saved = _save_history_order_detail_result(cookie_id, candidate, detail_result)
                        except Exception as sync_exc:
                            logger.warning(f"历史订单详情同步失败: cookie_id={cookie_id}, order_id={order_id}, error={sync_exc}")
                            _append_order_history_sync_warning(job, f'订单 {order_id} 详情刷新失败: {sync_exc}')

                    if not fetch_details or not detail_saved:
                        if _save_history_order_candidate(cookie_id, candidate):
                            detail_saved = True
                        else:
                            _append_order_history_sync_warning(job, f'订单 {order_id} 基础信息写库失败')

                    if detail_saved:
                        job['orders_saved'] += 1
                    else:
                        job['orders_skipped'] += 1
                        job['orders_failed'] += 1

                job['accounts_completed'] = account_index
            finally:
                await history_fetcher.close()

        job['status'] = 'completed'
        job['message'] = (
            f"历史订单同步完成，共扫描 {job.get('orders_discovered', 0)} 单，"
            f"命中时间范围 {job.get('matched_orders', 0)} 单，入库/更新 {job.get('orders_saved', 0)} 单"
        )
    except asyncio.CancelledError:
        logger.info(f"历史订单同步任务已取消: {job_id}")
        job['status'] = 'cancelled'
        job['error'] = None
        job['message'] = job.get('message') or '历史订单同步已取消'
    except Exception as exc:
        logger.error(f"历史订单同步任务失败: {exc}")
        job['status'] = 'failed'
        job['error'] = str(exc)
        job['message'] = f'历史订单同步失败: {exc}'
    finally:
        job['current_order_id'] = None
        job['current_account'] = None
        job['finished_at'] = get_local_now().strftime('%Y-%m-%d %H:%M:%S')
        job['finished_ts'] = time.time()


@app.post('/api/orders/history-sync')
async def start_order_history_sync(request: OrderHistorySyncRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    """按时间范围同步历史订单。"""
    try:
        request_data = request.dict()
        start_date = str(request_data.get('start_date') or '').strip()
        end_date = str(request_data.get('end_date') or '').strip()
        if not start_date or not end_date:
            raise HTTPException(status_code=400, detail='开始日期和结束日期不能为空')

        cookie_id = _normalize_history_optional_text(request_data.get('cookie_id'))
        max_orders = min(max(int(request_data.get('max_orders') or 120), 1), 500)
        fetch_details = bool(request_data.get('fetch_details', True))

        _cleanup_order_history_sync_jobs()

        job_id = f"history_sync_{secrets.token_hex(8)}"
        created_at = get_local_now().strftime('%Y-%m-%d %H:%M:%S')
        job = {
            'job_id': job_id,
            'status': 'pending',
            'message': '历史订单同步任务已创建，等待执行',
            'error': None,
            'created_at': created_at,
            'started_at': None,
            'finished_at': None,
            'finished_ts': None,
            'request': {
                'cookie_id': cookie_id,
                'start_date': start_date,
                'end_date': end_date,
                'max_orders': max_orders,
                'fetch_details': fetch_details,
            },
            'user_id': current_user['user_id'],
            'user_info': {
                'user_id': current_user['user_id'],
                'username': current_user.get('username'),
            },
            'current_account': None,
            'current_order_id': None,
            'accounts_total': 0,
            'accounts_completed': 0,
            'orders_discovered': 0,
            'orders_processed': 0,
            'orders_saved': 0,
            'orders_skipped': 0,
            'orders_failed': 0,
            'matched_orders': 0,
            'warnings': [],
        }
        order_history_sync_jobs[job_id] = job

        task = asyncio.create_task(_run_order_history_sync_job(job_id))
        order_history_sync_tasks[job_id] = task

        def _on_task_done(done_task: asyncio.Task) -> None:
            order_history_sync_tasks.pop(job_id, None)
            try:
                done_task.result()
            except asyncio.CancelledError:
                pass
            except Exception as task_exc:
                logger.error(f"历史订单同步后台任务异常: job_id={job_id}, error={task_exc}")

        task.add_done_callback(_on_task_done)

        log_with_user(
            'info',
            f"创建历史订单同步任务: job_id={job_id}, cookie_id={cookie_id or 'ALL'}, range={start_date}~{end_date}, max_orders={max_orders}, fetch_details={fetch_details}",
            current_user
        )
        return {"success": True, "data": _create_order_history_sync_job_snapshot(job)}
    except HTTPException:
        raise
    except Exception as exc:
        log_with_user('error', f"创建历史订单同步任务失败: {exc}", current_user)
        raise HTTPException(status_code=500, detail=f"创建历史订单同步任务失败: {exc}")


@app.get('/api/orders/history-sync/{job_id}')
def get_order_history_sync_status(job_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """查询历史订单同步任务状态。"""
    _cleanup_order_history_sync_jobs()

    job = order_history_sync_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail='历史订单同步任务不存在或已过期')
    if job.get('user_id') != current_user['user_id']:
        raise HTTPException(status_code=403, detail='无权访问该历史订单同步任务')

    return {"success": True, "data": _create_order_history_sync_job_snapshot(job)}


@app.post('/api/orders/history-sync/{job_id}/cancel')
def cancel_order_history_sync(job_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """取消历史订单同步任务。"""
    job = order_history_sync_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail='历史订单同步任务不存在或已过期')
    if job.get('user_id') != current_user['user_id']:
        raise HTTPException(status_code=403, detail='无权取消该历史订单同步任务')

    if str(job.get('status') or '') in {'completed', 'failed', 'cancelled'}:
        return {"success": True, "data": _create_order_history_sync_job_snapshot(job)}

    job['status'] = 'cancelled'
    job['error'] = None
    job['message'] = '历史订单同步已取消'
    job['finished_at'] = get_local_now().strftime('%Y-%m-%d %H:%M:%S')
    job['finished_ts'] = time.time()

    task = order_history_sync_tasks.get(job_id)
    if task and not task.done():
        task.cancel()

    return {"success": True, "data": _create_order_history_sync_job_snapshot(job)}


@app.post('/api/orders/recover')
async def recover_order_by_id(request: OrderRecoverRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    """按已知订单号强制补抓订单详情；详情确认待发货时可触发补偿发货。"""
    try:
        import cookie_manager

        cookie_id = _ensure_cookie_access(request.cookie_id, current_user)
        order_id = _normalize_history_optional_text(request.order_id)
        if not order_id or not re.fullmatch(r'\d{10,}', order_id):
            raise HTTPException(status_code=400, detail='订单ID格式不正确')

        xianyu_instance = cookie_manager.manager.get_xianyu_instance(cookie_id) if cookie_manager.manager else None
        if not xianyu_instance:
            return {"success": False, "recovered": False, "delivered": False, "message": f"账号 {cookie_id} 未运行，请先启动账号"}

        before_order = db_manager.get_order_by_id(order_id) or {}
        before_status = normalize_order_status_value(before_order.get('order_status')) if before_order else None

        detail_result = await _run_live_instance_on_manager_loop(
            cookie_id,
            lambda: xianyu_instance.fetch_order_detail_info(
                order_id=order_id,
                item_id=_normalize_history_optional_text(request.item_id) or before_order.get('item_id'),
                buyer_id=_normalize_history_optional_text(request.buyer_id) or before_order.get('buyer_id'),
                sid=_normalize_history_optional_text(request.sid) or before_order.get('sid'),
                buyer_nick=_normalize_history_optional_text(request.buyer_nick) or before_order.get('buyer_nick'),
                buyer_id_source='manual_order_recover',
                force_refresh=True,
            ),
            timeout=90,
        )
        if not detail_result:
            return {"success": False, "recovered": False, "delivered": False, "message": "订单详情补抓失败，请确认订单ID和账号是否匹配"}

        latest_order = db_manager.get_order_by_id(order_id) or {}
        latest_status = normalize_order_status_value(latest_order.get('order_status')) if latest_order else None
        delivered = False
        if request.auto_deliver and latest_status == 'pending_ship':
            delivered = bool(await _run_live_instance_on_manager_loop(
                cookie_id,
                lambda: xianyu_instance._auto_deliver_recovered_pending_order(
                    latest_order,
                    fallback_order={
                        'order_id': order_id,
                        'item_id': _normalize_history_optional_text(request.item_id),
                        'buyer_id': _normalize_history_optional_text(request.buyer_id),
                        'buyer_nick': _normalize_history_optional_text(request.buyer_nick),
                        'sid': _normalize_history_optional_text(request.sid),
                    },
                    source='manual_order_recover',
                ),
                timeout=None,
            ))

        publish_order_update_event(order_id, source='manual_order_recover')
        log_with_user(
            'info',
            f"按订单ID补抓完成: cookie_id={cookie_id}, order_id={order_id}, status={before_status}->{latest_status}, delivered={delivered}",
            current_user,
        )

        if latest_status == 'pending_ship' and request.auto_deliver and not delivered:
            message = '订单已补抓为待发货，但自动发货未完成，请查看发货日志'
        elif delivered:
            message = '订单已补抓并触发自动发货'
        else:
            message = f"订单已补抓，当前状态: {latest_status or '未知'}"

        return {
            "success": True,
            "recovered": True,
            "delivered": delivered,
            "order": latest_order,
            "old_status": before_status,
            "new_status": latest_status,
            "message": message,
        }
    except HTTPException:
        raise
    except Exception as exc:
        import traceback
        log_with_user('error', f"按订单ID补抓失败: {exc}", current_user)
        logger.error(f"按订单ID补抓异常堆栈: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"按订单ID补抓失败: {exc}")


@app.get('/api/orders')
def get_user_orders(current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取当前用户的订单信息"""
    try:
        from db_manager import db_manager

        user_id = current_user['user_id']
        log_with_user('info', "查询用户订单信息", current_user)

        # 获取用户的所有Cookie
        user_cookies = db_manager.get_all_cookies(user_id)

        # 获取所有订单数据
        all_orders = []
        for cookie_id in user_cookies.keys():
            # 截取前先按下单时间排序，避免补录的历史订单挤掉近期订单。
            orders = db_manager.get_orders_by_cookie(cookie_id, limit=1000, by_platform_time=True)
            # 为每个订单添加cookie_id信息
            for order in orders:
                order['cookie_id'] = cookie_id
                if normalize_order_status_value(order.get('order_status')) == 'partial_pending_finalize':
                    pending_states = db_manager.get_pending_platform_confirm_states(
                        cookie_id=cookie_id,
                        order_id=order.get('order_id'),
                        limit=20,
                    )
                    if pending_states:
                        pending_errors = []
                        for state in pending_states:
                            meta = state.get('delivery_meta') or {}
                            error_text = meta.get('confirm_error') or state.get('last_error')
                            if error_text and error_text not in pending_errors:
                                pending_errors.append(error_text)
                        order['pending_platform_confirm'] = True
                        order['pending_confirm_units'] = len(pending_states)
                        order['pending_confirm_error'] = '；'.join(pending_errors[:3]) if pending_errors else '平台确认发货失败，等待补确认'
                all_orders.append(order)

        # 历史订单补录后优先按平台下单时间展示，回退到本地入库时间
        all_orders.sort(
            key=lambda x: (
                str(x.get('platform_created_at') or '').strip() or str(x.get('created_at') or '').strip(),
                str(x.get('created_at') or '').strip(),
            ),
            reverse=True,
        )

        log_with_user('info', f"用户订单查询成功，共 {len(all_orders)} 条记录", current_user)
        return {"success": True, "data": all_orders}

    except Exception as e:
        log_with_user('error', f"查询用户订单失败: {str(e)}", current_user)
        raise HTTPException(status_code=500, detail=f"查询订单失败: {str(e)}")


TASK_LOG_TYPE_LABELS = {
    'auto_comment': '自动评价',
    'auto_red_flower': '求小红花',
    'item_polish': '商品擦亮',
    'login_renew': '登录续期',
    'cookie_refresh': 'Cookie刷新',
    'other_task': '其他任务',
}


def _normalize_task_log_limit(limit: int) -> int:
    try:
        return max(1, min(int(limit or 100), 500))
    except Exception:
        return 100


def _normalize_task_log_offset(offset: int) -> int:
    try:
        return max(0, int(offset or 0))
    except Exception:
        return 0


def _get_task_log_cookie_scope(current_user: Dict[str, Any], cookie_id: str = None) -> List[str]:
    if cookie_id:
        return [_ensure_cookie_access(cookie_id, current_user)]
    return list(_get_user_cookies_map(current_user).keys())


def _task_log_created_at_sort_value(log: Dict[str, Any]) -> float:
    value = log.get('created_at') or log.get('updated_at') or ''
    if isinstance(value, (int, float)):
        return float(value)
    try:
        text = str(value or '').strip()
        if not text:
            return 0.0
        normalized = text.replace('T', ' ')[:19]
        return datetime.strptime(normalized, '%Y-%m-%d %H:%M:%S').timestamp()
    except Exception:
        return 0.0


def _normalize_task_log_row(log: Dict[str, Any], task_type: str, task_label: str = None) -> Dict[str, Any]:
    normalized = dict(log or {})
    normalized['task_type'] = task_type
    normalized['task_label'] = task_label or TASK_LOG_TYPE_LABELS.get(task_type, task_type)
    normalized.setdefault('object_id', normalized.get('order_id') or normalized.get('item_id') or normalized.get('session_id') or '')
    normalized.setdefault('status', 'failed')
    normalized.setdefault('message', '')
    normalized.setdefault('created_at', normalized.get('updated_at') or '')
    return normalized


def _map_risk_log_to_task_type(log: Dict[str, Any]) -> str:
    event_type = str(log.get('event_type') or '').strip().lower()
    trigger_scene = str(log.get('trigger_scene') or '').strip().lower()
    result_code = str(log.get('result_code') or '').strip().lower()
    text = ' '.join(str(log.get(key) or '') for key in (
        'event_description', 'event_description_display', 'processing_result',
        'processing_result_display', 'error_message', 'error_message_display'
    )).lower()

    if (
        event_type in {'cookie_refresh', 'token_expired'}
        or trigger_scene in {'auto_cookie_refresh', 'manual_cookie_refresh', 'manual_password_refresh', 'manual_qr_refresh', 'qr_login', 'token_refresh'}
        or 'cookie_refresh' in result_code
        or 'token_refresh' in result_code
        or 'cookie刷新' in text
        or 'token刷新' in text
    ):
        return 'cookie_refresh'

    if (
        trigger_scene in {'password_login', 'login_renew', 'session_keepalive'}
        or event_type in {'password_login', 'password_error', 'face_verify', 'sms_verify', 'qr_verify'}
        or 'password_login' in result_code
        or '登录' in text
        or '保活' in text
    ):
        return 'login_renew'

    return 'other_task'


def _normalize_risk_task_status(log: Dict[str, Any]) -> str:
    status = str(log.get('processing_status') or '').strip().lower()
    result_code = str(log.get('result_code') or '').strip().lower()
    combined = ' '.join(str(log.get(key) or '') for key in (
        'processing_result', 'processing_result_display', 'error_message', 'error_message_display'
    )).lower()

    if status == 'success' or 'success' in result_code or '成功' in combined:
        return 'success'
    if status == 'processing':
        return 'processing'
    if 'expired' in result_code or '过期' in combined or 'session_expired' in combined:
        return 'cookie_expired'
    if status == 'failed' or 'failed' in result_code or '失败' in combined or '异常' in combined:
        return 'failed'
    return status or 'failed'


def _risk_log_to_task_log(log: Dict[str, Any]) -> Dict[str, Any]:
    task_type = _map_risk_log_to_task_type(log)
    message_parts = [
        log.get('event_description_display') or log.get('event_description'),
        log.get('processing_result_display') or log.get('processing_result'),
        log.get('error_message_display') or log.get('error_message'),
    ]
    message = ' / '.join(str(part).strip() for part in message_parts if str(part or '').strip())
    return _normalize_task_log_row({
        'id': f"risk-{log.get('id')}",
        'batch_id': log.get('session_id') or log.get('result_code') or f"risk_{log.get('id')}",
        'cookie_id': log.get('cookie_id'),
        'object_id': log.get('session_id') or log.get('result_code') or log.get('event_type'),
        'status': _normalize_risk_task_status(log),
        'message': message or '-',
        'raw_response': log,
        'created_at': log.get('updated_at') or log.get('created_at'),
    }, task_type)


def _load_risk_task_logs(current_user: Dict[str, Any], task_type: str = 'all', cookie_id: str = None,
                         limit: int = 100) -> List[Dict[str, Any]]:
    cookie_ids = _get_task_log_cookie_scope(current_user, cookie_id)
    logs: List[Dict[str, Any]] = []
    for scoped_cookie_id in cookie_ids:
        risk_logs = db_manager.get_risk_control_logs(
            cookie_id=scoped_cookie_id,
            limit=max(20, min(limit, 500)),
            offset=0,
        )
        for risk_log in risk_logs:
            task_log = _risk_log_to_task_log(risk_log)
            if task_type == 'all' or task_log.get('task_type') == task_type:
                logs.append(task_log)
    return logs


@app.get('/api/task-logs')
def get_task_logs(
    task_type: str = 'all',
    cookie_id: str = None,
    limit: int = 100,
    offset: int = 0,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """查询系统日志页的统一任务日志。"""
    try:
        safe_limit = _normalize_task_log_limit(limit)
        safe_offset = _normalize_task_log_offset(offset)
        requested_type = str(task_type or 'all').strip() or 'all'
        if requested_type not in {'all', *TASK_LOG_TYPE_LABELS.keys()}:
            requested_type = 'all'

        scoped_cookie_id = None
        if cookie_id:
            scoped_cookie_id = _ensure_cookie_access(cookie_id, current_user)

        logs: List[Dict[str, Any]] = []

        if requested_type in {'all', 'auto_comment'}:
            logs.extend(
                _normalize_task_log_row(log, 'auto_comment')
                for log in db_manager.get_scheduled_rate_logs(
                    user_id=current_user['user_id'],
                    cookie_id=scoped_cookie_id,
                    limit=safe_limit,
                    offset=0,
                )
            )

        if requested_type in {'all', 'auto_red_flower'}:
            logs.extend(
                _normalize_task_log_row(log, 'auto_red_flower')
                for log in db_manager.get_scheduled_red_flower_logs(
                    user_id=current_user['user_id'],
                    cookie_id=scoped_cookie_id,
                    limit=safe_limit,
                    offset=0,
                )
            )

        generic_types = {'item_polish', 'login_renew', 'cookie_refresh', 'other_task'}
        if requested_type == 'all':
            generic_task_type = None
        elif requested_type in generic_types:
            generic_task_type = requested_type
        else:
            generic_task_type = '__skip__'

        if generic_task_type != '__skip__':
            generic_logs = db_manager.get_scheduled_task_logs(
                user_id=current_user['user_id'],
                cookie_id=scoped_cookie_id,
                task_type=generic_task_type,
                limit=safe_limit,
                offset=0,
            )
            logs.extend(_normalize_task_log_row(log, log.get('task_type') or 'other_task') for log in generic_logs)

        if requested_type in {'all', 'login_renew', 'cookie_refresh', 'other_task'}:
            logs.extend(_load_risk_task_logs(current_user, requested_type, scoped_cookie_id, safe_limit))

        logs.sort(key=_task_log_created_at_sort_value, reverse=True)
        page = logs[safe_offset:safe_offset + safe_limit]
        return {"success": True, "data": page, "total": len(logs)}
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"查询统一任务日志失败: {str(e)}", current_user)
        raise HTTPException(status_code=500, detail=f"查询统一任务日志失败: {str(e)}")


@app.get('/api/auto-comment/logs')
def get_auto_comment_logs(
    cookie_id: str = None,
    limit: int = 100,
    offset: int = 0,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """查询自动评价执行日志。"""
    try:
        if cookie_id:
            cookie_id = _ensure_cookie_access(cookie_id, current_user)
        logs = db_manager.get_scheduled_rate_logs(
            user_id=current_user['user_id'],
            cookie_id=cookie_id,
            limit=limit,
            offset=offset,
        )
        return {"success": True, "data": logs}
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"查询自动评价日志失败: {str(e)}", current_user)
        raise HTTPException(status_code=500, detail=f"查询自动评价日志失败: {str(e)}")


def _find_first_nested_value(payload: Any, keys: List[str]) -> Any:
    """从闲鱼待评价列表项中尽量提取字段。"""
    if isinstance(payload, dict):
        for key in keys:
            if key in payload and payload[key] not in (None, ''):
                return payload[key]
        for value in payload.values():
            found = _find_first_nested_value(value, keys)
            if found not in (None, ''):
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = _find_first_nested_value(value, keys)
            if found not in (None, ''):
                return found
    return None


def _extract_merchant_rate_order_id(item: Dict[str, Any]) -> str:
    return str(_find_first_nested_value(item, [
        'orderId', 'tradeId', 'bizOrderId', 'biz_order_id', 'order_id', 'trade_id'
    ]) or '').strip()


def _extract_merchant_rate_item_meta(item: Dict[str, Any]) -> Dict[str, str]:
    return {
        'item_id': str(_find_first_nested_value(item, ['itemId', 'item_id', 'auctionId', 'auction_id']) or '').strip(),
        'buyer_id': str(_find_first_nested_value(item, ['buyerId', 'buyer_id', 'buyerUserId', 'userId']) or '').strip(),
        'buyer_nick': str(_find_first_nested_value(item, ['buyerNick', 'buyer_nick', 'buyerName', 'nick', 'userNick']) or '').strip(),
    }


@app.post('/api/auto-comment/batch-rate')
async def batch_rate_historical_orders(
    request: AutoCommentBatchRateRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """从闲鱼待评价列表拉取历史订单并批量补评价。"""
    try:
        from utils.rate_service import RateService, fetch_merchant_rate_list

        raw_ids = request.cookie_ids if request.cookie_ids is not None else request.account_ids
        account_ids = list(dict.fromkeys(
            str(account_id or '').strip()
            for account_id in (raw_ids or [])
            if str(account_id or '').strip()
        ))
        if not account_ids:
            raise HTTPException(status_code=400, detail='请选择账号')

        page_size = max(1, min(int(request.page_size or 100), 100))
        batch_id = f"manual_history_rate_{uuid.uuid4()}"
        details = []
        stats = {
            'batch_id': batch_id,
            'total_accounts': len(account_ids),
            'success_accounts': 0,
            'total_pending': 0,
            'total_rated': 0,
            'total_failed': 0,
            'total_skipped': 0,
        }

        for raw_cookie_id in account_ids:
            account_result = {
                'account_id': raw_cookie_id,
                'success': False,
                'rated_count': 0,
                'failed_count': 0,
                'skipped_count': 0,
                'total_pending': 0,
                'message': '',
            }
            try:
                cookie_id = _ensure_cookie_access(raw_cookie_id, current_user)
                account_result['account_id'] = cookie_id

                if not db_manager.get_auto_comment(cookie_id):
                    account_result['message'] = '未开启自动好评'
                    account_result['skipped_count'] += 1
                    stats['total_skipped'] += 1
                    db_manager.add_scheduled_rate_log(
                        batch_id, cookie_id, status='skipped', message='历史补评价跳过：未开启自动好评'
                    )
                    details.append(account_result)
                    continue

                template = db_manager.get_active_comment_template(cookie_id)
                feedback = str((template or {}).get('content') or '').strip()
                if not feedback:
                    account_result['message'] = '未设置激活的好评模板'
                    account_result['skipped_count'] += 1
                    stats['total_skipped'] += 1
                    db_manager.add_scheduled_rate_log(
                        batch_id, cookie_id, status='missing_template', message='历史补评价跳过：未设置激活的好评模板'
                    )
                    details.append(account_result)
                    continue

                cookie_string = db_manager.get_cookie(cookie_id)
                if not cookie_string:
                    account_result['message'] = '账号 Cookie 为空或不存在'
                    account_result['failed_count'] += 1
                    stats['total_failed'] += 1
                    db_manager.add_scheduled_rate_log(
                        batch_id, cookie_id, status='cookie_expired', message='历史补评价失败：账号 Cookie 为空或不存在'
                    )
                    details.append(account_result)
                    continue

                list_result = await fetch_merchant_rate_list(
                    cookie_string=cookie_string,
                    account_id=cookie_id,
                    page=1,
                    page_size=page_size,
                    max_retries=3,
                )
                if not list_result.get('success'):
                    status = 'cookie_expired' if list_result.get('session_expired') else 'failed'
                    message = f"获取待评价列表失败: {list_result.get('message') or '未知错误'}"
                    account_result['message'] = message
                    account_result['failed_count'] += 1
                    stats['total_failed'] += 1
                    db_manager.add_scheduled_rate_log(
                        batch_id=batch_id,
                        cookie_id=cookie_id,
                        status=status,
                        message=message,
                        raw_response=list_result.get('raw') or list_result,
                    )
                    details.append(account_result)
                    continue

                pending_items = list_result.get('items') or []
                if not isinstance(pending_items, list):
                    pending_items = []
                account_result['total_pending'] = len(pending_items)
                stats['total_pending'] += len(pending_items)

                if not pending_items:
                    account_result['success'] = True
                    account_result['message'] = '没有待评价订单'
                    stats['success_accounts'] += 1
                    db_manager.add_scheduled_rate_log(
                        batch_id, cookie_id, status='skipped', message='历史补评价：没有待评价订单'
                    )
                    details.append(account_result)
                    continue

                current_cookie = str(list_result.get('cookies_str') or cookie_string)
                for item in pending_items:
                    meta = _extract_merchant_rate_item_meta(item if isinstance(item, dict) else {})
                    order_id = _extract_merchant_rate_order_id(item if isinstance(item, dict) else {})
                    if not order_id:
                        account_result['failed_count'] += 1
                        stats['total_failed'] += 1
                        db_manager.add_scheduled_rate_log(
                            batch_id=batch_id,
                            cookie_id=cookie_id,
                            item_id=meta.get('item_id') or None,
                            buyer_id=meta.get('buyer_id') or None,
                            buyer_nick=meta.get('buyer_nick') or None,
                            comment=feedback,
                            status='failed',
                            message='待评价列表项缺少订单号',
                            raw_response=item,
                        )
                        continue

                    rate_service = RateService(current_cookie, account_id=cookie_id)
                    rate_result = await rate_service.rate_buyer(order_id, feedback=feedback)
                    if rate_service.cookie_string and rate_service.cookie_string != current_cookie:
                        current_cookie = rate_service.cookie_string

                    status = 'already_rated' if rate_result.get('already_rated') else (
                        'success' if rate_result.get('success') else ('cookie_expired' if rate_result.get('session_expired') else 'failed')
                    )
                    message = str(rate_result.get('message') or '')
                    db_manager.add_scheduled_rate_log(
                        batch_id=batch_id,
                        cookie_id=cookie_id,
                        order_id=order_id,
                        item_id=meta.get('item_id') or None,
                        buyer_id=meta.get('buyer_id') or None,
                        buyer_nick=meta.get('buyer_nick') or None,
                        comment=feedback,
                        status=status,
                        message=message,
                        raw_response=rate_result.get('raw') or rate_result,
                    )

                    if rate_result.get('success'):
                        account_result['rated_count'] += 1
                        stats['total_rated'] += 1
                        db_manager.mark_order_rated(order_id, True)
                        from utils.rate_followup import send_rate_thanks
                        await send_rate_thanks(cookie_id, order_id)
                    else:
                        account_result['failed_count'] += 1
                        stats['total_failed'] += 1
                        db_manager.mark_order_rated(order_id, False, message)

                    await asyncio.sleep(1)

                account_result['success'] = True
                account_result['message'] = (
                    f"评价完成: 成功 {account_result['rated_count']} 笔，"
                    f"失败 {account_result['failed_count']} 笔"
                )
                stats['success_accounts'] += 1
                details.append(account_result)
            except HTTPException as exc:
                account_result['message'] = str(exc.detail or '账号无权限或不存在')
                account_result['failed_count'] += 1
                stats['total_failed'] += 1
                details.append(account_result)
            except Exception as exc:
                logger.error(f"[历史补评价] 账号 {raw_cookie_id} 处理异常: {exc}")
                account_result['message'] = f"处理异常: {str(exc)}"
                account_result['failed_count'] += 1
                stats['total_failed'] += 1
                try:
                    db_manager.add_scheduled_rate_log(
                        batch_id, raw_cookie_id, status='failed', message=account_result['message']
                    )
                except Exception:
                    pass
                details.append(account_result)

        message = (
            f"历史补评价完成: {stats['success_accounts']}/{stats['total_accounts']} 个账号处理成功，"
            f"共评价 {stats['total_rated']} 笔，失败 {stats['total_failed']} 笔"
        )
        log_with_user('info', message, current_user)
        return {
            'success': True,
            'message': message,
            'data': {
                **stats,
                'details': details,
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"历史补评价失败: {str(e)}", current_user)
        raise HTTPException(status_code=500, detail=f"历史补评价失败: {str(e)}")


@app.post('/api/orders/{order_id}/comment')
async def comment_order_once(
    order_id: str,
    request: AutoCommentOrderRequest = AutoCommentOrderRequest(),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """手动对指定订单执行一次买家好评。"""
    try:
        order = db_manager.get_order_by_id(order_id)
        if not order:
            raise HTTPException(status_code=404, detail='订单不存在')

        cookie_id = str(request.cookie_id or order.get('cookie_id') or '').strip()
        cookie_id = _ensure_cookie_access(cookie_id, current_user)
        if order.get('cookie_id') and order.get('cookie_id') != cookie_id:
            raise HTTPException(status_code=403, detail='订单不属于该账号')

        from auto_rate_task import rate_order_once

        result = await rate_order_once(
            cookie_id=cookie_id,
            order_id=order_id,
            comment=request.comment,
            batch_id=f"manual_{uuid.uuid4()}",
            source='manual',
        )
        log_with_user('info', f"手动评价订单: order_id={order_id}, cookie_id={cookie_id}, result={result}", current_user)
        return {"success": bool(result.get('success')), "data": result, "message": result.get('message')}
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"手动评价订单失败: order_id={order_id}, error={str(e)}", current_user)
        raise HTTPException(status_code=500, detail=f"手动评价订单失败: {str(e)}")


@app.post('/api/auto-comment/run-once')
async def run_auto_comment_once(
    request: AutoCommentOrderRequest = AutoCommentOrderRequest(),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """手动触发一轮当前用户范围内的自动补评价。"""
    try:
        from auto_rate_task import rate_order_once

        user_cookies = db_manager.get_all_cookies(current_user['user_id'])
        target_cookie_ids = [request.cookie_id] if request.cookie_id else list(user_cookies.keys())
        batch_id = f"manual_batch_{uuid.uuid4()}"
        results = []
        stats = {"batch_id": batch_id, "accounts": 0, "orders": 0, "success": 0, "failed": 0, "skipped": 0}

        for raw_cookie_id in target_cookie_ids:
            cookie_id = _ensure_cookie_access(raw_cookie_id, current_user)
            if not db_manager.get_auto_comment(cookie_id):
                continue
            stats['accounts'] += 1
            template = db_manager.get_active_comment_template(cookie_id)
            if not template or not str(template.get('content') or '').strip():
                stats['skipped'] += 1
                continue
            orders = db_manager.get_pending_auto_comment_orders(cookie_id, limit=5, days=10, cooldown_minutes=0)
            for order in orders:
                stats['orders'] += 1
                result = await rate_order_once(
                    cookie_id=cookie_id,
                    order_id=order.get('order_id'),
                    comment=request.comment or str(template.get('content') or '').strip(),
                    batch_id=batch_id,
                    source='manual_batch',
                )
                results.append(result)
                if result.get('success'):
                    stats['success'] += 1
                elif result.get('status') in {'skipped', 'missing_template', 'already_rated'}:
                    stats['skipped'] += 1
                else:
                    stats['failed'] += 1
                await asyncio.sleep(1)

        return {"success": True, "data": {"stats": stats, "results": results}}
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"手动触发自动补评价失败: {str(e)}", current_user)
        raise HTTPException(status_code=500, detail=f"手动触发自动补评价失败: {str(e)}")


@app.get('/api/auto-red-flower/logs')
def get_auto_red_flower_logs(
    cookie_id: str = None,
    limit: int = 100,
    offset: int = 0,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """查询求小红花执行日志。"""
    try:
        if cookie_id:
            cookie_id = _ensure_cookie_access(cookie_id, current_user)
        logs = db_manager.get_scheduled_red_flower_logs(
            user_id=current_user['user_id'],
            cookie_id=cookie_id,
            limit=limit,
            offset=offset,
        )
        return {"success": True, "data": logs}
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"查询求小红花日志失败: {str(e)}", current_user)
        raise HTTPException(status_code=500, detail=f"查询求小红花日志失败: {str(e)}")


@app.post('/api/orders/{order_id}/red-flower')
async def request_order_red_flower_once(
    order_id: str,
    request: RedFlowerOrderRequest = RedFlowerOrderRequest(),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """手动对指定订单执行一次求小红花。"""
    try:
        order = db_manager.get_order_by_id(order_id)
        if not order:
            raise HTTPException(status_code=404, detail='订单不存在')

        cookie_id = str(request.cookie_id or order.get('cookie_id') or '').strip()
        cookie_id = _ensure_cookie_access(cookie_id, current_user)
        if order.get('cookie_id') and order.get('cookie_id') != cookie_id:
            raise HTTPException(status_code=403, detail='订单不属于该账号')

        from auto_red_flower_task import request_red_flower_once

        result = await request_red_flower_once(
            cookie_id=cookie_id,
            order_id=order_id,
            batch_id=f"manual_red_flower_{uuid.uuid4()}",
            source='manual',
        )
        log_with_user('info', f"手动求小红花: order_id={order_id}, cookie_id={cookie_id}, result={result}", current_user)
        return {"success": bool(result.get('success')), "data": result, "message": result.get('message')}
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"手动求小红花失败: order_id={order_id}, error={str(e)}", current_user)
        raise HTTPException(status_code=500, detail=f"手动求小红花失败: {str(e)}")


@app.post('/api/auto-red-flower/run-once')
async def run_auto_red_flower_once(
    request: RedFlowerOrderRequest = RedFlowerOrderRequest(),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """手动触发一轮当前用户范围内的自动求小红花。"""
    try:
        from auto_red_flower_task import request_red_flower_once

        user_cookies = db_manager.get_all_cookies(current_user['user_id'])
        target_cookie_ids = [request.cookie_id] if request.cookie_id else list(user_cookies.keys())
        batch_id = f"manual_red_flower_batch_{uuid.uuid4()}"
        results = []
        stats = {"batch_id": batch_id, "accounts": 0, "orders": 0, "success": 0, "failed": 0, "skipped": 0}

        for raw_cookie_id in target_cookie_ids:
            cookie_id = _ensure_cookie_access(raw_cookie_id, current_user)
            if not db_manager.get_auto_red_flower(cookie_id):
                continue
            stats['accounts'] += 1
            orders = db_manager.get_pending_red_flower_orders(cookie_id, limit=5, days=10, cooldown_minutes=0)
            for order in orders:
                stats['orders'] += 1
                result = await request_red_flower_once(
                    cookie_id=cookie_id,
                    order_id=order.get('order_id'),
                    batch_id=batch_id,
                    source='manual_batch',
                )
                results.append(result)
                if result.get('success'):
                    stats['success'] += 1
                elif result.get('status') in {'skipped', 'already_red_flower'}:
                    stats['skipped'] += 1
                else:
                    stats['failed'] += 1
                await asyncio.sleep(1)

        return {"success": True, "data": {"stats": stats, "results": results}}
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"手动触发自动求小红花失败: {str(e)}", current_user)
        raise HTTPException(status_code=500, detail=f"手动触发自动求小红花失败: {str(e)}")


@app.get('/api/orders/stream')
def stream_user_orders(current_user: Dict[str, Any] = Depends(get_current_user)):
    """订单实时事件流，仅在订单页激活时使用。"""
    user_id = current_user['user_id']
    subscriber = order_event_hub.subscribe(user_id)

    def event_generator():
        try:
            yield format_sse_event('stream.ready', {'type': 'stream.ready', 'timestamp': int(time.time() * 1000)})
            while True:
                try:
                    event = subscriber.get(timeout=25)
                    yield format_sse_event(event.get('type', 'message'), event)
                except queue.Empty:
                    yield format_sse_event('ping', {'type': 'ping', 'timestamp': int(time.time() * 1000)})
        finally:
            order_event_hub.unsubscribe(user_id, subscriber)

    return StreamingResponse(
        event_generator(),
        media_type='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'X-Accel-Buffering': 'no',
        }
    )


@app.post('/api/chat/connect/{cid}')
async def connect_chat_account(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """连接账号监听，供在线客服显式连接按钮使用。"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail='CookieManager 未就绪')
    try:
        cid = _ensure_cookie_access(cid, current_user)
        user_cookies = _get_user_cookies_map(current_user)
        cookie_value = user_cookies.get(cid) or db_manager.get_cookie(cid)
        if not cookie_value:
            raise HTTPException(status_code=400, detail='账号Cookie不存在')

        manager = cookie_manager.manager
        is_enabled = manager.get_cookie_status(cid)
        task = getattr(manager, 'tasks', {}).get(cid)
        if not is_enabled:
            manager.update_cookie_status(cid, True)
        elif not task or task.done():
            manager.add_cookie(cid, cookie_value, user_id=current_user.get('user_id'))

        return {
            'success': True,
            'message': '连接已启动',
            'cookie_id': cid,
            'runtime_status': _build_live_runtime_status(cid),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"在线客服连接账号失败: {cid} - {mask_sensitive_text(e)}")
        raise HTTPException(status_code=400, detail=safe_client_error('连接账号失败，请稍后重试'))


@app.post('/api/chat/disconnect/{cid}')
async def disconnect_chat_account(cid: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """断开账号监听，供在线客服显式断开按钮使用。"""
    if cookie_manager.manager is None:
        raise HTTPException(status_code=500, detail='CookieManager 未就绪')
    try:
        cid = _ensure_cookie_access(cid, current_user)
        cookie_manager.manager.update_cookie_status(cid, False)
        return {
            'success': True,
            'message': '已断开连接',
            'cookie_id': cid,
            'runtime_status': _build_live_runtime_status(cid),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"在线客服断开账号失败: {cid} - {mask_sensitive_text(e)}")
        raise HTTPException(status_code=400, detail=safe_client_error('断开账号失败，请稍后重试'))


@app.get('/api/chat/sessions')
async def get_chat_sessions(
    cookie_id: str = None,
    include_order_fallback: bool = True,
    limit: int = 100,
    cursor: Optional[int] = None,
    remote: bool = True,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('messages:read')),
):
    """获取指定账号的会话列表，优先直连IM，失败时回退本地缓存。"""
    try:
        if not cookie_id:
            raise HTTPException(status_code=400, detail="缺少 cookie_id 参数")
        cookie_id = _ensure_cookie_access(cookie_id, current_user)
        normalized_limit = max(1, min(int(limit or 100), 200))
        runtime_status = _build_live_runtime_status(cookie_id)
        remote_sessions: List[Dict[str, Any]] = []
        remote_error = None
        has_more = False
        next_cursor = None
        source = 'local_cache'

        cooldown_until = CHAT_SESSION_REMOTE_COOLDOWN.get(cookie_id, 0)
        cooldown_remaining = max(0, int(cooldown_until - time.time()))
        # 缓存读在冷却期也要试：缓存里带着 has_more / next_cursor，
        # 冷却期直接想「干脆别读缓存」会让翻页请求拿到空列表，用户点加载更多没反应。
        cached_page = _chat_session_cache_get(cookie_id, normalized_limit, cursor) if remote else None

        if remote and cached_page is not None:
            # 命中缓存：整段跳过平台请求，行为与一次真实成功完全一致。
            # 冷却期也走这里 —— 缓存是上一次成功的结果，比空列表有用得多
            # （翻页请求丢了 next_cursor 会让「加载更多」直接失灵）。
            remote_sessions = cached_page.get('sessions') or []
            source = cached_page.get('source') or 'remote_im'
            has_more = bool(cached_page.get('has_more'))
            next_cursor = cached_page.get('next_cursor')
            logger.debug(
                f"会话远端缓存命中: cookie_id={cookie_id}, limit={normalized_limit}, "
                f"条数={len(remote_sessions)}"
            )
            if cooldown_remaining > 0:
                remote_error = f'平台会话接口流控冷却中，约 {cooldown_remaining} 秒后自动重试'
            else:
                remote_error = None
        elif remote and cooldown_remaining > 0:
            remote_error = f'平台会话接口流控冷却中，约 {cooldown_remaining} 秒后自动重试'
        elif remote:
            live_instance = _get_chat_live_instance(cookie_id)
            if live_instance:
                owner_user_id = _clean_goofish_id(getattr(live_instance, 'myid', None))
                page_cursor = cursor
                seen_chat_ids = set()
                seen_cursors = set()
                # 平台单页最多 100 条。客户端要 200 条时不能只取第一页再把
                # has_more=true 丢掉，否则历史会话会静默缺失。
                #
                # 🔴 但必须设页数上限：`_run_live_instance_on_manager_loop` 单次超时 40 秒，
                # 而 `list_newest_conversations` 内部对 400600001 还会自己重试 3 次，
                # 无限翻页等于让一个前端请求能把事件循环拖几十分钟 —— 与限流目的相反。
                # 前端实际只用 100/200，2~3 页足够，这里硬顶 4 页。
                max_pages = max(1, min(4, (normalized_limit + 99) // 100 + 1))
                for _page_no in range(max_pages):
                    if len(remote_sessions) >= normalized_limit:
                        break
                    try:
                        body = await _run_live_instance_on_manager_loop(
                            cookie_id,
                            lambda page_cursor=page_cursor: live_instance.list_newest_conversations(
                                start_timestamp=page_cursor,
                                # 避免超取后截断结果，却跳过未返回的会话。
                                limit=min(normalized_limit - len(remote_sessions), 100),
                            ),
                            timeout=40,
                        )
                    except HTTPException as remote_exc:
                        detail_text = str(remote_exc.detail)
                        if '频繁' in detail_text or '400600001' in detail_text:
                            _cool_down_chat_remote(cookie_id)
                        if not remote_sessions:
                            remote_error = detail_text
                        else:
                            remote_error = '会话只加载了一部分，请刷新重试'
                            logger.warning(
                                f"直连IM会话翻页中断: cookie_id={cookie_id}, "
                                f"已取={len(remote_sessions)}, error={mask_sensitive_text(remote_exc)}"
                            )
                        break
                    except Exception as remote_exc:
                        if not remote_sessions:
                            remote_error = safe_client_error('直连IM会话拉取失败，已使用本地缓存')
                        else:
                            remote_error = '会话只加载了一部分，请刷新重试'
                        logger.warning(f"直连IM会话拉取失败: cookie_id={cookie_id}, error={mask_sensitive_text(remote_exc)}")
                        break

                    if isinstance(body, dict) and (body.get('reason') or body.get('code')) and not body.get('userConvs'):
                        error_code = str(body.get('code') or '')
                        if error_code == '400600001':
                            cooldown_seconds = _cool_down_chat_remote(cookie_id)
                            remote_error = (
                                f'请求过于频繁，已暂停远端会话刷新 '
                                f'{cooldown_seconds} 秒'
                            )
                        else:
                            remote_error = body.get('reason') or body.get('developerMessage') or error_code
                        break

                    page_sessions = []
                    for item in (body.get('userConvs', []) if isinstance(body, dict) else []):
                        session = _normalize_remote_conversation_session(item, owner_user_id=owner_user_id)
                        if not session:
                            continue
                        chat_id = str(session.get('chat_id') or '')
                        if chat_id and chat_id not in seen_chat_ids:
                            seen_chat_ids.add(chat_id)
                            page_sessions.append(session)
                    remote_sessions.extend(page_sessions)
                    source = 'remote_im'
                    remote_error = None
                    # ⚠️ 这里**不能**重置退避计数。翻页是一个多页请求，第一页成功
                    # 不代表整个请求成功：如果第 2 页才 400600001，在这里 pop 掉
                    # failures 会让「重试 → 第 1 页又成功 → 又 pop → 第 2 页又失败」
                    # 每轮都从 5 分钟起步，10/20/30 分钟退避永远到不了。
                    # 重置放到整个翻页循环成功之后（见循环结束处）。

                    raw_has_more = body.get('hasMore') if isinstance(body, dict) else False
                    has_more = raw_has_more if isinstance(raw_has_more, bool) else raw_has_more == 1
                    next_cursor = body.get('nextCursor') if isinstance(body, dict) else None
                    if (
                        not has_more
                        or next_cursor in (None, '')
                        or next_cursor == page_cursor
                        or next_cursor in seen_cursors
                        or not page_sessions
                    ):
                        break
                    seen_cursors.add(next_cursor)
                    page_cursor = next_cursor

                # 只有在「真的拿到数据且没报错」时才缓存，失败/部分成功一律不缓存。
                # 分页结果也按自己的 cursor 缓存：冷却期内点「加载更多」如果没有缓存，
                # 只会拿到空列表 + has_more=False，按钮直接消失。
                if remote_sessions and source == 'remote_im' and not remote_error:
                    _chat_session_cache_put(
                        cookie_id,
                        normalized_limit,
                        cursor,
                        {
                            'sessions': remote_sessions,
                            'source': source,
                            'has_more': has_more,
                            'next_cursor': next_cursor,
                        },
                    )
                    # 整个翻页循环跑完且无报错，才认定「这一轮真的通了」→ 清零退避。
                    # 放在循环内会让第 2 页的 400600001 把计数打回 1，退避永远 5 分钟起步。
                    CHAT_SESSION_REMOTE_COOLDOWN.pop(cookie_id, None)
                    CHAT_SESSION_REMOTE_FAILURES.pop(cookie_id, None)
            else:
                remote_error = '账号未连接，请先连接'

        if cursor is not None:
            sessions = remote_sessions
        else:
            local_sessions = db_manager.get_chat_sessions(cookie_id, limit=min(normalized_limit, 200))
            logger.info(
                f"获取聊天会话列表: cookie_id={cookie_id}, remote_sessions={len(remote_sessions)}, "
                f"local_sessions={len(local_sessions)}, include_order_fallback={include_order_fallback}, limit={normalized_limit}"
            )
            fallback_sessions = []
            if include_order_fallback:
                fallback_sessions = _build_chat_sessions_from_recent_orders(cookie_id, limit=min(max(normalized_limit, 50), 300))
            sessions = _merge_chat_session_sources(
                remote_sessions,
                local_sessions,
                fallback_sessions,
                limit=min(max(normalized_limit, 50), 300),
            )

        sessions = _annotate_chat_sessions(cookie_id, sessions)
        sessions = await _enrich_chat_sessions(cookie_id, sessions, limit=min(max(normalized_limit, 20), 30))
        return {
            'success': True,
            'sessions': sessions,
            'source': source,
            'remote_error': remote_error,
            'has_more': has_more,
            'next_cursor': next_cursor,
            'runtime_status': runtime_status,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取会话列表失败: {mask_sensitive_text(e)}")
        raise HTTPException(status_code=500, detail="获取会话列表失败")


@app.get('/api/chat/blacklist-status')
async def get_chat_blacklist_status(
    cookie_id: str,
    buyer_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """查询在线客服当前买家是否命中个人黑名单。"""
    try:
        cookie_id = _ensure_cookie_access(cookie_id, current_user)
        normalized_buyer_id = str(buyer_id or '').strip()
        if not normalized_buyer_id:
            raise HTTPException(status_code=400, detail='缺少买家ID')
        status_payload = _build_chat_blacklist_status(current_user['user_id'], normalized_buyer_id, cookie_id)
        return {'success': True, 'data': status_payload}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"查询客服黑名单状态失败: {mask_sensitive_text(e)}")
        raise HTTPException(status_code=500, detail='查询客服黑名单状态失败')


@app.post('/api/chat/blacklist-toggle')
async def toggle_chat_blacklist(
    req: ChatBlacklistToggleRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """在线客服一键加入/解除当前账号维度的个人黑名单。"""
    try:
        cookie_id = _ensure_cookie_access(req.cookie_id, current_user)
        buyer_id = str(req.buyer_id or '').strip()
        if not buyer_id:
            raise HTTPException(status_code=400, detail='缺少买家ID')

        action = str(req.action or '').strip().lower()
        if action not in {'block', 'unblock'}:
            raise HTTPException(status_code=400, detail='无效操作')

        user_id = current_user['user_id']
        exact_record = _find_exact_account_blacklist_record(user_id, buyer_id, cookie_id)

        if action == 'block':
            if exact_record:
                if not exact_record.get('is_enabled'):
                    blacklist_service.toggle_personal(int(exact_record['id']), user_id, True)
                message = '已加入当前账号黑名单'
            else:
                reason = str(req.reason or '').strip() or '在线客服手动拉黑'
                result = blacklist_service.create_personal(
                    user_id=user_id,
                    buyer_ids=[buyer_id],
                    cookie_id=cookie_id,
                    buyer_nick=str(req.buyer_nick or '').strip(),
                    reason=reason,
                    is_enabled=True,
                )
                if int(result.get('created') or 0) <= 0 and int(result.get('skipped') or 0) <= 0:
                    raise HTTPException(status_code=500, detail='加入黑名单失败')
                message = '已加入当前账号黑名单'
            log_with_user('info', f"客服会话拉黑买家: cookie_id={cookie_id}, buyer_id={buyer_id}", current_user)
        else:
            if not exact_record:
                status_payload = _build_chat_blacklist_status(user_id, buyer_id, cookie_id)
                scope_label = {'item': '商品级', 'account': '账号级', 'user': '用户级'}.get(status_payload.get('scope'), '其他范围')
                return {
                    'success': False,
                    'message': f'未找到当前账号级黑名单记录；如仍显示已拉黑，可能命中{scope_label}黑名单，请到黑名单管理解除',
                    'data': status_payload,
                }
            blacklist_service.toggle_personal(int(exact_record['id']), user_id, False)
            message = '已解除当前账号黑名单'
            log_with_user('info', f"客服会话解除拉黑买家: cookie_id={cookie_id}, buyer_id={buyer_id}, record_id={exact_record.get('id')}", current_user)

        status_payload = _build_chat_blacklist_status(user_id, buyer_id, cookie_id)
        return {'success': True, 'message': message, 'data': status_payload}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"客服黑名单操作失败: {mask_sensitive_text(e)}")
        raise HTTPException(status_code=500, detail='客服黑名单操作失败')


@app.post('/api/chat/avatars')
async def get_chat_avatar_infos(
    req: ChatAvatarBatchRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """批量补全在线客服会话头像与真实昵称，供前端后台懒加载使用。"""
    try:
        cookie_id = _ensure_cookie_access(req.cookie_id, current_user)
        live_instance = _get_chat_live_instance(cookie_id)
        users: Dict[str, Dict[str, Any]] = {}
        seen_session_ids = set()

        for query in list(req.queries or [])[:30]:
            session_id = _clean_goofish_id(query.chat_id)
            if not session_id or session_id in seen_session_ids:
                continue
            seen_session_ids.add(session_id)

            try:
                session_type = int(query.session_type or 1)
            except (TypeError, ValueError):
                session_type = 1

            sender_id = _clean_goofish_id(query.sender_id or query.buyer_id)
            fallback_name = query.buyer_name if _is_valid_chat_display_name(query.buyer_name) else query.sender_name
            info = await _fetch_chat_user_info_enrichment(
                cookie_id,
                session_id,
                session_type=session_type,
                live_instance=live_instance,
                fallback_name=fallback_name,
                sender_id=sender_id,
                message_id=query.message_id or None,
            )
            if not info:
                continue

            users[session_id] = {
                'chat_id': session_id,
                'avatar': info.get('avatar') or '',
                'fish_nick': info.get('fish_nick') or '',
                'buyer_name_resolved': info.get('buyer_name_resolved') or info.get('fish_nick') or '',
                'sender_id': info.get('sender_id') or sender_id,
            }

        return {
            'success': True,
            'users': users,
            'count': len(users),
            'queried': len(seen_session_ids),
            'runtime_status': _build_live_runtime_status(cookie_id),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"批量查询客服头像失败: {mask_sensitive_text(e)}")
        raise HTTPException(status_code=500, detail="批量查询客服头像失败")


@app.get('/api/chat/messages')
async def get_chat_messages(
    cookie_id: str = None,
    chat_id: str = None,
    limit: int = 50,
    before_id: int = None,
    cursor: Optional[int] = None,
    remote: bool = True,
    item_id: Optional[str] = None,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """获取指定会话消息，优先直连IM分页，失败时回退本地DB。"""
    try:
        if not cookie_id or not chat_id:
            raise HTTPException(status_code=400, detail="缺少 cookie_id 或 chat_id 参数")
        cookie_id = _ensure_cookie_access(cookie_id, current_user)
        normalized_limit = max(1, min(int(limit or 50), 100))
        normalized_chat_id = _clean_goofish_id(chat_id)
        remote_error = None

        if remote and before_id is None:
            live_instance = _get_chat_live_instance(cookie_id)
            if live_instance:
                owner_user_id = _clean_goofish_id(getattr(live_instance, 'myid', None))
                try:
                    body = await _run_live_instance_on_manager_loop(
                        cookie_id,
                        lambda: live_instance.list_conversation_messages_page(
                            normalized_chat_id,
                            start_timestamp=cursor,
                            limit=normalized_limit,
                        ),
                        timeout=40,
                    )
                    if isinstance(body, dict) and (body.get('reason') or body.get('code')) and not body.get('userMessageModels'):
                        remote_error = body.get('reason') or body.get('developerMessage') or body.get('code')
                    else:
                        messages = _normalize_remote_messages_page(
                            body if isinstance(body, dict) else {},
                            cookie_id=cookie_id,
                            chat_id=normalized_chat_id,
                            owner_user_id=owner_user_id,
                            fallback_item_id=item_id,
                        )
                        raw_has_more = body.get('hasMore') if isinstance(body, dict) else False
                        has_more = raw_has_more if isinstance(raw_has_more, bool) else raw_has_more == 1
                        return {
                            'success': True,
                            'messages': messages,
                            'source': 'remote_im',
                            'remote_error': None,
                            'has_more': has_more,
                            'next_cursor': body.get('nextCursor') if isinstance(body, dict) else None,
                        }
                except HTTPException as remote_exc:
                    remote_error = str(remote_exc.detail)
                except Exception as remote_exc:
                    remote_error = safe_client_error('直连IM消息拉取失败，已使用本地缓存')
                    logger.warning(f"直连IM消息拉取失败: cookie_id={cookie_id}, chat_id={normalized_chat_id}, error={mask_sensitive_text(remote_exc)}")
            else:
                remote_error = '账号未连接，请先连接'

        messages = db_manager.get_chat_messages(cookie_id, normalized_chat_id, limit=normalized_limit, before_id=before_id)
        return {
            'success': True,
            'messages': messages,
            'source': 'local_cache',
            'remote_error': remote_error,
            'has_more': bool(messages) and len(messages) >= normalized_limit,
            'next_cursor': None,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取聊天消息失败: {mask_sensitive_text(e)}")
        raise HTTPException(status_code=500, detail="获取聊天消息失败")


class AiManualPauseConfigIn(BaseModel):
    enabled: bool = False
    minutes: int = Field(default=10,ge=1,le=1440)


class ChatAiPauseIn(BaseModel):
    cookie_id: str
    chat_id: str
    buyer_id: str = ''
    item_id: str = ''
    minutes: int = Field(default=10,ge=1,le=1440)
    resume: bool = False


@app.get('/cookies/{cid}/ai-manual-pause')
def get_ai_manual_pause_config(cid:str,current_user:Dict[str,Any]=Depends(get_current_user)):
    from utils.ai_pause import AIPauseStore
    cid = _ensure_cookie_access(cid,current_user)
    return AIPauseStore(db_manager).config(cid)


@app.put('/cookies/{cid}/ai-manual-pause')
def set_ai_manual_pause_config(cid:str,request:AiManualPauseConfigIn,current_user:Dict[str,Any]=Depends(get_current_user)):
    from utils.ai_pause import AIPauseStore
    cid = _ensure_cookie_access(cid,current_user)
    AIPauseStore(db_manager).set_config(cid,request.enabled,request.minutes)
    return {'success':True}


@app.get('/api/chat/ai-pause')
def get_chat_ai_pause(cookie_id:str,chat_id:str,buyer_id:str='',item_id:str='',current_user:Dict[str,Any]=Depends(get_current_user)):
    from utils.ai_pause import AIPauseStore
    cookie_id = _ensure_cookie_access(cookie_id,current_user)
    store = AIPauseStore(db_manager)
    context = store.context(cookie_id,chat_id,buyer_id,item_id)
    overall_remaining = 0
    try:
        from XianyuAutoAsync import pause_manager
        overall_remaining = pause_manager.get_remaining_pause_time(chat_id,cookie_id)
    except ImportError:
        pass
    return {'remaining_seconds':store.remaining(cookie_id,*context) if context else 0,
            'all_reply_pause_remaining':overall_remaining,
            'buyer_id':context[0] if context else '', 'item_id':context[1] if context else ''}


@app.post('/api/chat/ai-pause')
def set_chat_ai_pause(request:ChatAiPauseIn,current_user:Dict[str,Any]=Depends(get_current_user)):
    from utils.ai_pause import AIPauseStore
    cookie_id = _ensure_cookie_access(request.cookie_id,current_user)
    store = AIPauseStore(db_manager)
    context = store.context(cookie_id,request.chat_id,request.buyer_id,request.item_id)
    if not context:
        raise HTTPException(status_code=400,detail='该会话尚无明确的买家和商品信息')
    if request.resume:
        store.resume(cookie_id,*context)
    else:
        store.pause(cookie_id,*context,request.minutes)
    return {'success':True,'remaining_seconds':store.remaining(cookie_id,*context)}


@app.post('/api/chat/send')
async def chat_send_message(
    req: ChatSendRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """在线客服发送消息"""
    try:
        cookie_id = _ensure_cookie_access(req.cookie_id, current_user)

        from XianyuAutoAsync import XianyuLive, ConnectionState
        live_instance = XianyuLive.get_instance(cookie_id)
        if not live_instance:
            raise HTTPException(status_code=400, detail="账号未启动")
        if live_instance.connection_state != ConnectionState.CONNECTED:
            raise HTTPException(status_code=400, detail="账号WebSocket未连接")
        if not live_instance.ws:
            raise HTTPException(status_code=400, detail="WebSocket连接未就绪")

        item_id_for_blacklist = None
        try:
            recent_order = db_manager.get_recent_order_by_sid(req.chat_id, cookie_id, minutes=60)
            if recent_order and str(recent_order.get('buyer_id') or '') == str(req.to_user_id or ''):
                item_id_for_blacklist = recent_order.get('item_id')
        except Exception:
            item_id_for_blacklist = None

        blacklist_hit = _get_blacklist_block_by_cookie(cookie_id, req.to_user_id, item_id_for_blacklist)
        if blacklist_hit:
            block_message = _format_blacklist_block_message(blacklist_hit)
            logger.warning(f"客服发送消息被黑名单拦截: cookie_id={cookie_id}, buyer_id={req.to_user_id}, scope={blacklist_hit.get('scope')}")
            return {'success': False, 'blocked': True, 'message': block_message, 'blacklist': blacklist_hit}

        await _run_live_instance_on_manager_loop(
            cookie_id,
            lambda: live_instance.send_msg(
                live_instance.ws, req.chat_id, req.to_user_id, req.message
            ),
            timeout=15,
        )

        try:
            from XianyuAutoAsync import pause_manager
            pause_manager.pause_after_manual_reply(req.chat_id,cookie_id,buyer_id=req.to_user_id)
        except Exception:
            logger.warning('手动发送完成，但暂停状态未更新')

        # 闲鱼通过 sendByReceiverScope 发出的消息，WebSocket 不会以"自己发出"形式
        # 稳定回推给同一连接，导致前端在线客服看不到自己刚发的消息。这里仿照
        # XianyuAutoAsync.py 手动发出分支，主动落库 + publish 一次；并 mark
        # 去重标记，避免闲鱼真的回推时再重复一条。
        try:
            from chat_event_hub import publish_chat_message, self_send_dedup
            myid = getattr(live_instance, 'myid', None) or ''
            sender_name = cookie_id
            try:
                detail = db_manager.get_cookie_details(cookie_id) or {}
                sender_name = detail.get('remark') or detail.get('username') or cookie_id
            except Exception:
                pass

            _msg_id_db = db_manager.save_chat_message(
                cookie_id=cookie_id, chat_id=req.chat_id,
                sender_id=str(myid), sender_name=str(sender_name),
                content=req.message, content_type=1,
                image_url=None, item_id=None,
                direction=1, reply_source='手动',
                media_url=None, link_url=None, extra_json=None,
            )
            publish_chat_message(cookie_id, {
                'msg_id': _msg_id_db, 'chat_id': req.chat_id,
                'sender_id': str(myid), 'sender_name': str(sender_name),
                'content': req.message, 'content_type': 1,
                'image_url': None,
                'item_id': None, 'direction': 1, 'reply_source': '手动',
                'media_url': None, 'link_url': None, 'extra_json': None,
            })
            self_send_dedup.mark(cookie_id, req.chat_id, str(myid), req.message)
        except Exception as e:
            logger.debug(f"客服 Web 发送后回显落库失败: {mask_sensitive_text(e)}")

        # 刚发完消息，会话的 lastMessage 变了 → 立刻失效缓存，
        # 否则下一次轮询（TTL 内）还会显示「最后一句是买家说的」。
        # 用 `_ensure_cookie_access` 返回的 cookie_id，它已 strip；
        # 直接拿 req.cookie_id 会在客户端传了空白字符时前缀对不上，缓存失效漏掉。
        _invalidate_chat_session_cache(cookie_id)

        return {'success': True, 'message': '发送成功'}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"客服发送消息失败: {mask_sensitive_text(e)}")
        raise HTTPException(status_code=500, detail="发送消息失败")


@app.get('/api/chat/stream')
async def stream_chat_messages(
    request: Request,
    current_user: Dict[str, Any] = Depends(require_user_or_external_scope('messages:stream')),
):
    """聊天消息实时事件流（异步 SSE，支持后台会话与 messages:stream 外部 Token）。"""
    user_id = current_user['user_id']
    external_token_id = (
        current_user.get('external_token_id')
        if current_user.get('auth_type') == 'external_token' else None
    )
    loop = asyncio.get_running_loop()
    try:
        subscriber = chat_event_hub.subscribe_async(
            user_id,
            loop=loop,
            token_id=external_token_id,
        )
    except ChatStreamLimitExceeded:
        raise HTTPException(status_code=429, detail="当前账号实时消息流并发连接数已达上限，请关闭闲置连接后重试")

    async def event_generator():
        try:
            yield format_sse_event('stream.ready', {'type': 'stream.ready', 'timestamp': int(time.time() * 1000)})
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(subscriber.queue.get(), timeout=25)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    yield format_sse_event('ping', {'type': 'ping', 'timestamp': int(time.time() * 1000)})
                    continue
                if event is STREAM_CLOSE_SENTINEL:
                    yield format_sse_event('stream.closed', {
                        'type': 'stream.closed',
                        'reason': 'token_revoked',
                        'timestamp': int(time.time() * 1000),
                    })
                    break
                yield format_sse_event(event.get('type', 'chat.message'), event)
        finally:
            chat_event_hub.unsubscribe_async(user_id, subscriber)

    return StreamingResponse(
        event_generator(),
        media_type='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'X-Accel-Buffering': 'no',
        }
    )


@app.get('/api/chat/accounts')
def get_chat_accounts(current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取当前用户的所有账号列表（在线客服三栏布局用）"""
    try:
        user_cookies = _get_user_cookies_map(current_user)
        accounts = []
        for cid in user_cookies.keys():
            status = _build_live_runtime_status(cid)
            detail = db_manager.get_cookie_details(cid) or {}
            display_name = detail.get('remark') or detail.get('username') or cid
            enabled = db_manager.get_cookie_status(cid)
            connected = bool(status and status.get('connection_state') == 'connected')
            accounts.append({
                'id': cid,
                'name': display_name,
                'enabled': enabled,
                'running': bool(status and status.get('running')),
                'connected': connected,
                'connection_state': status.get('connection_state') if status else 'not_running',
                'message_stream_ready': bool(status and status.get('message_stream_ready')),
                'message_stream_status': status.get('message_stream_status') if status else 'not_running',
                'message_stream_note': status.get('message_stream_note') if status else None,
                'runtime_status': status,
            })
        return {'success': True, 'accounts': accounts}
    except Exception as e:
        logger.error(f"获取聊天账号列表失败: {mask_sensitive_text(e)}")
        raise HTTPException(status_code=500, detail="获取账号列表失败")


@app.get('/api/chat/keywords/{cid}/item/{item_id}')
def get_item_keywords(
    cid: str, item_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """获取指定商品的关键词列表"""
    try:
        cid = _ensure_cookie_access(cid, current_user)
        keywords = db_manager.get_keywords_by_item_id(cid, item_id)
        item_reply_data = db_manager.get_item_reply(cid, item_id)
        item_reply = item_reply_data.get('reply_content') if item_reply_data else None
        return {'success': True, 'keywords': keywords, 'item_reply': item_reply}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取商品关键词失败: {mask_sensitive_text(e)}")
        raise HTTPException(status_code=500, detail="获取商品关键词失败")


@app.post('/api/chat/keywords/{cid}/item/{item_id}')
def save_item_keywords(
    cid: str, item_id: str,
    req: SaveItemKeywordsRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """保存指定商品的关键词和指定商品回复"""
    try:
        cid = _ensure_cookie_access(cid, current_user)
        success = db_manager.save_keywords_for_item(cid, item_id, req.keywords)
        if req.item_reply is not None:
            reply_content = str(req.item_reply or '').strip()
            if reply_content:
                db_manager.update_item_reply(cid, item_id, reply_content)
            else:
                db_manager.delete_item_reply(cid, item_id)
        return {'success': success, 'count': len(req.keywords)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"保存商品关键词失败: {mask_sensitive_text(e)}")
        raise HTTPException(status_code=500, detail="保存商品关键词失败")


@app.post('/api/chat/keywords/{cid}/copy')
def copy_item_keywords(
    cid: str,
    req: CopyKeywordsRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """复制商品关键词和指定商品回复到其他商品"""
    try:
        cid = _ensure_cookie_access(cid, current_user)
        results = {}
        source_reply = db_manager.get_item_reply(cid, req.source_item_id)
        source_reply_content = source_reply.get('reply_content', '') if source_reply else ''

        for target in req.target_item_ids:
            if target == req.source_item_id:
                continue
            count = db_manager.copy_keywords_to_item(cid, req.source_item_id, target)
            results[target] = count
            if source_reply_content:
                db_manager.update_item_reply(cid, target, source_reply_content)

        return {'success': True, 'results': results, 'total': sum(results.values())}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"复制商品关键词失败: {mask_sensitive_text(e)}")
        raise HTTPException(status_code=500, detail="复制商品关键词失败")


@app.get('/api/chat/items/{cid}')
def get_account_items(
    cid: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """获取账号下的商品列表（用于复制回复的目标选择）"""
    try:
        cid = _ensure_cookie_access(cid, current_user)
        cursor = db_manager.conn.cursor()
        db_manager._execute_sql(cursor, """
            SELECT item_id, item_title FROM item_info
            WHERE cookie_id = ? ORDER BY item_id
        """, (cid,))
        rows = cursor.fetchall()
        items = [{'item_id': r[0], 'item_title': r[1]} for r in rows]
        return {'success': True, 'items': items}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取商品列表失败: {mask_sensitive_text(e)}")
        raise HTTPException(status_code=500, detail="获取商品列表失败")


@app.delete('/api/orders/{order_id}')
def delete_user_order(order_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """删除当前用户自己的订单"""
    try:
        from db_manager import db_manager

        user_id = current_user['user_id']
        order = db_manager.get_order_by_id(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="订单不存在")

        cookie_id = order.get('cookie_id')
        cookie_info = db_manager.get_cookie_details(cookie_id) if cookie_id else None
        if not cookie_info or cookie_info.get('user_id') != user_id:
            raise HTTPException(status_code=403, detail="无权删除此订单")

        success = db_manager.delete_order(order_id, cookie_id=cookie_id)
        if not success:
            raise HTTPException(status_code=400, detail="删除订单失败")

        log_with_user('info', f"删除订单成功: {order_id}", current_user)
        return {"success": True, "message": "订单删除成功"}
    except HTTPException:
        raise
    except Exception as e:
        log_with_user('error', f"删除订单失败: {order_id} - {mask_sensitive_text(e)}", current_user)
        raise HTTPException(status_code=500, detail="删除订单失败，请稍后重试")


@app.post('/api/orders/{order_id}/confirm-retry')
async def retry_order_platform_confirm(order_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """只重试平台确认发货，不重复发送卡券。"""
    try:
        from db_manager import db_manager
        import cookie_manager

        user_id = current_user['user_id']
        log_with_user('info', f"补确认发货请求: 订单 {order_id}", current_user)

        order = db_manager.get_order_by_id(order_id)
        if not order:
            return {"success": False, "confirmed": False, "message": "订单不存在"}

        cookie_id = order.get('cookie_id')
        if not cookie_id:
            return {"success": False, "confirmed": False, "message": "订单缺少账号信息"}

        cookie_info = db_manager.get_cookie_details(cookie_id)
        if not cookie_info or cookie_info.get('user_id') != user_id:
            return {"success": False, "confirmed": False, "message": "无权操作此订单"}

        pending_states = db_manager.get_pending_platform_confirm_states(
            cookie_id=cookie_id,
            order_id=order_id,
            limit=50,
        )
        if not pending_states:
            return {"success": True, "confirmed": False, "message": "该订单没有待补确认记录"}

        xianyu_instance = cookie_manager.manager.get_xianyu_instance(cookie_id) if cookie_manager.manager else None
        if not xianyu_instance:
            return {"success": False, "confirmed": False, "message": f"账号 {cookie_id} 未运行，请先启动账号"}

        result = await _run_live_instance_on_manager_loop(
            cookie_id,
            lambda: xianyu_instance.retry_pending_platform_confirms(
                order_id=order_id,
                source='manual_confirm_retry',
                limit=50,
            ),
            timeout=None,
        )
        publish_order_update_event(order_id, source='manual_confirm_retry')

        return {
            "success": bool(result.get('success')),
            "confirmed": int(result.get('confirmed') or 0) > 0,
            "message": result.get('message') or '补确认完成',
            "data": result,
        }
    except HTTPException as e:
        log_with_user('error', f"补确认发货异常: 订单 {order_id} - {e.detail}", current_user)
        return {"success": False, "confirmed": False, "message": f"补确认失败: {e.detail}"}
    except Exception as e:
        import traceback
        log_with_user('error', f"补确认发货异常: 订单 {order_id} - {str(e)}", current_user)
        logger.error(f"补确认发货异常: {traceback.format_exc()}")
        return {"success": False, "confirmed": False, "message": f"补确认失败: {str(e)}"}


@app.post('/api/orders/{order_id}/deliver')
async def manual_deliver_order(order_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """手动发货 - 根据订单信息匹配发货规则并发送卡券"""
    try:
        from db_manager import db_manager
        import cookie_manager

        user_id = current_user['user_id']
        log_with_user('info', f"手动发货请求: 订单 {order_id}", current_user)

        # 获取订单信息
        order = db_manager.get_order_by_id(order_id)
        if not order:
            return {"success": False, "delivered": False, "message": "订单不存在"}

        # 验证订单属于当前用户
        cookie_id = order.get('cookie_id')
        if not cookie_id:
            return {"success": False, "delivered": False, "message": "订单缺少账号信息"}

        cookie_info = db_manager.get_cookie_details(cookie_id)
        if not cookie_info or cookie_info.get('user_id') != user_id:
            return {"success": False, "delivered": False, "message": "无权操作此订单"}

        # 获取 XianyuLive 实例
        xianyu_instance = cookie_manager.manager.get_xianyu_instance(cookie_id) if cookie_manager.manager else None
        if not xianyu_instance:
            return {"success": False, "delivered": False, "message": f"账号 {cookie_id} 未运行，请先启动账号"}

        # 获取订单详情
        item_id = order.get('item_id')
        buyer_id = order.get('buyer_id')

        if not item_id:
            return {"success": False, "delivered": False, "message": "订单缺少商品信息"}

        if not buyer_id:
            return {"success": False, "delivered": False, "message": "订单缺少买家信息，无法发送消息"}

        blacklist_hit = blacklist_service.is_buyer_blacklisted(
            user_id=user_id,
            buyer_id=buyer_id,
            cookie_id=cookie_id,
            item_id=item_id,
        )
        if blacklist_hit:
            block_message = _format_blacklist_block_message(blacklist_hit)
            db_manager.create_delivery_log(
                user_id=user_id,
                cookie_id=cookie_id,
                order_id=order_id,
                item_id=item_id,
                buyer_id=buyer_id,
                buyer_nick=order.get('buyer_nick'),
                rule_id=None,
                rule_keyword=None,
                card_type=None,
                match_mode='blacklist',
                channel='manual',
                status='skipped',
                reason=block_message,
            )
            log_with_user('warning', f"手动发货被黑名单拦截: order_id={order_id}, buyer_id={buyer_id}, scope={blacklist_hit.get('scope')}", current_user)
            return {"success": False, "delivered": False, "blocked": True, "message": block_message, "blacklist": blacklist_hit}

        # 获取商品标题
        item_info = db_manager.get_item_info(cookie_id, item_id)
        item_title = item_info.get('item_title', '') if item_info else ''

        try:
            expected_quantity = max(1, int(order.get('quantity') or 1))
        except (TypeError, ValueError):
            expected_quantity = 1

        async def _execute_manual_delivery_on_manager_loop():
            async def _run_locked_manual_delivery():
                progress_summary_before = xianyu_instance._summarize_delivery_progress(order_id, expected_quantity)
                pending_finalize_units = list(progress_summary_before.get('pending_finalize_unit_indexes') or [])
                finalize_completed_units = 0
                for unit_index in pending_finalize_units:
                    pending_finalize_meta = xianyu_instance._get_pending_delivery_finalization_meta(order_id, unit_index)
                    if not pending_finalize_meta:
                        continue

                    finalize_result = await xianyu_instance._finalize_delivery_after_send(
                        delivery_meta=pending_finalize_meta,
                        order_id=order_id,
                        item_id=item_id
                    )
                    if not finalize_result.get('success'):
                        finalize_error = finalize_result.get('error') or f'检测到第 {unit_index} 个发货单元已发送记录，但补完成收尾失败'
                        if hasattr(xianyu_instance, '_is_platform_confirm_failure_error') and xianyu_instance._is_platform_confirm_failure_error(finalize_error):
                            xianyu_instance._mark_delivery_pending_platform_confirm(
                                order_id=order_id,
                                item_id=item_id,
                                buyer_id=buyer_id,
                                delivery_meta=pending_finalize_meta,
                                confirm_error=finalize_error,
                                expected_quantity=expected_quantity,
                                context="手动发货补完成收尾时平台确认失败"
                            )
                        else:
                            xianyu_instance._persist_delivery_finalization_state(
                                order_id=order_id,
                                item_id=item_id,
                                buyer_id=buyer_id,
                                delivery_meta=pending_finalize_meta,
                                channel='manual',
                                status='sent',
                                last_error=finalize_error
                            )
                        return {"success": False, "delivered": False, "message": finalize_error}

                    xianyu_instance._persist_delivery_finalization_state(
                        order_id=order_id,
                        item_id=item_id,
                        buyer_id=buyer_id,
                        delivery_meta=pending_finalize_meta,
                        channel='manual',
                        status='finalized'
                    )
                    finalize_completed_units += 1

                if finalize_completed_units > 0:
                    progress_after_finalize = xianyu_instance._sync_order_delivery_progress(
                        order_id=order_id,
                        cookie_id=cookie_id,
                        expected_quantity=expected_quantity,
                        context="手动发货补完成收尾成功"
                    )
                    publish_order_update_event(order_id, source='manual_delivery_finalize')
                    log_with_user('info', f"检测到订单 {order_id} 存在待完成收尾记录，已先补完成 {finalize_completed_units} 个单元，继续执行补发", current_user)
                else:
                    progress_after_finalize = progress_summary_before

                remaining_unit_indexes = list(progress_after_finalize.get('remaining_unit_indexes') or [])
                if not remaining_unit_indexes:
                    aggregate_status = progress_after_finalize.get('aggregate_status')
                    if aggregate_status == 'shipped':
                        return {"success": True, "delivered": True, "message": "订单所有发货单元都已完成，本次仅补完成未收尾记录"}
                    return {"success": True, "delivered": True, "message": "订单当前没有可补发的未完成单元"}

                unit_results = []
                prepared_units = []

                def format_delivery_reason(reason: str, order_spec_mode: str = None, rule_spec_mode: str = None, item_config_mode: str = None) -> str:
                    context_parts = []
                    if order_spec_mode:
                        context_parts.append(f"order_spec_mode={order_spec_mode}")
                    if rule_spec_mode:
                        context_parts.append(f"rule_spec_mode={rule_spec_mode}")
                    if item_config_mode:
                        context_parts.append(f"item_config_mode={item_config_mode}")

                    if not context_parts:
                        return reason

                    reason_text = (reason or '').strip() or '未提供发货日志原因'
                    if any(part.split('=')[0] + '=' in reason_text for part in context_parts):
                        return reason_text
                    return f"{reason_text} [{', '.join(context_parts)}]"

                for unit_index in remaining_unit_indexes:
                    delivery_result = await xianyu_instance._auto_delivery(
                        item_id=item_id,
                        item_title=item_title,
                        order_id=order_id,
                        send_user_id=buyer_id,
                        include_meta=True,
                        delivery_unit_index=unit_index,
                        delivery_trigger='manual',
                        expected_quantity=expected_quantity,
                    )

                    if isinstance(delivery_result, dict):
                        delivery_content = delivery_result.get('content')
                        delivery_steps = delivery_result.get('delivery_steps') or []
                        delivery_success = bool(delivery_result.get('success') and delivery_content)
                        delivery_outcome = delivery_result.get('outcome')
                        delivery_error_code = delivery_result.get('error_code')
                        rule_id = delivery_result.get('rule_id')
                        rule_keyword = delivery_result.get('rule_keyword')
                        card_type = delivery_result.get('card_type')
                        card_id = delivery_result.get('card_id')
                        match_mode = delivery_result.get('match_mode')
                        order_spec_mode = delivery_result.get('order_spec_mode')
                        rule_spec_mode = delivery_result.get('rule_spec_mode')
                        item_config_mode = delivery_result.get('item_config_mode')
                        data_card_pending_consume = delivery_result.get('data_card_pending_consume')
                        data_line = delivery_result.get('data_line')
                        data_reservation_id = delivery_result.get('data_reservation_id')
                        data_reservation_status = delivery_result.get('data_reservation_status')
                        failure_reason = delivery_result.get('error')
                    else:
                        delivery_content = delivery_result
                        delivery_steps = []
                        delivery_success = bool(delivery_content)
                        delivery_outcome = 'ok' if delivery_success else 'failed'
                        delivery_error_code = None
                        rule_id = None
                        rule_keyword = None
                        card_type = None
                        card_id = None
                        match_mode = None
                        order_spec_mode = None
                        rule_spec_mode = None
                        item_config_mode = None
                        data_card_pending_consume = None
                        data_line = None
                        data_reservation_id = None
                        data_reservation_status = None
                        failure_reason = None

                    if delivery_success:
                        if not delivery_steps:
                            delivery_steps = xianyu_instance._build_delivery_steps(delivery_content, '')
                        if not delivery_steps:
                            fail_reason = f"第 {unit_index} 个发货单元发货步骤构建失败"
                            xianyu_instance._release_data_reservation_if_needed(
                                {'data_reservation_id': data_reservation_id},
                                error=fail_reason
                            )
                            db_manager.create_delivery_log(
                                user_id=user_id,
                                cookie_id=cookie_id,
                                order_id=order_id,
                                item_id=item_id,
                                buyer_id=buyer_id,
                                buyer_nick=order.get('buyer_nick'),
                                rule_id=rule_id,
                                rule_keyword=rule_keyword,
                                card_type=card_type,
                                match_mode=match_mode,
                                channel='manual',
                                status='failed',
                                reason=format_delivery_reason(fail_reason, order_spec_mode, rule_spec_mode, item_config_mode)
                            )
                            unit_results.append({'unit_index': unit_index, 'status': 'failed', 'error': fail_reason})
                            continue

                        prepared_units.append({
                            'unit_index': unit_index,
                            'delivery_steps': delivery_steps,
                            'card_type': card_type,
                            'rule_meta': {
                                'success': True,
                                'rule_id': rule_id,
                                'rule_keyword': rule_keyword,
                                'card_id': card_id,
                                'card_type': card_type,
                                'match_mode': match_mode,
                                'order_spec_mode': order_spec_mode,
                                'rule_spec_mode': rule_spec_mode,
                                'item_config_mode': item_config_mode,
                                'data_card_pending_consume': data_card_pending_consume,
                                'data_line': data_line,
                                'data_reservation_id': data_reservation_id,
                                'data_reservation_status': data_reservation_status,
                                'delivery_unit_index': unit_index,
                            }
                        })
                    else:
                        fail_reason = failure_reason or f"第 {unit_index} 个发货单元未匹配到发货规则，请检查卡券和发货规则配置"
                        if delivery_outcome == 'blocked_trigger':
                            log_status = 'skipped'
                        elif delivery_outcome == 'pending':
                            log_status = 'pending'
                        elif delivery_outcome == 'unknown':
                            log_status = 'unknown'
                        else:
                            log_status = 'failed'
                        db_manager.create_delivery_log(
                            user_id=user_id,
                            cookie_id=cookie_id,
                            order_id=order_id,
                            item_id=item_id,
                            buyer_id=buyer_id,
                            buyer_nick=order.get('buyer_nick'),
                            rule_id=rule_id,
                            rule_keyword=rule_keyword,
                            card_type=card_type,
                            match_mode=match_mode,
                            channel='manual',
                            status=log_status,
                            reason=format_delivery_reason(fail_reason, order_spec_mode, rule_spec_mode, item_config_mode)
                        )
                        unit_results.append({
                            'unit_index': unit_index,
                            'status': delivery_outcome or 'failed',
                            'error_code': delivery_error_code,
                            'error': fail_reason,
                        })
                        if delivery_outcome in {'blocked_trigger', 'pending', 'unknown'}:
                            break

                ws = getattr(xianyu_instance, 'ws', None)
                if ws is not None and getattr(ws, 'closed', False):
                    ws = None
                manual_chat_id = buyer_id
                if ws:
                    sid = order.get('sid', '')
                    if sid:
                        manual_chat_id = sid.replace('@goofish', '')
                        log_with_user('info', f"手动发货: 使用现有WebSocket连接发送, cid={manual_chat_id}, buyer_id={buyer_id}", current_user)
                    else:
                        log_with_user('warning', f"手动发货: 订单无sid，尝试使用buyer_id作为cid, buyer_id={buyer_id}", current_user)
                else:
                    log_with_user('warning', f"手动发货: 无现有WebSocket连接，使用send_delivery_steps_once, buyer_id={buyer_id}", current_user)

                send_groups = xianyu_instance._build_delivery_send_groups(prepared_units, expected_quantity)
                total_send_groups = len(send_groups)

                for group_index, send_group in enumerate(send_groups, start=1):
                    group_units = send_group.get('units') or []
                    if not group_units:
                        continue

                    first_unit = group_units[0]
                    first_unit_index = first_unit.get('unit_index') or 1
                    is_batched_text_group = send_group.get('mode') == 'batched_text'

                    try:
                        if ws:
                            await xianyu_instance._send_delivery_steps(
                                ws,
                                manual_chat_id,
                                buyer_id,
                                send_group.get('delivery_steps') or [],
                                log_prefix=(
                                    f"手动发货 order_id={order_id} batch={group_index}/{total_send_groups}"
                                    if is_batched_text_group else
                                    f"手动发货 order_id={order_id} unit={first_unit_index}"
                                )
                            )
                        else:
                            await xianyu_instance.send_delivery_steps_once(buyer_id, item_id, send_group.get('delivery_steps') or [])
                    except Exception as send_error:
                        send_error_text = str(send_error)
                        for prepared_unit in group_units:
                            unit_index = prepared_unit.get('unit_index') or 1
                            rule_meta = prepared_unit.get('rule_meta') or {}
                            xianyu_instance._release_data_reservation_if_needed(
                                rule_meta,
                                error=f"手动发货发送失败(unit={unit_index}): {send_error_text}"
                            )
                            db_manager.create_delivery_log(
                                user_id=user_id,
                                cookie_id=cookie_id,
                                order_id=order_id,
                                item_id=item_id,
                                buyer_id=buyer_id,
                                buyer_nick=order.get('buyer_nick'),
                                rule_id=rule_meta.get('rule_id'),
                                rule_keyword=rule_meta.get('rule_keyword'),
                                card_type=rule_meta.get('card_type'),
                                match_mode=rule_meta.get('match_mode'),
                                channel='manual',
                                status='failed',
                                reason=format_delivery_reason(f"第 {unit_index} 个发货单元消息发送失败: {send_error_text}", rule_meta.get('order_spec_mode'), rule_meta.get('rule_spec_mode'), rule_meta.get('item_config_mode'))
                            )
                            unit_results.append({'unit_index': unit_index, 'status': 'failed', 'error': send_error_text})
                        continue

                    for prepared_unit in group_units:
                        unit_index = prepared_unit.get('unit_index') or 1
                        rule_meta = prepared_unit.get('rule_meta') or {}

                        try:
                            if not xianyu_instance._mark_data_reservation_sent_if_needed(rule_meta):
                                xianyu_instance._release_data_reservation_if_needed(
                                    rule_meta,
                                    error=f'手动发货发送成功后标记预占已发送失败(unit={unit_index})'
                                )
                                db_manager.create_delivery_log(
                                    user_id=user_id,
                                    cookie_id=cookie_id,
                                    order_id=order_id,
                                    item_id=item_id,
                                    buyer_id=buyer_id,
                                    buyer_nick=order.get('buyer_nick'),
                                    rule_id=rule_meta.get('rule_id'),
                                    rule_keyword=rule_meta.get('rule_keyword'),
                                    card_type=rule_meta.get('card_type'),
                                    match_mode=rule_meta.get('match_mode'),
                                    channel='manual',
                                    status='failed',
                                    reason=format_delivery_reason('批量数据预占标记已发送失败', rule_meta.get('order_spec_mode'), rule_meta.get('rule_spec_mode'), rule_meta.get('item_config_mode'))
                                )
                                unit_results.append({'unit_index': unit_index, 'status': 'failed', 'error': '批量数据预占标记已发送失败'})
                                continue

                            xianyu_instance._persist_delivery_finalization_state(
                                order_id=order_id,
                                item_id=item_id,
                                buyer_id=buyer_id,
                                delivery_meta=rule_meta,
                                channel='manual',
                                status='sent'
                            )

                            finalize_result = await xianyu_instance._finalize_delivery_after_send(
                                delivery_meta=rule_meta,
                                order_id=order_id,
                                item_id=item_id
                            )
                            if not finalize_result.get('success'):
                                xianyu_instance._persist_delivery_finalization_state(
                                    order_id=order_id,
                                    item_id=item_id,
                                    buyer_id=buyer_id,
                                    delivery_meta=rule_meta,
                                    channel='manual',
                                    status='sent',
                                    last_error=finalize_result.get('error') or f'第 {unit_index} 个发货单元发送成功但提交发货副作用失败'
                                )
                                db_manager.create_delivery_log(
                                    user_id=user_id,
                                    cookie_id=cookie_id,
                                    order_id=order_id,
                                    item_id=item_id,
                                    buyer_id=buyer_id,
                                    buyer_nick=order.get('buyer_nick'),
                                    rule_id=rule_meta.get('rule_id'),
                                    rule_keyword=rule_meta.get('rule_keyword'),
                                    card_type=rule_meta.get('card_type'),
                                    match_mode=rule_meta.get('match_mode'),
                                    channel='manual',
                                    status='failed',
                                    reason=format_delivery_reason(finalize_result.get('error') or f'第 {unit_index} 个发货单元发送成功但提交发货副作用失败', rule_meta.get('order_spec_mode'), rule_meta.get('rule_spec_mode'), rule_meta.get('item_config_mode'))
                                )
                                unit_results.append({'unit_index': unit_index, 'status': 'pending_finalize', 'error': finalize_result.get('error') or '发送成功但提交发货副作用失败'})
                                continue

                            xianyu_instance._persist_delivery_finalization_state(
                                order_id=order_id,
                                item_id=item_id,
                                buyer_id=buyer_id,
                                delivery_meta=rule_meta,
                                channel='manual',
                                status='finalized'
                            )
                            success_reason = f'手动发货第 {unit_index} 个单元发送成功'
                            if is_batched_text_group and len(group_units) > 1:
                                success_reason += '（批量合并发送）'
                            db_manager.create_delivery_log(
                                user_id=user_id,
                                cookie_id=cookie_id,
                                order_id=order_id,
                                item_id=item_id,
                                buyer_id=buyer_id,
                                buyer_nick=order.get('buyer_nick'),
                                rule_id=rule_meta.get('rule_id'),
                                rule_keyword=rule_meta.get('rule_keyword'),
                                card_type=rule_meta.get('card_type'),
                                match_mode=rule_meta.get('match_mode'),
                                channel='manual',
                                status='success',
                                reason=format_delivery_reason(success_reason, rule_meta.get('order_spec_mode'), rule_meta.get('rule_spec_mode'), rule_meta.get('item_config_mode'))
                            )
                            unit_results.append({'unit_index': unit_index, 'status': 'finalized'})

                        except Exception as unit_post_error:
                            unit_error_text = str(unit_post_error)
                            xianyu_instance._persist_delivery_finalization_state(
                                order_id=order_id,
                                item_id=item_id,
                                buyer_id=buyer_id,
                                delivery_meta=rule_meta,
                                channel='manual',
                                status='sent',
                                last_error=f'第 {unit_index} 个发货单元消息已发送，但发送后处理异常: {unit_error_text}'
                            )
                            db_manager.create_delivery_log(
                                user_id=user_id,
                                cookie_id=cookie_id,
                                order_id=order_id,
                                item_id=item_id,
                                buyer_id=buyer_id,
                                buyer_nick=order.get('buyer_nick'),
                                rule_id=rule_meta.get('rule_id'),
                                rule_keyword=rule_meta.get('rule_keyword'),
                                card_type=rule_meta.get('card_type'),
                                match_mode=rule_meta.get('match_mode'),
                                channel='manual',
                                status='failed',
                                reason=format_delivery_reason(f"第 {unit_index} 个发货单元消息已发送，但发送后处理异常: {unit_error_text}", rule_meta.get('order_spec_mode'), rule_meta.get('rule_spec_mode'), rule_meta.get('item_config_mode'))
                            )
                            unit_results.append({'unit_index': unit_index, 'status': 'pending_finalize', 'error': unit_error_text})

                progress_summary_after = xianyu_instance._sync_order_delivery_progress(
                    order_id=order_id,
                    cookie_id=cookie_id,
                    expected_quantity=expected_quantity,
                    context="手动发货发送成功"
                )
                publish_order_update_event(order_id, source='manual_delivery')

                finalized_now = [r for r in unit_results if r.get('status') == 'finalized']
                pending_finalize_now = [r for r in unit_results if r.get('status') == 'pending_finalize']
                blocked_now = [r for r in unit_results if r.get('status') == 'blocked_trigger']
                pending_now = [r for r in unit_results if r.get('status') == 'pending']
                unknown_now = [r for r in unit_results if r.get('status') == 'unknown']
                failed_now = [r for r in unit_results if r.get('status') == 'failed']

                if not finalized_now and finalize_completed_units == 0 and not pending_finalize_now:
                    if blocked_now:
                        return {
                            "success": False,
                            "delivered": False,
                            "blocked": True,
                            "error_code": blocked_now[0].get('error_code') or 'TRIGGER_NOT_ALLOWED',
                            "message": blocked_now[0].get('error') or "当前发货规则不允许后台手动发货",
                        }
                    if pending_now:
                        return {
                            "success": False,
                            "delivered": False,
                            "pending": True,
                            "error_code": pending_now[0].get('error_code') or 'DELIVERY_PENDING',
                            "message": pending_now[0].get('error') or "上游返回等待状态，尚未发货",
                        }
                    if unknown_now:
                        first_unknown_code = unknown_now[0].get('error_code') or 'API_RESULT_UNKNOWN'
                        return {
                            "success": False,
                            "delivered": False,
                            "blocked": first_unknown_code == 'ORDER_NEEDS_REVIEW',
                            "requires_manual_review": True,
                            "error_code": first_unknown_code,
                            "message": unknown_now[0].get('error') or "第三方卡券接口结果不确定，请先核对上游发卡状态",
                        }

                message_parts = []
                if finalize_completed_units > 0:
                    message_parts.append(f"已补完成 {finalize_completed_units} 个未收尾单元")
                if finalized_now:
                    message_parts.append(f"本次补发成功 {len(finalized_now)} 个单元")
                if pending_finalize_now:
                    message_parts.append(f"仍有 {len(pending_finalize_now)} 个单元待补确认")
                if failed_now:
                    message_parts.append(f"仍有 {len(failed_now)} 个单元补发失败")

                aggregate_status = progress_summary_after.get('aggregate_status')
                if aggregate_status == 'shipped':
                    message_parts.append(f"订单已全部完成（{progress_summary_after.get('finalized_count', 0)}/{expected_quantity}）")
                elif aggregate_status == 'partial_pending_finalize':
                    message_parts.append(
                        f"订单当前为待补确认（已完成 {progress_summary_after.get('finalized_count', 0)}/{expected_quantity}，待补确认 {progress_summary_after.get('pending_finalize_count', 0)}）"
                    )
                elif aggregate_status == 'partial_success':
                    message_parts.append(
                        f"订单当前为部分发货（已完成 {progress_summary_after.get('finalized_count', 0)}/{expected_quantity}，待补发 {progress_summary_after.get('remaining_count', 0)}）"
                    )

                delivered = bool(finalized_now or finalize_completed_units > 0)
                if not message_parts:
                    message_parts.append("订单当前没有可推进的发货单元")

                return {"success": True, "delivered": delivered, "message": '，'.join(message_parts)}

            try:
                if hasattr(xianyu_instance, '_acquire_order_lock'):
                    async with xianyu_instance._acquire_order_lock(order_id, timeout=45.0):
                        return await _run_locked_manual_delivery()
                return await _run_locked_manual_delivery()
            except asyncio.TimeoutError:
                log_with_user('warning', f"手动发货获取订单锁超时: 订单 {order_id}", current_user)
                return {
                    "success": False,
                    "delivered": False,
                    "message": "订单正在发货处理中，请稍后核对订单与卡券状态后再试",
                }

        return await _run_live_instance_on_manager_loop(
            cookie_id,
            _execute_manual_delivery_on_manager_loop,
            timeout=None,
        )

    except HTTPException as e:
        log_with_user('error', f"手动发货异常: 订单 {order_id} - {e.detail}", current_user)
        return {"success": False, "delivered": False, "message": f"发货失败: {e.detail}"}
    except Exception as e:
        log_with_user('error', f"手动发货异常: 订单 {order_id} - {str(e)}", current_user)
        import traceback
        logger.error(f"手动发货异常堆栈: {traceback.format_exc()}")
        return {"success": False, "delivered": False, "message": f"发货失败: {str(e)}"}


# ==================== 独立外部授权 API Token 管理接口（后台登录态） ====================


@app.get('/api/external-tokens')
def list_external_tokens(current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取当前用户的外部授权 API Token 列表（不含明文与哈希）。"""
    from db_manager import db_manager
    tokens = db_manager.list_external_api_tokens(current_user['user_id'])
    return {"tokens": tokens}


@app.post('/api/external-tokens')
def create_external_token(
    payload: CreateExternalTokenRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """创建新的独立外部授权 API Token（明文仅本次响应返回一次）。"""
    from db_manager import db_manager
    try:
        created = db_manager.create_external_api_token(
            user_id=current_user['user_id'],
            name=payload.name,
            scopes=payload.scopes,
        )
        return {
            "success": True,
            "message": "外部 API Token 创建成功，请立即复制保存，页面关闭后将无法再次查看明文",
            "token_info": created,
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"创建外部 API Token 失败: {str(e)}")


@app.post('/api/external-tokens/{token_id}/revoke')
def revoke_external_token(token_id: int, current_user: Dict[str, Any] = Depends(get_current_user)):
    """吊销外部授权 API Token（立即生效）。"""
    from db_manager import db_manager
    ok = db_manager.revoke_external_api_token(token_id=token_id, user_id=current_user['user_id'])
    if not ok:
        raise HTTPException(status_code=404, detail="外部 API Token 不存在")
    chat_event_hub.disconnect_external_token(current_user['user_id'], token_id)
    return {"success": True, "message": "外部 API Token 已吊销"}


@app.delete('/api/external-tokens/{token_id}')
def delete_external_token(token_id: int, current_user: Dict[str, Any] = Depends(get_current_user)):
    """删除外部授权 API Token 记录。"""
    from db_manager import db_manager
    ok = db_manager.delete_external_api_token(token_id=token_id, user_id=current_user['user_id'])
    if not ok:
        raise HTTPException(status_code=404, detail="外部 API Token 不存在")
    chat_event_hub.disconnect_external_token(current_user['user_id'], token_id)
    return {"success": True, "message": "外部 API Token 已删除"}


@app.get('/api/external-delivery-requests')
def list_external_delivery_requests_admin(
    order_id: Optional[str] = None,
    status: Optional[str] = None,
    only_needs_review: bool = False,
    limit: int = 50,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """后台查看外部授权发货请求与待核查记录。"""
    from db_manager import db_manager
    records = db_manager.list_external_delivery_requests(
        user_id=current_user['user_id'],
        order_id=order_id,
        status=status,
        only_needs_review=only_needs_review,
        limit=limit,
    )
    return {"requests": records}


@app.post('/api/external-delivery-requests/{record_id}/resolve-review')
def resolve_external_delivery_review_admin(
    record_id: int,
    payload: Optional[ResolveExternalReviewRequest] = None,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """管理员核对上游发卡状态后，解除订单的 unknown 待核查锁定。"""
    from db_manager import db_manager
    note = payload.note if payload else None
    updated = db_manager.resolve_external_delivery_review(
        record_id=record_id,
        user_id=current_user['user_id'],
        note=note,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="未找到需要核查放行的外部发货记录")
    log_with_user(
        'info',
        f"已解除外部发货待核查锁定: record_id={record_id}, order_id={updated.get('order_id')}, request_id={updated.get('delivery_request_id')}",
        current_user,
    )
    return {
        "success": True,
        "message": "已解除待核查锁定，允许外部系统使用新的 idempotency_key 重新发起发货",
        "request": updated,
    }


# ==================== 独立外部授权发货与状态查询接口（外部 API Token） ====================


def _build_external_delivery_response_payload(
    record: Dict[str, Any],
    *,
    idempotent_replay: bool = False,
    order_status: Optional[str] = None,
    delivery_progress: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    status_val = record.get('status') or 'failed'
    snapshot = record.get('response_snapshot') if isinstance(record.get('response_snapshot'), dict) else {}
    return {
        "success": status_val == 'succeeded',
        "status": status_val,
        "delivered": bool(record.get('delivered')),
        "pending": status_val == 'pending',
        "requires_manual_review": bool(record.get('requires_manual_review')),
        "idempotent_replay": bool(idempotent_replay),
        "order_id": record.get('order_id'),
        "delivery_request_id": record.get('delivery_request_id'),
        "idempotency_key": record.get('idempotency_key'),
        "rule_id": record.get('rule_id'),
        "error_code": record.get('error_code'),
        "message": record.get('message') or snapshot.get('message') or '',
        "order_status": order_status if order_status is not None else snapshot.get('order_status'),
        "delivery_progress": delivery_progress if delivery_progress is not None else snapshot.get('delivery_progress'),
        "created_at": record.get('created_at'),
        "updated_at": record.get('updated_at'),
        "review_resolved_at": record.get('review_resolved_at'),
    }


@app.get('/api/external/token-info')
def get_external_token_info(
    external_auth: Dict[str, Any] = Depends(require_external_token()),
):
    """外部 Token 自检接口：校验 xyext_ 外部授权令牌是否有效并返回其所属权限范围。"""
    return {
        "success": True,
        "valid": True,
        "token_id": external_auth.get('token_id'),
        "name": external_auth.get('name'),
        "token_prefix": external_auth.get('token_prefix'),
        "user_id": external_auth.get('user_id'),
        "scopes": external_auth.get('scopes') or [],
    }


@app.post('/api/external/orders/{order_id}/deliver')
async def external_deliver_order(
    order_id: str,
    payload: ExternalDeliverOrderRequest,
    external_auth: Dict[str, Any] = Depends(require_external_token('orders:deliver')),
):
    """独立外部授权发货入口：服务端可信标识 external，本地持久化幂等防重与不确定结果保护。"""
    from db_manager import db_manager
    import cookie_manager
    from utils.external_delivery import has_crlf, redact_secret

    user_id = external_auth['user_id']
    token_id = external_auth['token_id']
    auth_log_user = {'user_id': user_id, 'username': f"ext:{external_auth['username']}#{token_id}"}

    idempotency_key = str(payload.idempotency_key or '').strip()
    if not idempotency_key or len(idempotency_key) > 128 or has_crlf(idempotency_key):
        raise HTTPException(status_code=400, detail="idempotency_key 必填、长度不超过 128 且不可包含换行符")

    delivery_request_id = str(payload.delivery_request_id or '').strip()
    if not delivery_request_id:
        delivery_request_id = f"extreq_{secrets.token_hex(12)}"
    elif len(delivery_request_id) > 128 or has_crlf(delivery_request_id):
        raise HTTPException(status_code=400, detail="delivery_request_id 长度不超过 128 且不可包含换行符")

    # delivery_token 仅保存在当前请求内存中用于白名单模板透传，绝不落库、绝不入日志
    delivery_token = payload.delivery_token if payload.delivery_token is not None else None
    if delivery_token is not None:
        delivery_token = str(delivery_token).strip()
        if len(delivery_token) > 4096 or has_crlf(delivery_token):
            raise HTTPException(status_code=400, detail="delivery_token 格式无效")

    # 1) 本地幂等重放检查（同 idempotency_key 直接返回已有状态，不重复调上游或发消息）
    existing_by_idem = db_manager.get_external_delivery_request_by_idempotency_key(user_id, idempotency_key)
    if existing_by_idem:
        if existing_by_idem.get('order_id') != order_id:
            return JSONResponse(
                status_code=409,
                content={
                    "success": False,
                    "status": "failed",
                    "delivered": False,
                    "error_code": "IDEMPOTENCY_KEY_ORDER_MISMATCH",
                    "message": "该 idempotency_key 已绑定到其他订单，请勿跨订单复用",
                    "idempotency_key": idempotency_key,
                    "existing_order_id": existing_by_idem.get('order_id'),
                },
            )
        order_now = db_manager.get_order_by_id(order_id) or {}
        try:
            qty_now = max(1, int(order_now.get('quantity') or 1))
        except (TypeError, ValueError):
            qty_now = 1
        progress_now = db_manager.get_delivery_progress_summary(order_id, expected_quantity=qty_now)
        return _build_external_delivery_response_payload(
            existing_by_idem,
            idempotent_replay=True,
            order_status=order_now.get('order_status'),
            delivery_progress=progress_now,
        )

    existing_by_req_id = db_manager.get_external_delivery_request_by_request_id(user_id, delivery_request_id)
    if existing_by_req_id:
        return JSONResponse(
            status_code=409,
            content={
                "success": False,
                "status": "failed",
                "delivered": False,
                "error_code": "DELIVERY_REQUEST_ID_CONFLICT",
                "message": "该 delivery_request_id 已被其他幂等请求使用",
                "delivery_request_id": delivery_request_id,
            },
        )

    # 2) 校验订单归属、在线状态与必要字段
    order = db_manager.get_order_by_id(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")

    cookie_id = order.get('cookie_id')
    if not cookie_id:
        raise HTTPException(status_code=400, detail="订单缺少账号信息")

    cookie_info = db_manager.get_cookie_details(cookie_id)
    if not cookie_info or cookie_info.get('user_id') != user_id:
        raise HTTPException(status_code=403, detail="无权操作此订单")

    # 3) 不确定结果（unknown 待核查）保护与并发处理中拦截（换新 idempotency_key 也绝不盲目重领）
    review_blocker = db_manager.get_unresolved_external_delivery_review(user_id, order_id)
    if review_blocker:
        return JSONResponse(
            status_code=409,
            content={
                "success": False,
                "status": "unknown",
                "delivered": False,
                "pending": False,
                "requires_manual_review": True,
                "idempotent_replay": False,
                "order_id": order_id,
                "delivery_request_id": delivery_request_id,
                "idempotency_key": idempotency_key,
                "blocking_request_id": review_blocker.get('delivery_request_id'),
                "blocking_record_id": review_blocker.get('id'),
                "error_code": "ORDER_NEEDS_REVIEW",
                "message": "该订单存在尚未核查放行的不确定结果请求，已阻断重新领卡；请在后台核对上游发卡状态并放行后再试",
            },
        )

    processing_blocker = db_manager.get_processing_external_delivery_request(user_id, order_id)
    if processing_blocker:
        return JSONResponse(
            status_code=409,
            content={
                "success": False,
                "status": "processing",
                "delivered": False,
                "pending": False,
                "requires_manual_review": False,
                "idempotent_replay": False,
                "order_id": order_id,
                "delivery_request_id": processing_blocker.get('delivery_request_id'),
                "idempotency_key": processing_blocker.get('idempotency_key'),
                "error_code": "ORDER_DELIVERY_IN_PROGRESS",
                "message": "该订单正在执行外部授权发货中，请稍后通过状态查询接口核对结果",
            },
        )

    xianyu_instance = cookie_manager.manager.get_xianyu_instance(cookie_id) if cookie_manager.manager else None
    if not xianyu_instance:
        return JSONResponse(
            status_code=503,
            content={
                "success": False,
                "status": "failed",
                "delivered": False,
                "error_code": "ACCOUNT_OFFLINE",
                "message": f"账号 {cookie_id} 未运行，请先启动账号后重试",
                "order_id": order_id,
            },
        )

    item_id = order.get('item_id')
    buyer_id = order.get('buyer_id')
    if not item_id:
        raise HTTPException(status_code=400, detail="订单缺少商品信息")
    if not buyer_id:
        raise HTTPException(status_code=400, detail="订单缺少买家信息，无法发送消息")

    try:
        expected_quantity = max(1, int(order.get('quantity') or 1))
    except (TypeError, ValueError):
        expected_quantity = 1

    # 4) 原子占坑本地幂等记录（状态 processing）
    claim = db_manager.create_external_delivery_request(
        user_id=user_id,
        order_id=order_id,
        delivery_request_id=delivery_request_id,
        idempotency_key=idempotency_key,
        token_id=token_id,
        cookie_id=cookie_id,
        status='processing',
        message='外部授权发货处理中',
    )
    if not claim.get('created'):
        conflict_record = claim.get('record')
        if claim.get('conflict_field') == 'idempotency_key' and conflict_record and conflict_record.get('order_id') == order_id:
            return _build_external_delivery_response_payload(conflict_record, idempotent_replay=True)
        return JSONResponse(
            status_code=409,
            content={
                "success": False,
                "status": "failed",
                "delivered": False,
                "error_code": "EXTERNAL_REQUEST_CONFLICT",
                "message": "幂等标识或请求标识冲突，请先查询原请求状态",
                "order_id": order_id,
                "idempotency_key": idempotency_key,
                "delivery_request_id": delivery_request_id,
            },
        )

    record_id = claim['record']['id']

    def _finish_request(
        *,
        status_val: str,
        delivered_val: bool,
        requires_review: bool,
        error_code: Optional[str],
        message: str,
        rule_id_val: Optional[int] = None,
    ) -> Dict[str, Any]:
        safe_message = redact_secret(message, delivery_token)
        order_latest = db_manager.get_order_by_id(order_id) or {}
        try:
            qty_latest = max(1, int(order_latest.get('quantity') or expected_quantity))
        except (TypeError, ValueError):
            qty_latest = expected_quantity
        progress_latest = db_manager.get_delivery_progress_summary(order_id, expected_quantity=qty_latest)
        snapshot = {
            "order_status": order_latest.get('order_status'),
            "delivery_progress": progress_latest,
            "message": safe_message,
        }
        updated_record = db_manager.update_external_delivery_request(
            record_id=record_id,
            user_id=user_id,
            status=status_val,
            cookie_id=cookie_id,
            rule_id=rule_id_val,
            error_code=error_code,
            message=safe_message,
            delivered=delivered_val,
            requires_manual_review=requires_review,
            response_snapshot=snapshot,
        )
        return _build_external_delivery_response_payload(
            updated_record,
            idempotent_replay=False,
            order_status=order_latest.get('order_status'),
            delivery_progress=progress_latest,
        )

    try:
        # 黑名单检查
        blacklist_hit = blacklist_service.is_buyer_blacklisted(
            user_id=user_id,
            buyer_id=buyer_id,
            cookie_id=cookie_id,
            item_id=item_id,
        )
        if blacklist_hit:
            block_message = _format_blacklist_block_message(blacklist_hit)
            db_manager.create_delivery_log(
                user_id=user_id,
                cookie_id=cookie_id,
                order_id=order_id,
                item_id=item_id,
                buyer_id=buyer_id,
                buyer_nick=order.get('buyer_nick'),
                rule_id=None,
                rule_keyword=None,
                card_type=None,
                match_mode='blacklist',
                channel='external',
                status='skipped',
                reason=block_message,
            )
            return _finish_request(
                status_val='failed',
                delivered_val=False,
                requires_review=False,
                error_code='BUYER_BLACKLISTED',
                message=block_message,
            )

        item_info = db_manager.get_item_info(cookie_id, item_id)
        item_title = item_info.get('item_title', '') if item_info else ''

        log_with_user(
            'info',
            f"外部授权发货请求开始: order_id={order_id}, request_id={delivery_request_id}, idempotency_key={idempotency_key}",
            auth_log_user,
        )

        async def _execute_external_delivery_on_manager_loop():
            async def _run_locked_external_delivery():
                from utils.external_delivery import (
                    EXTERNAL_FINALIZE_ONLY_ORDER_STATUSES,
                    EXTERNAL_INITIAL_DELIVERABLE_ORDER_STATUSES,
                )

                # 在订单锁内再次核查是否存在未解除的 unknown 待核查记录，并重新读取最新订单状态
                locked_review_blocker = db_manager.get_unresolved_external_delivery_review(user_id, order_id)
                if locked_review_blocker:
                    finished_payload = _finish_request(
                        status_val='failed',
                        delivered_val=False,
                        requires_review=False,
                        error_code='ORDER_NEEDS_REVIEW',
                        message='该订单存在尚未核查放行的不确定结果请求，已阻断重新领卡；请在后台核对上游发卡状态并放行后再试',
                    )
                    finished_payload['status'] = 'unknown'
                    finished_payload['requires_manual_review'] = True
                    finished_payload['blocking_request_id'] = locked_review_blocker.get('delivery_request_id')
                    finished_payload['blocking_record_id'] = locked_review_blocker.get('id')
                    return JSONResponse(status_code=409, content=finished_payload)

                latest_order = db_manager.get_order_by_id(order_id) or order
                normalized_order_status = db_manager._normalize_order_status(latest_order.get('order_status'))

                progress_before = xianyu_instance._summarize_delivery_progress(order_id, expected_quantity)
                pending_finalize_units = list(progress_before.get('pending_finalize_unit_indexes') or [])

                # 独立路径 1：之前已向买家发送消息、仅需补完成平台确认发货（绝不重新拉取卡券或重复发送）
                finalize_completed = 0
                if pending_finalize_units:
                    if normalized_order_status in {'shipped', 'completed'}:
                        # 平台侧已处于已发货/已完成，直接将本地待收尾记录收敛为已完成，不重复调确认也不重发内容
                        for unit_index in pending_finalize_units:
                            pending_meta = xianyu_instance._get_pending_delivery_finalization_meta(order_id, unit_index)
                            if not pending_meta:
                                continue
                            xianyu_instance._persist_delivery_finalization_state(
                                order_id=order_id,
                                item_id=item_id,
                                buyer_id=buyer_id,
                                delivery_meta=pending_meta,
                                channel='external',
                                status='finalized',
                            )
                            finalize_completed += 1
                    elif normalized_order_status not in EXTERNAL_FINALIZE_ONLY_ORDER_STATUSES:
                        status_err = (
                            f"订单当前状态({normalized_order_status or 'unknown'})处于不可确认发货状态，"
                            f"已拒绝执行平台补确认"
                        )
                        db_manager.create_delivery_log(
                            user_id=user_id,
                            cookie_id=cookie_id,
                            order_id=order_id,
                            item_id=item_id,
                            buyer_id=buyer_id,
                            buyer_nick=latest_order.get('buyer_nick'),
                            rule_id=None,
                            rule_keyword=None,
                            card_type=None,
                            match_mode='blocked_order_status',
                            channel='external',
                            status='skipped',
                            reason=status_err,
                        )
                        return _finish_request(
                            status_val='failed',
                            delivered_val=False,
                            requires_review=False,
                            error_code='ORDER_STATUS_NOT_DELIVERABLE',
                            message=status_err,
                        )
                    else:
                        for unit_index in pending_finalize_units:
                            pending_meta = xianyu_instance._get_pending_delivery_finalization_meta(order_id, unit_index)
                            if not pending_meta:
                                continue
                            finalize_res = await xianyu_instance._finalize_delivery_after_send(
                                delivery_meta=pending_meta,
                                order_id=order_id,
                                item_id=item_id,
                            )
                            if not finalize_res.get('success'):
                                finalize_err = finalize_res.get('error') or f"第 {unit_index} 个单元已发消息但补确认失败"
                                if hasattr(xianyu_instance, '_is_platform_confirm_failure_error') and xianyu_instance._is_platform_confirm_failure_error(finalize_err):
                                    xianyu_instance._mark_delivery_pending_platform_confirm(
                                        order_id=order_id,
                                        item_id=item_id,
                                        buyer_id=buyer_id,
                                        delivery_meta=pending_meta,
                                        confirm_error=finalize_err,
                                        expected_quantity=expected_quantity,
                                        context="外部授权发货补完成收尾时平台确认失败",
                                    )
                                else:
                                    xianyu_instance._persist_delivery_finalization_state(
                                        order_id=order_id,
                                        item_id=item_id,
                                        buyer_id=buyer_id,
                                        delivery_meta=pending_meta,
                                        channel='external',
                                        status='sent',
                                        last_error=finalize_err,
                                    )
                                return _finish_request(
                                    status_val='pending_finalize',
                                    delivered_val=False,
                                    requires_review=False,
                                    error_code='PLATFORM_CONFIRM_PENDING',
                                    message=finalize_err,
                                    rule_id_val=pending_meta.get('rule_id'),
                                )

                            xianyu_instance._persist_delivery_finalization_state(
                                order_id=order_id,
                                item_id=item_id,
                                buyer_id=buyer_id,
                                delivery_meta=pending_meta,
                                channel='external',
                                status='finalized',
                            )
                            finalize_completed += 1

                if finalize_completed > 0:
                    progress_after_finalize = xianyu_instance._sync_order_delivery_progress(
                        order_id=order_id,
                        cookie_id=cookie_id,
                        expected_quantity=expected_quantity,
                        context="外部授权发货补完成收尾成功",
                    )
                    publish_order_update_event(order_id, source='external_delivery_finalize')
                else:
                    progress_after_finalize = progress_before

                remaining_units = list(progress_after_finalize.get('remaining_unit_indexes') or [])
                if not remaining_units:
                    return _finish_request(
                        status_val='succeeded',
                        delivered_val=True,
                        requires_review=False,
                        error_code=None if finalize_completed > 0 else 'ALREADY_DELIVERED',
                        message=(
                            "检测到订单已发送消息，本次已补完成平台确认发货"
                            if finalize_completed > 0 else
                            "订单已完成发货（订单级防重生效，未重复领取卡券）"
                        ),
                    )

                # 独立路径 2：首次新领卡前置状态白名单校验（仅允许明确已付款待发货 pending_ship 的订单新领卡；
                # 未付款、取消、退款中、由其他渠道已发货/已完成且无本地发货凭据、状态不明均严禁新领卡）
                latest_order = db_manager.get_order_by_id(order_id) or latest_order
                normalized_order_status = db_manager._normalize_order_status(latest_order.get('order_status'))
                if normalized_order_status not in EXTERNAL_INITIAL_DELIVERABLE_ORDER_STATUSES:
                    status_block_msg = (
                        f"订单当前状态({normalized_order_status or 'unknown'})不满足外部首次发货条件，"
                        f"仅允许已付款待发货(pending_ship)订单领卡发货"
                    )
                    db_manager.create_delivery_log(
                        user_id=user_id,
                        cookie_id=cookie_id,
                        order_id=order_id,
                        item_id=item_id,
                        buyer_id=buyer_id,
                        buyer_nick=latest_order.get('buyer_nick'),
                        rule_id=None,
                        rule_keyword=None,
                        card_type=None,
                        match_mode='blocked_order_status',
                        channel='external',
                        status='skipped',
                        reason=status_block_msg,
                    )
                    return _finish_request(
                        status_val='failed',
                        delivered_val=False,
                        requires_review=False,
                        error_code='ORDER_STATUS_NOT_DELIVERABLE',
                        message=status_block_msg,
                    )

                # 调用统一发货引擎：服务端可信传入 delivery_trigger='external' 与受控上下文
                unit_index = remaining_units[0]
                delivery_result = await xianyu_instance._auto_delivery(
                    item_id=item_id,
                    item_title=item_title,
                    order_id=order_id,
                    send_user_id=buyer_id,
                    include_meta=True,
                    delivery_unit_index=unit_index,
                    delivery_trigger='external',
                    delivery_context={
                        'delivery_request_id': delivery_request_id,
                        'idempotency_key': idempotency_key,
                        'delivery_token': delivery_token,
                    },
                    expected_quantity=expected_quantity,
                )

                if not isinstance(delivery_result, dict):
                    delivery_result = {
                        'success': bool(delivery_result),
                        'outcome': 'ok' if delivery_result else 'failed',
                        'content': delivery_result if delivery_result else None,
                    }

                outcome = delivery_result.get('outcome') or ('ok' if delivery_result.get('success') else 'failed')
                rule_id_val = delivery_result.get('rule_id')
                rule_keyword = delivery_result.get('rule_keyword')
                card_type = delivery_result.get('card_type')
                card_id = delivery_result.get('card_id')
                match_mode = delivery_result.get('match_mode')
                err_code = delivery_result.get('error_code')
                err_msg = delivery_result.get('error') or '外部授权发货失败'

                if outcome == 'pending':
                    db_manager.create_delivery_log(
                        user_id=user_id,
                        cookie_id=cookie_id,
                        order_id=order_id,
                        item_id=item_id,
                        buyer_id=buyer_id,
                        buyer_nick=order.get('buyer_nick'),
                        rule_id=rule_id_val,
                        rule_keyword=rule_keyword,
                        card_type=card_type,
                        match_mode=match_mode,
                        channel='external',
                        status='pending',
                        reason=err_msg,
                    )
                    return _finish_request(
                        status_val='pending',
                        delivered_val=False,
                        requires_review=False,
                        error_code=err_code or 'DELIVERY_PENDING',
                        message=err_msg,
                        rule_id_val=rule_id_val,
                    )

                if outcome == 'unknown':
                    is_existing_review_lock = (err_code == 'ORDER_NEEDS_REVIEW')
                    db_manager.create_delivery_log(
                        user_id=user_id,
                        cookie_id=cookie_id,
                        order_id=order_id,
                        item_id=item_id,
                        buyer_id=buyer_id,
                        buyer_nick=order.get('buyer_nick'),
                        rule_id=rule_id_val,
                        rule_keyword=rule_keyword,
                        card_type=card_type,
                        match_mode=match_mode,
                        channel='external',
                        status='unknown',
                        reason=err_msg,
                    )
                    if is_existing_review_lock:
                        finished_payload = _finish_request(
                            status_val='failed',
                            delivered_val=False,
                            requires_review=False,
                            error_code='ORDER_NEEDS_REVIEW',
                            message=err_msg,
                            rule_id_val=rule_id_val,
                        )
                        finished_payload['status'] = 'unknown'
                        finished_payload['requires_manual_review'] = True
                        return JSONResponse(status_code=409, content=finished_payload)
                    return _finish_request(
                        status_val='unknown',
                        delivered_val=False,
                        requires_review=True,
                        error_code=err_code or 'API_RESULT_UNKNOWN',
                        message=err_msg,
                        rule_id_val=rule_id_val,
                    )

                if outcome != 'ok' or not delivery_result.get('content'):
                    log_status = 'skipped' if outcome == 'blocked_trigger' else 'failed'
                    db_manager.create_delivery_log(
                        user_id=user_id,
                        cookie_id=cookie_id,
                        order_id=order_id,
                        item_id=item_id,
                        buyer_id=buyer_id,
                        buyer_nick=order.get('buyer_nick'),
                        rule_id=rule_id_val,
                        rule_keyword=rule_keyword,
                        card_type=card_type,
                        match_mode=match_mode,
                        channel='external',
                        status=log_status,
                        reason=err_msg,
                    )
                    return _finish_request(
                        status_val='failed',
                        delivered_val=False,
                        requires_review=False,
                        error_code=err_code or 'EXTERNAL_DELIVERY_FAILED',
                        message=err_msg,
                        rule_id_val=rule_id_val,
                    )

                delivery_steps = delivery_result.get('delivery_steps') or xianyu_instance._build_delivery_steps(
                    delivery_result.get('content'),
                    delivery_result.get('card_description', ''),
                )
                rule_meta = {
                    'success': True,
                    'rule_id': rule_id_val,
                    'rule_keyword': rule_keyword,
                    'card_id': card_id,
                    'card_type': card_type,
                    'match_mode': match_mode,
                    'order_spec_mode': delivery_result.get('order_spec_mode'),
                    'rule_spec_mode': delivery_result.get('rule_spec_mode'),
                    'item_config_mode': delivery_result.get('item_config_mode'),
                    'data_card_pending_consume': delivery_result.get('data_card_pending_consume'),
                    'data_line': delivery_result.get('data_line'),
                    'data_reservation_id': delivery_result.get('data_reservation_id'),
                    'data_reservation_status': delivery_result.get('data_reservation_status'),
                    'delivery_unit_index': unit_index,
                }
                if not delivery_steps:
                    fail_msg = '发货步骤构建失败'
                    xianyu_instance._release_data_reservation_if_needed(rule_meta, error=fail_msg)
                    needs_post_claim_review = card_type in {'api', 'yifan_api'}
                    db_manager.create_delivery_log(
                        user_id=user_id,
                        cookie_id=cookie_id,
                        order_id=order_id,
                        item_id=item_id,
                        buyer_id=buyer_id,
                        buyer_nick=order.get('buyer_nick'),
                        rule_id=rule_id_val,
                        rule_keyword=rule_keyword,
                        card_type=card_type,
                        match_mode=match_mode,
                        channel='external',
                        status='unknown' if needs_post_claim_review else 'failed',
                        reason=fail_msg,
                    )
                    return _finish_request(
                        status_val='unknown' if needs_post_claim_review else 'failed',
                        delivered_val=False,
                        requires_review=needs_post_claim_review,
                        error_code='DELIVERY_STEPS_BUILD_FAILED',
                        message=fail_msg,
                        rule_id_val=rule_id_val,
                    )

                ws = getattr(xianyu_instance, 'ws', None)
                if ws is not None and getattr(ws, 'closed', False):
                    ws = None
                ext_chat_id = buyer_id
                if ws:
                    sid = order.get('sid', '')
                    if sid:
                        ext_chat_id = sid.replace('@goofish', '')

                try:
                    if ws:
                        await xianyu_instance._send_delivery_steps(
                            ws,
                            ext_chat_id,
                            buyer_id,
                            delivery_steps,
                            log_prefix=f"外部授权发货 order_id={order_id} req={delivery_request_id}",
                        )
                    else:
                        await xianyu_instance.send_delivery_steps_once(buyer_id, item_id, delivery_steps)
                except Exception as send_err:
                    send_err_text = redact_secret(str(send_err), delivery_token)
                    xianyu_instance._release_data_reservation_if_needed(
                        rule_meta,
                        error=f"外部授权发货消息发送失败: {send_err_text}",
                    )
                    # API 与亦凡卡券此时上游均已返回卡密或已提交上游订单，消息发送失败进入待核查态防止盲目重复领卡/重复下单
                    needs_review_after_send = card_type in {'api', 'yifan_api'}
                    db_manager.create_delivery_log(
                        user_id=user_id,
                        cookie_id=cookie_id,
                        order_id=order_id,
                        item_id=item_id,
                        buyer_id=buyer_id,
                        buyer_nick=order.get('buyer_nick'),
                        rule_id=rule_id_val,
                        rule_keyword=rule_keyword,
                        card_type=card_type,
                        match_mode=match_mode,
                        channel='external',
                        status='unknown' if needs_review_after_send else 'failed',
                        reason=f"外部授权发货消息发送失败: {send_err_text}",
                    )
                    return _finish_request(
                        status_val='unknown' if needs_review_after_send else 'failed',
                        delivered_val=False,
                        requires_review=needs_review_after_send,
                        error_code='WS_SEND_FAILED_AFTER_CLAIM' if needs_review_after_send else 'WS_SEND_FAILED',
                        message=(
                            f"已从上游获取到卡券内容但发送买家消息失败，已转入待核查防止重复领卡: {send_err_text}"
                            if needs_review_after_send else
                            f"外部授权发货消息发送失败: {send_err_text}"
                        ),
                        rule_id_val=rule_id_val,
                    )

                if not xianyu_instance._mark_data_reservation_sent_if_needed(rule_meta):
                    xianyu_instance._release_data_reservation_if_needed(rule_meta, error='外部发货标记预占已发送失败')
                    return _finish_request(
                        status_val='failed',
                        delivered_val=False,
                        requires_review=False,
                        error_code='DATA_RESERVATION_MARK_FAILED',
                        message='批量数据预占标记已发送失败',
                        rule_id_val=rule_id_val,
                    )

                xianyu_instance._persist_delivery_finalization_state(
                    order_id=order_id,
                    item_id=item_id,
                    buyer_id=buyer_id,
                    delivery_meta=rule_meta,
                    channel='external',
                    status='sent',
                )

                finalize_result = await xianyu_instance._finalize_delivery_after_send(
                    delivery_meta=rule_meta,
                    order_id=order_id,
                    item_id=item_id,
                )
                if not finalize_result.get('success'):
                    fin_err = finalize_result.get('error') or '消息已发送但平台确认发货或收尾失败'
                    if hasattr(xianyu_instance, '_is_platform_confirm_failure_error') and xianyu_instance._is_platform_confirm_failure_error(fin_err):
                        xianyu_instance._mark_delivery_pending_platform_confirm(
                            order_id=order_id,
                            item_id=item_id,
                            buyer_id=buyer_id,
                            delivery_meta=rule_meta,
                            confirm_error=fin_err,
                            expected_quantity=expected_quantity,
                            context="外部授权发货发送成功后平台确认失败",
                        )
                    else:
                        xianyu_instance._persist_delivery_finalization_state(
                            order_id=order_id,
                            item_id=item_id,
                            buyer_id=buyer_id,
                            delivery_meta=rule_meta,
                            channel='external',
                            status='sent',
                            last_error=fin_err,
                        )
                    db_manager.create_delivery_log(
                        user_id=user_id,
                        cookie_id=cookie_id,
                        order_id=order_id,
                        item_id=item_id,
                        buyer_id=buyer_id,
                        buyer_nick=order.get('buyer_nick'),
                        rule_id=rule_id_val,
                        rule_keyword=rule_keyword,
                        card_type=card_type,
                        match_mode=match_mode,
                        channel='external',
                        status='failed',
                        reason=fin_err,
                    )
                    publish_order_update_event(order_id, source='external_delivery_pending_finalize')
                    return _finish_request(
                        status_val='pending_finalize',
                        delivered_val=False,
                        requires_review=False,
                        error_code='PLATFORM_CONFIRM_PENDING',
                        message=fin_err,
                        rule_id_val=rule_id_val,
                    )

                xianyu_instance._persist_delivery_finalization_state(
                    order_id=order_id,
                    item_id=item_id,
                    buyer_id=buyer_id,
                    delivery_meta=rule_meta,
                    channel='external',
                    status='finalized',
                )
                xianyu_instance._sync_order_delivery_progress(
                    order_id=order_id,
                    cookie_id=cookie_id,
                    expected_quantity=expected_quantity,
                    context="外部授权发货成功",
                )
                publish_order_update_event(order_id, source='external_delivery')
                db_manager.create_delivery_log(
                    user_id=user_id,
                    cookie_id=cookie_id,
                    order_id=order_id,
                    item_id=item_id,
                    buyer_id=buyer_id,
                    buyer_nick=order.get('buyer_nick'),
                    rule_id=rule_id_val,
                    rule_keyword=rule_keyword,
                    card_type=card_type,
                    match_mode=match_mode,
                    channel='external',
                    status='success',
                    reason=f'外部授权发货成功 (request_id={delivery_request_id})',
                )
                return _finish_request(
                    status_val='succeeded',
                    delivered_val=True,
                    requires_review=False,
                    error_code=None,
                    message='外部授权发货成功，已完成消息发送与平台确认发货',
                    rule_id_val=rule_id_val,
                )

            try:
                if hasattr(xianyu_instance, '_acquire_order_lock'):
                    async with xianyu_instance._acquire_order_lock(order_id, timeout=45.0):
                        return await _run_locked_external_delivery()
                return await _run_locked_external_delivery()
            except asyncio.TimeoutError:
                return _finish_request(
                    status_val='failed',
                    delivered_val=False,
                    requires_review=False,
                    error_code='ORDER_LOCK_TIMEOUT',
                    message='订单正在其他发货流程中，获取订单锁超时，请先查询状态后再决定是否重试',
                )

        return await _run_live_instance_on_manager_loop(
            cookie_id,
            _execute_external_delivery_on_manager_loop,
            timeout=None,
        )
    except HTTPException:
        raise
    except Exception as exc:
        safe_exc = redact_secret(str(exc), delivery_token)
        log_with_user('error', f"外部授权发货异常: order_id={order_id}, request_id={delivery_request_id}, err={safe_exc}", auth_log_user)
        return _finish_request(
            status_val='unknown',
            delivered_val=False,
            requires_review=True,
            error_code='EXTERNAL_DELIVERY_EXCEPTION',
            message=f"外部授权发货处理异常，结果不确定已转入待核查: {safe_exc}",
        )


@app.get('/api/external/orders/{order_id}/delivery-status')
def get_external_order_delivery_status(
    order_id: str,
    external_auth: Dict[str, Any] = Depends(require_external_token('orders:read')),
):
    """外部最小权限查询接口：按订单号查询当前发货状态、进度与外部请求历史。"""
    from db_manager import db_manager

    user_id = external_auth['user_id']
    order = db_manager.get_order_by_id(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")

    cookie_id = order.get('cookie_id')
    cookie_info = db_manager.get_cookie_details(cookie_id) if cookie_id else None
    if not cookie_info or cookie_info.get('user_id') != user_id:
        raise HTTPException(status_code=403, detail="无权查询此订单")

    try:
        expected_quantity = max(1, int(order.get('quantity') or 1))
    except (TypeError, ValueError):
        expected_quantity = 1

    progress = db_manager.get_delivery_progress_summary(order_id, expected_quantity=expected_quantity)
    requests_list = db_manager.list_external_delivery_requests(user_id=user_id, order_id=order_id, limit=20)
    review_blocker = db_manager.get_unresolved_external_delivery_review(user_id=user_id, order_id=order_id)

    return {
        "success": True,
        "order_id": order_id,
        "item_id": order.get('item_id'),
        "order_status": order.get('order_status'),
        "quantity": expected_quantity,
        "requires_manual_review": bool(review_blocker),
        "blocking_request_id": review_blocker.get('delivery_request_id') if review_blocker else None,
        "delivery_progress": progress,
        "latest_request": (
            _build_external_delivery_response_payload(
                requests_list[0],
                order_status=order.get('order_status'),
                delivery_progress=progress,
            )
            if requests_list else None
        ),
        "requests": [
            _build_external_delivery_response_payload(
                rec,
                order_status=order.get('order_status'),
                delivery_progress=progress,
            )
            for rec in requests_list
        ],
    }


@app.get('/api/external/orders/count')
def external_count_orders(
    cookie_id: str = Query(...),
    item_id: str = Query(...),
    buyer_id: str = Query(...),
    external_auth: Dict[str, Any] = Depends(require_external_token('orders:read')),
):
    """外部最小权限查询：统计某买家在某商品下的已付款有效订单数（排除待付款/处理中/退款中/已取消，防重复发货）。"""
    from db_manager import db_manager

    cookie_id = (cookie_id or '').strip()
    item_id = (item_id or '').strip()
    buyer_id = (buyer_id or '').strip()
    if not cookie_id or not item_id or not buyer_id:
        raise HTTPException(status_code=400, detail="cookie_id、item_id、buyer_id 不能为空")

    user_id = external_auth['user_id']
    cookie_info = db_manager.get_cookie_details(cookie_id)
    if not cookie_info or cookie_info.get('user_id') != user_id:
        raise HTTPException(status_code=403, detail="无权查询该账号的订单")

    try:
        order_count, quantity = db_manager.count_valid_orders_by_item_buyer(cookie_id, item_id, buyer_id)
    except Exception as e:
        logger.error(
            f"查询外部有效订单数失败: cookie_id={cookie_id}, item_id={item_id}, "
            f"buyer_id={buyer_id}, err={mask_sensitive_text(e)}"
        )
        raise HTTPException(status_code=500, detail="查询有效订单数失败")

    return {
        "success": True,
        "cookie_id": cookie_id,
        "item_id": item_id,
        "buyer_id": buyer_id,
        "order_count": order_count,
        "quantity": quantity,
    }

@app.get('/api/external/delivery-requests/{delivery_request_id}')
def get_external_delivery_request_status(
    delivery_request_id: str,
    external_auth: Dict[str, Any] = Depends(require_external_token('orders:read')),
):
    """外部最小权限查询接口：按 delivery_request_id 查询单次外部发货请求结果。"""
    from db_manager import db_manager

    user_id = external_auth['user_id']
    record = db_manager.get_external_delivery_request_by_request_id(user_id, delivery_request_id)
    if not record:
        raise HTTPException(status_code=404, detail="外部发货请求记录不存在")

    order_id = record.get('order_id')
    order = db_manager.get_order_by_id(order_id) if order_id else None
    try:
        expected_quantity = max(1, int((order or {}).get('quantity') or 1))
    except (TypeError, ValueError):
        expected_quantity = 1
    progress = db_manager.get_delivery_progress_summary(order_id, expected_quantity=expected_quantity) if order_id else None

    return _build_external_delivery_response_payload(
        record,
        order_status=(order or {}).get('order_status'),
        delivery_progress=progress,
    )


@app.post('/api/orders/{order_id}/refresh')
async def refresh_order_status(order_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """刷新订单状态 - 从闲鱼平台获取最新订单状态"""
    try:
        from db_manager import db_manager
        import cookie_manager

        user_id = current_user['user_id']
        log_with_user('info', f"刷新订单状态请求: 订单 {order_id}", current_user)

        # 获取订单信息
        order = db_manager.get_order_by_id(order_id)
        if not order:
            return {"success": False, "updated": False, "message": "订单不存在"}

        old_status = order.get('order_status', '')

        # 验证订单属于当前用户
        cookie_id = order.get('cookie_id')
        if not cookie_id:
            return {"success": False, "updated": False, "message": "订单缺少账号信息"}

        cookie_info = db_manager.get_cookie_details(cookie_id)
        if not cookie_info or cookie_info.get('user_id') != user_id:
            return {"success": False, "updated": False, "message": "无权操作此订单"}

        # 获取 XianyuLive 实例
        xianyu_instance = cookie_manager.manager.get_xianyu_instance(cookie_id) if cookie_manager.manager else None
        if not xianyu_instance:
            return {"success": False, "updated": False, "message": f"账号 {cookie_id} 未运行，请先启动账号"}

        # 获取订单详情（强制从闲鱼平台获取最新信息，跳过缓存）
        item_id = order.get('item_id')
        buyer_id = order.get('buyer_id')
        sid = order.get('sid')

        result = await _run_live_instance_on_manager_loop(
            cookie_id,
            lambda: xianyu_instance.fetch_order_detail_info(
                order_id=order_id,
                item_id=item_id,
                buyer_id=buyer_id,
                sid=sid,
                force_refresh=True  # 强制刷新，跳过缓存
            ),
            timeout=90,
        )

        if result:
            # 获取更新后的订单信息
            updated_order = db_manager.get_order_by_id(order_id)
            new_status = updated_order.get('order_status', '') if updated_order else ''
            status_changed = old_status != new_status
            log_with_user('info', f"刷新订单状态成功: 订单 {order_id}, 状态: {old_status} -> {new_status}", current_user)
            return {
                "success": True,
                "updated": status_changed,
                "new_status": new_status,
                "message": f"状态已更新: {new_status}" if status_changed else "订单状态无变化"
            }
        else:
            log_with_user('warning', f"刷新订单状态失败: 订单 {order_id}", current_user)
            return {"success": False, "updated": False, "message": "获取订单详情失败，请稍后重试"}

    except HTTPException as e:
        log_with_user('error', f"刷新订单状态异常: 订单 {order_id} - {e.detail}", current_user)
        return {"success": False, "updated": False, "message": f"刷新失败: {e.detail}"}
    except Exception as e:
        log_with_user('error', f"刷新订单状态异常: 订单 {order_id} - {str(e)}", current_user)
        import traceback
        logger.error(f"刷新订单状态异常堆栈: {traceback.format_exc()}")
        return {"success": False, "updated": False, "message": f"刷新失败: {str(e)}"}


# ==================== 自动更新接口 ====================

from auto_updater import get_updater, UpdateStatus, init_updater
from pydantic import BaseModel as PydanticBaseModel

class UpdateCheckResponse(PydanticBaseModel):
    """更新检查响应"""
    has_update: bool
    current_version: str
    new_version: str = ""
    description: str = ""
    changelog: list = []
    files_count: int = 0
    total_size: int = 0
    release_date: str = ""


class UpdateProgressResponse(PydanticBaseModel):
    """更新进度响应"""
    status: str
    current_file: str = ""
    current_index: int = 0
    total_files: int = 0
    downloaded_bytes: int = 0
    total_bytes: int = 0
    message: str = ""
    error: str = ""


class UpdateResultResponse(PydanticBaseModel):
    """更新结果响应"""
    success: bool
    message: str
    updated_files: list = []
    deleted_files: list = []
    needs_restart: bool = False
    new_version: str = ""


@app.get('/api/update/check')
async def check_for_updates(current_user: Dict[str, Any] = Depends(get_current_user)):
    """
    检查是否有可用更新
    
    返回更新信息，包括新版本号、更新内容等
    """
    try:
        updater = get_updater()
        manifest = await updater.check_for_updates()
        git_commit = updater.get_local_git_commit()
        
        if manifest is None:
            if updater.last_version_relation == "check_failed":
                err_msg = updater.last_check_error or "检查更新失败，请稍后重试"
                return {
                    "success": False,
                    "message": err_msg,
                    "data": {
                        "has_update": False,
                        "status": "check_failed",
                        "current_version": updater.current_version,
                        "git_commit": git_commit,
                        "message": err_msg,
                    }
                }
            if updater.last_version_relation == "local_ahead":
                ahead_msg = (
                    f"当前版本 {updater.current_version} 领先于最新发布 {updater.last_remote_version}"
                )
                return {
                    "success": True,
                    "data": {
                        "has_update": False,
                        "status": "local_ahead",
                        "current_version": updater.current_version,
                        "latest_version": updater.last_remote_version,
                        "git_commit": git_commit,
                        "message": ahead_msg,
                    }
                }
            return {
                "success": True,
                "data": {
                    "has_update": False,
                    "status": "up_to_date",
                    "current_version": updater.current_version,
                    "latest_version": updater.last_remote_version or updater.current_version,
                    "git_commit": git_commit,
                    "message": "已是最新版本"
                }
            }
        
        # 获取需要更新的文件
        files_to_update = await updater.get_files_to_update(manifest)
        files_to_delete = await updater.get_files_to_delete(manifest)
        total_size = sum(f.size for f in files_to_update)

        if not files_to_update and not files_to_delete:
            return {
                "success": True,
                "data": {
                    "has_update": False,
                    "status": "up_to_date",
                    "current_version": updater.current_version,
                    "latest_version": manifest.version,
                    "git_commit": git_commit,
                    "message": "已是最新版本"
                }
            }
        
        return {
            "success": True,
            "data": {
                "has_update": True,
                "status": "update_available",
                "current_version": updater.current_version,
                "latest_version": manifest.version,
                "new_version": manifest.version,
                "git_commit": git_commit,
                "description": manifest.description,
                "changelog": manifest.changelog or [],
                "files_count": len(files_to_update),
                "deleted_files_count": len(files_to_delete),
                "total_size": total_size,
                "release_date": manifest.release_date,
                "files": [
                    {
                        "path": f.path,
                        "size": f.size,
                        "requires_restart": f.requires_restart,
                        "description": f.description
                    }
                    for f in files_to_update
                ],
                "deleted_files": [
                    {
                        "path": f.path,
                        "requires_restart": f.requires_restart,
                        "description": f.description
                    }
                    for f in files_to_delete
                ]
            }
        }
        
    except Exception as e:
        logger.error(f"检查更新失败: {e}")
        return {
            "success": False,
            "message": f"检查更新失败: {str(e)}"
        }


@app.post('/api/update/apply')
async def apply_updates(admin_user: Dict[str, Any] = Depends(require_admin)):
    """
    应用更新
    
    下载并安装所有可用更新（仅管理员；Docker 环境下默认禁用）
    """
    try:
        if is_docker_hot_update_blocked():
            raise HTTPException(
                status_code=403,
                detail="Docker 容器环境默认禁用在线热更新，请拉取最新镜像升级（如需放开请显式设置 ALLOW_DOCKER_HOT_UPDATE=true）",
            )
        
        updater = get_updater()
        
        log_with_user('info', "开始执行自动更新", admin_user)
        
        result = await updater.perform_update()
        
        if result["success"]:
            log_with_user('info', f"更新完成: {result['message']}", admin_user)
        else:
            log_with_user('error', f"更新失败: {result['message']}", admin_user)
        
        return {
            "success": result["success"],
            "data": result
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"应用更新失败: {e}")
        return {
            "success": False,
            "message": f"应用更新失败: {str(e)}"
        }


@app.get('/api/update/progress')
async def get_update_progress(admin_user: Dict[str, Any] = Depends(require_admin)):
    """
    获取更新进度（仅管理员）
    
    返回当前更新状态和进度信息
    """
    try:
        updater = get_updater()
        progress = updater.progress
        
        return {
            "success": True,
            "data": {
                "status": progress.status.value,
                "current_file": progress.current_file,
                "current_index": progress.current_index,
                "total_files": progress.total_files,
                "downloaded_bytes": progress.downloaded_bytes,
                "total_bytes": progress.total_bytes,
                "message": progress.message,
                "error": progress.error
            }
        }
        
    except Exception as e:
        logger.error(f"获取更新进度失败: {e}")
        return {
            "success": False,
            "message": f"获取更新进度失败: {str(e)}"
        }


@app.get('/api/update/local-hashes')
async def get_local_file_hashes(admin_user: Dict[str, Any] = Depends(require_admin)):
    """
    获取本地文件哈希值（仅管理员）
    
    用于服务端比对哪些文件需要更新
    """
    try:
        updater = get_updater()
        hashes = updater.get_local_file_hashes()
        
        return {
            "success": True,
            "data": {
                "version": updater.current_version,
                "files": hashes,
                "count": len(hashes)
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取文件哈希失败: {e}")
        return {
            "success": False,
            "message": f"获取文件哈希失败: {str(e)}"
        }


@app.post('/api/update/cleanup-backups')
async def cleanup_old_backups(days: int = 7, admin_user: Dict[str, Any] = Depends(require_admin)):
    """
    清理旧的备份文件（仅管理员）
    
    Args:
        days: 保留天数，默认7天
    """
    try:
        updater = get_updater()
        updater.cleanup_old_backups(keep_days=days)
        
        log_with_user('info', f"清理了 {days} 天前的备份文件", admin_user)
        
        return {
            "success": True,
            "message": f"已清理 {days} 天前的备份文件"
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"清理备份失败: {e}")
        return {
            "success": False,
            "message": f"清理备份失败: {str(e)}"
        }


@app.get('/api/update/file-changes')
async def get_file_changes(admin_user: Dict[str, Any] = Depends(require_admin)):
    """
    比较当前文件与上次更新后的哈希清单（仅管理员）
    
    用于检测哪些文件在更新后被本地修改过
    """
    try:
        updater = get_updater()
        result = updater.compare_file_hashes()
        
        return {
            "success": True,
            "data": result
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"比较文件变化失败: {e}")
        return {
            "success": False,
            "message": f"比较文件变化失败: {str(e)}"
        }


@app.post('/api/update/save-hashes')
async def save_current_hashes(admin_user: Dict[str, Any] = Depends(require_admin)):
    """
    手动保存当前文件的哈希清单（仅管理员）
    
    用于记录当前状态，以便以后比较
    """
    try:
        updater = get_updater()
        updater.save_file_hashes(updater.current_version)
        
        log_with_user('info', "手动保存文件哈希清单", admin_user)
        
        return {
            "success": True,
            "message": "文件哈希清单已保存"
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"保存哈希清单失败: {e}")
        return {
            "success": False,
            "message": f"保存哈希清单失败: {str(e)}"
        }


@app.get('/api/update/saved-hashes')
async def get_saved_hashes(admin_user: Dict[str, Any] = Depends(require_admin)):
    """
    获取上次保存的文件哈希清单（仅管理员）
    """
    try:
        updater = get_updater()
        saved_hashes = updater.load_file_hashes()
        
        if saved_hashes is None:
            return {
                "success": True,
                "data": None,
                "message": "没有保存的哈希清单"
            }
        
        return {
            "success": True,
            "data": {
                "version": saved_hashes.get("version"),
                "updated_at": saved_hashes.get("updated_at"),
                "total_files": saved_hashes.get("total_files"),
                "last_updated_files": saved_hashes.get("last_updated_files", []),
                "last_updated_count": saved_hashes.get("last_updated_count", 0)
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取哈希清单失败: {e}")
        return {
            "success": False,
            "message": f"获取哈希清单失败: {str(e)}"
        }


@app.post('/api/update/restart')
async def restart_application(admin_user: Dict[str, Any] = Depends(require_admin)):
    """
    重启应用（用于更新后重启；仅管理员，Docker 环境下默认禁用）
    
    注意：此操作会重启整个应用
    """
    try:
        if is_docker_hot_update_blocked():
            raise HTTPException(
                status_code=403,
                detail="Docker 容器环境默认禁用应用内自重启，请通过容器编排重启（如需放开请显式设置 ALLOW_DOCKER_HOT_UPDATE=true）",
            )
        
        log_with_user('info', "用户请求重启应用", admin_user)
        
        import subprocess
        import sys
        
        # 返回响应后异步重启
        async def delayed_restart():
            await asyncio.sleep(2)  # 等待2秒让响应返回
            logger.info("正在重启应用...")
            
            # 获取当前Python解释器和脚本路径
            python = sys.executable
            script = sys.argv[0]
            
            # 在Windows上使用start命令启动新进程
            if sys.platform == 'win32':
                subprocess.Popen(
                    [python, script],
                    creationflags=subprocess.CREATE_NEW_CONSOLE
                )
            else:
                # Linux/Mac
                subprocess.Popen([python, script])
            
            # 退出当前进程
            os._exit(0)
        
        # 创建后台任务
        asyncio.create_task(delayed_restart())
        
        return {
            "success": True,
            "message": "应用将在2秒后重启"
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"重启应用失败: {e}")
        return {
            "success": False,
            "message": f"重启应用失败: {str(e)}"
        }


# ==================== 一键擦亮API ====================

item_polish_jobs = ItemPolishJobs()


async def _execute_manual_item_polish(cid: str, cookies_str: str, on_progress=None):
    batch_id = f"manual_polish_{uuid.uuid4()}"
    try:
        from XianyuAutoAsync import XianyuLive

        xianyu_instance = XianyuLive(cookies_str, cid, register_instance=False)
        try:
            result = await xianyu_instance.polish_all_items(on_progress=on_progress)
        finally:
            await xianyu_instance.close_session()
        total = int(result.get('total') or 0)
        polished = int(result.get('polished') or 0)
        failed = int(result.get('failed') or 0)
        if result.get('success') and failed == 0 and not result.get('partial'):
            status = 'success'
        elif result.get('success') and polished > 0:
            status = 'partial_success'
        else:
            status = 'failed'
        message = result.get('message') or f"擦亮完成：总计 {total}，成功 {polished}，失败 {failed}"
        db_manager.add_scheduled_task_log(
            batch_id=batch_id, task_type='item_polish', cookie_id=cid,
            object_id='all_items', status=status, message=message, raw_response=result,
        )
        return result
    except asyncio.CancelledError:
        db_manager.add_scheduled_task_log(
            batch_id=batch_id, task_type='item_polish', cookie_id=cid,
            status='failed', message='擦亮任务已中断，部分商品可能已经处理',
        )
        raise
    except Exception:
        db_manager.add_scheduled_task_log(
            batch_id=batch_id, task_type='item_polish', cookie_id=cid,
            status='failed', message='擦亮任务异常中断，部分商品可能已经处理',
        )
        return {'success': False, 'message': '擦亮任务异常中断，请查看任务日志'}


@app.post("/accounts/{cid}/polish-items")
async def polish_account_items(
    cid: str, current_user: Dict[str, Any] = Depends(get_current_user), background: bool = False,
):
    """擦亮指定账号的所有在售商品"""
    try:
        cid = _ensure_cookie_access(cid, current_user)
        cookie_info = db_manager.get_cookie_by_id(cid)
        batch_id = f"manual_polish_{uuid.uuid4()}"
        if not cookie_info:
            db_manager.add_scheduled_task_log(
                batch_id=batch_id,
                task_type='item_polish',
                cookie_id=cid,
                status='failed',
                message='未找到指定的账号信息',
            )
            return {"success": False, "message": "未找到指定的账号信息"}

        cookies_str = cookie_info.get('cookies_str', '')
        if not cookies_str:
            db_manager.add_scheduled_task_log(
                batch_id=batch_id,
                task_type='item_polish',
                cookie_id=cid,
                status='failed',
                message='账号cookie信息为空',
            )
            return {"success": False, "message": "账号cookie信息为空"}

        if background:
            job = item_polish_jobs.start(
                cid, current_user['user_id'],
                lambda progress: _execute_manual_item_polish(cid, cookies_str, progress),
            )
            return {'success': True, 'accepted': True, 'job': job}
        return await _execute_manual_item_polish(cid, cookies_str)
    except HTTPException:
        raise
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except Exception as e:
        logger.error(f"擦亮账号商品异常: {str(e)}")
        try:
            db_manager.add_scheduled_task_log(
                batch_id=f"manual_polish_{uuid.uuid4()}",
                task_type='item_polish',
                cookie_id=cid,
                status='failed',
                message=f"擦亮异常: {str(e)}",
            )
        except Exception:
            pass
        return {"success": False, "message": f"擦亮异常: {str(e)}"}


@app.get("/accounts/{cid}/polish-items/{job_id}")
async def get_item_polish_job(cid: str, job_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    cid = _ensure_cookie_access(cid, current_user)
    try:
        job = item_polish_jobs.get(job_id, cid, current_user['user_id'])
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {'success': True, 'job': job}


# ==================== 定时任务管理API ====================

def _parse_enabled_flag(value):
    """将不同类型的 enabled 入参统一转换为 0/1"""
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return 1 if int(value) else 0
    if isinstance(value, str):
        return 1 if value.strip().lower() in {'1', 'true', 'yes', 'on'} else 0
    return 1 if value else 0


def _parse_run_hour(value, default=8):
    run_hour = default if value is None else int(value)
    if run_hour < 0 or run_hour > 23:
        raise ValueError("运行时间必须在 0-23 之间")
    return run_hour


def _parse_random_delay(value, default=10):
    random_delay_max = default if value is None else int(value)
    if random_delay_max < 0:
        raise ValueError("随机分钟不能小于 0")
    return random_delay_max

@app.post("/scheduled-tasks")
async def create_scheduled_task(request: dict, current_user: Dict[str, Any] = Depends(get_current_user)):
    """创建定时任务"""
    try:
        account_id = request.get('account_id', '').strip()
        run_hour = _parse_run_hour(request.get('run_hour', request.get('delay_minutes', 8)))
        random_delay_max = _parse_random_delay(request.get('random_delay_max', 10), 10)
        enabled = _parse_enabled_flag(request.get('enabled', True))

        if not account_id:
            return {"success": False, "message": "账号ID不能为空"}

        account_id = _ensure_cookie_access(account_id, current_user)

        name = f"每日擦亮-{account_id}"
        next_run_at = db_manager.calculate_next_daily_run(run_hour, random_delay_max, include_today=True)

        existing_task = db_manager.get_scheduled_task_by_account(
            account_id,
            user_id=current_user['user_id'],
            task_type='item_polish'
        )

        if existing_task:
            updated = db_manager.update_scheduled_task(
                existing_task['id'],
                name=name,
                interval_hours=24,
                delay_minutes=run_hour,
                random_delay_max=random_delay_max,
                enabled=enabled,
                next_run_at=next_run_at
            )
            if updated:
                task = db_manager.get_scheduled_task(existing_task['id'])
                return {
                    "success": True,
                    "message": "定时擦亮任务更新成功",
                    "task_id": existing_task['id'],
                    "task": task
                }
            return {"success": False, "message": "更新定时任务失败"}

        task_id = db_manager.create_scheduled_task(
            name=name, task_type='item_polish', account_id=account_id,
            user_id=current_user['user_id'],
            interval_hours=24, delay_minutes=run_hour,
            random_delay_max=random_delay_max,
            next_run_at=next_run_at,
            enabled=enabled
        )

        if task_id:
            task = db_manager.get_scheduled_task(task_id)
            return {"success": True, "message": "定时擦亮任务创建成功", "task_id": task_id, "task": task}
        else:
            return {"success": False, "message": "创建定时任务失败"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"创建定时任务异常: {str(e)}")
        return {"success": False, "message": f"创建定时任务异常: {str(e)}"}


@app.get("/scheduled-tasks")
async def list_scheduled_tasks(current_user: Dict[str, Any] = Depends(get_current_user)):
    """获取定时任务列表"""
    try:
        tasks = db_manager.get_scheduled_tasks(user_id=current_user['user_id'])
        return {"success": True, "tasks": tasks}
    except Exception as e:
        logger.error(f"获取定时任务列表异常: {str(e)}")
        return {"success": False, "message": f"获取定时任务列表异常: {str(e)}"}


@app.put("/scheduled-tasks/{task_id}")
async def update_scheduled_task(task_id: int, request: dict, current_user: Dict[str, Any] = Depends(get_current_user)):
    """更新定时任务"""
    try:
        task = db_manager.get_scheduled_task(task_id)
        if not task:
            return {"success": False, "message": "任务不存在"}
        if task['user_id'] != current_user['user_id']:
            return {"success": False, "message": "无权修改此任务"}

        kwargs = {}

        if 'name' in request:
            name = str(request.get('name') or '').strip()
            if name:
                kwargs['name'] = name

        if 'interval_hours' in request:
            kwargs['interval_hours'] = int(request.get('interval_hours', task.get('interval_hours', 24)))

        if 'run_hour' in request or 'delay_minutes' in request:
            kwargs['delay_minutes'] = _parse_run_hour(request.get('run_hour', request.get('delay_minutes')))

        if 'random_delay_max' in request:
            kwargs['random_delay_max'] = _parse_random_delay(
                request.get('random_delay_max'),
                task.get('random_delay_max', 10)
            )

        if 'enabled' in request:
            kwargs['enabled'] = _parse_enabled_flag(request.get('enabled'))

        effective_enabled = kwargs.get('enabled', 1 if task['enabled'] else 0)
        effective_run_hour = kwargs.get('delay_minutes', task.get('delay_minutes', 8))
        effective_random_delay = kwargs.get('random_delay_max', task.get('random_delay_max', 10))

        if task['task_type'] == 'item_polish' and effective_enabled:
            should_reschedule = (
                'delay_minutes' in kwargs or
                'random_delay_max' in kwargs or
                ('enabled' in kwargs and not task['enabled'])
            )
            if should_reschedule:
                kwargs['next_run_at'] = db_manager.calculate_next_daily_run(
                    effective_run_hour,
                    effective_random_delay,
                    include_today=True
                )

        if not kwargs:
            return {"success": False, "message": "没有可更新的字段"}

        if db_manager.update_scheduled_task(task_id, **kwargs):
            updated_task = db_manager.get_scheduled_task(task_id)
            return {"success": True, "message": "定时任务更新成功", "task": updated_task}
        else:
            return {"success": False, "message": "更新失败"}
    except Exception as e:
        logger.error(f"更新定时任务异常: {str(e)}")
        return {"success": False, "message": f"更新定时任务异常: {str(e)}"}


@app.delete("/scheduled-tasks/{task_id}")
async def delete_scheduled_task(task_id: int, current_user: Dict[str, Any] = Depends(get_current_user)):
    """删除定时任务"""
    try:
        task = db_manager.get_scheduled_task(task_id)
        if not task:
            return {"success": False, "message": "任务不存在"}
        if task['user_id'] != current_user['user_id']:
            return {"success": False, "message": "无权删除此任务"}

        if db_manager.delete_scheduled_task(task_id):
            return {"success": True, "message": "定时任务已删除"}
        else:
            return {"success": False, "message": "删除失败"}
    except Exception as e:
        logger.error(f"删除定时任务异常: {str(e)}")
        return {"success": False, "message": f"删除定时任务异常: {str(e)}"}


@app.put("/scheduled-tasks/{task_id}/toggle")
async def toggle_scheduled_task(task_id: int, current_user: Dict[str, Any] = Depends(get_current_user)):
    """启用/禁用定时任务"""
    try:
        task = db_manager.get_scheduled_task(task_id)
        if not task:
            return {"success": False, "message": "任务不存在"}
        if task['user_id'] != current_user['user_id']:
            return {"success": False, "message": "无权操作此任务"}

        new_enabled = 0 if task['enabled'] else 1
        update_kwargs = {'enabled': new_enabled}
        if new_enabled:
            update_kwargs['next_run_at'] = db_manager.calculate_next_daily_run(
                task.get('delay_minutes', 8),
                task.get('random_delay_max', 10),
                include_today=True
            )

        if db_manager.update_scheduled_task(task_id, **update_kwargs):
            status = "启用" if new_enabled else "禁用"
            updated_task = db_manager.get_scheduled_task(task_id)
            return {
                "success": True,
                "message": f"定时任务已{status}",
                "enabled": bool(new_enabled),
                "task": updated_task
            }
        else:
            return {"success": False, "message": "操作失败"}
    except Exception as e:
        logger.error(f"切换定时任务状态异常: {str(e)}")
        return {"success": False, "message": f"操作异常: {str(e)}"}


# ==================== 定时任务调度器 ====================

async def scheduled_task_checker():
    """每60秒检查并执行到期的定时任务"""
    while True:
        try:
            due_tasks = db_manager.get_due_tasks()
            for task in due_tasks:
                try:
                    account_id = task['account_id']
                    task_id = task['id']
                    task_type = task['task_type']

                    logger.info(f"执行定时任务: {task['name']} (ID: {task_id}, 账号: {account_id})")

                    if task_type == 'item_polish':
                        cookie_details = db_manager.get_cookie_details(account_id)
                        if not cookie_details:
                            logger.warning(f"定时任务 {task_id} 账号 {account_id} 不存在，跳过")
                            result = {"success": False, "message": "账号不存在"}
                        elif task.get('user_id') is not None and cookie_details.get('user_id') != task.get('user_id'):
                            logger.warning(f"定时任务 {task_id} 账号 {account_id} 归属不匹配，拒绝执行")
                            result = {"success": False, "message": "账号归属不匹配"}
                        else:
                            cookies_str = cookie_details.get('value', '') or ''
                            if not cookies_str:
                                result = {"success": False, "message": "账号cookie为空"}
                            else:
                                from XianyuAutoAsync import XianyuLive
                                xianyu_instance = XianyuLive(cookies_str, account_id, register_instance=False)
                                try:
                                    result = await xianyu_instance.polish_all_items()
                                finally:
                                    await xianyu_instance.close_session()
                    else:
                        result = {"success": False, "message": f"未知任务类型: {task_type}"}

                    run_hour = task.get('delay_minutes', 8)  # delay_minutes 复用为每日运行小时
                    random_max = task.get('random_delay_max', 10)
                    next_run_str = db_manager.calculate_next_daily_run(
                        run_hour,
                        random_max,
                        include_today=False
                    )

                    db_manager.update_task_run_result(task_id, result, next_run_str)
                    try:
                        total = int(result.get('total') or 0) if isinstance(result, dict) else 0
                        polished = int(result.get('polished') or 0) if isinstance(result, dict) else 0
                        failed = int(result.get('failed') or 0) if isinstance(result, dict) else 0
                        if result.get('success') and failed == 0 and not result.get('partial'):
                            status = 'success'
                        elif result.get('success') and polished > 0:
                            status = 'partial_success'
                        else:
                            status = 'failed'
                        message = result.get('message') or f"定时任务执行完成：总计 {total}，成功 {polished}，失败 {failed}"
                        db_manager.add_scheduled_task_log(
                            batch_id=f"scheduled_task_{task_id}_{uuid.uuid4()}",
                            task_type=task_type if task_type in TASK_LOG_TYPE_LABELS else 'other_task',
                            cookie_id=account_id,
                            object_id=f"scheduled_task:{task_id}",
                            status=status,
                            message=message,
                            raw_response=result,
                        )
                    except Exception as log_error:
                        logger.warning(f"记录定时任务日志失败: task_id={task_id}, error={log_error}")
                    logger.info(f"定时任务 {task_id} 执行完毕，下次运行: {next_run_str}")

                except Exception as e:
                    logger.error(f"执行定时任务 {task.get('id')} 异常: {str(e)}")
        except Exception as e:
            logger.error(f"定时任务检查异常: {str(e)}")
        await asyncio.sleep(60)


# 移除自动启动，由Start.py或手动启动
# if __name__ == "__main__":
#     uvicorn.run(app, host="0.0.0.0", port=8080)
