import sqlite3
import copy
import os
import sys
import threading
import hashlib
import hmac
import secrets
import time
import json
import random
import string
import re
import aiohttp
import io
import base64
from datetime import datetime, timedelta, timezone
from PIL import Image, ImageDraw, ImageFont
from typing import List, Tuple, Dict, Optional, Any, Set, Iterable
from urllib.parse import parse_qs, urlparse
from cryptography.fernet import Fernet, InvalidToken
from loguru import logger

from utils.security_helpers import (
    generate_initial_admin_password,
    get_default_registration_enabled_str,
    get_default_show_login_info_str,
    is_registration_forced_disabled,
    is_show_login_info_forced_disabled,
)

class DBManager:
    """SQLite数据库管理，持久化存储Cookie和关键字"""
    
    def __init__(self, db_path: str = None):
        """初始化数据库连接和表结构"""
        # 支持环境变量配置数据库路径
        if db_path is None:
            db_path = os.getenv('DB_PATH', 'data/xianyu_data.db')

        # 确保数据目录存在并有正确权限
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            try:
                os.makedirs(db_dir, mode=0o755, exist_ok=True)
                logger.info(f"创建数据目录: {db_dir}")
            except PermissionError as e:
                logger.error(f"创建数据目录失败，权限不足: {e}")
                # 尝试使用当前目录
                db_path = os.path.basename(db_path)
                logger.warning(f"使用当前目录作为数据库路径: {db_path}")
            except Exception as e:
                logger.error(f"创建数据目录失败: {e}")
                raise

        # 检查目录权限
        if db_dir and os.path.exists(db_dir):
            if not os.access(db_dir, os.W_OK):
                logger.error(f"数据目录没有写权限: {db_dir}")
                # 尝试使用当前目录
                db_path = os.path.basename(db_path)
                logger.warning(f"使用当前目录作为数据库路径: {db_path}")

        self.db_path = db_path
        logger.info(f"数据库路径: {self.db_path}")
        self.conn = None
        self.lock = threading.RLock()  # 使用可重入锁保护数据库操作
        self.secret_fernet = None
        self.secret_key_path = None

        # SQL日志配置 - 默认启用
        self.sql_log_enabled = True  # 默认启用SQL日志
        self.sql_log_level = 'INFO'  # 默认使用INFO级别

        # 允许通过环境变量覆盖默认设置
        if os.getenv('SQL_LOG_ENABLED'):
            self.sql_log_enabled = os.getenv('SQL_LOG_ENABLED', 'true').lower() == 'true'
        if os.getenv('SQL_LOG_LEVEL'):
            self.sql_log_level = os.getenv('SQL_LOG_LEVEL', 'INFO').upper()

        logger.info(f"SQL日志已启用，日志级别: {self.sql_log_level}")

        self._init_secret_cipher()

        self.init_db()
        try:
            self.recover_stale_batch_data_reservations()
        except Exception as e:
            logger.warning(f"恢复过期批量数据预占失败: {e}")
        try:
            self._migrate_plaintext_cookie_secrets()
        except Exception as e:
            logger.warning(f"迁移明文账号敏感信息失败: {e}")
        try:
            self._migrate_plaintext_application_secrets()
        except Exception as e:
            logger.warning(f"迁移明文应用凭据敏感信息失败: {e}")

    _ENCRYPTED_SYSTEM_SETTING_KEYS = frozenset({'smtp_password', 'qq_reply_secret_key'})
    _NOTIFICATION_SECRET_KEYS = frozenset({'email_password', 'secret', 'bot_token', 'device_key'})
    _CARD_API_SECRET_KEYS = frozenset({'user_key'})
    _PURE_PLACEHOLDER_VALUE_RE = re.compile(r'^(?:[A-Za-z][A-Za-z0-9_-]{1,23}\s+)?\{[A-Za-z_][A-Za-z0-9_]{0,63}\}$')

    def _init_secret_cipher(self):
        """初始化敏感字段加密器（密钥文件采用原子 0o600 创建，消除权限竞争窗口）。"""
        env_key = os.getenv('SECRET_ENCRYPTION_KEY', '').strip()
        if env_key:
            key = env_key.encode('utf-8')
        else:
            db_dir = os.path.dirname(self.db_path) or '.'
            os.makedirs(db_dir, exist_ok=True)
            self.secret_key_path = os.path.join(db_dir, '.secret_encryption.key')
            if os.path.exists(self.secret_key_path):
                with open(self.secret_key_path, 'rb') as f:
                    key = f.read().strip()
                if os.name != 'nt':
                    try:
                        os.chmod(self.secret_key_path, 0o600)
                    except Exception:
                        pass
            else:
                new_key = Fernet.generate_key()
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                if hasattr(os, 'O_BINARY'):
                    flags |= os.O_BINARY
                try:
                    fd = os.open(self.secret_key_path, flags, 0o600)
                    try:
                        with os.fdopen(fd, 'wb') as f:
                            f.write(new_key)
                    except Exception:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                        raise
                    if os.name != 'nt':
                        try:
                            os.chmod(self.secret_key_path, 0o600)
                        except Exception:
                            pass
                    key = new_key
                except FileExistsError:
                    with open(self.secret_key_path, 'rb') as f:
                        key = f.read().strip()

        self.secret_fernet = Fernet(key)

    def _is_encrypted_secret(self, value: Any) -> bool:
        return isinstance(value, str) and value.startswith('enc$')

    def _encrypt_secret(self, value: Any) -> Any:
        if value is None:
            return None
        text = str(value)
        if text == '':
            return ''
        if self._is_encrypted_secret(text):
            return text
        token = self.secret_fernet.encrypt(text.encode('utf-8')).decode('utf-8')
        return f'enc${token}'

    def _decrypt_secret(self, value: Any) -> str:
        if value in (None, ''):
            return ''
        text = str(value)
        if not self._is_encrypted_secret(text):
            return text
        try:
            return self.secret_fernet.decrypt(text[4:].encode('utf-8')).decode('utf-8')
        except InvalidToken:
            logger.warning("检测到无法解密的敏感字段，按原值返回")
            return text

    def _migrate_plaintext_cookie_secrets(self):
        """将 cookies 表中的明文敏感字段迁移为密文存储。"""
        with self.lock:
            cursor = self.conn.cursor()
            self._execute_sql(cursor, "SELECT id, value, password, proxy_pass FROM cookies")
            rows = cursor.fetchall()
            updated_count = 0

            for cookie_id, cookie_value, password, proxy_pass in rows:
                update_fields = []
                params = []

                if cookie_value and not self._is_encrypted_secret(cookie_value):
                    update_fields.append("value = ?")
                    params.append(self._encrypt_secret(cookie_value))

                if password and not self._is_encrypted_secret(password):
                    update_fields.append("password = ?")
                    params.append(self._encrypt_secret(password))

                if proxy_pass and not self._is_encrypted_secret(proxy_pass):
                    update_fields.append("proxy_pass = ?")
                    params.append(self._encrypt_secret(proxy_pass))

                if not update_fields:
                    continue

                params.append(cookie_id)
                self._execute_sql(cursor, f"UPDATE cookies SET {', '.join(update_fields)} WHERE id = ?", tuple(params))
                updated_count += 1

            if updated_count:
                self.conn.commit()
                logger.info(f"已迁移 {updated_count} 条 cookies 敏感字段为密文存储")

    def _encrypt_json_secrets(
        self,
        raw_value: Any,
        *,
        secret_keys: Iterable[str],
        encrypt_headers: bool = True,
    ) -> Tuple[Any, bool]:
        """对 JSON 对象或 JSON 字符串中的敏感字段及敏感请求头幂等加密，返回 (结果, 是否有字段发生变化)。"""
        if raw_value is None or raw_value == '':
            return raw_value, False

        was_str = isinstance(raw_value, str)
        if was_str:
            try:
                parsed = json.loads(raw_value)
            except (json.JSONDecodeError, TypeError):
                return raw_value, False
        elif isinstance(raw_value, dict):
            parsed = copy.deepcopy(raw_value)
        else:
            return raw_value, False

        if not isinstance(parsed, dict):
            return raw_value, False

        from utils.security_helpers import is_sensitive_header_name

        changed = False
        secret_key_set = set(secret_keys)

        for key in secret_key_set:
            if key in parsed and isinstance(parsed[key], str):
                val = parsed[key]
                if val.strip() and not self._is_encrypted_secret(val):
                    parsed[key] = self._encrypt_secret(val)
                    changed = True

        if encrypt_headers and 'headers' in parsed:
            raw_headers = parsed.get('headers')
            headers_was_str = isinstance(raw_headers, str)
            headers_dict = None
            if isinstance(raw_headers, dict):
                headers_dict = dict(raw_headers)
            elif headers_was_str and raw_headers.strip():
                try:
                    loaded_headers = json.loads(raw_headers)
                    if isinstance(loaded_headers, dict):
                        headers_dict = loaded_headers
                except (json.JSONDecodeError, TypeError):
                    headers_dict = None

            if headers_dict is not None:
                headers_changed = False
                for hk, hv in list(headers_dict.items()):
                    if (
                        is_sensitive_header_name(hk)
                        and isinstance(hv, str)
                        and hv.strip()
                        and not self._is_encrypted_secret(hv)
                        and not self._PURE_PLACEHOLDER_VALUE_RE.match(hv.strip())
                    ):
                        headers_dict[hk] = self._encrypt_secret(hv)
                        headers_changed = True
                if headers_changed:
                    parsed['headers'] = (
                        json.dumps(headers_dict, ensure_ascii=False)
                        if headers_was_str
                        else headers_dict
                    )
                    changed = True

        if not changed:
            return raw_value, False

        if was_str:
            return json.dumps(parsed, ensure_ascii=False), True
        return parsed, True

    def _decrypt_json_secrets(
        self,
        raw_value: Any,
        *,
        secret_keys: Iterable[str],
        decrypt_headers: bool = True,
    ) -> Any:
        """对 JSON 对象或 JSON 字符串中的敏感字段及敏感请求头透明解密。"""
        if raw_value is None or raw_value == '':
            return raw_value

        was_str = isinstance(raw_value, str)
        if was_str:
            if 'enc$' not in raw_value:
                return raw_value
            try:
                parsed = json.loads(raw_value)
            except (json.JSONDecodeError, TypeError):
                return raw_value
        elif isinstance(raw_value, dict):
            parsed = copy.deepcopy(raw_value)
        else:
            return raw_value

        if not isinstance(parsed, dict):
            return raw_value

        from utils.security_helpers import is_sensitive_header_name

        changed = False
        for key in set(secret_keys):
            if key in parsed and isinstance(parsed[key], str) and self._is_encrypted_secret(parsed[key]):
                parsed[key] = self._decrypt_secret(parsed[key])
                changed = True

        if decrypt_headers and 'headers' in parsed:
            raw_headers = parsed.get('headers')
            headers_was_str = isinstance(raw_headers, str)
            headers_dict = None
            if isinstance(raw_headers, dict):
                headers_dict = dict(raw_headers)
            elif headers_was_str and 'enc$' in raw_headers:
                try:
                    loaded_headers = json.loads(raw_headers)
                    if isinstance(loaded_headers, dict):
                        headers_dict = loaded_headers
                except (json.JSONDecodeError, TypeError):
                    headers_dict = None

            if headers_dict is not None:
                headers_changed = False
                for hk, hv in list(headers_dict.items()):
                    if is_sensitive_header_name(hk) and isinstance(hv, str) and self._is_encrypted_secret(hv):
                        headers_dict[hk] = self._decrypt_secret(hv)
                        headers_changed = True
                if headers_changed:
                    parsed['headers'] = (
                        json.dumps(headers_dict, ensure_ascii=False)
                        if headers_was_str
                        else headers_dict
                    )
                    changed = True

        if not changed:
            return raw_value
        return json.dumps(parsed, ensure_ascii=False) if was_str else parsed

    def _encrypt_notification_config_for_storage(self, config: Any) -> Any:
        if config is None:
            return None
        if isinstance(config, dict):
            encrypted_dict, _ = self._encrypt_json_secrets(
                config,
                secret_keys=self._NOTIFICATION_SECRET_KEYS,
                encrypt_headers=True,
            )
            return json.dumps(encrypted_dict, ensure_ascii=False)
        encrypted_str, _ = self._encrypt_json_secrets(
            str(config),
            secret_keys=self._NOTIFICATION_SECRET_KEYS,
            encrypt_headers=True,
        )
        return encrypted_str

    def _decrypt_notification_config(self, config: Any) -> Any:
        return self._decrypt_json_secrets(
            config,
            secret_keys=self._NOTIFICATION_SECRET_KEYS,
            decrypt_headers=True,
        )

    def _encrypt_api_config_for_storage(self, api_config: Any) -> Optional[str]:
        if api_config is None:
            return None
        if isinstance(api_config, dict):
            encrypted_dict, _ = self._encrypt_json_secrets(
                api_config,
                secret_keys=self._CARD_API_SECRET_KEYS,
                encrypt_headers=True,
            )
            return json.dumps(encrypted_dict, ensure_ascii=False)
        encrypted_str, _ = self._encrypt_json_secrets(
            str(api_config),
            secret_keys=self._CARD_API_SECRET_KEYS,
            encrypt_headers=True,
        )
        return encrypted_str

    def _parse_and_decrypt_api_config(self, raw_api_config: Any) -> Any:
        if not raw_api_config:
            return raw_api_config
        if isinstance(raw_api_config, dict):
            return self._decrypt_json_secrets(
                raw_api_config,
                secret_keys=self._CARD_API_SECRET_KEYS,
                decrypt_headers=True,
            )
        try:
            parsed = json.loads(raw_api_config)
        except (json.JSONDecodeError, TypeError):
            return raw_api_config
        if isinstance(parsed, dict):
            return self._decrypt_json_secrets(
                parsed,
                secret_keys=self._CARD_API_SECRET_KEYS,
                decrypt_headers=True,
            )
        return parsed

    def _migrate_plaintext_application_secrets(self):
        """静默迁移 AI API Key、敏感系统设置、通知渠道凭据及卡券 api_config 敏感字段为密文存储。"""
        with self.lock:
            cursor = self.conn.cursor()
            total_updated = 0

            # 1. ai_reply_settings.api_key
            cursor.execute("SELECT cookie_id, api_key FROM ai_reply_settings WHERE api_key IS NOT NULL AND api_key != ''")
            for cookie_id, api_key in cursor.fetchall():
                if api_key and not self._is_encrypted_secret(api_key):
                    cursor.execute(
                        "UPDATE ai_reply_settings SET api_key = ? WHERE cookie_id = ?",
                        (self._encrypt_secret(api_key), cookie_id),
                    )
                    total_updated += 1

            # 2. ai_config_presets.api_key
            cursor.execute("SELECT id, api_key FROM ai_config_presets WHERE api_key IS NOT NULL AND api_key != ''")
            for preset_id, api_key in cursor.fetchall():
                if api_key and not self._is_encrypted_secret(api_key):
                    cursor.execute(
                        "UPDATE ai_config_presets SET api_key = ? WHERE id = ?",
                        (self._encrypt_secret(api_key), preset_id),
                    )
                    total_updated += 1

            # 3. system_settings 中的敏感凭据
            placeholders = ','.join(['?'] * len(self._ENCRYPTED_SYSTEM_SETTING_KEYS))
            cursor.execute(
                f"SELECT key, value FROM system_settings WHERE key IN ({placeholders}) AND value IS NOT NULL AND value != ''",
                tuple(self._ENCRYPTED_SYSTEM_SETTING_KEYS),
            )
            for key_name, val in cursor.fetchall():
                if val and not self._is_encrypted_secret(val):
                    cursor.execute(
                        "UPDATE system_settings SET value = ? WHERE key = ?",
                        (self._encrypt_secret(val), key_name),
                    )
                    total_updated += 1

            # 4. notification_channels.config 中的敏感凭据
            cursor.execute("SELECT id, config FROM notification_channels WHERE config IS NOT NULL AND config != ''")
            for ch_id, cfg in cursor.fetchall():
                encrypted_cfg, changed = self._encrypt_json_secrets(
                    cfg,
                    secret_keys=self._NOTIFICATION_SECRET_KEYS,
                    encrypt_headers=True,
                )
                if changed:
                    cursor.execute(
                        "UPDATE notification_channels SET config = ? WHERE id = ?",
                        (encrypted_cfg, ch_id),
                    )
                    total_updated += 1

            # 5. cards.api_config 中的敏感凭据
            cursor.execute("SELECT id, api_config FROM cards WHERE api_config IS NOT NULL AND api_config != ''")
            for card_id, api_cfg in cursor.fetchall():
                encrypted_cfg, changed = self._encrypt_json_secrets(
                    api_cfg,
                    secret_keys=self._CARD_API_SECRET_KEYS,
                    encrypt_headers=True,
                )
                if changed:
                    cursor.execute(
                        "UPDATE cards SET api_config = ? WHERE id = ?",
                        (encrypted_cfg, card_id),
                    )
                    total_updated += 1

            if total_updated:
                self.conn.commit()
                logger.info(f"已迁移 {total_updated} 条应用敏感凭据为密文存储")

    def _normalize_order_status(self, status: str) -> str:
        """标准化订单状态，统一为系统内部状态值。"""
        if status is None:
            return None

        normalized = str(status).strip().lower()
        if not normalized:
            return None

        status_map = {
            # 内部标准状态
            'processing': 'processing',
            'pending_payment': 'pending_payment',
            'pending_ship': 'pending_ship',
            'pending_delivery': 'pending_ship',
            'partial_success': 'partial_success',
            'partial_pending_finalize': 'partial_pending_finalize',
            'shipped': 'shipped',
            'completed': 'completed',
            'refunding': 'refunding',
            'refund_cancelled': 'refund_cancelled',
            'cancelled': 'cancelled',
            'unknown': 'unknown',
            # 常见外部/历史状态兼容
            'success': 'completed',
            'refunded': 'cancelled',
            'closed': 'cancelled',
            'canceled': 'cancelled',
            'delivered': 'shipped',
            # 中文状态兼容
            '处理中': 'processing',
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

        mapped = status_map.get(normalized, normalized)
        if mapped != normalized:
            logger.info(f"标准化订单状态: {status} -> {mapped}")
        elif normalized not in {
            'processing', 'pending_payment', 'pending_ship', 'partial_success', 'partial_pending_finalize', 'shipped', 'completed',
            'refunding', 'refund_cancelled', 'cancelled', 'unknown'
        }:
            logger.warning(f"检测到未映射订单状态，按原值保存: {status}")
        return mapped

    def _get_order_status_priority(self, status: str) -> int:
        normalized = self._normalize_order_status(status)
        priority_map = {
            'processing': 10,
            'pending_payment': 15,
            'pending_ship': 20,
            'partial_success': 30,
            'partial_pending_finalize': 30,
            'shipped': 40,
            'completed': 50,
            'refunding': 60,
            'refund_cancelled': 65,
            'cancelled': 70,
        }
        return priority_map.get(normalized, 0)

    def resolve_external_order_status(self, current_status: str, incoming_status: str, source: str = "external_sync") -> str:
        """合并外部/旁路状态写入，避免更粗粒度状态覆盖内部进度状态。"""
        normalized_current = self._normalize_order_status(current_status)
        normalized_incoming = self._normalize_order_status(incoming_status)

        if not normalized_incoming or normalized_incoming == 'unknown':
            return None

        if not normalized_current or normalized_current == 'unknown':
            return normalized_incoming

        blocked_incoming_map = {
            'pending_payment': set(),
            'pending_ship': {'processing', 'pending_payment'},
            'partial_success': {'processing', 'pending_payment', 'pending_ship', 'shipped'},
            'partial_pending_finalize': {'processing', 'pending_payment', 'pending_ship', 'shipped'},
            'shipped': {'processing', 'pending_payment', 'pending_ship'},
            'completed': {'processing', 'pending_payment', 'pending_ship', 'partial_success', 'partial_pending_finalize', 'shipped'},
            'refunding': {'processing', 'pending_payment', 'pending_ship', 'partial_success', 'partial_pending_finalize', 'shipped'},
            'cancelled': {'processing', 'pending_payment', 'pending_ship', 'partial_success', 'partial_pending_finalize', 'shipped', 'completed', 'refunding'},
        }

        blocked_incoming = blocked_incoming_map.get(normalized_current, set())
        if normalized_incoming in blocked_incoming:
            logger.warning(
                f"忽略外部订单状态覆盖: source={source}, current={normalized_current}, incoming={normalized_incoming}"
            )
            return normalized_current

        current_priority = self._get_order_status_priority(normalized_current)
        incoming_priority = self._get_order_status_priority(normalized_incoming)
        if (
            current_priority
            and incoming_priority
            and incoming_priority < current_priority
            and normalized_incoming not in {'refunding', 'cancelled', 'refund_cancelled'}
        ):
            logger.warning(
                f"忽略低优先级外部状态覆盖: source={source}, current={normalized_current}, incoming={normalized_incoming}"
            )
            return normalized_current

        return normalized_incoming
    
    def init_db(self):
        """初始化数据库表结构"""
        try:
            self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
            cursor = self.conn.cursor()
            
            # 创建用户表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                is_active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            ''')

            # 创建邮箱验证码表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS email_verifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL,
                code TEXT NOT NULL,
                expires_at TIMESTAMP NOT NULL,
                used BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            ''')

            # 创建图形验证码表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS captcha_codes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                code TEXT NOT NULL,
                expires_at TIMESTAMP NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            ''')

            # 创建cookies表（添加user_id字段和auto_confirm字段）
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS cookies (
                id TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                auto_confirm INTEGER DEFAULT 1,
                auto_red_flower INTEGER DEFAULT 0,
                remark TEXT DEFAULT '',
                status_note TEXT DEFAULT '',
                qr_login_grace_until INTEGER DEFAULT 0,
                pause_duration INTEGER DEFAULT 10,
                username TEXT DEFAULT '',
                password TEXT DEFAULT '',
                show_browser INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            ''')

            
            # 创建个人黑名单表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS xy_personal_blacklist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                cookie_id TEXT,
                buyer_id TEXT NOT NULL,
                buyer_nick TEXT DEFAULT '',
                item_id TEXT,
                reason TEXT DEFAULT '',
                is_enabled INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE
            )
            ''')
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_xy_personal_blacklist_user_buyer ON xy_personal_blacklist(user_id, buyer_id)")
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_xy_personal_blacklist_scope ON xy_personal_blacklist(user_id, buyer_id, cookie_id, item_id, is_enabled)")

            # 创建平台黑名单表（预留平台同步能力）
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS xy_platform_blacklist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                buyer_id TEXT NOT NULL,
                buyer_nick TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            ''')
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_xy_platform_blacklist_user_buyer ON xy_platform_blacklist(user_id, buyer_id)")

            # 创建消息过滤规则表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS xy_message_filter_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                cookie_id TEXT,
                item_id TEXT,
                name TEXT NOT NULL,
                match_type TEXT DEFAULT 'contains',
                patterns TEXT NOT NULL,
                message_source TEXT DEFAULT 'user',
                is_enabled INTEGER DEFAULT 1,
                action_skip_auto_reply INTEGER DEFAULT 1,
                action_skip_ai_reply INTEGER DEFAULT 0,
                action_pause_minutes INTEGER DEFAULT 0,
                action_notify INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE
            )
            ''')
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_xy_message_filter_rules_user_enabled ON xy_message_filter_rules(user_id, is_enabled)")
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_xy_message_filter_rules_scope ON xy_message_filter_rules(user_id, cookie_id, item_id, is_enabled)")

            # 创建keywords表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS keywords (
                cookie_id TEXT,
                keyword TEXT,
                reply TEXT,
                item_id TEXT,
                type TEXT DEFAULT 'text',
                image_url TEXT,
                FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE
            )
            ''')

            # 创建cookie_status表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS cookie_status (
                cookie_id TEXT PRIMARY KEY,
                enabled BOOLEAN DEFAULT TRUE,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE
            )
            ''')

            # 创建AI回复配置表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS ai_reply_settings (
                cookie_id TEXT PRIMARY KEY,
                ai_enabled BOOLEAN DEFAULT FALSE,
                model_name TEXT DEFAULT 'qwen-plus',
                api_key TEXT,
                base_url TEXT DEFAULT 'https://dashscope.aliyuncs.com/compatible-mode/v1',
                api_type TEXT DEFAULT '',
                max_discount_percent INTEGER DEFAULT 10,
                max_discount_amount INTEGER DEFAULT 100,
                max_bargain_rounds INTEGER DEFAULT 3,
                custom_prompts TEXT,
                bargain_config TEXT DEFAULT '',
                use_auto_reply_as_prompt BOOLEAN DEFAULT FALSE,
                use_item_chat_history_as_prompt BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE
            )
            ''')

            # 创建AI配置预设表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS ai_config_presets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                preset_name TEXT NOT NULL,
                model_name TEXT NOT NULL,
                api_key TEXT NOT NULL DEFAULT '',
                base_url TEXT NOT NULL DEFAULT '',
                api_type TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                UNIQUE(user_id, preset_name)
            )
            ''')

            # 创建AI对话历史表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS ai_conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cookie_id TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                intent TEXT,
                bargain_count INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (cookie_id) REFERENCES cookies (id) ON DELETE CASCADE
            )
            ''')

            # 创建AI商品信息缓存表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS ai_item_cache (
                item_id TEXT PRIMARY KEY,
                data TEXT NOT NULL,
                price REAL,
                description TEXT,
                last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            ''')

            # 创建卡券表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS cards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                type TEXT NOT NULL CHECK (type IN ('api', 'yifan_api', 'text', 'data', 'image')),
                api_config TEXT,
                text_content TEXT,
                data_content TEXT,
                image_url TEXT,
                description TEXT,
                enabled BOOLEAN DEFAULT TRUE,
                delay_seconds INTEGER DEFAULT 0,
                is_multi_spec BOOLEAN DEFAULT FALSE,
                spec_name TEXT,
                spec_value TEXT,
                spec_name_2 TEXT,
                spec_value_2 TEXT,
                user_id INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (id)
            )
            ''')

            # 创建订单表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                item_id TEXT,
                buyer_id TEXT,
                sid TEXT,
                spec_name TEXT,
                spec_value TEXT,
                spec_name_2 TEXT,
                spec_value_2 TEXT,
                quantity TEXT,
                amount TEXT,
                bargain_flow_detected INTEGER DEFAULT 0,
                bargain_success_detected INTEGER DEFAULT 0,
                order_status TEXT DEFAULT 'unknown',
                pre_refund_status TEXT,
                platform_created_at TIMESTAMP,
                platform_paid_at TIMESTAMP,
                platform_completed_at TIMESTAMP,
                is_rated INTEGER DEFAULT 0,
                rated_at TIMESTAMP,
                rate_error TEXT,
                is_red_flower INTEGER DEFAULT 0,
                red_flower_at TIMESTAMP,
                red_flower_error TEXT,
                cookie_id TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE
            )
            ''')
            
            # 检查并添加 sid 列到 orders 表（用于简化消息查找订单）
            try:
                self._execute_sql(cursor, "SELECT sid FROM orders LIMIT 1")
            except sqlite3.OperationalError:
                # sid 列不存在，需要添加
                logger.info("正在为 orders 表添加 sid 列...")
                self._execute_sql(cursor, "ALTER TABLE orders ADD COLUMN sid TEXT")
                self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_orders_sid ON orders(sid)")
                logger.info("orders 表 sid 列添加完成")

            # 检查并添加 buyer_nick 列到 orders 表（用于存储买家昵称）
            try:
                self._execute_sql(cursor, "SELECT buyer_nick FROM orders LIMIT 1")
            except sqlite3.OperationalError:
                # buyer_nick 列不存在，需要添加
                logger.info("正在为 orders 表添加 buyer_nick 列...")
                self._execute_sql(cursor, "ALTER TABLE orders ADD COLUMN buyer_nick TEXT")
                logger.info("orders 表 buyer_nick 列添加完成")

            # 检查并添加 pre_refund_status 列到 orders 表（用于退款撤销跨重启回退）
            try:
                self._execute_sql(cursor, "SELECT pre_refund_status FROM orders LIMIT 1")
            except sqlite3.OperationalError:
                logger.info("正在为 orders 表添加 pre_refund_status 列...")
                self._execute_sql(cursor, "ALTER TABLE orders ADD COLUMN pre_refund_status TEXT")
                logger.info("orders 表 pre_refund_status 列添加完成")

            # 检查并添加 bargain_flow_detected 列（用于记录小刀/拼团成交价覆盖）
            try:
                self._execute_sql(cursor, "SELECT bargain_flow_detected FROM orders LIMIT 1")
            except sqlite3.OperationalError:
                logger.info("正在为 orders 表添加 bargain_flow_detected 列...")
                self._execute_sql(cursor, "ALTER TABLE orders ADD COLUMN bargain_flow_detected INTEGER DEFAULT 0")
                logger.info("orders 表 bargain_flow_detected 列添加完成")

            # 检查并添加 bargain_success_detected 列（用于记录小刀已进入第二阶段的成功证据）
            try:
                self._execute_sql(cursor, "SELECT bargain_success_detected FROM orders LIMIT 1")
            except sqlite3.OperationalError:
                logger.info("正在为 orders 表添加 bargain_success_detected 列...")
                self._execute_sql(cursor, "ALTER TABLE orders ADD COLUMN bargain_success_detected INTEGER DEFAULT 0")
                logger.info("orders 表 bargain_success_detected 列添加完成")

            # 检查并添加 user_id 列（用于数据库迁移）
            try:
                self._execute_sql(cursor, "SELECT user_id FROM cards LIMIT 1")
            except sqlite3.OperationalError:
                # user_id 列不存在，需要添加
                logger.info("正在为 cards 表添加 user_id 列...")
                self._execute_sql(cursor, "ALTER TABLE cards ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1")
                self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_cards_user_id ON cards(user_id)")
                logger.info("cards 表 user_id 列添加完成")

            # 检查并添加 delay_seconds 列（用于自动发货延时功能）
            try:
                self._execute_sql(cursor, "SELECT delay_seconds FROM cards LIMIT 1")
            except sqlite3.OperationalError:
                # delay_seconds 列不存在，需要添加
                logger.info("正在为 cards 表添加 delay_seconds 列...")
                self._execute_sql(cursor, "ALTER TABLE cards ADD COLUMN delay_seconds INTEGER DEFAULT 0")
                logger.info("cards 表 delay_seconds 列添加完成")

            # 检查并添加 item_id 列（用于自动回复商品ID功能）
            try:
                self._execute_sql(cursor, "SELECT item_id FROM keywords LIMIT 1")
            except sqlite3.OperationalError:
                # item_id 列不存在，需要添加
                logger.info("正在为 keywords 表添加 item_id 列...")
                self._execute_sql(cursor, "ALTER TABLE keywords ADD COLUMN item_id TEXT")
                logger.info("keywords 表 item_id 列添加完成")

            # 创建商品信息表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS item_info (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cookie_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                item_title TEXT,
                item_description TEXT,
                item_category TEXT,
                item_price TEXT,
                item_detail TEXT,
                is_multi_spec BOOLEAN DEFAULT FALSE,
                sku_specs_json TEXT,
                is_listed BOOLEAN NOT NULL DEFAULT TRUE,
                last_listing_seen_ns INTEGER NOT NULL DEFAULT 0,
                ai_prompt TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE,
                UNIQUE(cookie_id, item_id)
            )
            ''')

            cursor.execute('PRAGMA table_info(item_info)')
            item_columns = {row[1] for row in cursor.fetchall()}
            if 'is_listed' not in item_columns:
                cursor.execute('ALTER TABLE item_info ADD COLUMN is_listed BOOLEAN NOT NULL DEFAULT TRUE')
            if 'last_listing_seen_ns' not in item_columns:
                cursor.execute('ALTER TABLE item_info ADD COLUMN last_listing_seen_ns INTEGER NOT NULL DEFAULT 0')
            if 'ai_prompt' not in item_columns:
                cursor.execute("ALTER TABLE item_info ADD COLUMN ai_prompt TEXT NOT NULL DEFAULT ''")
            if 'sku_specs_json' not in item_columns:
                cursor.execute("ALTER TABLE item_info ADD COLUMN sku_specs_json TEXT")

            # 检查并添加 multi_quantity_delivery 列（用于多数量发货功能）
            try:
                self._execute_sql(cursor, "SELECT multi_quantity_delivery FROM item_info LIMIT 1")
            except sqlite3.OperationalError:
                # multi_quantity_delivery 列不存在，需要添加
                logger.info("正在为 item_info 表添加 multi_quantity_delivery 列...")
                self._execute_sql(cursor, "ALTER TABLE item_info ADD COLUMN multi_quantity_delivery BOOLEAN DEFAULT FALSE")
                logger.info("item_info 表 multi_quantity_delivery 列添加完成")

            # 创建自动发货规则表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS delivery_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                keyword TEXT NOT NULL,
                card_id INTEGER NOT NULL,
                delivery_count INTEGER DEFAULT 1,
                enabled BOOLEAN DEFAULT TRUE,
                trigger_mode TEXT NOT NULL DEFAULT 'auto',
                item_id TEXT,
                spec_rules_json TEXT,
                description TEXT,
                delivery_times INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (card_id) REFERENCES cards(id) ON DELETE CASCADE
            )
            ''')

            # 创建发货日志表（记录真实发货尝试结果：成功/失败）
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS delivery_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                cookie_id TEXT,
                order_id TEXT,
                item_id TEXT,
                buyer_id TEXT,
                buyer_nick TEXT,
                rule_id INTEGER,
                rule_keyword TEXT,
                card_type TEXT,
                match_mode TEXT,
                channel TEXT NOT NULL DEFAULT 'auto',
                status TEXT NOT NULL DEFAULT 'failed',
                reason TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id),
                FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE SET NULL,
                FOREIGN KEY (rule_id) REFERENCES delivery_rules(id) ON DELETE SET NULL
            )
            ''')
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_delivery_logs_user_time ON delivery_logs(user_id, created_at)")
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_delivery_logs_order_id ON delivery_logs(order_id)")

            cursor.execute('''
            CREATE TABLE IF NOT EXISTS delivery_finalization_states (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT NOT NULL,
                unit_index INTEGER NOT NULL DEFAULT 1,
                cookie_id TEXT,
                item_id TEXT,
                buyer_id TEXT,
                channel TEXT NOT NULL DEFAULT 'auto',
                status TEXT NOT NULL DEFAULT 'sent',
                delivery_meta TEXT,
                last_error TEXT,
                sent_at TIMESTAMP,
                finalized_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(order_id, unit_index)
            )
            ''')
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_delivery_finalization_states_status ON delivery_finalization_states(status, updated_at)")

            cursor.execute('''
            CREATE TABLE IF NOT EXISTS data_card_reservations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                card_id INTEGER NOT NULL,
                order_id TEXT NOT NULL,
                cookie_id TEXT,
                buyer_id TEXT,
                unit_index INTEGER NOT NULL DEFAULT 1,
                reserved_content TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'reserved',
                last_error TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                sent_at TIMESTAMP,
                finalized_at TIMESTAMP,
                released_at TIMESTAMP,
                expires_at TIMESTAMP,
                FOREIGN KEY (card_id) REFERENCES cards(id) ON DELETE CASCADE
            )
            ''')
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_data_card_reservations_card_status ON data_card_reservations(card_id, status)")
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_data_card_reservations_order_status ON data_card_reservations(order_id, status)")
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_data_card_reservations_card_order_unit ON data_card_reservations(card_id, order_id, unit_index)")

            # 创建独立外部授权 API Token 表（数据库仅存 SHA-256 哈希，不存明文）
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS external_api_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                token_prefix TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                scopes TEXT NOT NULL DEFAULT 'orders:deliver,orders:read',
                status TEXT NOT NULL DEFAULT 'active',
                last_used_at TIMESTAMP,
                last_used_ip TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                revoked_at TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            ''')
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_external_api_tokens_user_status ON external_api_tokens(user_id, status)")

            # 创建外部授权发货请求与本地幂等防重表（绝不存储 delivery_token 明文或卡密正文）
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS external_delivery_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                cookie_id TEXT,
                order_id TEXT NOT NULL,
                delivery_request_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                token_id INTEGER,
                rule_id INTEGER,
                status TEXT NOT NULL DEFAULT 'processing',
                error_code TEXT,
                message TEXT,
                delivered BOOLEAN DEFAULT FALSE,
                requires_manual_review BOOLEAN DEFAULT FALSE,
                review_resolved_at TIMESTAMP,
                review_note TEXT,
                response_snapshot TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, idempotency_key),
                UNIQUE(user_id, delivery_request_id),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            ''')
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_external_delivery_requests_order ON external_delivery_requests(user_id, order_id, created_at)")
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_external_delivery_requests_review ON external_delivery_requests(user_id, order_id, requires_manual_review)")
            # 进程启动时将上次异常退出残留的 processing 外部请求自动收敛为 unknown 待核查，防止永久卡在 processing 或被自动/手动入口绕过重领
            self._execute_sql(cursor, '''
            UPDATE external_delivery_requests
            SET status = 'unknown',
                requires_manual_review = 1,
                error_code = COALESCE(NULLIF(error_code, ''), 'INTERRUPTED_BY_RESTART'),
                message = '服务重启中断了处理中的外部授权发货请求，结果不确定已自动转入待核查',
                response_snapshot = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE status = 'processing'
            ''')
            if cursor.rowcount and cursor.rowcount > 0:
                logger.warning(f"启动恢复：已将 {cursor.rowcount} 条中断残留的外部授权发货请求(processing)转为待人工核查(unknown)")

            # 创建默认回复表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS default_replies (
                cookie_id TEXT PRIMARY KEY,
                enabled BOOLEAN DEFAULT FALSE,
                reply_content TEXT,
                reply_once BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE
            )
            ''')

            # 添加 reply_once 字段（如果不存在）
            try:
                cursor.execute('ALTER TABLE default_replies ADD COLUMN reply_once BOOLEAN DEFAULT FALSE')
                self.conn.commit()
                logger.info("已添加 reply_once 字段到 default_replies 表")
            except sqlite3.OperationalError as e:
                if "duplicate column name" not in str(e).lower():
                    logger.warning(f"添加 reply_once 字段失败: {e}")

            # 创建指定商品回复表
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS item_replay (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_id TEXT NOT NULL,
                    cookie_id TEXT NOT NULL,
                    reply_content TEXT NOT NULL ,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')

            cursor.execute('''
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cookie_id TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                sender_id TEXT,
                sender_name TEXT,
                content TEXT,
                content_type INTEGER DEFAULT 1,
                image_url TEXT,
                item_id TEXT,
                direction INTEGER DEFAULT 2,
                reply_source TEXT,
                media_url TEXT,
                link_url TEXT,
                extra_json TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE
            )
            ''')
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_chat_messages_lookup ON chat_messages(cookie_id, chat_id, created_at)")
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_chat_messages_item_lookup ON chat_messages(cookie_id, item_id, id)")

            # 创建默认回复记录表（记录已回复的chat_id）
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS default_reply_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cookie_id TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                replied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(cookie_id, chat_id),
                FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE
            )
            ''')

            # 创建通知渠道表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS notification_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                type TEXT NOT NULL CHECK (type IN ('qq','ding_talk','dingtalk','feishu','lark','bark','email','webhook','wechat','telegram')),
                config TEXT NOT NULL,
                enabled BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            ''')

            # 创建系统设置表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS system_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                description TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            ''')

            # 创建消息通知配置表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS message_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cookie_id TEXT NOT NULL,
                channel_id INTEGER NOT NULL,
                enabled BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE,
                FOREIGN KEY (channel_id) REFERENCES notification_channels(id) ON DELETE CASCADE,
                UNIQUE(cookie_id, channel_id)
            )
            ''')

            # 创建用户设置表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS user_settings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                description TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                UNIQUE(user_id, key)
            )
            ''')

            # 创建好评模板表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS comment_templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cookie_id TEXT NOT NULL,
                name TEXT NOT NULL,
                content TEXT NOT NULL,
                is_active BOOLEAN DEFAULT FALSE,
                sort_order INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE
            )
            ''')

            # 创建风控日志表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS risk_control_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cookie_id TEXT NOT NULL,
                event_type TEXT NOT NULL DEFAULT 'slider_captcha',
                session_id TEXT,
                trigger_scene TEXT,
                result_code TEXT,
                captcha_engine TEXT,
                event_description TEXT,
                event_meta TEXT,
                processing_result TEXT,
                processing_status TEXT DEFAULT 'processing',
                error_message TEXT,
                duration_ms INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE
            )
            ''')

            # 创建通知模板表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS notification_templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT NOT NULL UNIQUE CHECK (type IN ('message', 'token_refresh', 'delivery', 'slider_success', 'face_verify', 'password_login_success', 'cookie_refresh_success', 'account_paused')),
                template TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            ''')

            # 创建定时任务表
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS scheduled_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                task_type TEXT NOT NULL DEFAULT 'item_polish',
                account_id TEXT NOT NULL,
                enabled INTEGER DEFAULT 1,
                interval_hours INTEGER DEFAULT 24,
                delay_minutes INTEGER DEFAULT 0,
                random_delay_max INTEGER DEFAULT 10,
                next_run_at TEXT,
                last_run_at TEXT,
                last_run_result TEXT,
                user_id INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (account_id) REFERENCES cookies(id) ON DELETE CASCADE
            )
            ''')

            # 插入默认通知模板
            cursor.execute('''
            INSERT OR IGNORE INTO notification_templates (type, template) VALUES
            ('message', '🚨 接收消息通知

账号: {account_id}
买家: {buyer_name} (ID: {buyer_id})
商品ID: {item_id}
聊天ID: {chat_id}
消息内容: {message}

时间: {time}'),
            ('token_refresh', 'Token刷新异常

账号ID: {account_id}
异常时间: {time}
异常信息: {error_message}

请检查账号Cookie是否过期，如有需要请及时更新Cookie配置。'),
            ('delivery', '🚨 自动发货通知

账号: {account_id}
买家: {buyer_name} (ID: {buyer_id})
商品ID: {item_id}
聊天ID: {chat_id}
结果: {result}
时间: {time}

请及时处理！'),
            ('slider_success', '✅ 滑块验证成功，{status_text}

账号: {account_id}
时间: {time}'),
            ('face_verify', '⚠️ 需要{verification_type} 🚫
在验证期间，发货及自动回复暂时无法使用。

{verification_action}
{verification_url}

账号: {account_id}
时间: {time}'),
            ('password_login_success', '✅ 密码登录成功

账号: {account_id}
时间: {time}
Cookie数量: {cookie_count}

账号Cookie已更新，正在重启服务...'),
            ('cookie_refresh_success', '✅ 刷新Cookie成功

账号: {account_id}
时间: {time}
Cookie数量: {cookie_count}

账号已可正常使用。'),
            ('account_paused', '🚫 账号已暂停

账号: {account_id}
状态: {status_note}
原因: {pause_reason}
时间: {time}

说明: {error_message}
验证入口: {verification_url}

{action_hint}')
            ''')

            default_registration_enabled = get_default_registration_enabled_str()
            default_show_login_info = get_default_show_login_info_str()

            # 插入默认系统设置（不包括管理员密码，由reply_server.py初始化）
            cursor.execute('''
            INSERT OR IGNORE INTO system_settings (key, value, description) VALUES
            ('theme_color', 'blue', '主题颜色'),
            ('registration_enabled', ?, '是否开启用户注册'),
            ('show_default_login_info', ?, '是否显示默认登录信息'),
            ('login_captcha_enabled', 'true', '是否开启登录验证码'),
            ('risk_control_night_mode_enabled', 'false', '是否启用夜间风控降频'),
            ('risk_control_night_start_hour', '1', '夜间风控降频开始小时'),
            ('risk_control_night_end_hour', '6', '夜间风控降频结束小时'),
            ('smtp_server', '', 'SMTP服务器地址'),
            ('smtp_port', '587', 'SMTP端口'),
            ('smtp_user', '', 'SMTP登录用户名（发件邮箱）'),
            ('smtp_password', '', 'SMTP登录密码/授权码'),
            ('smtp_from', '', '发件人显示名（留空则使用邮箱地址）'),
            ('smtp_use_tls', 'true', '是否启用TLS'),
            ('smtp_use_ssl', 'false', '是否启用SSL'),
            ('verification_email_api_url', '', '验证码邮件 API 地址（留空则仅使用 SMTP，不再向旧硬编码地址外发）'),
            ('qq_notification_api_url', '', 'QQ 私信通知 API 地址（留空则禁用 QQ 私信通知）'),
            ('auto_comment_api_url', '', '自动好评辅助 API 地址（留空则禁用此功能，避免 Cookie 外发）'),
            ('auto_red_flower_interval_seconds', '300', '自动求小红花后台任务检查间隔秒数'),
            ('qq_reply_secret_key', '', 'QQ回复消息API秘钥（留空禁用，调用时还需账号所属用户的登录凭证）')
            ''', (default_registration_enabled, default_show_login_info))

            # 若部署显式通过环境变量禁用注册或默认登录信息，启动时同步写入数据库避免状态不一致
            if is_registration_forced_disabled():
                cursor.execute('''
                    UPDATE system_settings
                    SET value = 'false', updated_at = CURRENT_TIMESTAMP
                    WHERE key = 'registration_enabled' AND value != 'false'
                ''')
            if is_show_login_info_forced_disabled():
                cursor.execute('''
                    UPDATE system_settings
                    SET value = 'false', updated_at = CURRENT_TIMESTAMP
                    WHERE key = 'show_default_login_info' AND value != 'false'
                ''')

            # 升级旧安装时撤销公开秘钥，保留管理员自行设置的秘钥（兼容明文与已加密存储）。
            cursor.execute("SELECT value FROM system_settings WHERE key = 'qq_reply_secret_key'")
            qq_key_row = cursor.fetchone()
            if qq_key_row and qq_key_row[0]:
                decrypted_qq_key = self._decrypt_secret(qq_key_row[0]).strip()
                if decrypted_qq_key in ('xianyu_qq_reply_2024', 'xianyu_api_secret_2024', 'zhinina_test_key'):
                    cursor.execute('''
                        UPDATE system_settings
                        SET value = '', updated_at = CURRENT_TIMESTAMP
                        WHERE key = 'qq_reply_secret_key'
                    ''')

            # 检查并升级数据库
            self.check_and_upgrade_db(cursor)

            # 执行数据库迁移
            self._migrate_database(cursor)

            self.conn.commit()
            logger.info("数据库初始化完成")
        except Exception as e:
            logger.error(f"数据库初始化失败: {e}")
            self.conn.rollback()
            raise

    def _migrate_database(self, cursor):
        """执行数据库迁移"""
        try:
            # 检查cards表是否存在image_url列
            cursor.execute("PRAGMA table_info(cards)")
            columns = [column[1] for column in cursor.fetchall()]

            if 'image_url' not in columns:
                logger.info("添加cards表的image_url列...")
                cursor.execute("ALTER TABLE cards ADD COLUMN image_url TEXT")
                logger.info("数据库迁移完成：添加image_url列")

            # 检查并更新CHECK约束（重建表以支持image类型）
            self._update_cards_table_constraints(cursor)

            # 检查cookies表是否存在remark列
            cursor.execute("PRAGMA table_info(cookies)")
            cookie_columns = [column[1] for column in cursor.fetchall()]

            if 'remark' not in cookie_columns:
                logger.info("添加cookies表的remark列...")
                cursor.execute("ALTER TABLE cookies ADD COLUMN remark TEXT DEFAULT ''")
                logger.info("数据库迁移完成：添加remark列")

            if 'status_note' not in cookie_columns:
                logger.info("添加cookies表的status_note列...")
                cursor.execute("ALTER TABLE cookies ADD COLUMN status_note TEXT DEFAULT ''")
                logger.info("数据库迁移完成：添加status_note列")

            if 'qr_login_grace_until' not in cookie_columns:
                logger.info("添加cookies表的qr_login_grace_until列...")
                cursor.execute("ALTER TABLE cookies ADD COLUMN qr_login_grace_until INTEGER DEFAULT 0")
                logger.info("数据库迁移完成：添加qr_login_grace_until列")

            # 检查cookies表是否存在pause_duration列
            if 'pause_duration' not in cookie_columns:
                logger.info("添加cookies表的pause_duration列...")
                cursor.execute("ALTER TABLE cookies ADD COLUMN pause_duration INTEGER DEFAULT 10")
                logger.info("数据库迁移完成：添加pause_duration列")

            # 检查cookies表是否存在auto_comment列
            if 'auto_comment' not in cookie_columns:
                logger.info("添加cookies表的auto_comment列...")
                cursor.execute("ALTER TABLE cookies ADD COLUMN auto_comment INTEGER DEFAULT 0")
                logger.info("数据库迁移完成：添加auto_comment列")

            if 'auto_red_flower' not in cookie_columns:
                logger.info("添加cookies表的auto_red_flower列...")
                cursor.execute("ALTER TABLE cookies ADD COLUMN auto_red_flower INTEGER DEFAULT 0")
                logger.info("数据库迁移完成：添加auto_red_flower列")

            for name, definition in (
                ('rate_thanks_enabled', 'INTEGER NOT NULL DEFAULT 0'),
                ('rate_thanks_content', "TEXT NOT NULL DEFAULT ''"),
            ):
                if name not in cookie_columns:
                    cursor.execute(f'ALTER TABLE cookies ADD COLUMN {name} {definition}')

            # 历史版本可能缺少订单平台时间字段，不能再依赖旧版本号分支触发
            self._ensure_orders_platform_time_columns(cursor)
            self._ensure_orders_auto_comment_columns(cursor)
            cursor.execute('''CREATE TABLE IF NOT EXISTS rate_thanks_messages (
                cookie_id TEXT NOT NULL, order_id TEXT NOT NULL, attempt_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'sending', error_message TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (cookie_id, order_id)
            )''')
            self._ensure_scheduled_rate_logs_table(cursor)
            self._ensure_scheduled_red_flower_logs_table(cursor)
            self._ensure_scheduled_task_logs_table(cursor)
            self._ensure_product_publish_tables(cursor)
            from utils.relist_store import initialize_relist_schema
            initialize_relist_schema(cursor)
            from utils.login_audit import initialize_login_audit_schema
            initialize_login_audit_schema(cursor)
            from utils.ai_pause import initialize_ai_pause_schema
            initialize_ai_pause_schema(cursor)

            # 迁移notification_templates表以支持新的模板类型
            self._migrate_notification_templates(cursor)

            # 检查ai_reply_settings表是否存在新增列
            cursor.execute("PRAGMA table_info(ai_reply_settings)")
            ai_columns = [column[1] for column in cursor.fetchall()]
            if 'api_type' not in ai_columns:
                logger.info("添加ai_reply_settings表的api_type列...")
                cursor.execute("ALTER TABLE ai_reply_settings ADD COLUMN api_type TEXT DEFAULT ''")
                logger.info("数据库迁移完成：添加api_type列")
            if 'bargain_config' not in ai_columns:
                logger.info("添加ai_reply_settings表的bargain_config列...")
                cursor.execute("ALTER TABLE ai_reply_settings ADD COLUMN bargain_config TEXT DEFAULT ''")
                logger.info("数据库迁移完成：添加bargain_config列")
            if 'use_auto_reply_as_prompt' not in ai_columns:
                logger.info("添加ai_reply_settings表的use_auto_reply_as_prompt列...")
                cursor.execute("ALTER TABLE ai_reply_settings ADD COLUMN use_auto_reply_as_prompt BOOLEAN DEFAULT FALSE")
                logger.info("数据库迁移完成：添加use_auto_reply_as_prompt列")
            if 'use_item_chat_history_as_prompt' not in ai_columns:
                logger.info("添加ai_reply_settings表的use_item_chat_history_as_prompt列...")
                cursor.execute("ALTER TABLE ai_reply_settings ADD COLUMN use_item_chat_history_as_prompt BOOLEAN DEFAULT FALSE")
                logger.info("数据库迁移完成：添加use_item_chat_history_as_prompt列")

            # 检查ai_config_presets表是否存在api_type列
            cursor.execute("PRAGMA table_info(ai_config_presets)")
            preset_columns = [column[1] for column in cursor.fetchall()]
            if 'api_type' not in preset_columns:
                logger.info("添加ai_config_presets表的api_type列...")
                cursor.execute("ALTER TABLE ai_config_presets ADD COLUMN api_type TEXT NOT NULL DEFAULT ''")
                logger.info("数据库迁移完成：添加ai_config_presets.api_type列")

            # 检查risk_control_logs表扩展字段
            cursor.execute("PRAGMA table_info(risk_control_logs)")
            risk_log_columns = [column[1] for column in cursor.fetchall()]
            risk_log_column_defs = {
                'session_id': "TEXT",
                'trigger_scene': "TEXT",
                'result_code': "TEXT",
                'captcha_engine': "TEXT",
                'event_meta': "TEXT",
                'duration_ms': "INTEGER",
            }
            for column_name, column_type in risk_log_column_defs.items():
                if column_name not in risk_log_columns:
                    logger.info(f"添加risk_control_logs表的{column_name}列...")
                    cursor.execute(f"ALTER TABLE risk_control_logs ADD COLUMN {column_name} {column_type}")
                    logger.info(f"数据库迁移完成：添加risk_control_logs.{column_name}列")

            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_risk_control_logs_cookie_created ON risk_control_logs(cookie_id, created_at DESC)")
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_risk_control_logs_type_status_created ON risk_control_logs(event_type, processing_status, created_at DESC)")
            self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_risk_control_logs_session_id ON risk_control_logs(session_id)")

            cursor.execute("PRAGMA table_info(chat_messages)")
            chat_message_columns = [column[1] for column in cursor.fetchall()]
            if 'media_url' not in chat_message_columns:
                logger.info("添加chat_messages表的media_url列...")
                cursor.execute("ALTER TABLE chat_messages ADD COLUMN media_url TEXT")
            if 'link_url' not in chat_message_columns:
                logger.info("添加chat_messages表的link_url列...")
                cursor.execute("ALTER TABLE chat_messages ADD COLUMN link_url TEXT")
            if 'extra_json' not in chat_message_columns:
                logger.info("添加chat_messages表的extra_json列...")
                cursor.execute("ALTER TABLE chat_messages ADD COLUMN extra_json TEXT")

            # delivery_rules 的 trigger_mode / item_id 等后加字段，必须在此无条件补列：
            # 之前挂在 update_admin_user_id（只在 db_version=='1.0' 时执行）里，
            # 老库升级后 db_version 早已超过 1.0，这些列永远不会被补上。
            self._ensure_delivery_rule_columns(cursor)

        except Exception as e:
            logger.error(f"数据库迁移失败: {e}")
            # 迁移失败不应该阻止程序启动
            pass

    def _ensure_delivery_rule_columns(self, cursor):
        """无条件确保 delivery_rules 表存在 trigger_mode / item_id 列（幂等）。"""
        # trigger_mode：触发模式（auto/manual_only/external_only），默认 auto 兼容既有规则
        try:
            self._execute_sql(cursor, "SELECT trigger_mode FROM delivery_rules LIMIT 1")
        except sqlite3.OperationalError:
            self._execute_sql(cursor, "ALTER TABLE delivery_rules ADD COLUMN trigger_mode TEXT NOT NULL DEFAULT 'auto'")
            self._execute_sql(cursor, "UPDATE delivery_rules SET trigger_mode = 'auto' WHERE trigger_mode IS NULL OR TRIM(trigger_mode) = ''")
            logger.info("已添加 trigger_mode 字段到 delivery_rules 表")
        else:
            self._execute_sql(cursor, "UPDATE delivery_rules SET trigger_mode = 'auto' WHERE trigger_mode IS NULL OR TRIM(trigger_mode) = ''")

        # item_id：商品ID精确绑定发货规则（换行分隔多个 item_id，可空）
        try:
            self._execute_sql(cursor, "SELECT item_id FROM delivery_rules LIMIT 1")
        except sqlite3.OperationalError:
            self._execute_sql(cursor, "ALTER TABLE delivery_rules ADD COLUMN item_id TEXT")
            logger.info("已添加 item_id 字段到 delivery_rules 表")

        # spec_rules_json：发货规则自身承载的规格匹配条目（JSON数组；NULL 表示未迁移的历史行，'[]' 表示显式不限规格）
        try:
            self._execute_sql(cursor, "SELECT spec_rules_json FROM delivery_rules LIMIT 1")
        except sqlite3.OperationalError:
            self._execute_sql(cursor, "ALTER TABLE delivery_rules ADD COLUMN spec_rules_json TEXT")
            logger.info("已添加 spec_rules_json 字段到 delivery_rules 表")

        # item_info.sku_specs_json：缓存闲鱼商品真实 SKU 规格列表
        try:
            self._execute_sql(cursor, "SELECT sku_specs_json FROM item_info LIMIT 1")
        except sqlite3.OperationalError:
            self._execute_sql(cursor, "ALTER TABLE item_info ADD COLUMN sku_specs_json TEXT")
            logger.info("已添加 sku_specs_json 字段到 item_info 表")

        self._migrate_legacy_card_specs_to_delivery_rules(cursor)

    def _migrate_legacy_card_specs_to_delivery_rules(self, cursor):
        """启动幂等迁移：将历史带规格卡券上的规格平滑回填到对应的发货规则。"""
        from utils.delivery_spec import build_legacy_spec_rules, serialize_spec_rules

        try:
            self._execute_sql(cursor, '''
            SELECT dr.id, dr.item_id, c.is_multi_spec, c.spec_name, c.spec_value, c.spec_name_2, c.spec_value_2
            FROM delivery_rules dr
            LEFT JOIN cards c ON dr.card_id = c.id
            WHERE dr.spec_rules_json IS NULL
            ''')
            rows = cursor.fetchall()
            if not rows:
                return

            migrated_count = 0
            for row in rows:
                rule_id, bound_item_id, card_multi, s1n, s1v, s2n, s2v = row
                legacy_rules = build_legacy_spec_rules(
                    bound_item_id=bound_item_id,
                    legacy_card_is_multi_spec=card_multi,
                    legacy_spec_name=s1n,
                    legacy_spec_value=s1v,
                    legacy_spec_name_2=s2n,
                    legacy_spec_value_2=s2v,
                )
                serialized = serialize_spec_rules(legacy_rules, strict=False)
                self._execute_sql(
                    cursor,
                    "UPDATE delivery_rules SET spec_rules_json = ? WHERE id = ? AND spec_rules_json IS NULL",
                    (serialized, rule_id),
                )
                if legacy_rules:
                    migrated_count += 1
            if migrated_count > 0:
                logger.info(f"已平滑迁移 {migrated_count} 条历史多规格发货规则（从旧卡券规格回填）")
        except Exception as e:
            logger.warning(f"平滑迁移历史多规格发货规则异常（已跳过）: {e}")

    def _ensure_orders_platform_time_columns(self, cursor):
        """确保 orders 表存在平台时间字段。"""
        for order_time_column in ("platform_created_at", "platform_paid_at", "platform_completed_at"):
            try:
                self._execute_sql(cursor, f"SELECT {order_time_column} FROM orders LIMIT 1")
            except sqlite3.OperationalError:
                self._execute_sql(cursor, f"ALTER TABLE orders ADD COLUMN {order_time_column} TIMESTAMP")
                logger.info(f"为orders表添加平台时间字段({order_time_column})")

    def _ensure_orders_auto_comment_columns(self, cursor):
        """确保 orders 表存在自动评价状态字段。"""
        column_defs = {
            "is_rated": "INTEGER DEFAULT 0",
            "rated_at": "TIMESTAMP",
            "rate_error": "TEXT",
            "is_red_flower": "INTEGER DEFAULT 0",
            "red_flower_at": "TIMESTAMP",
            "red_flower_error": "TEXT",
        }
        for column_name, column_def in column_defs.items():
            try:
                self._execute_sql(cursor, f"SELECT {column_name} FROM orders LIMIT 1")
            except sqlite3.OperationalError:
                self._execute_sql(cursor, f"ALTER TABLE orders ADD COLUMN {column_name} {column_def}")
                logger.info(f"为orders表添加自动评价字段({column_name})")
        self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_orders_auto_comment ON orders(cookie_id, order_status, is_rated, updated_at)")
        self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_orders_red_flower ON orders(cookie_id, order_status, is_red_flower, updated_at)")

    def _ensure_scheduled_rate_logs_table(self, cursor):
        """创建自动评价执行日志表。"""
        self._execute_sql(cursor, '''
        CREATE TABLE IF NOT EXISTS scheduled_rate_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id TEXT NOT NULL,
            cookie_id TEXT NOT NULL,
            order_id TEXT,
            item_id TEXT,
            buyer_id TEXT,
            buyer_nick TEXT,
            comment TEXT,
            status TEXT NOT NULL,
            message TEXT,
            raw_response TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE
        )
        ''')
        self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_scheduled_rate_logs_cookie_time ON scheduled_rate_logs(cookie_id, created_at DESC)")
        self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_scheduled_rate_logs_batch ON scheduled_rate_logs(batch_id)")
        self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_scheduled_rate_logs_order ON scheduled_rate_logs(order_id)")

    def _ensure_scheduled_red_flower_logs_table(self, cursor):
        """创建求小红花执行日志表。"""
        self._execute_sql(cursor, '''
        CREATE TABLE IF NOT EXISTS scheduled_red_flower_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id TEXT NOT NULL,
            cookie_id TEXT NOT NULL,
            order_id TEXT,
            item_id TEXT,
            buyer_id TEXT,
            buyer_nick TEXT,
            status TEXT NOT NULL,
            message TEXT,
            raw_response TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE
        )
        ''')
        self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_scheduled_red_flower_logs_cookie_time ON scheduled_red_flower_logs(cookie_id, created_at DESC)")
        self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_scheduled_red_flower_logs_batch ON scheduled_red_flower_logs(batch_id)")
        self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_scheduled_red_flower_logs_order ON scheduled_red_flower_logs(order_id)")

    def _ensure_scheduled_task_logs_table(self, cursor):
        """创建通用任务执行日志表。"""
        self._execute_sql(cursor, '''
        CREATE TABLE IF NOT EXISTS scheduled_task_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id TEXT NOT NULL,
            task_type TEXT NOT NULL,
            cookie_id TEXT NOT NULL,
            object_id TEXT,
            order_id TEXT,
            item_id TEXT,
            buyer_id TEXT,
            buyer_nick TEXT,
            status TEXT NOT NULL,
            message TEXT,
            raw_response TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE
        )
        ''')
        self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_scheduled_task_logs_type_time ON scheduled_task_logs(task_type, created_at DESC)")
        self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_scheduled_task_logs_cookie_time ON scheduled_task_logs(cookie_id, created_at DESC)")
        self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_scheduled_task_logs_batch ON scheduled_task_logs(batch_id)")

    def _ensure_product_publish_tables(self, cursor):
        """创建商品发布素材和发布日志表。"""
        self._execute_sql(cursor, '''
        CREATE TABLE IF NOT EXISTS product_materials (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            price REAL,
            original_price REAL,
            category TEXT,
            images TEXT,
            delivery_method TEXT DEFAULT '包邮',
            postage REAL DEFAULT 0,
            can_self_pickup INTEGER DEFAULT 0,
            brand TEXT,
            condition TEXT DEFAULT '全新',
            remark TEXT,
            sku_config TEXT,
            quantity INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
        ''')
        cursor.execute("PRAGMA table_info(product_materials)")
        product_material_columns = {column[1] for column in cursor.fetchall()}
        if 'sku_config' not in product_material_columns:
            self._execute_sql(cursor, "ALTER TABLE product_materials ADD COLUMN sku_config TEXT")
            logger.info("数据库迁移完成：product_materials 添加 sku_config 列")
        if 'quantity' not in product_material_columns:
            self._execute_sql(cursor, "ALTER TABLE product_materials ADD COLUMN quantity INTEGER")
            logger.info("数据库迁移完成：product_materials 添加 quantity 列")
        self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_product_materials_user_time ON product_materials(user_id, created_at DESC)")

        self._execute_sql(cursor, '''
        CREATE TABLE IF NOT EXISTS publish_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            account_id TEXT NOT NULL,
            title TEXT NOT NULL,
            description TEXT,
            price TEXT,
            material_id INTEGER,
            batch_id TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            item_url TEXT,
            item_id TEXT,
            error_message TEXT,
            sync_status TEXT,
            sync_message TEXT,
            sync_total_count INTEGER DEFAULT 0,
            sync_saved_count INTEGER DEFAULT 0,
            raw_response TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (account_id) REFERENCES cookies(id) ON DELETE CASCADE,
            FOREIGN KEY (material_id) REFERENCES product_materials(id) ON DELETE SET NULL
        )
        ''')
        self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_publish_logs_user_time ON publish_logs(user_id, created_at DESC)")
        self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_publish_logs_batch ON publish_logs(batch_id)")
        self._execute_sql(cursor, "CREATE INDEX IF NOT EXISTS idx_publish_logs_account_status ON publish_logs(account_id, status, created_at DESC)")

    def _update_cards_table_constraints(self, cursor):
        """更新cards表的CHECK约束以支持image和yifan_api类型"""
        try:
            # 尝试插入一个测试的yifan_api类型记录来检查约束
            cursor.execute('''
                INSERT INTO cards (name, type, user_id)
                VALUES ('__test_yifan_constraint__', 'yifan_api', 1)
            ''')
            # 如果插入成功，立即删除测试记录
            cursor.execute("DELETE FROM cards WHERE name = '__test_yifan_constraint__'")
            logger.info("cards表约束检查通过，支持yifan_api类型")
        except Exception as e:
            if "CHECK constraint failed" in str(e) or "constraint" in str(e).lower():
                logger.info("检测到旧的CHECK约束，开始更新cards表以支持yifan_api类型...")

                # 重建表以更新约束
                try:
                    # 1. 创建新表
                    cursor.execute('''
                    CREATE TABLE IF NOT EXISTS cards_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        type TEXT NOT NULL CHECK (type IN ('api', 'yifan_api', 'text', 'data', 'image')),
                        api_config TEXT,
                        text_content TEXT,
                        data_content TEXT,
                        image_url TEXT,
                        description TEXT,
                        enabled BOOLEAN DEFAULT TRUE,
                        delay_seconds INTEGER DEFAULT 0,
                        is_multi_spec BOOLEAN DEFAULT FALSE,
                        spec_name TEXT,
                        spec_value TEXT,
                        spec_name_2 TEXT,
                        spec_value_2 TEXT,
                        user_id INTEGER NOT NULL DEFAULT 1,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (user_id) REFERENCES users (id)
                    )
                    ''')

                    # 2. 复制数据（双规格字段设为NULL，由后续迁移填充）
                    cursor.execute('''
                    INSERT INTO cards_new (id, name, type, api_config, text_content, data_content, image_url,
                                          description, enabled, delay_seconds, is_multi_spec, spec_name, spec_value,
                                          spec_name_2, spec_value_2, user_id, created_at, updated_at)
                    SELECT id, name, type, api_config, text_content, data_content, image_url,
                           description, enabled, delay_seconds, is_multi_spec, spec_name, spec_value,
                           NULL, NULL, user_id, created_at, updated_at
                    FROM cards
                    ''')

                    # 3. 删除旧表
                    cursor.execute("DROP TABLE cards")

                    # 4. 重命名新表
                    cursor.execute("ALTER TABLE cards_new RENAME TO cards")

                    logger.info("cards表约束更新完成，现在支持image类型")

                except Exception as rebuild_error:
                    logger.error(f"重建cards表失败: {rebuild_error}")
                    # 如果重建失败，尝试回滚
                    try:
                        cursor.execute("DROP TABLE IF EXISTS cards_new")
                    except:
                        pass
            else:
                logger.error(f"检查cards表约束时出现未知错误: {e}")

    def _migrate_notification_templates(self, cursor):
        """迁移notification_templates表以支持新的模板类型"""
        try:
            cursor.execute(
                "SELECT COUNT(*) FROM notification_templates WHERE type IN ('cookie_refresh_success', 'account_paused')"
            )
            existing_template_count = cursor.fetchone()[0]
            if existing_template_count < 2:
                logger.info("补充通知模板类型，重建notification_templates约束...")

                # 重建表以更新CHECK约束
                cursor.execute('''
                CREATE TABLE IF NOT EXISTS notification_templates_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    type TEXT NOT NULL UNIQUE CHECK (type IN ('message', 'token_refresh', 'delivery', 'slider_success', 'face_verify', 'password_login_success', 'cookie_refresh_success', 'account_paused')),
                    template TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                ''')

                # 复制现有数据
                cursor.execute('''
                INSERT OR IGNORE INTO notification_templates_new (id, type, template, created_at, updated_at)
                SELECT id, type, template, created_at, updated_at FROM notification_templates
                ''')

                # 删除旧表
                cursor.execute("DROP TABLE notification_templates")

                # 重命名新表
                cursor.execute("ALTER TABLE notification_templates_new RENAME TO notification_templates")

                # 插入新的默认模板（包括之前可能缺失的）
                cursor.execute('''
                INSERT OR IGNORE INTO notification_templates (type, template) VALUES
                ('slider_success', '✅ 滑块验证成功，{status_text}

账号: {account_id}
时间: {time}'),
                ('face_verify', '⚠️ 需要{verification_type} 🚫
在验证期间，发货及自动回复暂时无法使用。

{verification_action}
{verification_url}

账号: {account_id}
时间: {time}'),
                ('password_login_success', '✅ 密码登录成功

账号: {account_id}
时间: {time}
Cookie数量: {cookie_count}

账号Cookie已更新，正在重启服务...'),
                ('cookie_refresh_success', '✅ 刷新Cookie成功

账号: {account_id}
时间: {time}
Cookie数量: {cookie_count}

账号已可正常使用。'),
                ('account_paused', '🚫 账号已暂停

账号: {account_id}
状态: {status_note}
原因: {pause_reason}
时间: {time}

说明: {error_message}
验证入口: {verification_url}

{action_hint}')
                ''')

            old_slider_success_template = '''✅ 滑块验证成功，cookies已自动更新到数据库

账号: {account_id}
时间: {time}'''
            new_slider_success_template = '''✅ 滑块验证成功，{status_text}

账号: {account_id}
时间: {time}'''
            self._execute_sql(
                cursor,
                '''
                UPDATE notification_templates
                SET template = ?, updated_at = CURRENT_TIMESTAMP
                WHERE type = 'slider_success' AND template = ?
                ''',
                (new_slider_success_template, old_slider_success_template)
            )

            logger.info("通知模板类型迁移完成")
        except Exception as e:
            logger.warning(f"迁移notification_templates表时出错（可能表不存在）: {e}")
            # 如果迁移失败，尝试清理
            try:
                cursor.execute("DROP TABLE IF EXISTS notification_templates_new")
            except:
                pass

    def check_and_upgrade_db(self, cursor):
        """检查数据库版本并执行必要的升级"""
        try:
            # 获取当前数据库版本
            current_version = self.get_system_setting("db_version") or "1.0"
            logger.info(f"当前数据库版本: {current_version}")

            if current_version == "1.0":
                logger.info("开始升级数据库到版本1.0...")
                self.update_admin_user_id(cursor)
                self.set_system_setting("db_version", "1.0", "数据库版本号")
                logger.info("数据库升级到版本1.0完成")
            
            # 如果版本低于需要升级的版本，执行升级
            if current_version < "1.1":
                logger.info("开始升级数据库到版本1.1...")
                self.upgrade_notification_channels_table(cursor)
                self.set_system_setting("db_version", "1.1", "数据库版本号")
                logger.info("数据库升级到版本1.1完成")

            # 升级到版本1.2 - 支持更多通知渠道类型
            if current_version < "1.2":
                logger.info("开始升级数据库到版本1.2...")
                self.upgrade_notification_channels_types(cursor)
                self.set_system_setting("db_version", "1.2", "数据库版本号")
                logger.info("数据库升级到版本1.2完成")

            # 升级到版本1.3 - 添加关键词类型和图片URL字段
            if current_version < "1.3":
                logger.info("开始升级数据库到版本1.3...")
                self.upgrade_keywords_table_for_image_support(cursor)
                self.set_system_setting("db_version", "1.3", "数据库版本号")
                logger.info("数据库升级到版本1.3完成")
            
            
            # 升级到版本1.4 - 添加关键词类型和图片URL字段
            if current_version < "1.4":
                logger.info("开始升级数据库到版本1.4...")
                self.upgrade_notification_channels_types(cursor)
                self.set_system_setting("db_version", "1.4", "数据库版本号")
                logger.info("数据库升级到版本1.4完成")

            # 升级到版本1.5 - 为cookies表添加账号登录字段
            if current_version < "1.5":
                logger.info("开始升级数据库到版本1.5...")
                self.upgrade_cookies_table_for_account_login(cursor)
                self.set_system_setting("db_version", "1.5", "数据库版本号")
                logger.info("数据库升级到版本1.5完成")

            # 升级到版本1.6 - 为cookies表添加代理配置字段
            if current_version < "1.6":
                logger.info("开始升级数据库到版本1.6...")
                self.upgrade_cookies_table_for_proxy(cursor)
                self.set_system_setting("db_version", "1.6", "数据库版本号")
                logger.info("数据库升级到版本1.6完成")

            # 升级到版本1.7 - 为users表添加is_admin字段
            if current_version < "1.7":
                logger.info("开始升级数据库到版本1.7...")
                self.upgrade_users_table_for_admin(cursor)
                self.set_system_setting("db_version", "1.7", "数据库版本号")
                logger.info("数据库升级到版本1.7完成")

            # 迁移遗留数据（在所有版本升级完成后执行）
            self.migrate_legacy_data(cursor)

        except Exception as e:
            logger.error(f"数据库版本检查或升级失败: {e}")
            raise
            
    def _emit_generated_admin_password_notice(self, password: str) -> None:
        """将首次自动生成的管理员初始密码仅输出到标准错误，避免进入持久化文件日志。"""
        notice = (
            "\n"
            "============================================================\n"
            "  首次初始化已自动生成管理员初始密码（仅本次输出，不写入日志文件）\n"
            "  管理员用户名: admin\n"
            f"  初始登录密码: {password}\n"
            "  请首次登录后及时修改密码，或在初始化前通过 ADMIN_PASSWORD 环境变量指定。\n"
            "============================================================\n"
        )
        try:
            sys.stderr.write(notice)
            sys.stderr.flush()
        except Exception:
            pass

    def update_admin_user_id(self, cursor):
        """更新admin用户ID"""
        try:
            logger.info("开始更新admin用户ID...")
            # 创建默认admin用户（只在首次初始化时创建）
            cursor.execute('SELECT COUNT(*) FROM users WHERE username = ?', ('admin',))
            admin_exists = cursor.fetchone()[0] > 0

            if not admin_exists:
                # 首次创建admin用户：优先读取环境变量 ADMIN_PASSWORD；未配置时自动生成随机强密码，不再写死默认密码
                configured_admin_password = os.getenv('ADMIN_PASSWORD', '').strip()
                if configured_admin_password:
                    initial_admin_password = configured_admin_password
                    generated_random_password = False
                else:
                    initial_admin_password = generate_initial_admin_password(16)
                    generated_random_password = True
                default_password_hash = self._hash_password(initial_admin_password)
                # 检查is_admin列是否存在
                try:
                    cursor.execute('SELECT is_admin FROM users LIMIT 1')
                    cursor.execute('''
                    INSERT INTO users (username, email, password_hash, is_admin) VALUES
                    ('admin', 'admin@localhost', ?, 1)
                    ''', (default_password_hash,))
                except sqlite3.OperationalError:
                    # is_admin列不存在，使用旧的INSERT语句
                    cursor.execute('''
                    INSERT INTO users (username, email, password_hash) VALUES
                    ('admin', 'admin@localhost', ?)
                    ''', (default_password_hash,))
                if generated_random_password:
                    self._emit_generated_admin_password_notice(initial_admin_password)
                    logger.warning(
                        "首次初始化未配置 ADMIN_PASSWORD，已为 admin 自动生成随机初始密码"
                        "（已输出到启动控制台 / docker logs，不写入日志文件），请首次登录后尽快修改"
                    )
                else:
                    logger.info("创建默认admin用户，已使用环境变量 ADMIN_PASSWORD 初始化密码")

            # 获取admin用户ID，用于历史数据绑定
            self._execute_sql(cursor, "SELECT id FROM users WHERE username = 'admin'")
            admin_user = cursor.fetchone()
            if admin_user:
                admin_user_id = admin_user[0]

                # 将历史cookies数据绑定到admin用户（如果user_id列不存在）
                try:
                    self._execute_sql(cursor, "SELECT user_id FROM cookies LIMIT 1")
                except sqlite3.OperationalError:
                    # user_id列不存在，需要添加并更新历史数据
                    self._execute_sql(cursor, "ALTER TABLE cookies ADD COLUMN user_id INTEGER")
                    self._execute_sql(cursor, "UPDATE cookies SET user_id = ? WHERE user_id IS NULL", (admin_user_id,))
                else:
                    # user_id列存在，更新NULL值
                    self._execute_sql(cursor, "UPDATE cookies SET user_id = ? WHERE user_id IS NULL", (admin_user_id,))

                # 为cookies表添加auto_confirm字段（如果不存在）
                try:
                    self._execute_sql(cursor, "SELECT auto_confirm FROM cookies LIMIT 1")
                except sqlite3.OperationalError:
                    # auto_confirm列不存在，需要添加并设置默认值
                    self._execute_sql(cursor, "ALTER TABLE cookies ADD COLUMN auto_confirm INTEGER DEFAULT 1")
                    self._execute_sql(cursor, "UPDATE cookies SET auto_confirm = 1 WHERE auto_confirm IS NULL")
                else:
                    # auto_confirm列存在，更新NULL值
                    self._execute_sql(cursor, "UPDATE cookies SET auto_confirm = 1 WHERE auto_confirm IS NULL")

                # 为delivery_rules表添加user_id字段（如果不存在）
                try:
                    self._execute_sql(cursor, "SELECT user_id FROM delivery_rules LIMIT 1")
                except sqlite3.OperationalError:
                    # user_id列不存在，需要添加并更新历史数据
                    self._execute_sql(cursor, "ALTER TABLE delivery_rules ADD COLUMN user_id INTEGER")
                    self._execute_sql(cursor, "UPDATE delivery_rules SET user_id = ? WHERE user_id IS NULL", (admin_user_id,))
                else:
                    # user_id列存在，更新NULL值
                    self._execute_sql(cursor, "UPDATE delivery_rules SET user_id = ? WHERE user_id IS NULL", (admin_user_id,))

                # 为delivery_rules表添加今日发货统计字段（如果不存在）
                try:
                    self._execute_sql(cursor, "SELECT last_delivery_date FROM delivery_rules LIMIT 1")
                except sqlite3.OperationalError:
                    # 今日发货字段不存在，需要添加
                    self._execute_sql(cursor, "ALTER TABLE delivery_rules ADD COLUMN last_delivery_date DATE")
                    self._execute_sql(cursor, "ALTER TABLE delivery_rules ADD COLUMN today_delivery_times INTEGER DEFAULT 0")
                    logger.info("已添加 last_delivery_date 和 today_delivery_times 字段到 delivery_rules 表")

                # 为notification_channels表添加user_id字段（如果不存在）
                try:
                    self._execute_sql(cursor, "SELECT user_id FROM notification_channels LIMIT 1")
                except sqlite3.OperationalError:
                    # user_id列不存在，需要添加并更新历史数据
                    self._execute_sql(cursor, "ALTER TABLE notification_channels ADD COLUMN user_id INTEGER")
                    self._execute_sql(cursor, "UPDATE notification_channels SET user_id = ? WHERE user_id IS NULL", (admin_user_id,))
                else:
                    # user_id列存在，更新NULL值
                    self._execute_sql(cursor, "UPDATE notification_channels SET user_id = ? WHERE user_id IS NULL", (admin_user_id,))

                # 为email_verifications表添加type字段（如果不存在）
                try:
                    self._execute_sql(cursor, "SELECT type FROM email_verifications LIMIT 1")
                except sqlite3.OperationalError:
                    # type列不存在，需要添加并更新历史数据
                    self._execute_sql(cursor, "ALTER TABLE email_verifications ADD COLUMN type TEXT DEFAULT 'register'")
                    self._execute_sql(cursor, "UPDATE email_verifications SET type = 'register' WHERE type IS NULL")
                else:
                    # type列存在，更新NULL值
                    self._execute_sql(cursor, "UPDATE email_verifications SET type = 'register' WHERE type IS NULL")

                # 为cards表添加多规格字段（如果不存在）
                try:
                    self._execute_sql(cursor, "SELECT is_multi_spec FROM cards LIMIT 1")
                except sqlite3.OperationalError:
                    # 多规格字段不存在，需要添加
                    self._execute_sql(cursor, "ALTER TABLE cards ADD COLUMN is_multi_spec BOOLEAN DEFAULT FALSE")
                    self._execute_sql(cursor, "ALTER TABLE cards ADD COLUMN spec_name TEXT")
                    self._execute_sql(cursor, "ALTER TABLE cards ADD COLUMN spec_value TEXT")
                    logger.info("为cards表添加多规格字段")

                # 为cards表添加双规格字段（如果不存在）
                try:
                    self._execute_sql(cursor, "SELECT spec_name_2 FROM cards LIMIT 1")
                except sqlite3.OperationalError:
                    # 双规格字段不存在，需要添加
                    self._execute_sql(cursor, "ALTER TABLE cards ADD COLUMN spec_name_2 TEXT")
                    self._execute_sql(cursor, "ALTER TABLE cards ADD COLUMN spec_value_2 TEXT")
                    logger.info("为cards表添加双规格字段(spec_name_2, spec_value_2)")

                # 为orders表添加双规格字段（如果不存在）
                try:
                    self._execute_sql(cursor, "SELECT spec_name_2 FROM orders LIMIT 1")
                except sqlite3.OperationalError:
                    # 双规格字段不存在，需要添加
                    self._execute_sql(cursor, "ALTER TABLE orders ADD COLUMN spec_name_2 TEXT")
                    self._execute_sql(cursor, "ALTER TABLE orders ADD COLUMN spec_value_2 TEXT")
                    logger.info("为orders表添加双规格字段(spec_name_2, spec_value_2)")

                self._ensure_orders_platform_time_columns(cursor)

                # 为item_info表添加多规格字段（如果不存在）
                try:
                    self._execute_sql(cursor, "SELECT is_multi_spec FROM item_info LIMIT 1")
                except sqlite3.OperationalError:
                    # 多规格字段不存在，需要添加
                    self._execute_sql(cursor, "ALTER TABLE item_info ADD COLUMN is_multi_spec BOOLEAN DEFAULT FALSE")
                    logger.info("为item_info表添加多规格字段")

                # 为item_info表添加多数量发货字段（如果不存在）
                try:
                    self._execute_sql(cursor, "SELECT multi_quantity_delivery FROM item_info LIMIT 1")
                except sqlite3.OperationalError:
                    # 多数量发货字段不存在，需要添加
                    self._execute_sql(cursor, "ALTER TABLE item_info ADD COLUMN multi_quantity_delivery BOOLEAN DEFAULT FALSE")
                    logger.info("为item_info表添加多数量发货字段")

                # 处理keywords表的唯一约束问题
                # 由于SQLite不支持直接修改约束，我们需要重建表
                self._migrate_keywords_table_constraints(cursor)

            self.conn.commit()
            logger.info(f"admin用户ID更新完成")
        except Exception as e:
            logger.error(f"更新admin用户ID失败: {e}")
            raise
            
    def upgrade_notification_channels_table(self, cursor):
        """升级notification_channels表的type字段约束"""
        try:
            logger.info("开始升级notification_channels表...")
            
            # 检查表是否存在
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='notification_channels'")
            if not cursor.fetchone():
                logger.info("notification_channels表不存在，无需升级")
                return True
                
            # 检查表中是否有数据
            cursor.execute("SELECT COUNT(*) FROM notification_channels")
            count = cursor.fetchone()[0]

            # 删除可能存在的临时表
            cursor.execute("DROP TABLE IF EXISTS notification_channels_new")

            # 创建临时表
            cursor.execute('''
            CREATE TABLE notification_channels_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                type TEXT NOT NULL CHECK (type IN ('qq','ding_talk')),
                config TEXT NOT NULL,
                enabled BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            ''')
            
            # 复制数据，并转换不兼容的类型
            if count > 0:
                logger.info(f"复制 {count} 条通知渠道数据到新表")
                # 先查看现有数据的类型
                cursor.execute("SELECT DISTINCT type FROM notification_channels")
                existing_types = [row[0] for row in cursor.fetchall()]
                logger.info(f"现有通知渠道类型: {existing_types}")

                # 获取所有现有数据进行逐行处理
                cursor.execute("SELECT * FROM notification_channels")
                existing_data = cursor.fetchall()

                # 逐行转移数据，确保类型映射正确
                for row in existing_data:
                    old_type = row[3] if len(row) > 3 else 'qq'  # type字段，默认为qq

                    # 类型映射规则
                    type_mapping = {
                        'dingtalk': 'ding_talk',
                        'ding_talk': 'ding_talk',
                        'qq': 'qq',
                        'email': 'qq',  # 暂时映射为qq，后续版本会支持
                        'webhook': 'qq',  # 暂时映射为qq，后续版本会支持
                        'wechat': 'qq',  # 暂时映射为qq，后续版本会支持
                        'telegram': 'qq'  # 暂时映射为qq，后续版本会支持
                    }

                    new_type = type_mapping.get(old_type, 'qq')  # 默认转换为qq类型

                    if old_type != new_type:
                        logger.info(f"转换通知渠道类型: {old_type} -> {new_type}")

                    # 插入到新表
                    cursor.execute('''
                    INSERT INTO notification_channels_new
                    (id, name, user_id, type, config, enabled, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (
                        row[0],  # id
                        row[1],  # name
                        row[2],  # user_id
                        new_type,  # type (转换后的)
                        row[4] if len(row) > 4 else '{}',  # config
                        row[5] if len(row) > 5 else True,  # enabled
                        row[6] if len(row) > 6 else None,  # created_at
                        row[7] if len(row) > 7 else None   # updated_at
                    ))
            
            # 删除旧表
            cursor.execute("DROP TABLE notification_channels")
            
            # 重命名新表
            cursor.execute("ALTER TABLE notification_channels_new RENAME TO notification_channels")
            
            logger.info("notification_channels表升级完成")
            return True
        except Exception as e:
            logger.error(f"升级notification_channels表失败: {e}")
            raise

    def upgrade_notification_channels_types(self, cursor):
        """升级notification_channels表支持更多渠道类型"""
        try:
            logger.info("开始升级notification_channels表支持更多渠道类型...")

            # 检查表是否存在
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='notification_channels'")
            if not cursor.fetchone():
                logger.info("notification_channels表不存在，无需升级")
                return True

            # 检查表中是否有数据
            cursor.execute("SELECT COUNT(*) FROM notification_channels")
            count = cursor.fetchone()[0]

            # 获取现有数据
            existing_data = []
            if count > 0:
                cursor.execute("SELECT * FROM notification_channels")
                existing_data = cursor.fetchall()
                logger.info(f"备份 {count} 条通知渠道数据")

            # 创建新表，支持所有通知渠道类型
            cursor.execute('''
            CREATE TABLE notification_channels_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                type TEXT NOT NULL CHECK (type IN ('qq','ding_talk','dingtalk','feishu','lark','bark','email','webhook','wechat','telegram')),
                config TEXT NOT NULL,
                enabled BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            ''')

            # 复制数据，同时处理类型映射
            if existing_data:
                logger.info(f"迁移 {len(existing_data)} 条通知渠道数据到新表")
                for row in existing_data:
                    # 处理类型映射，支持更多渠道类型
                    old_type = row[3] if len(row) > 3 else 'qq'  # type字段

                    # 完整的类型映射规则，支持所有通知渠道
                    type_mapping = {
                        'ding_talk': 'dingtalk',  # 统一为dingtalk
                        'dingtalk': 'dingtalk',
                        'qq': 'qq',
                        'feishu': 'feishu',      # 飞书通知
                        'lark': 'lark',          # 飞书通知（英文名）
                        'bark': 'bark',          # Bark通知
                        'email': 'email',        # 邮件通知
                        'webhook': 'webhook',    # Webhook通知
                        'wechat': 'wechat',      # 微信通知
                        'telegram': 'telegram'   # Telegram通知
                    }

                    new_type = type_mapping.get(old_type, 'qq')  # 默认为qq

                    if old_type != new_type:
                        logger.info(f"转换通知渠道类型: {old_type} -> {new_type}")

                    # 插入到新表，确保字段完整性
                    cursor.execute('''
                    INSERT INTO notification_channels_new
                    (id, name, user_id, type, config, enabled, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (
                        row[0],  # id
                        row[1],  # name
                        row[2],  # user_id
                        new_type,  # type (转换后的)
                        row[4] if len(row) > 4 else '{}',  # config
                        row[5] if len(row) > 5 else True,  # enabled
                        row[6] if len(row) > 6 else None,  # created_at
                        row[7] if len(row) > 7 else None   # updated_at
                    ))

            # 删除旧表
            cursor.execute("DROP TABLE notification_channels")

            # 重命名新表
            cursor.execute("ALTER TABLE notification_channels_new RENAME TO notification_channels")

            logger.info("notification_channels表类型升级完成")
            logger.info("✅ 现在支持以下所有通知渠道类型:")
            logger.info("   - qq (QQ通知)")
            logger.info("   - ding_talk/dingtalk (钉钉通知)")
            logger.info("   - feishu/lark (飞书通知)")
            logger.info("   - bark (Bark通知)")
            logger.info("   - email (邮件通知)")
            logger.info("   - webhook (Webhook通知)")
            logger.info("   - wechat (微信通知)")
            logger.info("   - telegram (Telegram通知)")
            return True
        except Exception as e:
            logger.error(f"升级notification_channels表类型失败: {e}")
            raise

    def upgrade_cookies_table_for_account_login(self, cursor):
        """升级cookies表支持账号密码登录功能"""
        try:
            logger.info("开始为cookies表添加账号登录相关字段...")

            # 为cookies表添加username字段（如果不存在）
            try:
                self._execute_sql(cursor, "SELECT username FROM cookies LIMIT 1")
                logger.info("cookies表username字段已存在")
            except sqlite3.OperationalError:
                # username字段不存在，需要添加
                self._execute_sql(cursor, "ALTER TABLE cookies ADD COLUMN username TEXT DEFAULT ''")
                logger.info("为cookies表添加username字段")

            # 为cookies表添加password字段（如果不存在）
            try:
                self._execute_sql(cursor, "SELECT password FROM cookies LIMIT 1")
                logger.info("cookies表password字段已存在")
            except sqlite3.OperationalError:
                # password字段不存在，需要添加
                self._execute_sql(cursor, "ALTER TABLE cookies ADD COLUMN password TEXT DEFAULT ''")
                logger.info("为cookies表添加password字段")

            # 为cookies表添加show_browser字段（如果不存在）
            try:
                self._execute_sql(cursor, "SELECT show_browser FROM cookies LIMIT 1")
                logger.info("cookies表show_browser字段已存在")
            except sqlite3.OperationalError:
                # show_browser字段不存在，需要添加
                self._execute_sql(cursor, "ALTER TABLE cookies ADD COLUMN show_browser INTEGER DEFAULT 0")
                logger.info("为cookies表添加show_browser字段")

            logger.info("✅ cookies表账号登录字段升级完成")
            logger.info("   - username: 用于密码登录的用户名")
            logger.info("   - password: 用于密码登录的密码")
            logger.info("   - show_browser: 登录时是否显示浏览器（0=隐藏，1=显示）")
            return True
        except Exception as e:
            logger.error(f"升级cookies表账号登录字段失败: {e}")
            raise

    def upgrade_cookies_table_for_proxy(self, cursor):
        """升级cookies表支持代理配置功能"""
        try:
            logger.info("开始为cookies表添加代理配置相关字段...")

            # 为cookies表添加proxy_type字段（代理类型：none/http/https/socks5）
            try:
                self._execute_sql(cursor, "SELECT proxy_type FROM cookies LIMIT 1")
                logger.info("cookies表proxy_type字段已存在")
            except sqlite3.OperationalError:
                self._execute_sql(cursor, "ALTER TABLE cookies ADD COLUMN proxy_type TEXT DEFAULT 'none'")
                logger.info("为cookies表添加proxy_type字段")

            # 为cookies表添加proxy_host字段（代理服务器地址）
            try:
                self._execute_sql(cursor, "SELECT proxy_host FROM cookies LIMIT 1")
                logger.info("cookies表proxy_host字段已存在")
            except sqlite3.OperationalError:
                self._execute_sql(cursor, "ALTER TABLE cookies ADD COLUMN proxy_host TEXT DEFAULT ''")
                logger.info("为cookies表添加proxy_host字段")

            # 为cookies表添加proxy_port字段（代理端口）
            try:
                self._execute_sql(cursor, "SELECT proxy_port FROM cookies LIMIT 1")
                logger.info("cookies表proxy_port字段已存在")
            except sqlite3.OperationalError:
                self._execute_sql(cursor, "ALTER TABLE cookies ADD COLUMN proxy_port INTEGER DEFAULT 0")
                logger.info("为cookies表添加proxy_port字段")

            # 为cookies表添加proxy_user字段（代理认证用户名）
            try:
                self._execute_sql(cursor, "SELECT proxy_user FROM cookies LIMIT 1")
                logger.info("cookies表proxy_user字段已存在")
            except sqlite3.OperationalError:
                self._execute_sql(cursor, "ALTER TABLE cookies ADD COLUMN proxy_user TEXT DEFAULT ''")
                logger.info("为cookies表添加proxy_user字段")

            # 为cookies表添加proxy_pass字段（代理认证密码）
            try:
                self._execute_sql(cursor, "SELECT proxy_pass FROM cookies LIMIT 1")
                logger.info("cookies表proxy_pass字段已存在")
            except sqlite3.OperationalError:
                self._execute_sql(cursor, "ALTER TABLE cookies ADD COLUMN proxy_pass TEXT DEFAULT ''")
                logger.info("为cookies表添加proxy_pass字段")

            logger.info("✅ cookies表代理配置字段升级完成")
            logger.info("   - proxy_type: 代理类型 (none/http/https/socks5)")
            logger.info("   - proxy_host: 代理服务器地址")
            logger.info("   - proxy_port: 代理端口")
            logger.info("   - proxy_user: 代理认证用户名（可选）")
            logger.info("   - proxy_pass: 代理认证密码（可选）")
            return True
        except Exception as e:
            logger.error(f"升级cookies表代理配置字段失败: {e}")
            raise

    def upgrade_users_table_for_admin(self, cursor):
        """升级users表支持管理员权限字段"""
        try:
            logger.info("开始为users表添加管理员权限字段...")

            # 为users表添加is_admin字段（如果不存在）
            try:
                self._execute_sql(cursor, "SELECT is_admin FROM users LIMIT 1")
                logger.info("users表is_admin字段已存在")
            except sqlite3.OperationalError:
                # is_admin字段不存在，需要添加
                self._execute_sql(cursor, "ALTER TABLE users ADD COLUMN is_admin BOOLEAN DEFAULT FALSE")
                logger.info("为users表添加is_admin字段")

            # 将admin用户设置为管理员
            self._execute_sql(cursor, "UPDATE users SET is_admin = 1 WHERE username = 'admin'")
            logger.info("已将admin用户设置为管理员")

            logger.info("✅ users表管理员权限字段升级完成")
            logger.info("   - is_admin: 是否为管理员 (0=普通用户, 1=管理员)")
            return True
        except Exception as e:
            logger.error(f"升级users表管理员权限字段失败: {e}")
            raise

    def migrate_legacy_data(self, cursor):
        """迁移遗留数据到新表结构"""
        try:
            logger.info("开始检查和迁移遗留数据...")

            # 检查是否有需要迁移的老表
            legacy_tables = [
                'old_notification_channels',
                'legacy_delivery_rules',
                'old_keywords',
                'backup_cookies'
            ]

            for table_name in legacy_tables:
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
                if cursor.fetchone():
                    logger.info(f"发现遗留表: {table_name}，开始迁移数据...")
                    self._migrate_table_data(cursor, table_name)

            logger.info("遗留数据迁移完成")
            return True
        except Exception as e:
            logger.error(f"迁移遗留数据失败: {e}")
            return False

    def _migrate_table_data(self, cursor, table_name: str):
        """迁移指定表的数据"""
        try:
            if table_name == 'old_notification_channels':
                # 迁移通知渠道数据
                cursor.execute(f"SELECT COUNT(*) FROM {table_name}")
                count = cursor.fetchone()[0]

                if count > 0:
                    cursor.execute(f"SELECT * FROM {table_name}")
                    old_data = cursor.fetchall()

                    for row in old_data:
                        # 处理数据格式转换
                        cursor.execute('''
                        INSERT OR IGNORE INTO notification_channels
                        (name, user_id, type, config, enabled)
                        VALUES (?, ?, ?, ?, ?)
                        ''', (
                            row[1] if len(row) > 1 else f"迁移渠道_{row[0]}",
                            row[2] if len(row) > 2 else 1,  # 默认admin用户
                            self._normalize_channel_type(row[3] if len(row) > 3 else 'qq'),
                            row[4] if len(row) > 4 else '{}',
                            row[5] if len(row) > 5 else True
                        ))

                    logger.info(f"成功迁移 {count} 条通知渠道数据")

                    # 迁移完成后删除老表
                    cursor.execute(f"DROP TABLE {table_name}")
                    logger.info(f"已删除遗留表: {table_name}")

        except Exception as e:
            logger.error(f"迁移表 {table_name} 数据失败: {e}")

    def _normalize_channel_type(self, old_type: str) -> str:
        """标准化通知渠道类型"""
        type_mapping = {
            'ding_talk': 'dingtalk',
            'dingtalk': 'dingtalk',
            'qq': 'qq',
            'email': 'email',
            'webhook': 'webhook',
            'wechat': 'wechat',
            'telegram': 'telegram',
            # 处理一些可能的变体
            'dingding': 'dingtalk',
            'weixin': 'wechat',
            'tg': 'telegram'
        }
        return type_mapping.get(old_type.lower(), 'qq')
    
    def _migrate_keywords_table_constraints(self, cursor):
        """迁移keywords表的约束，支持基于商品ID的唯一性校验"""
        try:
            # 检查是否已经迁移过（通过检查是否存在新的唯一索引）
            cursor.execute("SELECT name FROM sqlite_master WHERE type='index' AND name='idx_keywords_unique_with_item'")
            if cursor.fetchone():
                logger.info("keywords表约束已经迁移过，跳过")
                return

            logger.info("开始迁移keywords表约束...")

            # 1. 创建临时表，不设置主键约束
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS keywords_temp (
                cookie_id TEXT,
                keyword TEXT,
                reply TEXT,
                item_id TEXT,
                FOREIGN KEY (cookie_id) REFERENCES cookies(id) ON DELETE CASCADE
            )
            ''')

            # 2. 复制现有数据到临时表
            cursor.execute('''
            INSERT INTO keywords_temp (cookie_id, keyword, reply, item_id)
            SELECT cookie_id, keyword, reply, item_id FROM keywords
            ''')

            # 3. 删除原表
            cursor.execute('DROP TABLE keywords')

            # 4. 重命名临时表
            cursor.execute('ALTER TABLE keywords_temp RENAME TO keywords')

            # 5. 创建复合唯一索引来实现我们需要的约束逻辑
            # 对于item_id为空的情况：(cookie_id, keyword)必须唯一
            cursor.execute('''
            CREATE UNIQUE INDEX idx_keywords_unique_no_item
            ON keywords(cookie_id, keyword)
            WHERE item_id IS NULL OR item_id = ''
            ''')

            # 对于item_id不为空的情况：(cookie_id, keyword, item_id)必须唯一
            cursor.execute('''
            CREATE UNIQUE INDEX idx_keywords_unique_with_item
            ON keywords(cookie_id, keyword, item_id)
            WHERE item_id IS NOT NULL AND item_id != ''
            ''')

            logger.info("keywords表约束迁移完成")

        except Exception as e:
            logger.error(f"迁移keywords表约束失败: {e}")
            # 如果迁移失败，尝试回滚
            try:
                cursor.execute('DROP TABLE IF EXISTS keywords_temp')
            except:
                pass
            raise

    def close(self):
        """关闭数据库连接"""
        if self.conn:
            self.conn.close()
            self.conn = None
    
    def get_connection(self):
        """获取数据库连接，如果已关闭则重新连接"""
        if self.conn is None:
            self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        return self.conn

    def _log_sql(self, sql: str, params: tuple = None, operation: str = "EXECUTE"):
        """记录SQL执行日志"""
        if not self.sql_log_enabled:
            return

        # 格式化SQL（移除多余空白）
        formatted_sql = ' '.join(sql.split())
        sql_lower = formatted_sql.lower()
        sensitive_keywords = (
            'password',
            'proxy_pass',
            'smtp_password',
            'admin_password_hash',
            'api_key',
            'api_config',
            'data_content',
            'reserved_content',
            'text_content',
            'token',
            'secret',
            'cookies',
            'cards',
            'notification_channels',
            'ai_reply_settings',
            'ai_config_presets',
            'external_api_tokens',
            'system_settings',
        )
        contains_sensitive = any(keyword in sql_lower for keyword in sensitive_keywords)

        # 格式化参数
        params_str = ""
        if params:
            # 包含敏感字段的SQL统一脱敏参数，避免日志泄露密码等敏感信息
            if contains_sensitive:
                if isinstance(params, (list, tuple)):
                    params_str = f" | 参数: [***敏感参数已脱敏，共{len(params)}项***]"
                else:
                    params_str = " | 参数: [***敏感参数已脱敏***]"
            elif isinstance(params, (list, tuple)):
                if len(params) > 0:
                    # 限制参数长度，避免日志过长
                    formatted_params = []
                    for param in params:
                        if isinstance(param, str) and len(param) > 100:
                            formatted_params.append(f"{param[:100]}...")
                        else:
                            formatted_params.append(repr(param))
                    params_str = f" | 参数: [{', '.join(formatted_params)}]"
            else:
                params_str = f" | 参数: {repr(params)}"

        # 根据配置的日志级别输出
        log_message = f"🗄️ SQL {operation}: {formatted_sql}{params_str}"

        if self.sql_log_level == 'DEBUG':
            logger.debug(log_message)
        elif self.sql_log_level == 'INFO':
            logger.info(log_message)
        elif self.sql_log_level == 'WARNING':
            logger.warning(log_message)
        else:
            logger.debug(log_message)

    def _execute_sql(self, cursor, sql: str, params: tuple = None):
        """执行SQL并记录日志"""
        self._log_sql(sql, params, "EXECUTE")
        if params:
            return cursor.execute(sql, params)
        else:
            return cursor.execute(sql)

    def _executemany_sql(self, cursor, sql: str, params_list):
        """批量执行SQL并记录日志"""
        self._log_sql(sql, f"批量执行 {len(params_list)} 条记录", "EXECUTEMANY")
        return cursor.executemany(sql, params_list)
    
    def execute_query(self, sql: str, params: tuple = None):
        """执行查询并返回结果"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if params:
                    cursor.execute(sql, params)
                else:
                    cursor.execute(sql)
                return cursor.fetchall()
            except Exception as e:
                logger.error(f"执行查询失败: {e}")
                raise
    
    # -------------------- Cookie操作 --------------------
    def save_cookie(self, cookie_id: str, cookie_value: str, user_id: int = None) -> bool:
        """保存Cookie到数据库；已有记录仅更新Cookie值和用户绑定，保留其他账号字段"""
        with self.lock:
            try:
                cursor = self.conn.cursor()

                self._execute_sql(cursor, "SELECT user_id FROM cookies WHERE id = ?", (cookie_id,))
                existing = cursor.fetchone()

                # 如果没有提供user_id，优先沿用现有绑定，否则回落到admin用户
                if user_id is None:
                    if existing:
                        user_id = existing[0]
                    else:
                        self._execute_sql(cursor, "SELECT id FROM users WHERE username = 'admin'")
                        admin_user = cursor.fetchone()
                        user_id = admin_user[0] if admin_user else 1

                encrypted_cookie_value = self._encrypt_secret(cookie_value)
                if existing:
                    self._execute_sql(cursor,
                        "UPDATE cookies SET value = ?, user_id = ? WHERE id = ?",
                        (encrypted_cookie_value, user_id, cookie_id)
                    )
                    action = "更新"
                else:
                    self._execute_sql(cursor,
                        "INSERT INTO cookies (id, value, user_id) VALUES (?, ?, ?)",
                        (cookie_id, encrypted_cookie_value, user_id)
                    )
                    action = "创建"

                self.conn.commit()
                logger.info(f"Cookie{action}成功: {cookie_id} (用户ID: {user_id})")

                # 验证保存结果
                self._execute_sql(cursor, "SELECT user_id FROM cookies WHERE id = ?", (cookie_id,))
                saved_user_id = cursor.fetchone()
                if saved_user_id:
                    logger.info(f"Cookie保存验证: {cookie_id} 实际绑定到用户ID: {saved_user_id[0]}")
                else:
                    logger.error(f"Cookie保存验证失败: {cookie_id} 未找到记录")
                return True
            except Exception as e:
                logger.error(f"Cookie保存失败: {e}")
                self.conn.rollback()
                return False

    
    def delete_cookie(self, cookie_id: str) -> bool:
        """从数据库删除Cookie及其关键字"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                # 删除关联的关键字
                self._execute_sql(cursor, "DELETE FROM keywords WHERE cookie_id = ?", (cookie_id,))
                # 删除Cookie
                self._execute_sql(cursor, "DELETE FROM cookies WHERE id = ?", (cookie_id,))
                self.conn.commit()
                logger.debug(f"Cookie删除成功: {cookie_id}")
                return True
            except Exception as e:
                logger.error(f"Cookie删除失败: {e}")
                self.conn.rollback()
                return False
    
    def get_cookie(self, cookie_id: str) -> Optional[str]:
        """获取指定Cookie值"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "SELECT value FROM cookies WHERE id = ?", (cookie_id,))
                result = cursor.fetchone()
                return self._decrypt_secret(result[0]) if result else None
            except Exception as e:
                logger.error(f"获取Cookie失败: {e}")
                return None
    
    def get_all_cookies(self, user_id: int = None) -> Dict[str, str]:
        """获取所有Cookie（支持用户隔离）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if user_id is not None:
                    self._execute_sql(cursor, "SELECT id, value FROM cookies WHERE user_id = ?", (user_id,))
                else:
                    self._execute_sql(cursor, "SELECT id, value FROM cookies")
                return {row[0]: self._decrypt_secret(row[1]) for row in cursor.fetchall()}
            except Exception as e:
                logger.error(f"获取所有Cookie失败: {e}")
                return {}



    def get_cookie_by_id(self, cookie_id: str) -> Optional[Dict[str, str]]:
        """根据ID获取Cookie信息

        Args:
            cookie_id: Cookie ID

        Returns:
            Dict包含cookie信息，包括cookies_str字段，如果不存在返回None
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "SELECT id, value, created_at FROM cookies WHERE id = ?", (cookie_id,))
                result = cursor.fetchone()
                if result:
                    cookie_value = self._decrypt_secret(result[1])
                    return {
                        'id': result[0],
                        'cookies_str': cookie_value,  # 使用cookies_str字段名以匹配调用方期望
                        'value': cookie_value,        # 保持向后兼容
                        'created_at': result[2]
                    }
                return None
            except Exception as e:
                logger.error(f"根据ID获取Cookie失败: {e}")
                return None

    def get_cookie_details(self, cookie_id: str) -> Optional[Dict[str, any]]:
        """获取Cookie的详细信息，包括备注、状态文案、暂停时间、账号信息和代理配置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, """
                    SELECT id, value, user_id, auto_confirm, remark, status_note,
                           qr_login_grace_until, pause_duration, username, password, show_browser, created_at,
                           proxy_type, proxy_host, proxy_port, proxy_user, proxy_pass
                    FROM cookies WHERE id = ?
                """, (cookie_id,))
                result = cursor.fetchone()
                if result:
                    cookie_value = self._decrypt_secret(result[1])
                    password = self._decrypt_secret(result[9])
                    proxy_pass = self._decrypt_secret(result[16])
                    return {
                        'id': result[0],
                        'value': cookie_value,
                        'user_id': result[2],
                        'auto_confirm': bool(result[3]),
                        'remark': result[4] or '',
                        'status_note': result[5] or '',
                        'qr_login_grace_until': int(result[6] or 0),
                        'pause_duration': result[7] if result[7] is not None else 10,  # 0是有效值，表示不暂停
                        'username': result[8] or '',
                        'password': password,
                        'show_browser': bool(result[10]) if result[10] is not None else False,
                        'created_at': result[11],
                        # 代理配置
                        'proxy_type': result[12] or 'none',
                        'proxy_host': result[13] or '',
                        'proxy_port': result[14] or 0,
                        'proxy_user': result[15] or '',
                        'proxy_pass': proxy_pass
                    }
                return None
            except Exception as e:
                logger.error(f"获取Cookie详细信息失败: {e}")
                return None

    def update_auto_confirm(self, cookie_id: str, auto_confirm: bool) -> bool:
        """更新Cookie的自动确认发货设置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "UPDATE cookies SET auto_confirm = ? WHERE id = ?", (int(auto_confirm), cookie_id))
                self.conn.commit()
                logger.info(f"更新账号 {cookie_id} 自动确认发货设置: {'开启' if auto_confirm else '关闭'}")
                return True
            except Exception as e:
                logger.error(f"更新自动确认发货设置失败: {e}")
                return False

    def update_cookie_remark(self, cookie_id: str, remark: str) -> bool:
        """更新Cookie的备注"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "UPDATE cookies SET remark = ? WHERE id = ?", (remark, cookie_id))
                self.conn.commit()
                logger.info(f"更新账号 {cookie_id} 备注: {remark}")
                return True
            except Exception as e:
                logger.error(f"更新账号备注失败: {e}")
                return False

    def update_cookie_status_note(self, cookie_id: str, status_note: str) -> bool:
        """更新Cookie的状态说明文案"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "UPDATE cookies SET status_note = ? WHERE id = ?", (status_note, cookie_id))
                self.conn.commit()
                logger.info(f"更新账号 {cookie_id} 状态文案: {status_note}")
                return True
            except Exception as e:
                logger.error(f"更新账号状态文案失败: {e}")
                return False

    def set_cookie_qr_login_grace_until(self, cookie_id: str, grace_until: int) -> bool:
        """更新账号扫码登录稳定期截止时间"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "UPDATE cookies SET qr_login_grace_until = ? WHERE id = ?", (int(grace_until or 0), cookie_id))
                self.conn.commit()
                logger.info(f"更新账号 {cookie_id} 扫码稳定期截止时间: {int(grace_until or 0)}")
                return True
            except Exception as e:
                logger.error(f"更新账号扫码稳定期失败: {e}")
                return False

    def update_cookie_pause_duration(self, cookie_id: str, pause_duration: int) -> bool:
        """更新Cookie的自动回复暂停时间"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "UPDATE cookies SET pause_duration = ? WHERE id = ?", (pause_duration, cookie_id))
                self.conn.commit()
                logger.info(f"更新账号 {cookie_id} 自动回复暂停时间: {pause_duration}分钟")
                return True
            except Exception as e:
                logger.error(f"更新账号自动回复暂停时间失败: {e}")
                return False

    def get_cookie_pause_duration(self, cookie_id: str) -> int:
        """获取Cookie的自动回复暂停时间"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "SELECT pause_duration FROM cookies WHERE id = ?", (cookie_id,))
                result = cursor.fetchone()
                if result:
                    if result[0] is None:
                        logger.warning(f"账号 {cookie_id} 的pause_duration为NULL，使用默认值10分钟并修复数据库")
                        # 修复数据库中的NULL值
                        self._execute_sql(cursor, "UPDATE cookies SET pause_duration = 10 WHERE id = ?", (cookie_id,))
                        self.conn.commit()
                        return 10
                    return result[0]  # 返回实际值，包括0（0表示不暂停）
                else:
                    logger.warning(f"账号 {cookie_id} 未找到记录，使用默认值10分钟")
                    return 10
            except Exception as e:
                logger.error(f"获取账号自动回复暂停时间失败: {e}")
                return 10

    def update_cookie_account_info(self, cookie_id: str, cookie_value: str = None, username: str = None, password: str = None, show_browser: bool = None, user_id: int = None) -> bool:
        """更新Cookie的账号信息（包括cookie值、用户名、密码和显示浏览器设置）
        如果记录不存在，会先创建记录（需要提供cookie_value和user_id）
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()
                
                # 检查记录是否存在及其归属
                self._execute_sql(cursor, "SELECT user_id FROM cookies WHERE id = ?", (cookie_id,))
                existing_row = cursor.fetchone()
                exists = existing_row is not None
                
                if not exists:
                    # 记录不存在，需要创建新记录
                    if cookie_value is None:
                        logger.warning(f"账号 {cookie_id} 不存在，且未提供cookie_value，无法创建新记录")
                        return False
                    
                    # 如果没有提供user_id，尝试从现有记录获取，否则使用admin用户ID
                    if user_id is None:
                        # 获取admin用户ID作为默认值
                        self._execute_sql(cursor, "SELECT id FROM users WHERE username = 'admin'")
                        admin_user = cursor.fetchone()
                        user_id = admin_user[0] if admin_user else 1
                    
                    # 构建插入语句
                    insert_fields = ['id', 'value', 'user_id']
                    insert_values = [cookie_id, self._encrypt_secret(cookie_value), user_id]
                    insert_placeholders = ['?', '?', '?']
                    
                    if username is not None:
                        insert_fields.append('username')
                        insert_values.append(username)
                        insert_placeholders.append('?')
                    
                    if password is not None:
                        insert_fields.append('password')
                        insert_values.append(self._encrypt_secret(password))
                        insert_placeholders.append('?')
                    
                    if show_browser is not None:
                        insert_fields.append('show_browser')
                        insert_values.append(1 if show_browser else 0)
                        insert_placeholders.append('?')
                    
                    sql = f"INSERT INTO cookies ({', '.join(insert_fields)}) VALUES ({', '.join(insert_placeholders)})"
                    self._execute_sql(cursor, sql, tuple(insert_values))
                    self.conn.commit()
                    logger.info(f"创建新账号 {cookie_id} 并保存信息成功: {insert_fields}")
                    return True
                else:
                    # 记录存在时若显式传入了 user_id，必须校验归属，防止跨用户覆盖
                    if user_id is not None and existing_row[0] != user_id:
                        logger.warning(f"拒绝跨用户更新账号 {cookie_id} 信息: owner={existing_row[0]}, caller={user_id}")
                        return False

                    # 构建动态SQL更新语句
                    update_fields = []
                    params = []
                    
                    if cookie_value is not None:
                        update_fields.append("value = ?")
                        params.append(self._encrypt_secret(cookie_value))
                    
                    if username is not None:
                        update_fields.append("username = ?")
                        params.append(username)
                    
                    if password is not None:
                        update_fields.append("password = ?")
                        params.append(self._encrypt_secret(password))
                    
                    if show_browser is not None:
                        update_fields.append("show_browser = ?")
                        params.append(1 if show_browser else 0)
                    
                    if not update_fields:
                        logger.warning(f"更新账号 {cookie_id} 信息时没有提供任何更新字段")
                        return False
                    
                    params.append(cookie_id)
                    if user_id is not None:
                        params.append(user_id)
                        sql = f"UPDATE cookies SET {', '.join(update_fields)} WHERE id = ? AND user_id = ?"
                    else:
                        sql = f"UPDATE cookies SET {', '.join(update_fields)} WHERE id = ?"
                    
                    self._execute_sql(cursor, sql, tuple(params))
                    if cursor.rowcount <= 0:
                        return False
                    self.conn.commit()
                    logger.info(f"更新账号 {cookie_id} 信息成功: {update_fields}")
                    return True
            except Exception as e:
                logger.error(f"更新账号信息失败: {e}")
                import traceback
                logger.error(traceback.format_exc())
                self.conn.rollback()
                return False

    def update_cookie_proxy_config(self, cookie_id: str, proxy_type: str = None, proxy_host: str = None, 
                                     proxy_port: int = None, proxy_user: str = None, proxy_pass: str = None) -> bool:
        """更新Cookie的代理配置
        
        Args:
            cookie_id: Cookie ID
            proxy_type: 代理类型 (none/http/https/socks5)
            proxy_host: 代理服务器地址
            proxy_port: 代理端口
            proxy_user: 代理认证用户名（可选）
            proxy_pass: 代理认证密码（可选）
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()
                
                # 检查记录是否存在
                self._execute_sql(cursor, "SELECT id FROM cookies WHERE id = ?", (cookie_id,))
                if not cursor.fetchone():
                    logger.warning(f"账号 {cookie_id} 不存在，无法更新代理配置")
                    return False
                
                # 构建动态SQL更新语句
                update_fields = []
                params = []
                
                if proxy_type is not None:
                    update_fields.append("proxy_type = ?")
                    params.append(proxy_type)
                
                if proxy_host is not None:
                    update_fields.append("proxy_host = ?")
                    params.append(proxy_host)
                
                if proxy_port is not None:
                    update_fields.append("proxy_port = ?")
                    params.append(proxy_port)
                
                if proxy_user is not None:
                    update_fields.append("proxy_user = ?")
                    params.append(proxy_user)
                
                if proxy_pass is not None:
                    update_fields.append("proxy_pass = ?")
                    params.append(self._encrypt_secret(proxy_pass))
                
                if not update_fields:
                    logger.warning(f"更新账号 {cookie_id} 代理配置时没有提供任何更新字段")
                    return False
                
                params.append(cookie_id)
                sql = f"UPDATE cookies SET {', '.join(update_fields)} WHERE id = ?"
                
                self._execute_sql(cursor, sql, tuple(params))
                self.conn.commit()
                logger.info(f"更新账号 {cookie_id} 代理配置成功: type={proxy_type}, host={proxy_host}, port={proxy_port}")
                return True
            except Exception as e:
                logger.error(f"更新代理配置失败: {e}")
                import traceback
                logger.error(traceback.format_exc())
                self.conn.rollback()
                return False

    def get_cookie_proxy_config(self, cookie_id: str) -> Dict[str, any]:
        """获取Cookie的代理配置
        
        Returns:
            包含代理配置的字典，如果账号不存在则返回默认配置
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, """
                    SELECT proxy_type, proxy_host, proxy_port, proxy_user, proxy_pass
                    FROM cookies WHERE id = ?
                """, (cookie_id,))
                result = cursor.fetchone()
                if result:
                    return {
                        'proxy_type': result[0] or 'none',
                        'proxy_host': result[1] or '',
                        'proxy_port': result[2] or 0,
                        'proxy_user': result[3] or '',
                        'proxy_pass': self._decrypt_secret(result[4])
                    }
                # 返回默认配置
                return {
                    'proxy_type': 'none',
                    'proxy_host': '',
                    'proxy_port': 0,
                    'proxy_user': '',
                    'proxy_pass': ''
                }
            except Exception as e:
                logger.error(f"获取代理配置失败: {e}")
                return {
                    'proxy_type': 'none',
                    'proxy_host': '',
                    'proxy_port': 0,
                    'proxy_user': '',
                    'proxy_pass': ''
                }

    def get_auto_confirm(self, cookie_id: str) -> bool:
        """获取Cookie的自动确认发货设置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "SELECT auto_confirm FROM cookies WHERE id = ?", (cookie_id,))
                result = cursor.fetchone()
                if result:
                    return bool(result[0])
                return True  # 默认开启
            except Exception as e:
                logger.error(f"获取自动确认发货设置失败: {e}")
                return True  # 出错时默认开启

    # -------------------- 自动求小红花操作 --------------------
    def get_auto_red_flower(self, cookie_id: str) -> bool:
        """获取Cookie的自动求小红花设置。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "SELECT auto_red_flower FROM cookies WHERE id = ?", (cookie_id,))
                result = cursor.fetchone()
                if result and result[0] is not None:
                    return bool(result[0])
                return False
            except Exception as e:
                logger.error(f"获取自动求小红花设置失败: {e}")
                return False

    def update_auto_red_flower(self, cookie_id: str, auto_red_flower: bool) -> bool:
        """更新Cookie的自动求小红花设置。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(
                    cursor,
                    "UPDATE cookies SET auto_red_flower = ? WHERE id = ?",
                    (int(auto_red_flower), cookie_id)
                )
                self.conn.commit()
                logger.info(f"更新账号 {cookie_id} 自动求小红花设置: {'开启' if auto_red_flower else '关闭'}")
                return cursor.rowcount > 0
            except Exception as e:
                logger.error(f"更新自动求小红花设置失败: {e}")
                self.conn.rollback()
                return False

    # -------------------- 自动好评操作 --------------------
    def get_auto_comment(self, cookie_id: str) -> bool:
        """获取Cookie的自动好评设置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "SELECT auto_comment FROM cookies WHERE id = ?", (cookie_id,))
                result = cursor.fetchone()
                if result and result[0] is not None:
                    return bool(result[0])
                return False  # 默认关闭
            except Exception as e:
                logger.error(f"获取自动好评设置失败: {e}")
                return False  # 出错时默认关闭

    def update_auto_comment(self, cookie_id: str, auto_comment: bool) -> bool:
        """更新Cookie的自动好评设置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "UPDATE cookies SET auto_comment = ? WHERE id = ?", (int(auto_comment), cookie_id))
                self.conn.commit()
                logger.info(f"更新账号 {cookie_id} 自动好评设置: {'开启' if auto_comment else '关闭'}")
                return True
            except Exception as e:
                logger.error(f"更新自动好评设置失败: {e}")
                return False

    def get_rate_thanks_config(self, cookie_id: str) -> Dict[str, Any]:
        with self.lock:
            row = self.conn.execute('''SELECT rate_thanks_enabled, rate_thanks_content, user_id
                FROM cookies WHERE id = ?''', (cookie_id,)).fetchone()
            return {'enabled': bool(row[0]), 'content': row[1] or '', 'user_id': row[2]} if row else {}

    def set_rate_thanks_config(self, cookie_id: str, enabled: bool, content: str) -> bool:
        with self.lock, self.conn:
            cursor = self.conn.execute('''UPDATE cookies SET rate_thanks_enabled = ?, rate_thanks_content = ?
                WHERE id = ?''', (int(enabled), content, cookie_id))
            return cursor.rowcount > 0

    def claim_rate_thanks(self, cookie_id: str, order_id: str) -> Optional[str]:
        """只有已评价且属于该账号的订单能领取一次发送资格，重启后仍防重复。"""
        import uuid
        attempt_id = uuid.uuid4().hex
        with self.lock, self.conn:
            cursor = self.conn.execute('''INSERT OR IGNORE INTO rate_thanks_messages (cookie_id, order_id, attempt_id)
                SELECT cookie_id, order_id, ? FROM orders
                WHERE order_id = ? AND cookie_id = ? AND is_rated = 1
            ''', (attempt_id, order_id, cookie_id))
            return attempt_id if cursor.rowcount == 1 else None

    def finish_rate_thanks(self, cookie_id: str, order_id: str, attempt_id: str, status: str, error_message: str = '') -> bool:
        if status not in {'sent', 'unknown'}:
            raise ValueError('无效的好评后消息状态')
        with self.lock, self.conn:
            cursor = self.conn.execute('''UPDATE rate_thanks_messages SET status = ?, error_message = ?,
                updated_at = CURRENT_TIMESTAMP WHERE cookie_id = ? AND order_id = ? AND attempt_id = ? AND status = 'sending'
            ''', (status, error_message, cookie_id, order_id, attempt_id))
            return cursor.rowcount == 1

    def get_rate_thanks_state(self, cookie_id: str, order_id: str) -> Optional[str]:
        with self.lock:
            row = self.conn.execute('SELECT status FROM rate_thanks_messages WHERE cookie_id = ? AND order_id = ?',
                                    (cookie_id, order_id)).fetchone()
            return row[0] if row else None

    def get_comment_templates(self, cookie_id: str) -> List[Dict]:
        """获取账号的好评模板列表"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, """
                    SELECT id, name, content, is_active, sort_order, created_at, updated_at 
                    FROM comment_templates 
                    WHERE cookie_id = ? 
                    ORDER BY sort_order, id
                """, (cookie_id,))
                results = cursor.fetchall()
                templates = []
                for row in results:
                    templates.append({
                        'id': row[0],
                        'name': row[1],
                        'content': row[2],
                        'is_active': bool(row[3]),
                        'sort_order': row[4],
                        'created_at': row[5],
                        'updated_at': row[6]
                    })
                return templates
            except Exception as e:
                logger.error(f"获取好评模板列表失败: {e}")
                return []

    def get_active_comment_template(self, cookie_id: str) -> Optional[Dict]:
        """获取账号当前激活的好评模板"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, """
                    SELECT id, name, content, is_active, sort_order, created_at, updated_at 
                    FROM comment_templates 
                    WHERE cookie_id = ? AND is_active = 1 
                    LIMIT 1
                """, (cookie_id,))
                result = cursor.fetchone()
                if result:
                    return {
                        'id': result[0],
                        'name': result[1],
                        'content': result[2],
                        'is_active': bool(result[3]),
                        'sort_order': result[4],
                        'created_at': result[5],
                        'updated_at': result[6]
                    }
                return None
            except Exception as e:
                logger.error(f"获取激活的好评模板失败: {e}")
                return None

    def add_comment_template(self, cookie_id: str, name: str, content: str, is_active: bool = False) -> Optional[int]:
        """添加好评模板"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                
                # 如果设置为激活状态，先将其他模板设为非激活
                if is_active:
                    self._execute_sql(cursor, "UPDATE comment_templates SET is_active = 0 WHERE cookie_id = ?", (cookie_id,))
                
                # 获取最大排序号
                self._execute_sql(cursor, "SELECT MAX(sort_order) FROM comment_templates WHERE cookie_id = ?", (cookie_id,))
                max_order = cursor.fetchone()[0]
                sort_order = (max_order or 0) + 1
                
                self._execute_sql(cursor, """
                    INSERT INTO comment_templates (cookie_id, name, content, is_active, sort_order) 
                    VALUES (?, ?, ?, ?, ?)
                """, (cookie_id, name, content, int(is_active), sort_order))
                
                template_id = cursor.lastrowid
                self.conn.commit()
                logger.info(f"添加好评模板成功: cookie_id={cookie_id}, name={name}, id={template_id}")
                return template_id
            except Exception as e:
                logger.error(f"添加好评模板失败: {e}")
                self.conn.rollback()
                return None

    def update_comment_template(
        self,
        template_id: int,
        name: str = None,
        content: str = None,
        is_active: bool = None,
        cookie_id: str = None,
    ) -> bool:
        """更新好评模板（传入 cookie_id 时强制校验模板归属）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()

                # 获取模板所属的cookie_id
                if cookie_id is not None:
                    self._execute_sql(
                        cursor,
                        "SELECT cookie_id FROM comment_templates WHERE id = ? AND cookie_id = ?",
                        (template_id, cookie_id),
                    )
                else:
                    self._execute_sql(cursor, "SELECT cookie_id FROM comment_templates WHERE id = ?", (template_id,))
                result = cursor.fetchone()
                if not result:
                    logger.warning(f"好评模板不存在或不属于指定账号: id={template_id}, cookie_id={cookie_id}")
                    return False
                owner_cookie_id = result[0]

                # 如果设置为激活状态，先将其他模板设为非激活
                if is_active:
                    self._execute_sql(cursor, "UPDATE comment_templates SET is_active = 0 WHERE cookie_id = ?", (owner_cookie_id,))

                # 构建动态更新语句
                update_fields = []
                params = []

                if name is not None:
                    update_fields.append("name = ?")
                    params.append(name)

                if content is not None:
                    update_fields.append("content = ?")
                    params.append(content)

                if is_active is not None:
                    update_fields.append("is_active = ?")
                    params.append(int(is_active))

                if not update_fields:
                    return True

                update_fields.append("updated_at = CURRENT_TIMESTAMP")
                params.append(template_id)

                if cookie_id is not None:
                    params.append(cookie_id)
                    sql = f"UPDATE comment_templates SET {', '.join(update_fields)} WHERE id = ? AND cookie_id = ?"
                else:
                    sql = f"UPDATE comment_templates SET {', '.join(update_fields)} WHERE id = ?"
                self._execute_sql(cursor, sql, tuple(params))
                if cursor.rowcount <= 0:
                    return False
                self.conn.commit()
                logger.info(f"更新好评模板成功: id={template_id}")
                return True
            except Exception as e:
                logger.error(f"更新好评模板失败: {e}")
                self.conn.rollback()
                return False

    def delete_comment_template(self, template_id: int, cookie_id: str = None) -> bool:
        """删除好评模板（传入 cookie_id 时强制校验模板归属）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if cookie_id is not None:
                    self._execute_sql(
                        cursor,
                        "DELETE FROM comment_templates WHERE id = ? AND cookie_id = ?",
                        (template_id, cookie_id),
                    )
                    if cursor.rowcount <= 0:
                        return False
                else:
                    self._execute_sql(cursor, "DELETE FROM comment_templates WHERE id = ?", (template_id,))
                self.conn.commit()
                logger.info(f"删除好评模板成功: id={template_id}")
                return True
            except Exception as e:
                logger.error(f"删除好评模板失败: {e}")
                self.conn.rollback()
                return False

    def set_active_comment_template(self, cookie_id: str, template_id: int) -> bool:
        """设置激活的好评模板"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                # 先将所有模板设为非激活
                self._execute_sql(cursor, "UPDATE comment_templates SET is_active = 0 WHERE cookie_id = ?", (cookie_id,))
                # 设置指定模板为激活
                self._execute_sql(cursor, "UPDATE comment_templates SET is_active = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND cookie_id = ?", (template_id, cookie_id))
                self.conn.commit()
                logger.info(f"设置激活好评模板: cookie_id={cookie_id}, template_id={template_id}")
                return True
            except Exception as e:
                logger.error(f"设置激活好评模板失败: {e}")
                self.conn.rollback()
                return False
    
    # -------------------- 关键字操作 --------------------
    def save_keywords(self, cookie_id: str, keywords: List[Tuple[str, str]]) -> bool:
        """保存关键字列表，先删除旧数据再插入新数据（向后兼容方法）"""
        # 转换为新格式（不包含item_id）
        keywords_with_item_id = [(keyword, reply, None) for keyword, reply in keywords]
        return self.save_keywords_with_item_id(cookie_id, keywords_with_item_id)

    def save_keywords_with_item_id(self, cookie_id: str, keywords: List[Tuple[str, str, str]]) -> bool:
        """保存关键字列表（包含商品ID），先删除旧数据再插入新数据"""
        with self.lock:
            try:
                cursor = self.conn.cursor()

                # 先删除该cookie_id的所有关键字
                self._execute_sql(cursor, "DELETE FROM keywords WHERE cookie_id = ?", (cookie_id,))

                # 插入新关键字，使用INSERT OR REPLACE来处理可能的唯一约束冲突
                for keyword, reply, item_id in keywords:
                    # 标准化item_id：空字符串转为NULL
                    normalized_item_id = item_id if item_id and item_id.strip() else None

                    try:
                        self._execute_sql(cursor,
                            "INSERT INTO keywords (cookie_id, keyword, reply, item_id) VALUES (?, ?, ?, ?)",
                            (cookie_id, keyword, reply, normalized_item_id))
                    except sqlite3.IntegrityError as ie:
                        # 如果遇到唯一约束冲突，记录详细错误信息
                        item_desc = f"商品ID: {normalized_item_id}" if normalized_item_id else "通用关键词"
                        logger.error(f"关键词唯一约束冲突: Cookie={cookie_id}, 关键词='{keyword}', {item_desc}")
                        raise ie

                self.conn.commit()
                logger.info(f"关键字保存成功: {cookie_id}, {len(keywords)}条")
                return True
            except Exception as e:
                logger.error(f"关键字保存失败: {e}")
                self.conn.rollback()
                return False

    def save_text_keywords_only(self, cookie_id: str, keywords: List[Tuple[str, str, str]]) -> bool:
        """保存文本关键字列表，只删除文本类型的关键词，保留图片关键词"""
        with self.lock:
            try:
                cursor = self.conn.cursor()

                # 检查是否与现有图片关键词冲突
                for keyword, reply, item_id in keywords:
                    normalized_item_id = item_id if item_id and item_id.strip() else None

                    # 检查是否存在同名的图片关键词
                    if normalized_item_id:
                        # 有商品ID的情况：检查 (cookie_id, keyword, item_id) 是否存在图片关键词
                        self._execute_sql(cursor,
                            "SELECT type FROM keywords WHERE cookie_id = ? AND keyword = ? AND item_id = ? AND type = 'image'",
                            (cookie_id, keyword, normalized_item_id))
                    else:
                        # 通用关键词的情况：检查 (cookie_id, keyword) 是否存在图片关键词
                        self._execute_sql(cursor,
                            "SELECT type FROM keywords WHERE cookie_id = ? AND keyword = ? AND (item_id IS NULL OR item_id = '') AND type = 'image'",
                            (cookie_id, keyword))

                    if cursor.fetchone():
                        # 存在同名图片关键词，抛出友好的错误信息
                        item_desc = f"商品ID: {normalized_item_id}" if normalized_item_id else "通用关键词"
                        error_msg = f"关键词 '{keyword}' （{item_desc}） 已存在（图片关键词），无法保存为文本关键词"
                        logger.warning(f"文本关键词与图片关键词冲突: Cookie={cookie_id}, 关键词='{keyword}', {item_desc}")
                        raise ValueError(error_msg)

                # 只删除该cookie_id的文本类型关键字，保留图片关键词
                self._execute_sql(cursor,
                    "DELETE FROM keywords WHERE cookie_id = ? AND (type IS NULL OR type = 'text')",
                    (cookie_id,))

                # 插入新的文本关键字
                for keyword, reply, item_id in keywords:
                    # 标准化item_id：空字符串转为NULL
                    normalized_item_id = item_id if item_id and item_id.strip() else None

                    self._execute_sql(cursor,
                        "INSERT INTO keywords (cookie_id, keyword, reply, item_id, type) VALUES (?, ?, ?, ?, 'text')",
                        (cookie_id, keyword, reply, normalized_item_id))

                self.conn.commit()
                logger.info(f"文本关键字保存成功: {cookie_id}, {len(keywords)}条，图片关键词已保留")
                return True
            except ValueError:
                # 重新抛出友好的错误信息
                raise
            except Exception as e:
                logger.error(f"文本关键字保存失败: {e}")
                self.conn.rollback()
                return False
    
    def get_keywords(self, cookie_id: str) -> List[Tuple[str, str]]:
        """获取指定Cookie的关键字列表（向后兼容方法）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "SELECT keyword, reply FROM keywords WHERE cookie_id = ?", (cookie_id,))
                return [(row[0], row[1]) for row in cursor.fetchall()]
            except Exception as e:
                logger.error(f"获取关键字失败: {e}")
                return []

    def get_keywords_with_item_id(self, cookie_id: str) -> List[Tuple[str, str, str]]:
        """获取指定Cookie的关键字列表（包含商品ID）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "SELECT keyword, reply, item_id FROM keywords WHERE cookie_id = ?", (cookie_id,))
                return [(row[0], row[1], row[2]) for row in cursor.fetchall()]
            except Exception as e:
                logger.error(f"获取关键字失败: {e}")
                return []

    def check_keyword_duplicate(self, cookie_id: str, keyword: str, item_id: str = None) -> bool:
        """检查关键词是否重复"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if item_id:
                    # 如果有商品ID，检查相同cookie_id、keyword、item_id的组合
                    self._execute_sql(cursor,
                        "SELECT COUNT(*) FROM keywords WHERE cookie_id = ? AND keyword = ? AND item_id = ?",
                        (cookie_id, keyword, item_id))
                else:
                    # 如果没有商品ID，检查相同cookie_id、keyword且item_id为空的组合
                    self._execute_sql(cursor,
                        "SELECT COUNT(*) FROM keywords WHERE cookie_id = ? AND keyword = ? AND (item_id IS NULL OR item_id = '')",
                        (cookie_id, keyword))

                count = cursor.fetchone()[0]
                return count > 0
            except Exception as e:
                logger.error(f"检查关键词重复失败: {e}")
                return False

    def save_image_keyword(self, cookie_id: str, keyword: str, image_url: str, item_id: str = None) -> bool:
        """保存图片关键词（调用前应先检查重复）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()

                # 标准化item_id：空字符串转为NULL
                normalized_item_id = item_id if item_id and item_id.strip() else None

                # 直接插入图片关键词（重复检查应在调用前完成）
                self._execute_sql(cursor,
                    "INSERT INTO keywords (cookie_id, keyword, reply, item_id, type, image_url) VALUES (?, ?, ?, ?, ?, ?)",
                    (cookie_id, keyword, '', normalized_item_id, 'image', image_url))

                self.conn.commit()
                logger.info(f"图片关键词保存成功: {cookie_id}, 关键词: {keyword}, 图片: {image_url}")
                return True
            except Exception as e:
                logger.error(f"图片关键词保存失败: {e}")
                self.conn.rollback()
                return False

    def get_keywords_with_type(self, cookie_id: str) -> List[Dict[str, any]]:
        """获取指定Cookie的关键字列表（包含类型信息和商品名称）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                # 关联查询商品信息表，获取商品名称
                self._execute_sql(cursor,
                    """SELECT k.keyword, k.reply, k.item_id, k.type, k.image_url, i.item_title 
                    FROM keywords k 
                    LEFT JOIN item_info i ON k.item_id = i.item_id AND k.cookie_id = i.cookie_id 
                    WHERE k.cookie_id = ?""",
                    (cookie_id,))

                results = []
                for row in cursor.fetchall():
                    keyword_data = {
                        'keyword': row[0],
                        'reply': row[1],
                        'item_id': row[2],
                        'type': row[3] or 'text',  # 默认为text类型
                        'image_url': row[4],
                        'item_title': row[5]  # 添加商品名称
                    }
                    results.append(keyword_data)

                return results
            except Exception as e:
                logger.error(f"获取关键字失败: {e}")
                return []

    def update_keyword_image_url(self, cookie_id: str, keyword: str, new_image_url: str) -> bool:
        """更新关键词的图片URL"""
        with self.lock:
            try:
                cursor = self.conn.cursor()

                # 更新图片URL
                self._execute_sql(cursor,
                    "UPDATE keywords SET image_url = ? WHERE cookie_id = ? AND keyword = ? AND type = 'image'",
                    (new_image_url, cookie_id, keyword))

                self.conn.commit()

                # 检查是否有行被更新
                if cursor.rowcount > 0:
                    logger.info(f"关键词图片URL更新成功: {cookie_id}, 关键词: {keyword}, 新URL: {new_image_url}")
                    return True
                else:
                    logger.warning(f"未找到匹配的图片关键词: {cookie_id}, 关键词: {keyword}")
                    return False

            except Exception as e:
                logger.error(f"更新关键词图片URL失败: {e}")
                self.conn.rollback()
                return False

    def delete_keyword_by_index(self, cookie_id: str, index: int) -> bool:
        """根据索引删除关键词"""
        with self.lock:
            try:
                cursor = self.conn.cursor()

                # 先获取所有关键词
                self._execute_sql(cursor,
                    "SELECT rowid FROM keywords WHERE cookie_id = ? ORDER BY rowid",
                    (cookie_id,))
                rows = cursor.fetchall()

                if 0 <= index < len(rows):
                    rowid = rows[index][0]
                    self._execute_sql(cursor, "DELETE FROM keywords WHERE rowid = ?", (rowid,))
                    self.conn.commit()
                    logger.info(f"删除关键词成功: {cookie_id}, 索引: {index}")
                    return True
                else:
                    logger.warning(f"关键词索引超出范围: {index}")
                    return False

            except Exception as e:
                logger.error(f"删除关键词失败: {e}")
                self.conn.rollback()
                return False


    def get_all_keywords(self, user_id: int = None) -> Dict[str, List[Tuple[str, str]]]:
        """获取所有Cookie的关键字（支持用户隔离）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if user_id is not None:
                    cursor.execute("""
                    SELECT k.cookie_id, k.keyword, k.reply
                    FROM keywords k
                    JOIN cookies c ON k.cookie_id = c.id
                    WHERE c.user_id = ?
                    """, (user_id,))
                else:
                    self._execute_sql(cursor, "SELECT cookie_id, keyword, reply FROM keywords")

                result = {}
                for row in cursor.fetchall():
                    cookie_id, keyword, reply = row
                    if cookie_id not in result:
                        result[cookie_id] = []
                    result[cookie_id].append((keyword, reply))

                return result
            except Exception as e:
                logger.error(f"获取所有关键字失败: {e}")
                return {}

    def save_cookie_status(self, cookie_id: str, enabled: bool):
        """保存Cookie的启用状态"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                INSERT OR REPLACE INTO cookie_status (cookie_id, enabled, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ''', (cookie_id, enabled))
                self.conn.commit()
                logger.debug(f"保存Cookie状态: {cookie_id} -> {'启用' if enabled else '禁用'}")
            except Exception as e:
                logger.error(f"保存Cookie状态失败: {e}")
                raise

    def get_cookie_status(self, cookie_id: str) -> bool:
        """获取Cookie的启用状态"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('SELECT enabled FROM cookie_status WHERE cookie_id = ?', (cookie_id,))
                result = cursor.fetchone()
                return bool(result[0]) if result else True  # 默认启用
            except Exception as e:
                logger.error(f"获取Cookie状态失败: {e}")
                return True  # 出错时默认启用

    def get_all_cookie_status(self) -> Dict[str, bool]:
        """获取所有Cookie的启用状态"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('SELECT cookie_id, enabled FROM cookie_status')

                result = {}
                for row in cursor.fetchall():
                    cookie_id, enabled = row
                    result[cookie_id] = bool(enabled)

                return result
            except Exception as e:
                logger.error(f"获取所有Cookie状态失败: {e}")
                return {}

    # -------------------- AI回复设置操作 --------------------
    def save_ai_reply_settings(self, cookie_id: str, settings: dict) -> bool:
        """保存AI回复设置"""
        with self.lock:
            try:
                raw_bargain = settings.get('bargain_config', '')
                if isinstance(raw_bargain, dict):
                    bargain_config_str = json.dumps(raw_bargain, ensure_ascii=False)
                else:
                    bargain_config_str = str(raw_bargain or '')
                use_auto_reply_as_prompt = bool(settings.get('use_auto_reply_as_prompt', False))
                use_item_chat_history_as_prompt = bool(settings.get('use_item_chat_history_as_prompt', False))

                cursor = self.conn.cursor()
                cursor.execute('''
                INSERT OR REPLACE INTO ai_reply_settings
                (cookie_id, ai_enabled, model_name, api_key, base_url, api_type,
                 max_discount_percent, max_discount_amount, max_bargain_rounds,
                 custom_prompts, bargain_config, use_auto_reply_as_prompt,
                 use_item_chat_history_as_prompt, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ''', (
                    cookie_id,
                    settings.get('ai_enabled', False),
                    settings.get('model_name', 'qwen-plus'),
                    self._encrypt_secret(settings.get('api_key', '')),
                    settings.get('base_url', 'https://dashscope.aliyuncs.com/compatible-mode/v1'),
                    settings.get('api_type', ''),
                    settings.get('max_discount_percent', 10),
                    settings.get('max_discount_amount', 100),
                    settings.get('max_bargain_rounds', 3),
                    settings.get('custom_prompts', ''),
                    bargain_config_str,
                    use_auto_reply_as_prompt,
                    use_item_chat_history_as_prompt,
                ))
                self.conn.commit()
                logger.debug(f"AI回复设置保存成功: {cookie_id}")
                return True
            except Exception as e:
                logger.error(f"保存AI回复设置失败: {e}")
                self.conn.rollback()
                return False

    def get_ai_reply_settings(self, cookie_id: str) -> dict:
        """获取AI回复设置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT ai_enabled, model_name, api_key, base_url, api_type,
                       max_discount_percent, max_discount_amount, max_bargain_rounds,
                       custom_prompts, bargain_config, use_auto_reply_as_prompt,
                       use_item_chat_history_as_prompt
                FROM ai_reply_settings WHERE cookie_id = ?
                ''', (cookie_id,))

                result = cursor.fetchone()
                if result:
                    return {
                        'ai_enabled': bool(result[0]),
                        'model_name': result[1],
                        'api_key': self._decrypt_secret(result[2]),
                        'base_url': result[3],
                        'api_type': result[4] or '',
                        'max_discount_percent': result[5],
                        'max_discount_amount': result[6],
                        'max_bargain_rounds': result[7],
                        'custom_prompts': result[8],
                        'bargain_config': result[9] or '',
                        'use_auto_reply_as_prompt': bool(result[10]),
                        'use_item_chat_history_as_prompt': bool(result[11]),
                    }
                else:
                    # 返回默认设置
                    return {
                        'ai_enabled': False,
                        'model_name': 'qwen-plus',
                        'api_key': '',
                        'base_url': 'https://dashscope.aliyuncs.com/compatible-mode/v1',
                        'api_type': '',
                        'max_discount_percent': 10,
                        'max_discount_amount': 100,
                        'max_bargain_rounds': 3,
                        'custom_prompts': '',
                        'bargain_config': '',
                        'use_auto_reply_as_prompt': False,
                        'use_item_chat_history_as_prompt': False,
                    }
            except Exception as e:
                logger.error(f"获取AI回复设置失败: {e}")
                return {
                    'ai_enabled': False,
                    'model_name': 'qwen-plus',
                    'api_key': '',
                    'base_url': 'https://dashscope.aliyuncs.com/compatible-mode/v1',
                    'api_type': '',
                    'max_discount_percent': 10,
                    'max_discount_amount': 100,
                    'max_bargain_rounds': 3,
                    'custom_prompts': '',
                    'bargain_config': '',
                    'use_auto_reply_as_prompt': False,
                    'use_item_chat_history_as_prompt': False,
                }

    def get_all_ai_reply_settings(self) -> Dict[str, dict]:
        """获取所有账号的AI回复设置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT cookie_id, ai_enabled, model_name, api_key, base_url, api_type,
                       max_discount_percent, max_discount_amount, max_bargain_rounds,
                       custom_prompts, bargain_config, use_auto_reply_as_prompt,
                       use_item_chat_history_as_prompt
                FROM ai_reply_settings
                ''')

                result = {}
                for row in cursor.fetchall():
                    cookie_id = row[0]
                    result[cookie_id] = {
                        'ai_enabled': bool(row[1]),
                        'model_name': row[2],
                        'api_key': self._decrypt_secret(row[3]),
                        'base_url': row[4],
                        'api_type': row[5] or '',
                        'max_discount_percent': row[6],
                        'max_discount_amount': row[7],
                        'max_bargain_rounds': row[8],
                        'custom_prompts': row[9],
                        'bargain_config': row[10] or '',
                        'use_auto_reply_as_prompt': bool(row[11]),
                        'use_item_chat_history_as_prompt': bool(row[12]),
                    }

                return result
            except Exception as e:
                logger.error(f"获取所有AI回复设置失败: {e}")
                return {}

    # -------------------- AI配置预设操作 --------------------
    def save_ai_config_preset(self, user_id: int, preset_name: str, model_name: str, api_key: str = '', base_url: str = '', api_type: str = '') -> int:
        """保存AI配置预设（存在则更新）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                INSERT INTO ai_config_presets (user_id, preset_name, model_name, api_key, base_url, api_type, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id, preset_name) DO UPDATE SET
                    model_name = excluded.model_name,
                    api_key = excluded.api_key,
                    base_url = excluded.base_url,
                    api_type = excluded.api_type,
                    updated_at = CURRENT_TIMESTAMP
                ''', (user_id, preset_name, model_name, self._encrypt_secret(api_key), base_url, api_type))
                self.conn.commit()
                preset_id = cursor.lastrowid
                logger.debug(f"保存AI配置预设: user_id={user_id}, preset_name={preset_name}")
                return preset_id
            except Exception as e:
                logger.error(f"保存AI配置预设失败: {e}")
                raise

    def get_ai_config_presets(self, user_id: int) -> list:
        """获取用户的所有AI配置预设"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT id, preset_name, model_name, api_key, base_url, api_type, created_at, updated_at
                FROM ai_config_presets
                WHERE user_id = ?
                ORDER BY updated_at DESC
                ''', (user_id,))
                presets = []
                for row in cursor.fetchall():
                    presets.append({
                        'id': row[0],
                        'preset_name': row[1],
                        'model_name': row[2],
                        'api_key': self._decrypt_secret(row[3]),
                        'base_url': row[4],
                        'api_type': row[5] or '',
                        'created_at': row[6],
                        'updated_at': row[7]
                    })
                return presets
            except Exception as e:
                logger.error(f"获取AI配置预设失败: {e}")
                return []

    def delete_ai_config_preset(self, user_id: int, preset_id: int) -> bool:
        """删除AI配置预设（带user_id校验）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                DELETE FROM ai_config_presets WHERE id = ? AND user_id = ?
                ''', (preset_id, user_id))
                self.conn.commit()
                deleted = cursor.rowcount > 0
                if deleted:
                    logger.debug(f"删除AI配置预设: preset_id={preset_id}, user_id={user_id}")
                return deleted
            except Exception as e:
                logger.error(f"删除AI配置预设失败: {e}")
                return False

    # -------------------- 默认回复操作 --------------------
    def save_default_reply(self, cookie_id: str, enabled: bool, reply_content: str = None, reply_once: bool = False):
        """保存默认回复设置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                INSERT OR REPLACE INTO default_replies (cookie_id, enabled, reply_content, reply_once, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ''', (cookie_id, enabled, reply_content, reply_once))
                self.conn.commit()
                logger.debug(f"保存默认回复设置: {cookie_id} -> {'启用' if enabled else '禁用'}, 只回复一次: {'是' if reply_once else '否'}")
            except Exception as e:
                logger.error(f"保存默认回复设置失败: {e}")
                raise

    def get_default_reply(self, cookie_id: str) -> Optional[Dict[str, any]]:
        """获取指定账号的默认回复设置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT enabled, reply_content, reply_once FROM default_replies WHERE cookie_id = ?
                ''', (cookie_id,))
                result = cursor.fetchone()
                if result:
                    enabled, reply_content, reply_once = result
                    return {
                        'enabled': bool(enabled),
                        'reply_content': reply_content or '',
                        'reply_once': bool(reply_once) if reply_once is not None else False
                    }
                return None
            except Exception as e:
                logger.error(f"获取默认回复设置失败: {e}")
                return None

    def get_all_default_replies(self) -> Dict[str, Dict[str, any]]:
        """获取所有账号的默认回复设置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('SELECT cookie_id, enabled, reply_content, reply_once FROM default_replies')

                result = {}
                for row in cursor.fetchall():
                    cookie_id, enabled, reply_content, reply_once = row
                    result[cookie_id] = {
                        'enabled': bool(enabled),
                        'reply_content': reply_content or '',
                        'reply_once': bool(reply_once) if reply_once is not None else False
                    }

                return result
            except Exception as e:
                logger.error(f"获取所有默认回复设置失败: {e}")
                return {}

    def add_default_reply_record(self, cookie_id: str, chat_id: str):
        """记录已回复的chat_id"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                INSERT OR IGNORE INTO default_reply_records (cookie_id, chat_id)
                VALUES (?, ?)
                ''', (cookie_id, chat_id))
                self.conn.commit()
                logger.debug(f"记录默认回复: {cookie_id} -> {chat_id}")
            except Exception as e:
                logger.error(f"记录默认回复失败: {e}")

    def has_default_reply_record(self, cookie_id: str, chat_id: str) -> bool:
        """检查是否已经回复过该chat_id"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT 1 FROM default_reply_records WHERE cookie_id = ? AND chat_id = ?
                ''', (cookie_id, chat_id))
                result = cursor.fetchone()
                return result is not None
            except Exception as e:
                logger.error(f"检查默认回复记录失败: {e}")
                return False

    def clear_default_reply_records(self, cookie_id: str):
        """清空指定账号的默认回复记录"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('DELETE FROM default_reply_records WHERE cookie_id = ?', (cookie_id,))
                self.conn.commit()
                logger.debug(f"清空默认回复记录: {cookie_id}")
            except Exception as e:
                logger.error(f"清空默认回复记录失败: {e}")

    def delete_default_reply(self, cookie_id: str) -> bool:
        """删除指定账号的默认回复设置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "DELETE FROM default_replies WHERE cookie_id = ?", (cookie_id,))
                self.conn.commit()
                logger.debug(f"删除默认回复设置: {cookie_id}")
                return True
            except Exception as e:
                logger.error(f"删除默认回复设置失败: {e}")
                self.conn.rollback()
                return False

    # -------------------- 通知渠道操作 --------------------
    def create_notification_channel(self, name: str, channel_type: str, config: str, user_id: int = None) -> int:
        """创建通知渠道"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                encrypted_config = self._encrypt_notification_config_for_storage(config)
                cursor.execute('''
                INSERT INTO notification_channels (name, type, config, user_id)
                VALUES (?, ?, ?, ?)
                ''', (name, channel_type, encrypted_config, user_id))
                self.conn.commit()
                channel_id = cursor.lastrowid
                logger.debug(f"创建通知渠道: {name} (ID: {channel_id})")
                return channel_id
            except Exception as e:
                logger.error(f"创建通知渠道失败: {e}")
                self.conn.rollback()
                raise

    def get_notification_channels(self, user_id: int = None) -> List[Dict[str, any]]:
        """获取所有通知渠道"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if user_id is not None:
                    cursor.execute('''
                    SELECT id, name, type, config, enabled, created_at, updated_at
                    FROM notification_channels
                    WHERE user_id = ?
                    ORDER BY created_at DESC
                    ''', (user_id,))
                else:
                    cursor.execute('''
                    SELECT id, name, type, config, enabled, created_at, updated_at
                    FROM notification_channels
                    ORDER BY created_at DESC
                    ''')

                channels = []
                for row in cursor.fetchall():
                    channels.append({
                        'id': row[0],
                        'name': row[1],
                        'type': row[2],
                        'config': self._decrypt_notification_config(row[3]),
                        'enabled': bool(row[4]),
                        'created_at': row[5],
                        'updated_at': row[6]
                    })

                return channels
            except Exception as e:
                logger.error(f"获取通知渠道失败: {e}")
                return []

    def get_notification_channel(self, channel_id: int, user_id: int = None) -> Optional[Dict[str, any]]:
        """获取指定通知渠道"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if user_id is not None:
                    cursor.execute('''
                    SELECT id, name, type, config, enabled, created_at, updated_at, user_id
                    FROM notification_channels WHERE id = ? AND user_id = ?
                    ''', (channel_id, user_id))
                else:
                    cursor.execute('''
                    SELECT id, name, type, config, enabled, created_at, updated_at, user_id
                    FROM notification_channels WHERE id = ?
                    ''', (channel_id,))

                row = cursor.fetchone()
                if row:
                    return {
                        'id': row[0],
                        'name': row[1],
                        'type': row[2],
                        'config': self._decrypt_notification_config(row[3]),
                        'enabled': bool(row[4]),
                        'created_at': row[5],
                        'updated_at': row[6],
                        'user_id': row[7]
                    }
                return None
            except Exception as e:
                logger.error(f"获取通知渠道失败: {e}")
                return None

    def update_notification_channel(self, channel_id: int, name: str, config: str, enabled: bool = True, user_id: int = None) -> bool:
        """更新通知渠道"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                encrypted_config = self._encrypt_notification_config_for_storage(config)
                if user_id is not None:
                    cursor.execute('''
                    UPDATE notification_channels
                    SET name = ?, config = ?, enabled = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND user_id = ?
                    ''', (name, encrypted_config, enabled, channel_id, user_id))
                else:
                    cursor.execute('''
                    UPDATE notification_channels
                    SET name = ?, config = ?, enabled = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    ''', (name, encrypted_config, enabled, channel_id))
                self.conn.commit()
                logger.debug(f"更新通知渠道: {channel_id}")
                return cursor.rowcount > 0
            except Exception as e:
                logger.error(f"更新通知渠道失败: {e}")
                self.conn.rollback()
                return False

    def delete_notification_channel(self, channel_id: int, user_id: int = None) -> bool:
        """删除通知渠道"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if user_id is not None:
                    self._execute_sql(cursor, "DELETE FROM notification_channels WHERE id = ? AND user_id = ?", (channel_id, user_id))
                else:
                    self._execute_sql(cursor, "DELETE FROM notification_channels WHERE id = ?", (channel_id,))
                self.conn.commit()
                logger.debug(f"删除通知渠道: {channel_id}")
                return cursor.rowcount > 0
            except Exception as e:
                logger.error(f"删除通知渠道失败: {e}")
                self.conn.rollback()
                return False

    # -------------------- 消息通知配置操作 --------------------
    def set_message_notification(self, cookie_id: str, channel_id: int, enabled: bool = True) -> bool:
        """设置账号的消息通知"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                INSERT OR REPLACE INTO message_notifications (cookie_id, channel_id, enabled)
                VALUES (?, ?, ?)
                ''', (cookie_id, channel_id, enabled))
                self.conn.commit()
                logger.debug(f"设置消息通知: {cookie_id} -> {channel_id}")
                return True
            except Exception as e:
                logger.error(f"设置消息通知失败: {e}")
                self.conn.rollback()
                return False

    def get_account_notifications(self, cookie_id: str) -> List[Dict[str, any]]:
        """获取账号的通知配置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT mn.id, mn.channel_id, mn.enabled, nc.name, nc.type, nc.config
                FROM message_notifications mn
                JOIN notification_channels nc ON mn.channel_id = nc.id
                JOIN cookies c ON mn.cookie_id = c.id
                WHERE mn.cookie_id = ? AND nc.enabled = 1 AND nc.user_id = c.user_id
                ORDER BY mn.id
                ''', (cookie_id,))

                notifications = []
                for row in cursor.fetchall():
                    notifications.append({
                        'id': row[0],
                        'channel_id': row[1],
                        'enabled': bool(row[2]),
                        'channel_name': row[3],
                        'channel_type': row[4],
                        'channel_config': self._decrypt_notification_config(row[5])
                    })

                return notifications
            except Exception as e:
                logger.error(f"获取账号通知配置失败: {e}")
                return []

    def get_all_message_notifications(self) -> Dict[str, List[Dict[str, any]]]:
        """获取所有账号的通知配置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT mn.cookie_id, mn.id, mn.channel_id, mn.enabled, nc.name, nc.type, nc.config
                FROM message_notifications mn
                JOIN notification_channels nc ON mn.channel_id = nc.id
                JOIN cookies c ON mn.cookie_id = c.id
                WHERE nc.enabled = 1 AND nc.user_id = c.user_id
                ORDER BY mn.cookie_id, mn.id
                ''')

                result = {}
                for row in cursor.fetchall():
                    cookie_id = row[0]
                    if cookie_id not in result:
                        result[cookie_id] = []

                    result[cookie_id].append({
                        'id': row[1],
                        'channel_id': row[2],
                        'enabled': bool(row[3]),
                        'channel_name': row[4],
                        'channel_type': row[5],
                        'channel_config': self._decrypt_notification_config(row[6])
                    })

                return result
            except Exception as e:
                logger.error(f"获取所有消息通知配置失败: {e}")
                return {}

    def delete_message_notification(self, notification_id: int, user_id: int = None) -> bool:
        """删除消息通知配置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if user_id is not None:
                    self._execute_sql(cursor, '''
                    DELETE FROM message_notifications
                    WHERE id = ? AND channel_id IN (
                        SELECT id FROM notification_channels WHERE user_id = ?
                    )
                    ''', (notification_id, user_id))
                else:
                    self._execute_sql(cursor, "DELETE FROM message_notifications WHERE id = ?", (notification_id,))
                self.conn.commit()
                logger.debug(f"删除消息通知配置: {notification_id}")
                return cursor.rowcount > 0
            except Exception as e:
                logger.error(f"删除消息通知配置失败: {e}")
                self.conn.rollback()
                return False

    def delete_account_notifications(self, cookie_id: str, user_id: int = None) -> bool:
        """删除账号的所有消息通知配置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if user_id is not None:
                    self._execute_sql(cursor, '''
                    DELETE FROM message_notifications
                    WHERE cookie_id = ? AND cookie_id IN (
                        SELECT id FROM cookies WHERE user_id = ?
                    )
                    ''', (cookie_id, user_id))
                else:
                    self._execute_sql(cursor, "DELETE FROM message_notifications WHERE cookie_id = ?", (cookie_id,))
                self.conn.commit()
                logger.debug(f"删除账号通知配置: {cookie_id}")
                return cursor.rowcount > 0
            except Exception as e:
                logger.error(f"删除账号通知配置失败: {e}")
                self.conn.rollback()
                return False

    # -------------------- 通知模板操作 --------------------
    def get_all_notification_templates(self) -> List[Dict[str, any]]:
        """获取所有通知模板"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT id, type, template, created_at, updated_at
                FROM notification_templates
                ORDER BY id
                ''')

                templates = []
                for row in cursor.fetchall():
                    templates.append({
                        'id': row[0],
                        'type': row[1],
                        'template': row[2],
                        'created_at': row[3],
                        'updated_at': row[4]
                    })

                return templates
            except Exception as e:
                logger.error(f"获取通知模板失败: {e}")
                return []

    def get_notification_template(self, template_type: str) -> Optional[Dict[str, any]]:
        """获取指定类型的通知模板"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT id, type, template, created_at, updated_at
                FROM notification_templates
                WHERE type = ?
                ''', (template_type,))

                row = cursor.fetchone()
                if row:
                    return {
                        'id': row[0],
                        'type': row[1],
                        'template': row[2],
                        'created_at': row[3],
                        'updated_at': row[4]
                    }
                return None
            except Exception as e:
                logger.error(f"获取通知模板失败: {e}")
                return None

    def update_notification_template(self, template_type: str, template: str) -> bool:
        """更新通知模板"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, '''
                UPDATE notification_templates
                SET template = ?, updated_at = CURRENT_TIMESTAMP
                WHERE type = ?
                ''', (template, template_type))
                self.conn.commit()
                logger.info(f"更新通知模板: {template_type}")
                return cursor.rowcount > 0
            except Exception as e:
                logger.error(f"更新通知模板失败: {e}")
                self.conn.rollback()
                return False

    def reset_notification_template(self, template_type: str) -> bool:
        """重置通知模板为默认值"""
        default_templates = {
            'message': '''🚨 接收消息通知

账号: {account_id}
买家: {buyer_name} (ID: {buyer_id})
商品ID: {item_id}
聊天ID: {chat_id}
消息内容: {message}

时间: {time}''',
            'token_refresh': '''Token刷新异常

账号ID: {account_id}
异常时间: {time}
异常信息: {error_message}

请检查账号Cookie是否过期，如有需要请及时更新Cookie配置。''',
            'delivery': '''🚨 自动发货通知

账号: {account_id}
买家: {buyer_name} (ID: {buyer_id})
商品ID: {item_id}
聊天ID: {chat_id}
结果: {result}
时间: {time}

请及时处理！''',
            'slider_success': '''✅ 滑块验证成功，{status_text}

账号: {account_id}
时间: {time}''',
            'face_verify': '''⚠️ 需要{verification_type} 🚫
在验证期间，发货及自动回复暂时无法使用。

{verification_action}
{verification_url}

账号: {account_id}
时间: {time}''',
            'password_login_success': '''✅ 密码登录成功

账号: {account_id}
时间: {time}
Cookie数量: {cookie_count}

账号Cookie已更新，正在重启服务...''',
            'cookie_refresh_success': '''✅ 刷新Cookie成功

账号: {account_id}
时间: {time}
Cookie数量: {cookie_count}

账号已可正常使用。''',
            'account_paused': '''🚫 账号已暂停

账号: {account_id}
状态: {status_note}
原因: {pause_reason}
时间: {time}

说明: {error_message}
验证入口: {verification_url}

{action_hint}'''
        }

        if template_type not in default_templates:
            logger.error(f"未知的模板类型: {template_type}")
            return False

        return self.update_notification_template(template_type, default_templates[template_type])

    def get_default_notification_template(self, template_type: str) -> Optional[str]:
        """获取默认通知模板"""
        default_templates = {
            'message': '''🚨 接收消息通知

账号: {account_id}
买家: {buyer_name} (ID: {buyer_id})
商品ID: {item_id}
聊天ID: {chat_id}
消息内容: {message}

时间: {time}''',
            'token_refresh': '''Token刷新异常

账号ID: {account_id}
异常时间: {time}
异常信息: {error_message}

请检查账号Cookie是否过期，如有需要请及时更新Cookie配置。''',
            'delivery': '''🚨 自动发货通知

账号: {account_id}
买家: {buyer_name} (ID: {buyer_id})
商品ID: {item_id}
聊天ID: {chat_id}
结果: {result}
时间: {time}

请及时处理！''',
            'slider_success': '''✅ 滑块验证成功，{status_text}

账号: {account_id}
时间: {time}''',
            'face_verify': '''⚠️ 需要{verification_type} 🚫
在验证期间，发货及自动回复暂时无法使用。

{verification_action}
{verification_url}

账号: {account_id}
时间: {time}''',
            'password_login_success': '''✅ 密码登录成功

账号: {account_id}
时间: {time}
Cookie数量: {cookie_count}

账号Cookie已更新，正在重启服务...''',
            'cookie_refresh_success': '''✅ 刷新Cookie成功

账号: {account_id}
时间: {time}
Cookie数量: {cookie_count}

账号已可正常使用。''',
            'account_paused': '''🚫 账号已暂停

账号: {account_id}
状态: {status_note}
原因: {pause_reason}
时间: {time}

说明: {error_message}
验证入口: {verification_url}

{action_hint}'''
        }

        return default_templates.get(template_type)

    # -------------------- 备份和恢复操作 --------------------
    def export_backup(self, user_id: int = None) -> Dict[str, any]:
        """导出系统备份数据（支持用户隔离）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                backup_data = {
                    'version': '1.0',
                    'timestamp': time.time(),
                    'user_id': user_id,
                    'data': {}
                }

                if user_id is not None:
                    # 用户级备份：只备份该用户的数据
                    # 备份用户的cookies
                    self._execute_sql(cursor, "SELECT * FROM cookies WHERE user_id = ?", (user_id,))
                    columns = [description[0] for description in cursor.description]
                    rows = cursor.fetchall()
                    backup_data['data']['cookies'] = {
                        'columns': columns,
                        'rows': [list(row) for row in rows]
                    }

                    # 备份用户cookies相关的其他数据
                    user_cookie_ids = [row[0] for row in rows]  # 获取用户的cookie_id列表

                    if user_cookie_ids:
                        placeholders = ','.join(['?' for _ in user_cookie_ids])

                        # 备份关键字
                        cursor.execute(f"SELECT * FROM keywords WHERE cookie_id IN ({placeholders})", user_cookie_ids)
                        columns = [description[0] for description in cursor.description]
                        rows = cursor.fetchall()
                        backup_data['data']['keywords'] = {
                            'columns': columns,
                            'rows': [list(row) for row in rows]
                        }

                        # 备份其他相关表
                        related_tables = ['cookie_status', 'default_replies', 'message_notifications',
                                        'item_info', 'ai_reply_settings', 'ai_conversations']

                        for table in related_tables:
                            cursor.execute(f"SELECT * FROM {table} WHERE cookie_id IN ({placeholders})", user_cookie_ids)
                            columns = [description[0] for description in cursor.description]
                            rows = cursor.fetchall()
                            backup_data['data'][table] = {
                                'columns': columns,
                                'rows': [list(row) for row in rows]
                            }
                else:
                    # 系统级备份：备份所有数据
                    tables = [
                        'cookies', 'keywords', 'cookie_status', 'cards',
                        'delivery_rules', 'default_replies', 'notification_channels',
                        'message_notifications', 'system_settings', 'item_info',
                        'ai_reply_settings', 'ai_conversations', 'ai_item_cache'
                    ]

                    for table in tables:
                        cursor.execute(f"SELECT * FROM {table}")
                        columns = [description[0] for description in cursor.description]
                        rows = cursor.fetchall()

                        backup_data['data'][table] = {
                            'columns': columns,
                            'rows': [list(row) for row in rows]
                        }

                logger.info(f"导出备份成功，用户ID: {user_id}")
                return backup_data

            except Exception as e:
                logger.error(f"导出备份失败: {e}")
                raise

    # 备份导入安全白名单与表顺序
    _SAFE_SQL_IDENTIFIER_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
    _USER_BACKUP_TABLES = (
        'cookies',
        'keywords',
        'cookie_status',
        'default_replies',
        'message_notifications',
        'item_info',
        'ai_reply_settings',
        'ai_conversations',
    )
    _USER_BACKUP_COOKIE_SCOPED_TABLES = frozenset({
        'keywords',
        'cookie_status',
        'default_replies',
        'message_notifications',
        'item_info',
        'ai_reply_settings',
        'ai_conversations',
    })
    _USER_BACKUP_STRIP_AUTOINC_ID_TABLES = frozenset({
        'item_info',
        'message_notifications',
        'ai_conversations',
    })
    _SYSTEM_BACKUP_TABLES = (
        'cookies',
        'cards',
        'delivery_rules',
        'notification_channels',
        'message_notifications',
        'cookie_status',
        'keywords',
        'default_replies',
        'system_settings',
        'item_info',
        'ai_reply_settings',
        'ai_conversations',
        'ai_item_cache',
    )
    _COOKIE_SECRET_COLUMNS = ('value', 'password', 'proxy_pass')

    def _get_table_columns(self, cursor, table_name: str) -> set:
        """读取白名单表的真实列名集合"""
        cursor.execute(f'PRAGMA table_info("{table_name}")')
        return {row[1] for row in cursor.fetchall()}

    def _validate_backup_table(
        self,
        cursor,
        table_name: str,
        table_data: Any,
    ) -> Tuple[List[str], List[List[Any]]]:
        """校验单张备份表的结构、列名白名单与行数据长度"""
        if not isinstance(table_data, dict):
            raise ValueError(f"备份数据中 {table_name} 格式无效")

        columns = table_data.get('columns')
        rows = table_data.get('rows')
        if not isinstance(columns, list) or not isinstance(rows, list):
            raise ValueError(f"备份数据中 {table_name} 缺少有效的 columns/rows")

        if not rows and not columns:
            return [], []

        if not columns:
            raise ValueError(f"备份数据中 {table_name} 列名不能为空")

        valid_columns = self._get_table_columns(cursor, table_name)
        seen_columns = set()
        validated_columns: List[str] = []
        for col in columns:
            if (
                not isinstance(col, str)
                or not self._SAFE_SQL_IDENTIFIER_RE.match(col)
                or col not in valid_columns
                or col in seen_columns
            ):
                raise ValueError(f"备份数据中 {table_name} 的列名无效")
            seen_columns.add(col)
            validated_columns.append(col)

        validated_rows: List[List[Any]] = []
        expected_len = len(validated_columns)
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) != expected_len:
                raise ValueError(f"备份数据中 {table_name} 的行数据列数不匹配")
            validated_rows.append(list(row))

        return validated_columns, validated_rows

    def import_backup(self, backup_data: Dict[str, any], user_id: int = None) -> bool:
        """导入系统备份数据（支持用户隔离与列名白名单防护）"""
        with self.lock:
            try:
                # 验证备份数据格式
                if not isinstance(backup_data, dict) or not isinstance(backup_data.get('data'), dict):
                    raise ValueError("备份数据格式无效")

                cursor = self.conn.cursor()
                data = backup_data['data']

                allowed_tables_order = (
                    self._USER_BACKUP_TABLES if user_id is not None else self._SYSTEM_BACKUP_TABLES
                )
                allowed_tables = set(allowed_tables_order)

                # 先完整校验所有表名、列名和行结构，避免执行任何清理后再失败
                parsed_tables: Dict[str, Tuple[List[str], List[List[Any]]]] = {}
                for table_name, table_data in data.items():
                    if not isinstance(table_name, str) or table_name not in allowed_tables:
                        if user_id is not None:
                            raise ValueError(f"用户备份不允许导入表: {table_name}")
                        continue
                    cols, rows = self._validate_backup_table(cursor, table_name, table_data)
                    parsed_tables[table_name] = (cols, rows)

                # 用户级导入归属权预校验
                user_import_cookie_ids = set()
                if user_id is not None:
                    cookies_entry = parsed_tables.get('cookies')
                    if cookies_entry and cookies_entry[1]:
                        cookie_cols, cookie_rows = cookies_entry
                        if 'id' not in cookie_cols:
                            raise ValueError("备份数据中 cookies 缺少 id 列")
                        id_idx = cookie_cols.index('id')
                        for row in cookie_rows:
                            cid = row[id_idx]
                            if not isinstance(cid, str) or not cid.strip():
                                raise ValueError("备份数据中 cookies 包含无效账号ID")
                            if cid in user_import_cookie_ids:
                                raise ValueError("备份数据中 cookies 包含重复账号ID")
                            user_import_cookie_ids.add(cid)

                        # 禁止抢占其他用户已存在的 cookie_id（分批查询避免超出 SQLite 参数数量上限）
                        cookie_id_list = list(user_import_cookie_ids)
                        for start in range(0, len(cookie_id_list), 500):
                            chunk = cookie_id_list[start:start + 500]
                            placeholders = ','.join(['?' for _ in chunk])
                            cursor.execute(
                                f'SELECT id FROM cookies WHERE id IN ({placeholders}) AND (user_id IS NULL OR user_id != ?)',
                                [*chunk, user_id],
                            )
                            if cursor.fetchone():
                                raise ValueError("备份数据包含不属于当前用户的账号")

                        # 强制写入/覆盖 user_id 为当前用户，并对敏感字段幂等加密
                        normalized_cols = list(cookie_cols)
                        if 'user_id' in normalized_cols:
                            uid_idx = normalized_cols.index('user_id')
                            append_uid = False
                        else:
                            normalized_cols.append('user_id')
                            uid_idx = len(normalized_cols) - 1
                            append_uid = True

                        secret_indices = [
                            normalized_cols.index(col)
                            for col in self._COOKIE_SECRET_COLUMNS
                            if col in normalized_cols
                        ]

                        updated_cookie_rows: List[List[Any]] = []
                        for row in cookie_rows:
                            new_row = list(row)
                            if append_uid:
                                new_row.append(user_id)
                            else:
                                new_row[uid_idx] = user_id
                            for sec_idx in secret_indices:
                                if new_row[sec_idx] not in (None, ''):
                                    new_row[sec_idx] = self._encrypt_secret(new_row[sec_idx])
                            updated_cookie_rows.append(new_row)
                        parsed_tables['cookies'] = (normalized_cols, updated_cookie_rows)

                    # 校验所有 cookie 关联表的 cookie_id 与外部引用归属
                    owned_channel_ids = None
                    for table_name in self._USER_BACKUP_COOKIE_SCOPED_TABLES:
                        entry = parsed_tables.get(table_name)
                        if not entry or not entry[1]:
                            continue
                        cols, rows = entry
                        if 'cookie_id' not in cols:
                            raise ValueError(f"备份数据中 {table_name} 缺少 cookie_id 列")
                        cid_idx = cols.index('cookie_id')
                        for row in rows:
                            if row[cid_idx] not in user_import_cookie_ids:
                                raise ValueError(f"备份数据中 {table_name} 包含不属于当前用户的账号")

                        if table_name == 'message_notifications':
                            if 'channel_id' not in cols:
                                raise ValueError("备份数据中 message_notifications 缺少 channel_id 列")
                            ch_idx = cols.index('channel_id')
                            if owned_channel_ids is None:
                                self._execute_sql(
                                    cursor,
                                    "SELECT id FROM notification_channels WHERE user_id = ?",
                                    (user_id,),
                                )
                                owned_channel_ids = {r[0] for r in cursor.fetchall()}
                            for row in rows:
                                ch_id = row[ch_idx]
                                if isinstance(ch_id, bool) or not isinstance(ch_id, int) or ch_id not in owned_channel_ids:
                                    raise ValueError("备份数据中 message_notifications 包含不属于当前用户的通知渠道")

                        # 剥离无外部引用的自增 id 列，防止与其他用户自增主键冲突或 ID 探测
                        if table_name in self._USER_BACKUP_STRIP_AUTOINC_ID_TABLES and 'id' in cols:
                            auto_id_idx = cols.index('id')
                            stripped_cols = [c for i, c in enumerate(cols) if i != auto_id_idx]
                            stripped_rows = [
                                [val for i, val in enumerate(row) if i != auto_id_idx]
                                for row in rows
                            ]
                            parsed_tables[table_name] = (stripped_cols, stripped_rows)
                else:
                    # 系统级导入：cookies 敏感字段幂等加密，system_settings 校验 key 列
                    cookies_entry = parsed_tables.get('cookies')
                    if cookies_entry and cookies_entry[1]:
                        cookie_cols, cookie_rows = cookies_entry
                        secret_indices = [
                            cookie_cols.index(col)
                            for col in self._COOKIE_SECRET_COLUMNS
                            if col in cookie_cols
                        ]
                        if secret_indices:
                            encrypted_rows: List[List[Any]] = []
                            for row in cookie_rows:
                                new_row = list(row)
                                for sec_idx in secret_indices:
                                    if new_row[sec_idx] not in (None, ''):
                                        new_row[sec_idx] = self._encrypt_secret(new_row[sec_idx])
                                encrypted_rows.append(new_row)
                            parsed_tables['cookies'] = (cookie_cols, encrypted_rows)

                    settings_entry = parsed_tables.get('system_settings')
                    if settings_entry and settings_entry[1]:
                        settings_cols, settings_rows = settings_entry
                        if 'key' not in settings_cols:
                            raise ValueError("备份数据中 system_settings 缺少 key 列")
                        key_idx = settings_cols.index('key')
                        filtered_settings_rows = [
                            row for row in settings_rows if row[key_idx] != 'admin_password_hash'
                        ]
                        parsed_tables['system_settings'] = (settings_cols, filtered_settings_rows)

                # 对导入表中的应用敏感凭据执行幂等加密（支持旧明文备份自动升级与密文备份无损重导）
                for _api_key_table in ('ai_reply_settings', 'ai_config_presets'):
                    _entry = parsed_tables.get(_api_key_table)
                    if _entry and _entry[1]:
                        _cols, _rows = _entry
                        if 'api_key' in _cols:
                            _idx = _cols.index('api_key')
                            _new_rows = []
                            for _r in _rows:
                                _nr = list(_r)
                                if _nr[_idx] not in (None, ''):
                                    _nr[_idx] = self._encrypt_secret(_nr[_idx])
                                _new_rows.append(_nr)
                            parsed_tables[_api_key_table] = (_cols, _new_rows)

                _ss_entry = parsed_tables.get('system_settings')
                if _ss_entry and _ss_entry[1]:
                    _cols, _rows = _ss_entry
                    if 'key' in _cols and 'value' in _cols:
                        _k_idx = _cols.index('key')
                        _v_idx = _cols.index('value')
                        _new_rows = []
                        for _r in _rows:
                            _nr = list(_r)
                            if _nr[_k_idx] in self._ENCRYPTED_SYSTEM_SETTING_KEYS and _nr[_v_idx] not in (None, ''):
                                _nr[_v_idx] = self._encrypt_secret(_nr[_v_idx])
                            _new_rows.append(_nr)
                        parsed_tables['system_settings'] = (_cols, _new_rows)

                _nc_entry = parsed_tables.get('notification_channels')
                if _nc_entry and _nc_entry[1]:
                    _cols, _rows = _nc_entry
                    if 'config' in _cols:
                        _c_idx = _cols.index('config')
                        _new_rows = []
                        for _r in _rows:
                            _nr = list(_r)
                            if _nr[_c_idx] not in (None, ''):
                                _nr[_c_idx] = self._encrypt_notification_config_for_storage(_nr[_c_idx])
                            _new_rows.append(_nr)
                        parsed_tables['notification_channels'] = (_cols, _new_rows)

                _cards_entry = parsed_tables.get('cards')
                if _cards_entry and _cards_entry[1]:
                    _cols, _rows = _cards_entry
                    if 'api_config' in _cols:
                        _a_idx = _cols.index('api_config')
                        _new_rows = []
                        for _r in _rows:
                            _nr = list(_r)
                            if _nr[_a_idx] not in (None, ''):
                                _nr[_a_idx] = self._encrypt_api_config_for_storage(_nr[_a_idx])
                            _new_rows.append(_nr)
                        parsed_tables['cards'] = (_cols, _new_rows)

                # 开始事务
                self._execute_sql(cursor, "BEGIN TRANSACTION")

                if user_id is not None:
                    # 用户级导入：只清空该用户的数据
                    self._execute_sql(cursor, "SELECT id FROM cookies WHERE user_id = ?", (user_id,))
                    user_cookie_ids = [row[0] for row in cursor.fetchall()]

                    if user_cookie_ids:
                        placeholders = ','.join(['?' for _ in user_cookie_ids])

                        # 删除用户相关数据
                        related_tables = ['message_notifications', 'default_replies', 'item_info',
                                        'cookie_status', 'keywords', 'ai_conversations', 'ai_reply_settings']

                        for table in related_tables:
                            cursor.execute(f'DELETE FROM "{table}" WHERE cookie_id IN ({placeholders})', user_cookie_ids)

                        # 删除用户的cookies
                        self._execute_sql(cursor, "DELETE FROM cookies WHERE user_id = ?", (user_id,))
                else:
                    # 系统级导入：清空所有数据（除了用户和管理员密码）
                    tables = [
                        'message_notifications', 'notification_channels', 'default_replies',
                        'delivery_rules', 'cards', 'item_info', 'cookie_status', 'keywords',
                        'ai_conversations', 'ai_reply_settings', 'ai_item_cache', 'cookies'
                    ]

                    for table in tables:
                        cursor.execute(f'DELETE FROM "{table}"')

                    # 清空系统设置（保留管理员密码）
                    self._execute_sql(cursor, "DELETE FROM system_settings WHERE key != 'admin_password_hash'")

                # 按固定依赖顺序插入已校验的数据
                for table_name in allowed_tables_order:
                    entry = parsed_tables.get(table_name)
                    if not entry:
                        continue
                    columns, rows = entry
                    if not rows:
                        continue

                    quoted_columns = ', '.join(f'"{col}"' for col in columns)
                    placeholders = ', '.join(['?' for _ in columns])
                    cursor.executemany(
                        f'INSERT INTO "{table_name}" ({quoted_columns}) VALUES ({placeholders})',
                        rows,
                    )

                # 提交事务
                self.conn.commit()
                logger.info("导入备份成功")
                return True

            except Exception as e:
                logger.error(f"导入备份失败: {e}")
                if self.conn and self.conn.in_transaction:
                    self.conn.rollback()
                return False

    # -------------------- 系统设置操作 --------------------
    def get_system_setting(self, key: str) -> Optional[str]:
        """获取系统设置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "SELECT value FROM system_settings WHERE key = ?", (key,))
                result = cursor.fetchone()
                if not result:
                    return None
                val = result[0]
                if key in self._ENCRYPTED_SYSTEM_SETTING_KEYS and val:
                    return self._decrypt_secret(val)
                return val
            except Exception as e:
                logger.error(f"获取系统设置失败: {e}")
                return None

    def set_system_setting(self, key: str, value: str, description: str = None) -> bool:
        """设置系统设置"""
        with self.lock:
            try:
                stored_value = (
                    self._encrypt_secret(value)
                    if key in self._ENCRYPTED_SYSTEM_SETTING_KEYS and value
                    else value
                )
                cursor = self.conn.cursor()
                cursor.execute('''
                INSERT OR REPLACE INTO system_settings (key, value, description, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ''', (key, stored_value, description))
                self.conn.commit()
                logger.debug(f"设置系统设置: {key}")
                return True
            except Exception as e:
                logger.error(f"设置系统设置失败: {e}")
                self.conn.rollback()
                return False

    def get_all_system_settings(self) -> Dict[str, str]:
        """获取所有系统设置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "SELECT key, value FROM system_settings")

                settings = {}
                for row in cursor.fetchall():
                    k, v = row[0], row[1]
                    settings[k] = self._decrypt_secret(v) if (k in self._ENCRYPTED_SYSTEM_SETTING_KEYS and v) else v

                return settings
            except Exception as e:
                logger.error(f"获取所有系统设置失败: {e}")
                return {}

    # 管理员密码现在统一使用用户表管理，不再需要单独的方法

    # ==================== 用户管理方法 ====================

    _PASSWORD_SCRYPT_N = 16384
    _PASSWORD_SCRYPT_R = 8
    _PASSWORD_SCRYPT_P = 1
    _PASSWORD_SCRYPT_DKLEN = 32
    _PASSWORD_SCRYPT_MAXMEM = 64 * 1024 * 1024
    _PASSWORD_PBKDF2_ITERATIONS = 600000
    _PASSWORD_SALT_BYTES = 16

    @classmethod
    def _hash_password(cls, password: str) -> str:
        """生成带随机盐的密码哈希（优先使用 scrypt，不可用时回退 PBKDF2-SHA256）。"""
        salt = secrets.token_bytes(cls._PASSWORD_SALT_BYTES)
        password_bytes = password.encode('utf-8')
        if hasattr(hashlib, 'scrypt'):
            derived = hashlib.scrypt(
                password_bytes,
                salt=salt,
                n=cls._PASSWORD_SCRYPT_N,
                r=cls._PASSWORD_SCRYPT_R,
                p=cls._PASSWORD_SCRYPT_P,
                maxmem=cls._PASSWORD_SCRYPT_MAXMEM,
                dklen=cls._PASSWORD_SCRYPT_DKLEN,
            )
            return (
                f"scrypt${cls._PASSWORD_SCRYPT_N}${cls._PASSWORD_SCRYPT_R}$"
                f"{cls._PASSWORD_SCRYPT_P}${salt.hex()}${derived.hex()}"
            )
        derived = hashlib.pbkdf2_hmac(
            'sha256',
            password_bytes,
            salt,
            cls._PASSWORD_PBKDF2_ITERATIONS,
            dklen=cls._PASSWORD_SCRYPT_DKLEN,
        )
        return f"pbkdf2_sha256${cls._PASSWORD_PBKDF2_ITERATIONS}${salt.hex()}${derived.hex()}"

    @classmethod
    def _verify_password_hash(cls, password: str, stored_hash: str) -> Tuple[bool, bool]:
        """校验密码哈希，返回 (是否匹配, 是否需要平滑升级哈希)。"""
        if not isinstance(password, str) or not isinstance(stored_hash, str) or not stored_hash:
            return False, False

        password_bytes = password.encode('utf-8')

        if stored_hash.startswith('scrypt$'):
            if not hasattr(hashlib, 'scrypt'):
                return False, False
            parts = stored_hash.split('$')
            if len(parts) != 6:
                return False, False
            try:
                n = int(parts[1])
                r = int(parts[2])
                p = int(parts[3])
                salt = bytes.fromhex(parts[4])
                expected = bytes.fromhex(parts[5])
            except ValueError:
                return False, False
            if (
                n < 1024
                or n > (1 << 18)
                or (n & (n - 1)) != 0
                or r < 1
                or r > 32
                or p < 1
                or p > 8
                or not salt
                or not expected
                or 128 * r * n > cls._PASSWORD_SCRYPT_MAXMEM
            ):
                return False, False
            try:
                derived = hashlib.scrypt(
                    password_bytes,
                    salt=salt,
                    n=n,
                    r=r,
                    p=p,
                    maxmem=cls._PASSWORD_SCRYPT_MAXMEM,
                    dklen=len(expected),
                )
            except ValueError:
                return False, False
            matched = hmac.compare_digest(derived, expected)
            needs_upgrade = matched and (
                n < cls._PASSWORD_SCRYPT_N
                or r < cls._PASSWORD_SCRYPT_R
                or p < cls._PASSWORD_SCRYPT_P
            )
            return matched, needs_upgrade

        if stored_hash.startswith('pbkdf2_sha256$'):
            parts = stored_hash.split('$')
            if len(parts) != 4:
                return False, False
            try:
                iterations = int(parts[1])
                salt = bytes.fromhex(parts[2])
                expected = bytes.fromhex(parts[3])
            except ValueError:
                return False, False
            if iterations < 10000 or iterations > 2000000 or not salt or not expected:
                return False, False
            derived = hashlib.pbkdf2_hmac('sha256', password_bytes, salt, iterations, dklen=len(expected))
            matched = hmac.compare_digest(derived, expected)
            needs_upgrade = matched and (hasattr(hashlib, 'scrypt') or iterations < cls._PASSWORD_PBKDF2_ITERATIONS)
            return matched, needs_upgrade

        # 兼容历史无盐 SHA-256 哈希，登录成功后由调用方自动升级为带盐哈希
        legacy_hash = hashlib.sha256(password_bytes).hexdigest()
        matched = hmac.compare_digest(legacy_hash, stored_hash)
        return matched, matched

    def create_user(self, username: str, email: str, password: str) -> bool:
        """创建新用户"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                password_hash = self._hash_password(password)

                cursor.execute('''
                INSERT INTO users (username, email, password_hash)
                VALUES (?, ?, ?)
                ''', (username, email, password_hash))

                self.conn.commit()
                logger.info(f"创建用户成功: {username} ({email})")
                return True
            except sqlite3.IntegrityError as e:
                logger.error(f"创建用户失败，用户名或邮箱已存在: {e}")
                self.conn.rollback()
                return False
            except Exception as e:
                logger.error(f"创建用户失败: {e}")
                self.conn.rollback()
                return False

    def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        """根据用户名获取用户信息"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                # 检查is_admin列是否存在
                cursor.execute("PRAGMA table_info(users)")
                columns = [col[1] for col in cursor.fetchall()]
                has_is_admin = 'is_admin' in columns

                if has_is_admin:
                    cursor.execute('''
                    SELECT id, username, email, password_hash, is_active, created_at, updated_at, is_admin
                    FROM users WHERE username = ?
                    ''', (username,))
                else:
                    cursor.execute('''
                    SELECT id, username, email, password_hash, is_active, created_at, updated_at
                    FROM users WHERE username = ?
                    ''', (username,))

                row = cursor.fetchone()
                if row:
                    user_data = {
                        'id': row[0],
                        'username': row[1],
                        'email': row[2],
                        'password_hash': row[3],
                        'is_active': row[4],
                        'created_at': row[5],
                        'updated_at': row[6],
                    }
                    if has_is_admin:
                        user_data['is_admin'] = bool(row[7]) if row[7] is not None else (row[1] == 'admin')
                    else:
                        user_data['is_admin'] = (row[1] == 'admin')
                    return user_data
                return None
            except Exception as e:
                logger.error(f"获取用户信息失败: {e}")
                return None

    def get_user_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        """根据邮箱获取用户信息"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                # 检查is_admin列是否存在
                cursor.execute("PRAGMA table_info(users)")
                columns = [col[1] for col in cursor.fetchall()]
                has_is_admin = 'is_admin' in columns

                if has_is_admin:
                    cursor.execute('''
                    SELECT id, username, email, password_hash, is_active, created_at, updated_at, is_admin
                    FROM users WHERE email = ?
                    ''', (email,))
                else:
                    cursor.execute('''
                    SELECT id, username, email, password_hash, is_active, created_at, updated_at
                    FROM users WHERE email = ?
                    ''', (email,))

                row = cursor.fetchone()
                if row:
                    user_data = {
                        'id': row[0],
                        'username': row[1],
                        'email': row[2],
                        'password_hash': row[3],
                        'is_active': row[4],
                        'created_at': row[5],
                        'updated_at': row[6],
                    }
                    if has_is_admin:
                        user_data['is_admin'] = bool(row[7]) if row[7] is not None else (row[1] == 'admin')
                    else:
                        user_data['is_admin'] = (row[1] == 'admin')
                    return user_data
                return None
            except Exception as e:
                logger.error(f"获取用户信息失败: {e}")
                return None

    def verify_user_password(self, username: str, password: str) -> bool:
        """验证用户密码（兼容历史 SHA-256 并在验证成功后无感升级为带盐 scrypt 哈希）"""
        user = self.get_user_by_username(username)
        if not user:
            return False

        matched, needs_upgrade = self._verify_password_hash(password, user['password_hash'])
        if not (matched and user['is_active']):
            return False

        if needs_upgrade:
            with self.lock:
                try:
                    new_hash = self._hash_password(password)
                    cursor = self.conn.cursor()
                    cursor.execute('''
                    UPDATE users SET password_hash = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    ''', (new_hash, user['id']))
                    self.conn.commit()
                    logger.info(f"用户 {username} 的密码哈希已自动升级为加盐格式")
                except Exception as e:
                    logger.warning(f"自动升级用户 {username} 密码哈希失败: {e}")
                    if self.conn and self.conn.in_transaction:
                        self.conn.rollback()
        return True

    def update_user_password(self, username: str, new_password: str) -> bool:
        """更新用户密码"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                password_hash = self._hash_password(new_password)

                cursor.execute('''
                UPDATE users SET password_hash = ?, updated_at = CURRENT_TIMESTAMP
                WHERE username = ?
                ''', (password_hash, username))

                if cursor.rowcount > 0:
                    self.conn.commit()
                    logger.info(f"用户 {username} 密码更新成功")
                    return True
                else:
                    logger.warning(f"用户 {username} 不存在，密码更新失败")
                    return False

            except Exception as e:
                logger.error(f"更新用户密码失败: {e}")
                self.conn.rollback()
                return False

    def generate_verification_code(self) -> str:
        """生成6位密码学安全数字验证码"""
        return ''.join(secrets.choice(string.digits) for _ in range(6))

    def generate_captcha(self) -> Tuple[str, str]:
        """生成图形验证码
        返回: (验证码文本, base64编码的图片)
        """
        try:
            # 生成4位密码学安全随机验证码（数字+字母）
            chars = string.ascii_uppercase + string.digits
            captcha_text = ''.join(secrets.choice(chars) for _ in range(4))

            # 创建图片
            width, height = 120, 40
            image = Image.new('RGB', (width, height), color='white')
            draw = ImageDraw.Draw(image)

            # 尝试使用系统字体，如果失败则使用默认字体
            try:
                # Windows系统字体
                font = ImageFont.truetype("arial.ttf", 20)
            except:
                try:
                    # 备用字体
                    font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 20)
                except:
                    # 使用默认字体
                    font = ImageFont.load_default()

            # 绘制验证码文本
            for i, char in enumerate(captcha_text):
                # 随机颜色
                color = (
                    random.randint(0, 100),
                    random.randint(0, 100),
                    random.randint(0, 100)
                )

                # 随机位置（稍微偏移）
                x = 20 + i * 20 + random.randint(-3, 3)
                y = 8 + random.randint(-3, 3)

                draw.text((x, y), char, font=font, fill=color)

            # 添加干扰线
            for _ in range(3):
                start = (random.randint(0, width), random.randint(0, height))
                end = (random.randint(0, width), random.randint(0, height))
                draw.line([start, end], fill=(random.randint(100, 200), random.randint(100, 200), random.randint(100, 200)), width=1)

            # 添加干扰点
            for _ in range(20):
                x = random.randint(0, width)
                y = random.randint(0, height)
                draw.point((x, y), fill=(random.randint(0, 255), random.randint(0, 255), random.randint(0, 255)))

            # 转换为base64
            buffer = io.BytesIO()
            image.save(buffer, format='PNG')
            img_base64 = base64.b64encode(buffer.getvalue()).decode()

            return captcha_text, f"data:image/png;base64,{img_base64}"

        except Exception as e:
            logger.error(f"生成图形验证码失败: {e}")
            # 返回简单的文本验证码作为备用
            simple_code = ''.join(secrets.choice(string.digits) for _ in range(4))
            return simple_code, ""

    def save_captcha(self, session_id: str, captcha_text: str, expires_minutes: int = 5) -> bool:
        """保存图形验证码"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                expires_at = time.time() + (expires_minutes * 60)

                # 删除该session的旧验证码
                cursor.execute('DELETE FROM captcha_codes WHERE session_id = ?', (session_id,))

                cursor.execute('''
                INSERT INTO captcha_codes (session_id, code, expires_at)
                VALUES (?, ?, ?)
                ''', (session_id, captcha_text.upper(), expires_at))

                self.conn.commit()
                logger.debug(f"保存图形验证码成功: {session_id}")
                return True
            except Exception as e:
                logger.error(f"保存图形验证码失败: {e}")
                self.conn.rollback()
                return False

    def verify_captcha(self, session_id: str, user_input: str) -> bool:
        """验证图形验证码（无论成功与否单次消费，防止在线爆破同一验证码）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                current_time = time.time()

                # 查找该会话最新有效验证码
                cursor.execute('''
                SELECT id, code FROM captcha_codes
                WHERE session_id = ? AND expires_at > ?
                ORDER BY created_at DESC LIMIT 1
                ''', (session_id, current_time))

                row = cursor.fetchone()
                if not row:
                    logger.warning(f"图形验证码不存在或已过期: {session_id}")
                    return False

                code_id, expected_code = row[0], str(row[1] or '')
                matched = hmac.compare_digest(str(user_input or '').strip().upper(), expected_code.upper())
                # 无论匹配与否均立即作废该会话当前验证码，防止暴力猜测
                cursor.execute('DELETE FROM captcha_codes WHERE session_id = ?', (session_id,))
                self.conn.commit()
                if matched:
                    logger.debug(f"图形验证码验证成功: {session_id}")
                    return True
                logger.warning(f"图形验证码验证失败（已作废需刷新）: {session_id}")
                return False
            except Exception as e:
                logger.error(f"验证图形验证码失败: {e}")
                return False

    def save_verification_code(self, email: str, code: str, code_type: str = 'register', expires_minutes: int = 10) -> bool:
        """保存邮箱验证码"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                expires_at = time.time() + (expires_minutes * 60)

                cursor.execute('''
                INSERT INTO email_verifications (email, code, type, expires_at)
                VALUES (?, ?, ?, ?)
                ''', (email, code, code_type, expires_at))

                self.conn.commit()
                if hasattr(self, '_email_code_failed_attempts'):
                    self._email_code_failed_attempts.pop((email.strip().lower(), code_type), None)
                logger.info(f"保存验证码成功: {email} ({code_type})")
                return True
            except Exception as e:
                logger.error(f"保存验证码失败: {e}")
                self.conn.rollback()
                return False

    def verify_email_code(self, email: str, code: str, code_type: str = 'register', max_attempts: int = 5) -> bool:
        """验证邮箱验证码（增加连续失败次数上限，超过上限立即作废当前活跃验证码）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                current_time = time.time()
                attempt_key = (str(email or '').strip().lower(), str(code_type or 'register'))
                if not hasattr(self, '_email_code_failed_attempts'):
                    self._email_code_failed_attempts = {}

                # 查找该邮箱最新未使用的有效验证码
                cursor.execute('''
                SELECT id, code FROM email_verifications
                WHERE email = ? AND type = ? AND expires_at > ? AND used = FALSE
                ORDER BY created_at DESC, id DESC LIMIT 1
                ''', (email, code_type, current_time))

                row = cursor.fetchone()
                if row and hmac.compare_digest(str(code or '').strip(), str(row[1] or '').strip()):
                    cursor.execute('''
                    UPDATE email_verifications SET used = TRUE WHERE id = ?
                    ''', (row[0],))
                    self.conn.commit()
                    self._email_code_failed_attempts.pop(attempt_key, None)
                    logger.info(f"验证码验证成功: {email} ({code_type})")
                    return True

                # 记录失败次数，达到上限后作废该邮箱同类型未使用的活跃验证码
                if row:
                    if len(self._email_code_failed_attempts) > 10000:
                        self._email_code_failed_attempts.clear()
                    failures = self._email_code_failed_attempts.get(attempt_key, 0) + 1
                    self._email_code_failed_attempts[attempt_key] = failures
                    if failures >= max(1, int(max_attempts)):
                        cursor.execute('''
                        UPDATE email_verifications SET used = TRUE
                        WHERE email = ? AND type = ? AND used = FALSE
                        ''', (email, code_type))
                        self.conn.commit()
                        self._email_code_failed_attempts.pop(attempt_key, None)
                        logger.warning(f"邮箱验证码连续失败达到上限({failures}次)，已自动作废: {email} ({code_type})")
                        return False

                logger.warning(f"验证码验证失败: {email} ({code_type})")
                return False
            except Exception as e:
                logger.error(f"验证邮箱验证码失败: {e}")
                return False

    async def send_verification_email(self, email: str, code: str) -> bool:
        """发送验证码邮件（支持SMTP和API两种方式）"""
        try:
            subject = "闲鱼管理系统 - 邮箱验证码"
            # 使用简单的纯文本邮件内容
            text_content = f"""【闲鱼管理系统】邮箱验证码

您好！

感谢您使用闲鱼管理系统。为了确保账户安全，请使用以下验证码完成邮箱验证：

验证码：{code}

重要提醒：
• 验证码有效期为 10 分钟，请及时使用
• 请勿将验证码分享给任何人
• 如非本人操作，请忽略此邮件
• 系统不会主动索要您的验证码

感谢您选择闲鱼管理系统！

---
此邮件由系统自动发送，请勿直接回复
© 2026 闲鱼管理系统"""

            # 从系统设置读取SMTP配置
            try:
                smtp_server = self.get_system_setting('smtp_server') or ''
                smtp_port = int(self.get_system_setting('smtp_port') or 0)
                smtp_user = self.get_system_setting('smtp_user') or ''
                smtp_password = self.get_system_setting('smtp_password') or ''
                smtp_from = (self.get_system_setting('smtp_from') or '').strip() or smtp_user
                smtp_use_tls = (self.get_system_setting('smtp_use_tls') or 'true').lower() == 'true'
                smtp_use_ssl = (self.get_system_setting('smtp_use_ssl') or 'false').lower() == 'true'
            except Exception as e:
                logger.error(f"读取SMTP系统设置失败: {e}")
                # 如果读取配置失败，使用API方式
                return await self._send_email_via_api(email, subject, text_content)

            # 检查SMTP配置是否完整
            if smtp_server and smtp_port and smtp_user and smtp_password:
                # 配置完整，使用SMTP方式发送
                logger.info(f"使用SMTP方式发送验证码邮件: {email}")
                return await self._send_email_via_smtp(email, subject, text_content,
                                                     smtp_server, smtp_port, smtp_user,
                                                     smtp_password, smtp_from, smtp_use_tls, smtp_use_ssl)
            else:
                # 配置不完整，使用API方式发送
                logger.info(f"SMTP配置不完整，使用API方式发送验证码邮件: {email}")
                return await self._send_email_via_api(email, subject, text_content)

        except Exception as e:
            logger.error(f"发送验证码邮件异常: {e}")
            return False

    async def _send_email_via_smtp(self, email: str, subject: str, text_content: str,
                                 smtp_server: str, smtp_port: int, smtp_user: str,
                                 smtp_password: str, smtp_from: str, smtp_use_tls: bool, smtp_use_ssl: bool) -> bool:
        """使用SMTP方式发送邮件（严格校验证书、显式超时，并卸载到后台线程避免阻塞事件循环）"""
        try:
            import asyncio
            import smtplib
            import ssl
            from email.mime.text import MIMEText
            from email.mime.multipart import MIMEMultipart
            from utils.outbound_guard import OutboundURLBlockedError, validate_outbound_host

            try:
                validate_outbound_host(smtp_server, int(smtp_port))
            except OutboundURLBlockedError as sec_err:
                logger.warning(f"SMTP 服务器地址被安全策略拦截: {sec_err}")
                return False

            def _send_sync() -> None:
                msg = MIMEMultipart()
                msg['Subject'] = subject
                msg['From'] = smtp_from
                msg['To'] = email
                msg.attach(MIMEText(text_content, 'plain', 'utf-8'))

                tls_context = ssl.create_default_context()
                server = None
                try:
                    if smtp_use_ssl:
                        server = smtplib.SMTP_SSL(
                            smtp_server,
                            smtp_port,
                            timeout=30,
                            context=tls_context,
                        )
                    else:
                        server = smtplib.SMTP(smtp_server, smtp_port, timeout=30)

                    server.ehlo()
                    if smtp_use_tls and not smtp_use_ssl:
                        server.starttls(context=tls_context)
                        server.ehlo()

                    server.login(smtp_user, smtp_password)
                    server.sendmail(smtp_user, [email], msg.as_string())
                finally:
                    if server is not None:
                        try:
                            server.quit()
                        except Exception:
                            try:
                                server.close()
                            except Exception:
                                pass

            await asyncio.to_thread(_send_sync)

            logger.info(f"验证码邮件发送成功(SMTP): {email}")
            return True
        except Exception as e:
            logger.error(f"SMTP发送验证码邮件失败: {e}")
            # SMTP发送失败，尝试使用API方式
            logger.info(f"SMTP发送失败，尝试使用API方式发送: {email}")
            return await self._send_email_via_api(email, subject, text_content)

    async def _send_email_via_api(self, email: str, subject: str, text_content: str) -> bool:
        """使用API方式发送邮件"""
        try:
            import aiohttp

            # 邮件 API 地址：从系统设置读取，未配置则拒绝调用以避免向未知第三方泄露
            api_url = (self.get_system_setting('verification_email_api_url') or '').strip()
            if not api_url:
                logger.warning(f"未配置 verification_email_api_url，无法通过 API 渠道发送验证码邮件: {email}")
                return False
            from utils.outbound_guard import OutboundURLBlockedError, validate_outbound_url
            try:
                validate_outbound_url(api_url)
            except OutboundURLBlockedError as sec_err:
                logger.warning(f"验证码邮件 API 地址被安全策略拦截: {sec_err}")
                return False
            params = {
                'subject': subject,
                'receiveUser': email,
                'sendHtml': text_content
            }

            async with aiohttp.ClientSession() as session:
                try:
                    logger.info(f"使用API发送验证码邮件: {email}")
                    async with session.get(api_url, params=params, timeout=15, allow_redirects=False) as response:
                        response_text = await response.text()
                        logger.info(f"邮件API响应: {response.status}")

                        if response.status == 200:
                            logger.info(f"验证码邮件发送成功(API): {email}")
                            return True
                        else:
                            logger.error(f"API发送验证码邮件失败: {email}, 状态码: {response.status}, 响应: {response_text[:200]}")
                            return False
                except Exception as e:
                    logger.error(f"API邮件发送异常: {email}, 错误: {e}")
                    return False
        except Exception as e:
            logger.error(f"API邮件发送方法异常: {e}")
            return False

    # ==================== 卡券管理方法 ====================

    def create_card(self, name: str, card_type: str, api_config=None,
                   text_content: str = None, data_content: str = None, image_url: str = None,
                   description: str = None, enabled: bool = True, delay_seconds: int = 0,
                   is_multi_spec: bool = False, spec_name: str = None, spec_value: str = None,
                   spec_name_2: str = None, spec_value_2: str = None, user_id: int = None):
        """创建新卡券（支持双规格）"""
        # 调试日志
        logger.info(f"[DEBUG DB] create_card 被调用 - name: {name}")
        logger.info(f"[DEBUG DB] is_multi_spec: {is_multi_spec}, type: {type(is_multi_spec)}")
        logger.info(f"[DEBUG DB] spec_name: {spec_name}, spec_value: {spec_value}")
        logger.info(f"[DEBUG DB] spec_name_2: {spec_name_2}, type: {type(spec_name_2)}")
        logger.info(f"[DEBUG DB] spec_value_2: {spec_value_2}, type: {type(spec_value_2)}")

        with self.lock:
            try:
                # 验证多规格参数
                if is_multi_spec:
                    if not spec_name or not spec_value:
                        raise ValueError("多规格卡券必须提供规格名称和规格值")

                    # 检查唯一性：卡券名称+规格名称+规格值
                    cursor = self.conn.cursor()
                    cursor.execute('''
                    SELECT COUNT(*) FROM cards
                    WHERE name = ? AND spec_name = ? AND spec_value = ? AND user_id = ?
                    ''', (name, spec_name, spec_value, user_id))

                    if cursor.fetchone()[0] > 0:
                        raise ValueError(f"卡券已存在：{name} - {spec_name}:{spec_value}")
                else:
                    # 检查唯一性：仅卡券名称
                    cursor = self.conn.cursor()
                    cursor.execute('''
                    SELECT COUNT(*) FROM cards
                    WHERE name = ? AND (is_multi_spec = 0 OR is_multi_spec IS NULL) AND user_id = ?
                    ''', (name, user_id))

                    if cursor.fetchone()[0] > 0:
                        raise ValueError(f"卡券名称已存在：{name}")

                # 处理api_config参数 - 加密敏感字段并序列化为JSON字符串
                api_config_str = self._encrypt_api_config_for_storage(api_config)

                cursor.execute('''
                INSERT INTO cards (name, type, api_config, text_content, data_content, image_url,
                                 description, enabled, delay_seconds, is_multi_spec,
                                 spec_name, spec_value, spec_name_2, spec_value_2, user_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (name, card_type, api_config_str, text_content, data_content, image_url,
                      description, enabled, delay_seconds, is_multi_spec,
                      spec_name, spec_value, spec_name_2, spec_value_2, user_id))
                self.conn.commit()
                card_id = cursor.lastrowid

                if is_multi_spec:
                    logger.info(f"创建多规格卡券成功: {name} - {spec_name}:{spec_value} (ID: {card_id})")
                else:
                    logger.info(f"创建卡券成功: {name} (ID: {card_id})")
                return card_id
            except Exception as e:
                logger.error(f"创建卡券失败: {e}")
                raise

    def get_all_cards(self, user_id: int = None):
        """获取所有卡券（支持用户隔离）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if user_id is not None:
                    cursor.execute('''
                    SELECT id, name, type, api_config, text_content, data_content, image_url,
                           description, enabled, delay_seconds, is_multi_spec,
                           spec_name, spec_value, spec_name_2, spec_value_2, created_at, updated_at
                    FROM cards
                    WHERE user_id = ?
                    ORDER BY created_at DESC
                    ''', (user_id,))
                else:
                    cursor.execute('''
                    SELECT id, name, type, api_config, text_content, data_content, image_url,
                           description, enabled, delay_seconds, is_multi_spec,
                           spec_name, spec_value, spec_name_2, spec_value_2, created_at, updated_at
                    FROM cards
                    ORDER BY created_at DESC
                    ''')

                cards = []
                for row in cursor.fetchall():
                    # 解析并解密 api_config JSON 字符串
                    api_config = self._parse_and_decrypt_api_config(row[3])

                    cards.append({
                        'id': row[0],
                        'name': row[1],
                        'type': row[2],
                        'api_config': api_config,
                        'text_content': row[4],
                        'data_content': row[5],
                        'image_url': row[6],
                        'description': row[7],
                        'enabled': bool(row[8]),
                        'delay_seconds': row[9] or 0,
                        'is_multi_spec': bool(row[10]) if row[10] is not None else False,
                        'spec_name': row[11],
                        'spec_value': row[12],
                        'spec_name_2': row[13],
                        'spec_value_2': row[14],
                        'created_at': row[15],
                        'updated_at': row[16]
                    })

                return cards
            except Exception as e:
                logger.error(f"获取卡券列表失败: {e}")
                return []

    def get_card_by_id(self, card_id: int, user_id: int = None):
        """根据ID获取卡券（支持用户隔离）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if user_id is not None:
                    cursor.execute('''
                    SELECT id, name, type, api_config, text_content, data_content, image_url,
                           description, enabled, delay_seconds, is_multi_spec,
                           spec_name, spec_value, spec_name_2, spec_value_2, created_at, updated_at
                    FROM cards WHERE id = ? AND user_id = ?
                    ''', (card_id, user_id))
                else:
                    cursor.execute('''
                    SELECT id, name, type, api_config, text_content, data_content, image_url,
                           description, enabled, delay_seconds, is_multi_spec,
                           spec_name, spec_value, spec_name_2, spec_value_2, created_at, updated_at
                    FROM cards WHERE id = ?
                    ''', (card_id,))

                row = cursor.fetchone()
                if row:
                    # 解析并解密 api_config JSON 字符串
                    api_config = self._parse_and_decrypt_api_config(row[3])

                    return {
                        'id': row[0],
                        'name': row[1],
                        'type': row[2],
                        'api_config': api_config,
                        'text_content': row[4],
                        'data_content': row[5],
                        'image_url': row[6],
                        'description': row[7],
                        'enabled': bool(row[8]),
                        'delay_seconds': row[9] or 0,
                        'is_multi_spec': bool(row[10]) if row[10] is not None else False,
                        'spec_name': row[11],
                        'spec_value': row[12],
                        'spec_name_2': row[13],
                        'spec_value_2': row[14],
                        'created_at': row[15],
                        'updated_at': row[16]
                    }
                return None
            except Exception as e:
                logger.error(f"获取卡券失败: {e}")
                return None

    def update_card(self, card_id: int, name: str = None, card_type: str = None,
                   api_config=None, text_content: str = None, data_content: str = None,
                   image_url: str = None, description: str = None, enabled: bool = None,
                   delay_seconds: int = None, is_multi_spec: bool = None, spec_name: str = None,
                   spec_value: str = None, spec_name_2: str = None, spec_value_2: str = None,
                   user_id: int = None):
        """更新卡券（支持用户隔离）"""
        # 调试日志
        logger.info(f"[DEBUG DB] update_card 被调用 - card_id: {card_id}")
        logger.info(f"[DEBUG DB] is_multi_spec: {is_multi_spec}, type: {type(is_multi_spec)}")
        logger.info(f"[DEBUG DB] spec_name: {spec_name}, spec_value: {spec_value}")
        logger.info(f"[DEBUG DB] spec_name_2: {spec_name_2}, type: {type(spec_name_2)}")
        logger.info(f"[DEBUG DB] spec_value_2: {spec_value_2}, type: {type(spec_value_2)}")

        with self.lock:
            try:
                # 处理api_config参数 - 加密敏感字段并序列化为JSON字符串
                api_config_str = self._encrypt_api_config_for_storage(api_config)

                cursor = self.conn.cursor()

                # 构建更新语句
                update_fields = []
                params = []

                if name is not None:
                    update_fields.append("name = ?")
                    params.append(name)
                if card_type is not None:
                    update_fields.append("type = ?")
                    params.append(card_type)
                if api_config_str is not None:
                    update_fields.append("api_config = ?")
                    params.append(api_config_str)
                if text_content is not None:
                    update_fields.append("text_content = ?")
                    params.append(text_content)
                if data_content is not None:
                    update_fields.append("data_content = ?")
                    params.append(data_content)
                if image_url is not None:
                    update_fields.append("image_url = ?")
                    params.append(image_url)
                if description is not None:
                    update_fields.append("description = ?")
                    params.append(description)
                if enabled is not None:
                    update_fields.append("enabled = ?")
                    params.append(enabled)
                if delay_seconds is not None:
                    update_fields.append("delay_seconds = ?")
                    params.append(delay_seconds)
                if is_multi_spec is not None:
                    update_fields.append("is_multi_spec = ?")
                    params.append(is_multi_spec)
                    if not is_multi_spec:
                        if spec_name is None:
                            update_fields.append("spec_name = NULL")
                        if spec_value is None:
                            update_fields.append("spec_value = NULL")
                        if spec_name_2 is None:
                            update_fields.append("spec_name_2 = NULL")
                        if spec_value_2 is None:
                            update_fields.append("spec_value_2 = NULL")
                if spec_name is not None:
                    update_fields.append("spec_name = ?")
                    params.append(spec_name or None)
                if spec_value is not None:
                    update_fields.append("spec_value = ?")
                    params.append(spec_value or None)
                if spec_name_2 is not None:
                    update_fields.append("spec_name_2 = ?")
                    params.append(spec_name_2 or None)
                if spec_value_2 is not None:
                    update_fields.append("spec_value_2 = ?")
                    params.append(spec_value_2 or None)

                if not update_fields:
                    return True  # 没有需要更新的字段

                update_fields.append("updated_at = CURRENT_TIMESTAMP")
                params.append(card_id)

                if user_id is not None:
                    params.append(user_id)
                    sql = f"UPDATE cards SET {', '.join(update_fields)} WHERE id = ? AND user_id = ?"
                else:
                    sql = f"UPDATE cards SET {', '.join(update_fields)} WHERE id = ?"

                self._execute_sql(cursor, sql, params)

                if cursor.rowcount > 0:
                    self.conn.commit()
                    logger.info(f"更新卡券成功: ID {card_id}")
                    return True
                else:
                    return False  # 没有找到对应的记录

            except Exception as e:
                logger.error(f"更新卡券失败: {e}")
                self.conn.rollback()
                raise

    def update_card_image_url(self, card_id: int, new_image_url: str) -> bool:
        """更新卡券的图片URL"""
        with self.lock:
            try:
                cursor = self.conn.cursor()

                # 更新图片URL
                self._execute_sql(cursor,
                    "UPDATE cards SET image_url = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND type = 'image'",
                    (new_image_url, card_id))

                self.conn.commit()

                # 检查是否有行被更新
                if cursor.rowcount > 0:
                    logger.info(f"卡券图片URL更新成功: 卡券ID: {card_id}, 新URL: {new_image_url}")
                    return True
                else:
                    logger.warning(f"未找到匹配的图片卡券: 卡券ID: {card_id}")
                    return False

            except Exception as e:
                logger.error(f"更新卡券图片URL失败: {e}")
                self.conn.rollback()
                return False

    # ==================== 自动发货规则方法 ====================

    @staticmethod
    def _normalize_delivery_rule_item_ids(item_id) -> Optional[str]:
        """将发货规则绑定的商品ID归一化为换行分隔字符串（去空去重保序）；空返回 None。"""
        if item_id is None:
            return None
        if isinstance(item_id, (list, tuple)):
            raw_parts = [str(x).strip() for x in item_id]
        else:
            raw_parts = [x.strip() for x in str(item_id).splitlines()]
        expanded = []
        for part in raw_parts:
            expanded.extend(item.strip() for item in part.split(',') if item.strip())
        seen = set()
        result = []
        for item in expanded:
            if item and item not in seen:
                seen.add(item)
                result.append(item)
        return '\n'.join(result) if result else None

    def create_delivery_rule(self, keyword: str, card_id: int, delivery_count: int = 1,
                           enabled: bool = True, description: str = None, user_id: int = None,
                           trigger_mode: str = 'auto', item_id: str = None, spec_rules=None):
        """创建发货规则（item_id 为换行分隔的多个商品ID，可空；spec_rules 为可选规格列表）"""
        from utils.delivery_spec import serialize_spec_rules
        from utils.external_delivery import normalize_trigger_mode

        normalized_trigger_mode = normalize_trigger_mode(trigger_mode, default='auto', strict=True)
        normalized_keyword = str(keyword or '').strip()
        normalized_item_id = self._normalize_delivery_rule_item_ids(item_id)
        if not normalized_keyword and not normalized_item_id:
            raise ValueError("商品关键字和绑定商品至少填写一个")

        serialized_spec_rules = serialize_spec_rules(spec_rules, strict=True) if spec_rules is not None else None

        with self.lock:
            try:
                cursor = self.conn.cursor()

                if user_id is not None and card_id is not None:
                    self._execute_sql(cursor, '''
                    SELECT 1 FROM cards WHERE id = ? AND user_id = ?
                    ''', (card_id, user_id))
                    if not cursor.fetchone():
                        raise ValueError(f"卡券不存在或无权限访问: {card_id}")

                cursor.execute('''
                INSERT INTO delivery_rules (keyword, card_id, delivery_count, enabled, trigger_mode, description, user_id, item_id, spec_rules_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (normalized_keyword, card_id, delivery_count, enabled, normalized_trigger_mode, description, user_id, normalized_item_id, serialized_spec_rules))
                self.conn.commit()
                rule_id = cursor.lastrowid
                logger.info(f"创建发货规则成功: {normalized_keyword or '[仅绑定商品]'} -> 卡券ID {card_id} (规则ID: {rule_id}, 触发模式: {normalized_trigger_mode})")
                return rule_id
            except Exception as e:
                logger.error(f"创建发货规则失败: {e}")
                raise

    @staticmethod
    def _build_delivery_rule_spec_fields(
        spec_rules_json,
        bound_item_id,
        card_is_multi_spec,
        card_spec_name,
        card_spec_value,
        card_spec_name_2,
        card_spec_value_2,
        matched_spec=None,
    ) -> Dict[str, Any]:
        from utils.delivery_spec import parse_spec_rules_json, resolve_effective_spec_rules

        explicit_parsed = parse_spec_rules_json(spec_rules_json)
        effective_specs = resolve_effective_spec_rules(
            spec_rules_json,
            bound_item_id=bound_item_id,
            legacy_card_is_multi_spec=card_is_multi_spec,
            legacy_spec_name=card_spec_name,
            legacy_spec_value=card_spec_value,
            legacy_spec_name_2=card_spec_name_2,
            legacy_spec_value_2=card_spec_value_2,
        )
        primary = matched_spec or (effective_specs[0] if effective_specs else None)
        return {
            'spec_rules': effective_specs,
            'has_spec_rules': bool(effective_specs),
            'legacy_card_spec_fallback': bool(explicit_parsed is None and effective_specs),
            'card_is_multi_spec': bool(card_is_multi_spec) if card_is_multi_spec is not None else False,
            'is_multi_spec': bool(effective_specs),
            'spec_name': primary.get('spec_name') if primary else None,
            'spec_value': primary.get('spec_value') if primary else None,
            'spec_name_2': (primary.get('spec_name_2') or None) if primary else None,
            'spec_value_2': (primary.get('spec_value_2') or None) if primary else None,
            **({'matched_spec': dict(matched_spec)} if matched_spec else {}),
        }

    def get_all_delivery_rules(self, user_id: int = None):
        """获取所有发货规则"""
        from utils.external_delivery import normalize_trigger_mode

        with self.lock:
            try:
                cursor = self.conn.cursor()
                if user_id is not None:
                    cursor.execute('''
                    SELECT dr.id, dr.keyword, dr.card_id, dr.delivery_count, dr.enabled,
                           dr.description, dr.delivery_times, dr.created_at, dr.updated_at,
                           c.name as card_name, c.type as card_type,
                           c.is_multi_spec, c.spec_name, c.spec_value,
                           c.spec_name_2, c.spec_value_2, dr.trigger_mode, dr.item_id,
                           dr.spec_rules_json
                    FROM delivery_rules dr
                    LEFT JOIN cards c ON dr.card_id = c.id AND c.user_id = dr.user_id
                    WHERE dr.user_id = ?
                    ORDER BY dr.created_at DESC
                    ''', (user_id,))
                else:
                    cursor.execute('''
                    SELECT dr.id, dr.keyword, dr.card_id, dr.delivery_count, dr.enabled,
                           dr.description, dr.delivery_times, dr.created_at, dr.updated_at,
                           c.name as card_name, c.type as card_type,
                           c.is_multi_spec, c.spec_name, c.spec_value,
                           c.spec_name_2, c.spec_value_2, dr.trigger_mode, dr.item_id,
                           dr.spec_rules_json
                    FROM delivery_rules dr
                    LEFT JOIN cards c ON dr.card_id = c.id
                    ORDER BY dr.created_at DESC
                    ''')

                rules = []
                for row in cursor.fetchall():
                    spec_fields = self._build_delivery_rule_spec_fields(
                        row[18], row[17], row[11], row[12], row[13], row[14], row[15]
                    )
                    rules.append({
                        'id': row[0],
                        'keyword': row[1],
                        'card_id': row[2],
                        'delivery_count': row[3],
                        'enabled': bool(row[4]),
                        'description': row[5],
                        'delivery_times': row[6],
                        'created_at': row[7],
                        'updated_at': row[8],
                        'card_name': row[9],
                        'card_type': row[10],
                        'trigger_mode': normalize_trigger_mode(row[16], default='auto'),
                        'item_id': row[17],
                        **spec_fields,
                    })

                return rules
            except Exception as e:
                logger.error(f"获取发货规则列表失败: {e}")
                return []

    def get_delivery_rules_by_keyword(self, keyword: str, user_id: int = None, only_non_multi_spec: bool = False):
        """根据关键字获取匹配的发货规则

        Args:
            keyword: 搜索关键字（商品标题）
            user_id: 用户ID，用于过滤只属于该用户的发货规则
            only_non_multi_spec: 是否仅返回普通无规格规则（同时排除规则自身带规格或旧卡券带规格）
        """
        from utils.external_delivery import normalize_trigger_mode

        if not str(keyword or '').strip():
            return []

        with self.lock:
            try:
                cursor = self.conn.cursor()
                # 使用更灵活的匹配方式：既支持商品内容包含关键字，也支持关键字包含在商品内容中
                # 排除 keyword 为空的“纯商品ID绑定”规则，避免 '%' || '' || '%' 退化为 '%%' 通配全店
                if user_id is not None:
                    cursor.execute('''
                    SELECT dr.id, dr.keyword, dr.card_id, dr.delivery_count, dr.enabled,
                           dr.description, dr.delivery_times,
                           c.name as card_name, c.type as card_type, c.api_config,
                           c.text_content, c.data_content, c.image_url, c.enabled as card_enabled, c.description as card_description,
                           c.delay_seconds as card_delay_seconds,
                           c.is_multi_spec, c.spec_name, c.spec_value, c.spec_name_2, c.spec_value_2,
                           dr.trigger_mode, dr.item_id, dr.spec_rules_json
                    FROM delivery_rules dr
                    LEFT JOIN cards c ON dr.card_id = c.id AND c.user_id = dr.user_id
                    WHERE dr.enabled = 1 AND c.enabled = 1 AND dr.user_id = ?
                    AND dr.keyword IS NOT NULL AND TRIM(dr.keyword) != ''
                    AND (? LIKE '%' || dr.keyword || '%' OR dr.keyword LIKE '%' || ? || '%')
                    ORDER BY
                        CASE
                            WHEN ? LIKE '%' || dr.keyword || '%' THEN LENGTH(dr.keyword)
                            ELSE LENGTH(dr.keyword) / 2
                        END DESC,
                        dr.id ASC
                    ''', (user_id, keyword, keyword, keyword))
                else:
                    cursor.execute('''
                    SELECT dr.id, dr.keyword, dr.card_id, dr.delivery_count, dr.enabled,
                           dr.description, dr.delivery_times,
                           c.name as card_name, c.type as card_type, c.api_config,
                           c.text_content, c.data_content, c.image_url, c.enabled as card_enabled, c.description as card_description,
                           c.delay_seconds as card_delay_seconds,
                           c.is_multi_spec, c.spec_name, c.spec_value, c.spec_name_2, c.spec_value_2,
                           dr.trigger_mode, dr.item_id, dr.spec_rules_json
                    FROM delivery_rules dr
                    LEFT JOIN cards c ON dr.card_id = c.id
                    WHERE dr.enabled = 1 AND c.enabled = 1
                    AND dr.keyword IS NOT NULL AND TRIM(dr.keyword) != ''
                    AND (? LIKE '%' || dr.keyword || '%' OR dr.keyword LIKE '%' || ? || '%')
                    ORDER BY
                        CASE
                            WHEN ? LIKE '%' || dr.keyword || '%' THEN LENGTH(dr.keyword)
                            ELSE LENGTH(dr.keyword) / 2
                        END DESC,
                        dr.id ASC
                    ''', (keyword, keyword, keyword))

                rules = []
                for row in cursor.fetchall():
                    spec_fields = self._build_delivery_rule_spec_fields(
                        row[23], row[22], row[16], row[17], row[18], row[19], row[20]
                    )
                    if only_non_multi_spec and spec_fields['has_spec_rules']:
                        continue

                    api_config = self._parse_and_decrypt_api_config(row[9])

                    rules.append({
                        'id': row[0],
                        'keyword': row[1],
                        'card_id': row[2],
                        'delivery_count': row[3],
                        'enabled': bool(row[4]),
                        'description': row[5],
                        'delivery_times': row[6],
                        'card_name': row[7],
                        'card_type': row[8],
                        'api_config': api_config,
                        'text_content': row[10],
                        'data_content': row[11],
                        'image_url': row[12],
                        'card_enabled': bool(row[13]),
                        'card_description': row[14],
                        'card_delay_seconds': row[15] or 0,
                        'trigger_mode': normalize_trigger_mode(row[21], default='auto'),
                        'item_id': row[22],
                        **spec_fields,
                    })

                return rules
            except Exception as e:
                logger.error(f"根据关键字获取发货规则失败: {e}")
                return []

    def get_delivery_rules_by_item_id(self, item_id: str, user_id: int = None, only_non_multi_spec: bool = False):
        """根据商品ID精确匹配发货规则（规则显式绑定 item_id 时优先走这里，避免标题+详情模糊匹配二义性）

        item_id 字段为换行分隔的多个商品ID，命中其中任意一个即视为匹配。
        """
        from utils.external_delivery import normalize_trigger_mode

        if not item_id:
            return []
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if user_id is not None:
                    self._execute_sql(cursor, '''
                    SELECT dr.id, dr.keyword, dr.card_id, dr.delivery_count, dr.enabled,
                           dr.description, dr.delivery_times,
                           c.name as card_name, c.type as card_type, c.api_config,
                           c.text_content, c.data_content, c.image_url, c.enabled as card_enabled, c.description as card_description,
                           c.delay_seconds as card_delay_seconds,
                           c.is_multi_spec, c.spec_name, c.spec_value, c.spec_name_2, c.spec_value_2,
                           dr.trigger_mode, dr.item_id, dr.spec_rules_json
                    FROM delivery_rules dr
                    LEFT JOIN cards c ON dr.card_id = c.id AND c.user_id = dr.user_id
                    WHERE dr.enabled = 1 AND c.enabled = 1 AND dr.user_id = ?
                    AND dr.item_id IS NOT NULL AND TRIM(dr.item_id) != ''
                    ORDER BY dr.id ASC
                    ''', (user_id,))
                else:
                    self._execute_sql(cursor, '''
                    SELECT dr.id, dr.keyword, dr.card_id, dr.delivery_count, dr.enabled,
                           dr.description, dr.delivery_times,
                           c.name as card_name, c.type as card_type, c.api_config,
                           c.text_content, c.data_content, c.image_url, c.enabled as card_enabled, c.description as card_description,
                           c.delay_seconds as card_delay_seconds,
                           c.is_multi_spec, c.spec_name, c.spec_value, c.spec_name_2, c.spec_value_2,
                           dr.trigger_mode, dr.item_id, dr.spec_rules_json
                    FROM delivery_rules dr
                    LEFT JOIN cards c ON dr.card_id = c.id
                    WHERE dr.enabled = 1 AND c.enabled = 1
                    AND dr.item_id IS NOT NULL AND TRIM(dr.item_id) != ''
                    ORDER BY dr.id ASC
                    ''')

                target = str(item_id).strip()
                rules = []
                for row in cursor.fetchall():
                    bound_ids = {x.strip() for x in str(row[22] or '').splitlines() if x.strip()}
                    if target not in bound_ids:
                        continue
                    spec_fields = self._build_delivery_rule_spec_fields(
                        row[23], row[22], row[16], row[17], row[18], row[19], row[20]
                    )
                    if only_non_multi_spec and spec_fields['has_spec_rules']:
                        continue
                    api_config = self._parse_and_decrypt_api_config(row[9])
                    rules.append({
                        'id': row[0],
                        'keyword': row[1],
                        'card_id': row[2],
                        'delivery_count': row[3],
                        'enabled': bool(row[4]),
                        'description': row[5],
                        'delivery_times': row[6],
                        'card_name': row[7],
                        'card_type': row[8],
                        'api_config': api_config,
                        'text_content': row[10],
                        'data_content': row[11],
                        'image_url': row[12],
                        'card_enabled': bool(row[13]),
                        'card_description': row[14],
                        'card_delay_seconds': row[15] or 0,
                        'trigger_mode': normalize_trigger_mode(row[21], default='auto'),
                        'item_id': row[22],
                        **spec_fields,
                    })
                return rules
            except Exception as e:
                logger.error(f"根据商品ID获取发货规则失败: {e}")
                return []

    def get_delivery_rules_by_item_id_and_spec(
        self,
        item_id: str,
        spec_name: str = None,
        spec_value: str = None,
        spec_name_2: str = None,
        spec_value_2: str = None,
        user_id: int = None,
        expected_mode: str = None,
    ):
        """P1 精确匹配：根据商品ID与规格信息获取匹配的发货规则（支持规则自身 spec_rules 与旧卡券规格兼容）。"""
        from utils.delivery_spec import find_matching_spec_entry, resolve_effective_spec_rules, split_bound_item_ids
        from utils.external_delivery import normalize_trigger_mode

        target_item_id = str(item_id or '').strip()
        if not target_item_id or not str(spec_name or '').strip() or not str(spec_value or '').strip():
            return []

        with self.lock:
            try:
                cursor = self.conn.cursor()
                if user_id is not None:
                    self._execute_sql(cursor, '''
                    SELECT dr.id, dr.keyword, dr.card_id, dr.delivery_count, dr.enabled,
                           dr.description, dr.delivery_times,
                           c.name as card_name, c.type as card_type, c.api_config,
                           c.text_content, c.data_content, c.image_url, c.enabled as card_enabled, c.description as card_description,
                           c.delay_seconds as card_delay_seconds,
                           c.is_multi_spec, c.spec_name, c.spec_value, c.spec_name_2, c.spec_value_2,
                           dr.trigger_mode, dr.item_id, dr.spec_rules_json
                    FROM delivery_rules dr
                    LEFT JOIN cards c ON dr.card_id = c.id AND c.user_id = dr.user_id
                    WHERE dr.enabled = 1 AND c.enabled = 1 AND dr.user_id = ?
                    ORDER BY dr.id ASC
                    ''', (user_id,))
                else:
                    self._execute_sql(cursor, '''
                    SELECT dr.id, dr.keyword, dr.card_id, dr.delivery_count, dr.enabled,
                           dr.description, dr.delivery_times,
                           c.name as card_name, c.type as card_type, c.api_config,
                           c.text_content, c.data_content, c.image_url, c.enabled as card_enabled, c.description as card_description,
                           c.delay_seconds as card_delay_seconds,
                           c.is_multi_spec, c.spec_name, c.spec_value, c.spec_name_2, c.spec_value_2,
                           dr.trigger_mode, dr.item_id, dr.spec_rules_json
                    FROM delivery_rules dr
                    LEFT JOIN cards c ON dr.card_id = c.id
                    WHERE dr.enabled = 1 AND c.enabled = 1
                    ORDER BY dr.id ASC
                    ''')

                rules = []
                for row in cursor.fetchall():
                    bound_ids = split_bound_item_ids(row[22])
                    effective_specs = resolve_effective_spec_rules(
                        row[23],
                        bound_item_id=row[22],
                        legacy_card_is_multi_spec=row[16],
                        legacy_spec_name=row[17],
                        legacy_spec_value=row[18],
                        legacy_spec_name_2=row[19],
                        legacy_spec_value_2=row[20],
                    )
                    if not effective_specs:
                        continue
                    matched = find_matching_spec_entry(
                        effective_specs,
                        spec_name=spec_name,
                        spec_value=spec_value,
                        spec_name_2=spec_name_2,
                        spec_value_2=spec_value_2,
                        expected_mode=expected_mode,
                        target_item_id=target_item_id,
                        bound_item_ids=bound_ids,
                    )
                    if not matched:
                        continue

                    api_config = self._parse_and_decrypt_api_config(row[9])

                    spec_fields = self._build_delivery_rule_spec_fields(
                        row[23], row[22], row[16], row[17], row[18], row[19], row[20],
                        matched_spec=matched,
                    )
                    rules.append({
                        'id': row[0],
                        'keyword': row[1],
                        'card_id': row[2],
                        'delivery_count': row[3],
                        'enabled': bool(row[4]),
                        'description': row[5],
                        'delivery_times': row[6] or 0,
                        'card_name': row[7],
                        'card_type': row[8],
                        'api_config': api_config,
                        'text_content': row[10],
                        'data_content': row[11],
                        'image_url': row[12],
                        'card_enabled': bool(row[13]),
                        'card_description': row[14],
                        'card_delay_seconds': row[15] or 0,
                        'trigger_mode': normalize_trigger_mode(row[21], default='auto'),
                        'item_id': row[22],
                        **spec_fields,
                    })
                return rules
            except Exception as e:
                logger.error(f"根据商品ID和规格获取发货规则失败: {e}")
                return []

    def get_delivery_rule_by_id(self, rule_id: int, user_id: int = None):
        """根据ID获取发货规则（支持用户隔离）"""
        from utils.external_delivery import normalize_trigger_mode

        with self.lock:
            try:
                cursor = self.conn.cursor()
                if user_id is not None:
                    self._execute_sql(cursor, '''
                    SELECT dr.id, dr.keyword, dr.card_id, dr.delivery_count, dr.enabled,
                           dr.description, dr.delivery_times, dr.created_at, dr.updated_at,
                           c.name as card_name, c.type as card_type,
                           c.is_multi_spec, c.spec_name, c.spec_value,
                           c.spec_name_2, c.spec_value_2, dr.trigger_mode, dr.item_id,
                           dr.spec_rules_json
                    FROM delivery_rules dr
                    LEFT JOIN cards c ON dr.card_id = c.id AND c.user_id = dr.user_id
                    WHERE dr.id = ? AND dr.user_id = ?
                    ''', (rule_id, user_id))
                else:
                    self._execute_sql(cursor, '''
                    SELECT dr.id, dr.keyword, dr.card_id, dr.delivery_count, dr.enabled,
                           dr.description, dr.delivery_times, dr.created_at, dr.updated_at,
                           c.name as card_name, c.type as card_type,
                           c.is_multi_spec, c.spec_name, c.spec_value,
                           c.spec_name_2, c.spec_value_2, dr.trigger_mode, dr.item_id,
                           dr.spec_rules_json
                    FROM delivery_rules dr
                    LEFT JOIN cards c ON dr.card_id = c.id
                    WHERE dr.id = ?
                    ''', (rule_id,))

                row = cursor.fetchone()
                if row:
                    spec_fields = self._build_delivery_rule_spec_fields(
                        row[18], row[17], row[11], row[12], row[13], row[14], row[15]
                    )
                    return {
                        'id': row[0],
                        'keyword': row[1],
                        'card_id': row[2],
                        'delivery_count': row[3],
                        'enabled': bool(row[4]),
                        'description': row[5],
                        'delivery_times': row[6],
                        'created_at': row[7],
                        'updated_at': row[8],
                        'card_name': row[9],
                        'card_type': row[10],
                        'trigger_mode': normalize_trigger_mode(row[16], default='auto'),
                        'item_id': row[17],
                        **spec_fields,
                    }
                return None
            except Exception as e:
                logger.error(f"获取发货规则失败: {e}")
                return None

    def update_delivery_rule(self, rule_id: int, keyword: str = None, card_id: int = None,
                           delivery_count: int = None, enabled: bool = None,
                           description: str = None, user_id: int = None,
                           trigger_mode: str = None, item_id: str = None, spec_rules=None):
        """更新发货规则（支持用户隔离；item_id 为换行分隔的多个商品ID；spec_rules 为可选规格列表）"""
        from utils.delivery_spec import serialize_spec_rules
        from utils.external_delivery import normalize_trigger_mode

        normalized_trigger_mode = (
            normalize_trigger_mode(trigger_mode, default='auto', strict=True)
            if trigger_mode is not None else None
        )
        serialized_spec_rules = serialize_spec_rules(spec_rules, strict=True) if spec_rules is not None else None
        with self.lock:
            try:
                cursor = self.conn.cursor()

                if user_id is not None and card_id is not None:
                    self._execute_sql(cursor, '''
                    SELECT 1 FROM cards WHERE id = ? AND user_id = ?
                    ''', (card_id, user_id))
                    if not cursor.fetchone():
                        raise ValueError(f"卡券不存在或无权限访问: {card_id}")

                # 构建更新语句
                update_fields = []
                params = []

                if keyword is not None:
                    update_fields.append("keyword = ?")
                    params.append(str(keyword).strip())
                if card_id is not None:
                    update_fields.append("card_id = ?")
                    params.append(card_id)
                if delivery_count is not None:
                    update_fields.append("delivery_count = ?")
                    params.append(delivery_count)
                if enabled is not None:
                    update_fields.append("enabled = ?")
                    params.append(enabled)
                if normalized_trigger_mode is not None:
                    update_fields.append("trigger_mode = ?")
                    params.append(normalized_trigger_mode)
                if description is not None:
                    update_fields.append("description = ?")
                    params.append(description)
                if item_id is not None:
                    update_fields.append("item_id = ?")
                    params.append(self._normalize_delivery_rule_item_ids(item_id))
                if serialized_spec_rules is not None:
                    update_fields.append("spec_rules_json = ?")
                    params.append(serialized_spec_rules)

                if not update_fields:
                    return True  # 没有需要更新的字段

                update_fields.append("updated_at = CURRENT_TIMESTAMP")
                params.append(rule_id)

                if user_id is not None:
                    params.append(user_id)
                    sql = f"UPDATE delivery_rules SET {', '.join(update_fields)} WHERE id = ? AND user_id = ?"
                else:
                    sql = f"UPDATE delivery_rules SET {', '.join(update_fields)} WHERE id = ?"

                self._execute_sql(cursor, sql, params)

                if cursor.rowcount > 0:
                    self.conn.commit()
                    logger.info(f"更新发货规则成功: ID {rule_id}")
                    return True
                else:
                    return False  # 没有找到对应的记录

            except Exception as e:
                logger.error(f"更新发货规则失败: {e}")
                self.conn.rollback()
                raise

    def increment_delivery_times(self, rule_id: int):
        """增加发货次数（同时更新今日发货次数）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                today = datetime.now().strftime('%Y-%m-%d')

                # 先查询当前规则的最后发货日期
                cursor.execute('SELECT last_delivery_date FROM delivery_rules WHERE id = ?', (rule_id,))
                row = cursor.fetchone()
                last_date = row[0] if row else None

                if last_date == today:
                    # 今天已有发货记录，增加今日发货次数
                    cursor.execute('''
                    UPDATE delivery_rules
                    SET delivery_times = delivery_times + 1,
                        today_delivery_times = today_delivery_times + 1,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    ''', (rule_id,))
                else:
                    # 新的一天，重置今日发货次数为1
                    cursor.execute('''
                    UPDATE delivery_rules
                    SET delivery_times = delivery_times + 1,
                        last_delivery_date = ?,
                        today_delivery_times = 1,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    ''', (today, rule_id))

                self.conn.commit()
                logger.debug(f"发货规则 {rule_id} 发货次数已增加")
            except Exception as e:
                logger.error(f"更新发货次数失败: {e}")

    def get_today_delivery_count(self, user_id: int = None):
        """获取今日发货总数"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                today = datetime.now().strftime('%Y-%m-%d')

                if user_id is not None:
                    cursor.execute('''
                    SELECT COALESCE(SUM(today_delivery_times), 0)
                    FROM delivery_rules
                    WHERE last_delivery_date = ? AND user_id = ?
                    ''', (today, user_id))
                else:
                    cursor.execute('''
                    SELECT COALESCE(SUM(today_delivery_times), 0)
                    FROM delivery_rules
                    WHERE last_delivery_date = ?
                    ''', (today,))

                row = cursor.fetchone()
                return row[0] if row else 0
            except Exception as e:
                logger.error(f"获取今日发货统计失败: {e}")
                return 0

    def create_delivery_log(self, user_id: int = None, cookie_id: str = None, order_id: str = None,
                            item_id: str = None, buyer_id: str = None, buyer_nick: str = None,
                            rule_id: int = None, rule_keyword: str = None, card_type: str = None,
                            match_mode: str = None, channel: str = 'auto', status: str = 'failed',
                            reason: str = None):
        """记录一次真实发货尝试日志（成功/失败）。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                INSERT INTO delivery_logs (
                    user_id, cookie_id, order_id, item_id, buyer_id, buyer_nick,
                    rule_id, rule_keyword, card_type, match_mode, channel, status, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    user_id if user_id is not None else 1,
                    cookie_id,
                    order_id,
                    item_id,
                    buyer_id,
                    buyer_nick,
                    rule_id,
                    rule_keyword,
                    card_type,
                    match_mode,
                    (channel or 'auto'),
                    (status or 'failed'),
                    reason
                ))
                self.conn.commit()
                return cursor.lastrowid
            except Exception as e:
                logger.error(f"记录发货日志失败: {e}")
                self.conn.rollback()
                return None

    def upsert_delivery_finalization_state(self, order_id: str, unit_index: int = 1, cookie_id: str = None,
                                           item_id: str = None, buyer_id: str = None, channel: str = 'auto',
                                           status: str = 'sent', delivery_meta: Dict[str, Any] = None,
                                           last_error: str = None):
        """记录发货消息已发送但仍需 finalize 的状态。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                delivery_meta_json = json.dumps(delivery_meta or {}, ensure_ascii=False)
                sent_at_value = 'CURRENT_TIMESTAMP' if status == 'sent' else 'sent_at'
                finalized_at_value = 'CURRENT_TIMESTAMP' if status == 'finalized' else 'NULL'

                self._execute_sql(cursor, f'''
                INSERT INTO delivery_finalization_states (
                    order_id, unit_index, cookie_id, item_id, buyer_id, channel, status, delivery_meta, last_error, sent_at, finalized_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, {finalized_at_value})
                ON CONFLICT(order_id, unit_index) DO UPDATE SET
                    cookie_id = excluded.cookie_id,
                    item_id = excluded.item_id,
                    buyer_id = excluded.buyer_id,
                    channel = excluded.channel,
                    status = excluded.status,
                    delivery_meta = excluded.delivery_meta,
                    last_error = excluded.last_error,
                    sent_at = CASE WHEN excluded.status = 'sent' THEN CURRENT_TIMESTAMP ELSE delivery_finalization_states.sent_at END,
                    finalized_at = CASE WHEN excluded.status = 'finalized' THEN CURRENT_TIMESTAMP ELSE delivery_finalization_states.finalized_at END,
                    updated_at = CURRENT_TIMESTAMP
                ''', (order_id, unit_index, cookie_id, item_id, buyer_id, channel, status, delivery_meta_json, last_error))
                self.conn.commit()
                return True
            except Exception as e:
                logger.error(f"更新发货 finalize 状态失败: {e}")
                self.conn.rollback()
                return False

    def get_delivery_finalization_state(self, order_id: str, unit_index: int = 1):
        """获取订单某个发货单元的 finalize 状态。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, '''
                SELECT order_id, unit_index, cookie_id, item_id, buyer_id, channel, status,
                       delivery_meta, last_error, sent_at, finalized_at, created_at, updated_at
                FROM delivery_finalization_states
                WHERE order_id = ? AND unit_index = ?
                ''', (order_id, unit_index))
                row = cursor.fetchone()
                if not row:
                    return None

                return {
                    'order_id': row[0],
                    'unit_index': row[1],
                    'cookie_id': row[2],
                    'item_id': row[3],
                    'buyer_id': row[4],
                    'channel': row[5],
                    'status': row[6],
                    'delivery_meta': json.loads(row[7] or '{}'),
                    'last_error': row[8],
                    'sent_at': row[9],
                    'finalized_at': row[10],
                    'created_at': row[11],
                    'updated_at': row[12],
                }
            except Exception as e:
                logger.error(f"获取发货 finalize 状态失败: {e}")
                return None

    def get_delivery_finalization_states(self, order_id: str):
        """获取订单全部发货单元的 finalize 状态。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, '''
                SELECT order_id, unit_index, cookie_id, item_id, buyer_id, channel, status,
                       delivery_meta, last_error, sent_at, finalized_at, created_at, updated_at
                FROM delivery_finalization_states
                WHERE order_id = ?
                ORDER BY unit_index ASC
                ''', (order_id,))

                states = []
                for row in cursor.fetchall():
                    states.append({
                        'order_id': row[0],
                        'unit_index': row[1],
                        'cookie_id': row[2],
                        'item_id': row[3],
                        'buyer_id': row[4],
                        'channel': row[5],
                        'status': row[6],
                        'delivery_meta': json.loads(row[7] or '{}'),
                        'last_error': row[8],
                        'sent_at': row[9],
                        'finalized_at': row[10],
                        'created_at': row[11],
                        'updated_at': row[12],
                    })
                return states
            except Exception as e:
                logger.error(f"获取订单全部发货 finalize 状态失败: {e}")
                return []

    def get_pending_platform_confirm_states(self, cookie_id: str = None, order_id: str = None, limit: int = 100):
        """获取“卡券已发出但平台确认失败，等待补确认”的发货单元。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                safe_limit = max(1, min(int(limit or 100), 500))
                conditions = ["status = 'sent'"]
                params = []

                if cookie_id:
                    conditions.append("cookie_id = ?")
                    params.append(cookie_id)
                if order_id:
                    conditions.append("order_id = ?")
                    params.append(order_id)

                conditions.append("""
                (
                    COALESCE(last_error, '') LIKE '%平台确认发货失败%'
                    OR COALESCE(last_error, '') LIKE '%自动确认发货失败%'
                    OR COALESCE(delivery_meta, '') LIKE '%"pending_platform_confirm"%'
                    OR COALESCE(delivery_meta, '') LIKE '%"platform_confirm_status": "failed"%'
                    OR COALESCE(delivery_meta, '') LIKE '%"confirm_retry_required"%'
                )
                """)

                params.append(safe_limit)
                self._execute_sql(cursor, f'''
                SELECT order_id, unit_index, cookie_id, item_id, buyer_id, channel, status,
                       delivery_meta, last_error, sent_at, finalized_at, created_at, updated_at
                FROM delivery_finalization_states
                WHERE {' AND '.join(conditions)}
                ORDER BY datetime(updated_at) ASC, id ASC
                LIMIT ?
                ''', tuple(params))

                states = []
                for row in cursor.fetchall():
                    try:
                        delivery_meta = json.loads(row[7] or '{}')
                    except Exception:
                        delivery_meta = {}
                    states.append({
                        'order_id': row[0],
                        'unit_index': row[1],
                        'cookie_id': row[2],
                        'item_id': row[3],
                        'buyer_id': row[4],
                        'channel': row[5],
                        'status': row[6],
                        'delivery_meta': delivery_meta,
                        'last_error': row[8],
                        'sent_at': row[9],
                        'finalized_at': row[10],
                        'created_at': row[11],
                        'updated_at': row[12],
                    })
                return states
            except Exception as e:
                logger.error(f"获取待补确认发货单元失败: {e}")
                return []

    def get_delivery_progress_summary(self, order_id: str, expected_quantity: int = 1):
        """汇总订单的多数量发货进度。"""
        try:
            expected = max(1, int(expected_quantity or 1))
        except (TypeError, ValueError):
            expected = 1

        states = self.get_delivery_finalization_states(order_id)
        state_by_unit = {}
        for state in states:
            try:
                unit_index = max(1, int(state.get('unit_index') or 1))
            except (TypeError, ValueError):
                unit_index = 1
            state_by_unit[unit_index] = state

        finalized_unit_indexes = []
        pending_finalize_unit_indexes = []
        remaining_unit_indexes = []

        for unit_index in range(1, expected + 1):
            status = (state_by_unit.get(unit_index) or {}).get('status')
            if status == 'finalized':
                finalized_unit_indexes.append(unit_index)
            elif status == 'sent':
                pending_finalize_unit_indexes.append(unit_index)
            else:
                remaining_unit_indexes.append(unit_index)

        if pending_finalize_unit_indexes:
            aggregate_status = 'partial_pending_finalize'
        elif len(finalized_unit_indexes) >= expected:
            aggregate_status = 'shipped'
        elif finalized_unit_indexes:
            aggregate_status = 'partial_success'
        else:
            aggregate_status = 'pending_ship'

        return {
            'order_id': order_id,
            'expected_quantity': expected,
            'state_count': len(states),
            'finalized_count': len(finalized_unit_indexes),
            'pending_finalize_count': len(pending_finalize_unit_indexes),
            'remaining_count': len(remaining_unit_indexes),
            'finalized_unit_indexes': finalized_unit_indexes,
            'pending_finalize_unit_indexes': pending_finalize_unit_indexes,
            'remaining_unit_indexes': remaining_unit_indexes,
            'aggregate_status': aggregate_status,
            'states': states,
        }

    def get_recent_delivery_logs(self, user_id: int, limit: int = 20):
        """获取最近发货日志（按用户隔离）。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                safe_limit = max(1, min(int(limit), 200))
                cursor.execute('''
                SELECT dl.id, dl.user_id, dl.cookie_id, dl.order_id, dl.item_id, dl.buyer_id, dl.buyer_nick,
                       dl.rule_id, dl.rule_keyword, dl.card_type, dl.match_mode, dl.channel, dl.status,
                       dl.reason, dl.created_at,
                       c.name AS card_name, dr.description AS rule_description, dr.item_id AS rule_item_id
                FROM delivery_logs dl
                LEFT JOIN delivery_rules dr ON dl.rule_id = dr.id AND dr.user_id = dl.user_id
                LEFT JOIN cards c ON dr.card_id = c.id AND c.user_id = dl.user_id
                WHERE dl.user_id = ?
                ORDER BY datetime(dl.created_at) DESC, dl.id DESC
                LIMIT ?
                ''', (user_id, safe_limit))

                logs = []
                for row in cursor.fetchall():
                    logs.append({
                        'id': row[0],
                        'user_id': row[1],
                        'cookie_id': row[2],
                        'order_id': row[3],
                        'item_id': row[4],
                        'buyer_id': row[5],
                        'buyer_nick': row[6],
                        'rule_id': row[7],
                        'rule_keyword': row[8],
                        'card_type': row[9],
                        'match_mode': row[10],
                        'channel': row[11],
                        'status': row[12],
                        'reason': row[13],
                        'created_at': row[14],
                        'card_name': row[15],
                        'rule_description': row[16],
                        'rule_item_id': row[17],
                    })
                return logs
            except Exception as e:
                logger.error(f"获取最近发货日志失败: {e}")
                return []

    def get_delivery_rules_by_keyword_and_spec(self, keyword: str, spec_name: str = None, spec_value: str = None,
                                               spec_name_2: str = None, spec_value_2: str = None, user_id: int = None,
                                               expected_mode: str = None):
        """P2 关键字+规格匹配：根据关键字和规格信息获取匹配的发货规则（兼容规则 spec_rules 与旧卡券规格）"""
        from utils.delivery_spec import find_matching_spec_entry, normalize_spec_text, resolve_effective_spec_rules
        from utils.external_delivery import normalize_trigger_mode

        if not str(keyword or '').strip():
            return []

        normalized_spec_name = normalize_spec_text(spec_name)
        normalized_spec_value = normalize_spec_text(spec_value)
        normalized_spec_name_2 = normalize_spec_text(spec_name_2)
        normalized_spec_value_2 = normalize_spec_text(spec_value_2)

        if not normalized_spec_name or not normalized_spec_value:
            logger.info(f"规格参数不完整，跳过规格匹配: {keyword}")
            return []

        if expected_mode is None:
            expected_mode = 'two_spec' if (normalized_spec_name_2 and normalized_spec_value_2) else 'one_spec'

        if expected_mode not in {'one_spec', 'two_spec'}:
            logger.warning(f"未知的规格匹配模式: {expected_mode}")
            return []

        if expected_mode == 'two_spec' and not (normalized_spec_name_2 and normalized_spec_value_2):
            logger.info(f"期望两组规格匹配但订单规格不完整: {keyword}")
            return []

        with self.lock:
            try:
                cursor = self.conn.cursor()
                user_filter = "AND dr.user_id = ? AND c.user_id = dr.user_id" if user_id is not None else ""
                sql = f'''
                SELECT dr.id, dr.keyword, dr.card_id, dr.delivery_count, dr.enabled,
                       dr.description, dr.delivery_times,
                       c.name as card_name, c.type as card_type, c.api_config,
                       c.text_content, c.data_content, c.image_url, c.enabled as card_enabled,
                       c.description as card_description, c.delay_seconds as card_delay_seconds,
                       c.is_multi_spec, c.spec_name, c.spec_value, c.spec_name_2, c.spec_value_2,
                       dr.trigger_mode, dr.item_id, dr.spec_rules_json
                FROM delivery_rules dr
                LEFT JOIN cards c ON dr.card_id = c.id
                WHERE dr.enabled = 1 AND c.enabled = 1 {user_filter}
                AND dr.keyword IS NOT NULL AND TRIM(dr.keyword) != ''
                AND (? LIKE '%' || dr.keyword || '%' OR dr.keyword LIKE '%' || ? || '%')
                ORDER BY
                    CASE
                        WHEN ? LIKE '%' || dr.keyword || '%' THEN LENGTH(dr.keyword)
                        ELSE LENGTH(dr.keyword) / 2
                    END DESC,
                    dr.delivery_times ASC
                '''
                params = [user_id, keyword, keyword, keyword] if user_id is not None else [keyword, keyword, keyword]
                cursor.execute(sql, params)

                rules = []
                for row in cursor.fetchall():
                    effective_specs = resolve_effective_spec_rules(
                        row[23],
                        bound_item_id=row[22],
                        legacy_card_is_multi_spec=row[16],
                        legacy_spec_name=row[17],
                        legacy_spec_value=row[18],
                        legacy_spec_name_2=row[19],
                        legacy_spec_value_2=row[20],
                    )
                    if not effective_specs:
                        continue
                    matched = find_matching_spec_entry(
                        effective_specs,
                        spec_name=spec_name,
                        spec_value=spec_value,
                        spec_name_2=spec_name_2,
                        spec_value_2=spec_value_2,
                        expected_mode=expected_mode,
                        target_item_id=None,
                    )
                    if not matched:
                        continue

                    api_config = self._parse_and_decrypt_api_config(row[9])

                    spec_fields = self._build_delivery_rule_spec_fields(
                        row[23], row[22], row[16], row[17], row[18], row[19], row[20],
                        matched_spec=matched,
                    )
                    rules.append({
                        'id': row[0],
                        'keyword': row[1],
                        'card_id': row[2],
                        'delivery_count': row[3],
                        'enabled': bool(row[4]),
                        'description': row[5],
                        'delivery_times': row[6] or 0,
                        'card_name': row[7],
                        'card_type': row[8],
                        'api_config': api_config,
                        'text_content': row[10],
                        'data_content': row[11],
                        'image_url': row[12],
                        'card_enabled': bool(row[13]),
                        'card_description': row[14],
                        'card_delay_seconds': row[15] or 0,
                        'trigger_mode': normalize_trigger_mode(row[21], default='auto'),
                        'item_id': row[22],
                        **spec_fields,
                    })

                if rules:
                    if expected_mode == 'two_spec':
                        logger.info(f"找到两组规格匹配规则: {keyword} - {spec_name}:{spec_value}, {spec_name_2}:{spec_value_2}")
                    else:
                        logger.info(f"找到一组规格匹配规则: {keyword} - {spec_name}:{spec_value}")
                else:
                    if expected_mode == 'two_spec':
                        logger.info(f"未找到两组规格匹配规则: {keyword}")
                    else:
                        logger.info(f"未找到一组规格匹配规则: {keyword}")

                return rules

            except Exception as e:
                logger.error(f"获取发货规则失败: {e}")
                return []

    def delete_card(self, card_id: int, user_id: int = None):
        """删除卡券（支持用户隔离）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if user_id is not None:
                    self._execute_sql(cursor, "DELETE FROM cards WHERE id = ? AND user_id = ?", (card_id, user_id))
                else:
                    self._execute_sql(cursor, "DELETE FROM cards WHERE id = ?", (card_id,))

                if cursor.rowcount > 0:
                    self.conn.commit()
                    logger.info(f"删除卡券成功: ID {card_id} (用户ID: {user_id})")
                    return True
                else:
                    return False  # 没有找到对应的记录

            except Exception as e:
                logger.error(f"删除卡券失败: {e}")
                self.conn.rollback()
                raise

    def delete_delivery_rule(self, rule_id: int, user_id: int = None):
        """删除发货规则（支持用户隔离）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if user_id is not None:
                    self._execute_sql(cursor, "DELETE FROM delivery_rules WHERE id = ? AND user_id = ?", (rule_id, user_id))
                else:
                    self._execute_sql(cursor, "DELETE FROM delivery_rules WHERE id = ?", (rule_id,))

                if cursor.rowcount > 0:
                    self.conn.commit()
                    logger.info(f"删除发货规则成功: ID {rule_id} (用户ID: {user_id})")
                    return True
                else:
                    return False  # 没有找到对应的记录

            except Exception as e:
                logger.error(f"删除发货规则失败: {e}")
                self.conn.rollback()
                raise

    # ==================== 独立外部授权 API Token 方法 ====================

    def create_external_api_token(self, user_id: int, name: str, scopes=None):
        """创建持久化外部授权 API Token（数据库仅存 SHA-256 哈希，明文仅本次返回）。"""
        from utils.external_delivery import generate_external_api_token, normalize_external_token_scopes

        clean_name = str(name or '').strip()
        if not clean_name:
            raise ValueError("Token 名称不能为空")
        if len(clean_name) > 80:
            raise ValueError("Token 名称长度不能超过 80 个字符")

        normalized_scopes = normalize_external_token_scopes(scopes)
        scopes_str = ','.join(normalized_scopes)
        raw_token, token_prefix, token_hash = generate_external_api_token()

        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, '''
                INSERT INTO external_api_tokens (user_id, name, token_prefix, token_hash, scopes, status)
                VALUES (?, ?, ?, ?, ?, 'active')
                ''', (user_id, clean_name, token_prefix, token_hash, scopes_str))
                self.conn.commit()
                token_id = cursor.lastrowid
                self._execute_sql(cursor, '''
                SELECT id, user_id, name, token_prefix, scopes, status, last_used_at, last_used_ip, created_at, revoked_at
                FROM external_api_tokens
                WHERE id = ?
                ''', (token_id,))
                row = cursor.fetchone()
                logger.info(f"创建外部 API Token 成功: user_id={user_id}, token_id={token_id}, prefix={token_prefix}, scopes={scopes_str}")
                return {
                    'id': row[0],
                    'user_id': row[1],
                    'name': row[2],
                    'token_prefix': row[3],
                    'scopes': [s for s in str(row[4] or '').split(',') if s],
                    'status': row[5],
                    'last_used_at': row[6],
                    'last_used_ip': row[7],
                    'created_at': row[8],
                    'revoked_at': row[9],
                    'token': raw_token,
                }
            except Exception as e:
                logger.error(f"创建外部 API Token 失败: {e}")
                self.conn.rollback()
                raise

    def list_external_api_tokens(self, user_id: int):
        """列出用户的外部授权 API Token（不返回明文与哈希）。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, '''
                SELECT id, user_id, name, token_prefix, scopes, status, last_used_at, last_used_ip, created_at, revoked_at
                FROM external_api_tokens
                WHERE user_id = ?
                ORDER BY CASE WHEN status = 'active' THEN 0 ELSE 1 END, id DESC
                ''', (user_id,))
                tokens = []
                for row in cursor.fetchall():
                    tokens.append({
                        'id': row[0],
                        'user_id': row[1],
                        'name': row[2],
                        'token_prefix': row[3],
                        'scopes': [s for s in str(row[4] or '').split(',') if s],
                        'status': row[5],
                        'last_used_at': row[6],
                        'last_used_ip': row[7],
                        'created_at': row[8],
                        'revoked_at': row[9],
                    })
                return tokens
            except Exception as e:
                logger.error(f"获取外部 API Token 列表失败: {e}")
                return []

    def verify_external_api_token(self, raw_token: str, client_ip: str = None):
        """验证外部 API Token，有效时返回绑定用户与最小权限信息。"""
        from utils.external_delivery import EXTERNAL_TOKEN_PREFIX, hash_external_api_token

        token_str = str(raw_token or '').strip()
        if not token_str or not token_str.startswith(EXTERNAL_TOKEN_PREFIX):
            return None
        token_hash = hash_external_api_token(token_str)

        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, '''
                SELECT t.id, t.user_id, t.name, t.token_prefix, t.scopes, t.status, u.username, u.is_active
                FROM external_api_tokens t
                INNER JOIN users u ON u.id = t.user_id
                WHERE t.token_hash = ?
                LIMIT 1
                ''', (token_hash,))
                row = cursor.fetchone()
                if not row:
                    return None
                if row[5] != 'active' or not bool(row[7]):
                    return None

                self._execute_sql(cursor, '''
                UPDATE external_api_tokens
                SET last_used_at = CURRENT_TIMESTAMP,
                    last_used_ip = COALESCE(?, last_used_ip)
                WHERE id = ?
                ''', (str(client_ip)[:64] if client_ip else None, row[0]))
                self.conn.commit()
                return {
                    'token_id': row[0],
                    'user_id': row[1],
                    'name': row[2],
                    'token_prefix': row[3],
                    'scopes': [s for s in str(row[4] or '').split(',') if s],
                    'status': row[5],
                    'username': row[6],
                }
            except Exception as e:
                logger.error(f"验证外部 API Token 失败: {e}")
                return None

    def revoke_external_api_token(self, token_id: int, user_id: int) -> bool:
        """吊销指定外部 API Token（立即失效）。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, '''
                UPDATE external_api_tokens
                SET status = 'revoked',
                    revoked_at = COALESCE(revoked_at, CURRENT_TIMESTAMP)
                WHERE id = ? AND user_id = ?
                ''', (token_id, user_id))
                if cursor.rowcount > 0:
                    self.conn.commit()
                    logger.info(f"已吊销外部 API Token: token_id={token_id}, user_id={user_id}")
                    return True
                return False
            except Exception as e:
                logger.error(f"吊销外部 API Token 失败: {e}")
                self.conn.rollback()
                raise

    def delete_external_api_token(self, token_id: int, user_id: int) -> bool:
        """删除指定外部 API Token 记录。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, '''
                DELETE FROM external_api_tokens
                WHERE id = ? AND user_id = ?
                ''', (token_id, user_id))
                if cursor.rowcount > 0:
                    self.conn.commit()
                    logger.info(f"已删除外部 API Token: token_id={token_id}, user_id={user_id}")
                    return True
                return False
            except Exception as e:
                logger.error(f"删除外部 API Token 失败: {e}")
                self.conn.rollback()
                raise

    # ==================== 外部授权发货请求与本地幂等记录 ====================

    @staticmethod
    def _serialize_external_delivery_request_row(row):
        if not row:
            return None
        snapshot = row[14]
        if isinstance(snapshot, str) and snapshot.strip():
            try:
                snapshot = json.loads(snapshot)
            except Exception:
                pass
        else:
            snapshot = None
        return {
            'id': row[0],
            'user_id': row[1],
            'cookie_id': row[2],
            'order_id': row[3],
            'delivery_request_id': row[4],
            'idempotency_key': row[5],
            'token_id': row[6],
            'rule_id': row[7],
            'status': row[8],
            'error_code': row[9],
            'message': row[10],
            'delivered': bool(row[11]),
            'requires_manual_review': bool(row[12]),
            'review_resolved_at': row[13],
            'response_snapshot': snapshot,
            'review_note': row[15],
            'created_at': row[16],
            'updated_at': row[17],
        }

    def _select_external_delivery_request_sql(self, where_clause: str) -> str:
        return f'''
        SELECT id, user_id, cookie_id, order_id, delivery_request_id, idempotency_key,
               token_id, rule_id, status, error_code, message, delivered,
               requires_manual_review, review_resolved_at, response_snapshot, review_note,
               created_at, updated_at
        FROM external_delivery_requests
        {where_clause}
        '''

    def get_external_delivery_request_by_idempotency_key(self, user_id: int, idempotency_key: str):
        """按 (user_id, idempotency_key) 获取外部发货幂等记录。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(
                    cursor,
                    self._select_external_delivery_request_sql("WHERE user_id = ? AND idempotency_key = ? LIMIT 1"),
                    (user_id, idempotency_key),
                )
                return self._serialize_external_delivery_request_row(cursor.fetchone())
            except Exception as e:
                logger.error(f"按幂等键查询外部发货请求失败: {e}")
                return None

    def get_external_delivery_request_by_request_id(self, user_id: int, delivery_request_id: str):
        """按 (user_id, delivery_request_id) 获取外部发货请求记录。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(
                    cursor,
                    self._select_external_delivery_request_sql("WHERE user_id = ? AND delivery_request_id = ? LIMIT 1"),
                    (user_id, delivery_request_id),
                )
                return self._serialize_external_delivery_request_row(cursor.fetchone())
            except Exception as e:
                logger.error(f"按 delivery_request_id 查询外部发货请求失败: {e}")
                return None

    def get_external_delivery_request_by_id(self, user_id: int, record_id: int):
        """按记录 ID 查询外部发货请求。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(
                    cursor,
                    self._select_external_delivery_request_sql("WHERE id = ? AND user_id = ? LIMIT 1"),
                    (record_id, user_id),
                )
                return self._serialize_external_delivery_request_row(cursor.fetchone())
            except Exception as e:
                logger.error(f"按 ID 查询外部发货请求失败: {e}")
                return None

    def list_external_delivery_requests(self, user_id: int, order_id: str = None, status: str = None,
                                        only_needs_review: bool = False, limit: int = 50):
        """列出用户的外部发货请求记录。"""
        safe_limit = max(1, min(int(limit or 50), 200))
        with self.lock:
            try:
                cursor = self.conn.cursor()
                clauses = ["user_id = ?"]
                params = [user_id]
                if order_id:
                    clauses.append("order_id = ?")
                    params.append(str(order_id))
                if status:
                    clauses.append("status = ?")
                    params.append(str(status))
                if only_needs_review:
                    clauses.append("(requires_manual_review = 1 OR status = 'processing')")
                where_sql = f"WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?"
                params.append(safe_limit)
                self._execute_sql(cursor, self._select_external_delivery_request_sql(where_sql), tuple(params))
                return [self._serialize_external_delivery_request_row(r) for r in cursor.fetchall()]
            except Exception as e:
                logger.error(f"查询外部发货请求列表失败: {e}")
                return []

    def get_unresolved_external_delivery_review(self, user_id: int, order_id: str):
        """检查订单是否存在尚未人工核查放行的 unknown 不确定结果记录。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(
                    cursor,
                    self._select_external_delivery_request_sql(
                        "WHERE user_id = ? AND order_id = ? AND requires_manual_review = 1 ORDER BY id DESC LIMIT 1"
                    ),
                    (user_id, str(order_id)),
                )
                return self._serialize_external_delivery_request_row(cursor.fetchone())
            except Exception as e:
                logger.error(f"检查订单待核查记录失败: {e}")
                return None

    def get_processing_external_delivery_request(self, user_id: int, order_id: str, exclude_request_id: str = None):
        """检查订单是否存在正在处理中的外部发货请求（可选排除当前正在执行的 request_id）。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                clean_exclude = str(exclude_request_id or '').strip()
                if clean_exclude:
                    self._execute_sql(
                        cursor,
                        self._select_external_delivery_request_sql(
                            "WHERE user_id = ? AND order_id = ? AND status = 'processing' AND delivery_request_id != ? ORDER BY id DESC LIMIT 1"
                        ),
                        (user_id, str(order_id), clean_exclude),
                    )
                else:
                    self._execute_sql(
                        cursor,
                        self._select_external_delivery_request_sql(
                            "WHERE user_id = ? AND order_id = ? AND status = 'processing' ORDER BY id DESC LIMIT 1"
                        ),
                        (user_id, str(order_id)),
                    )
                return self._serialize_external_delivery_request_row(cursor.fetchone())
            except Exception as e:
                logger.error(f"检查处理中外部发货请求失败: {e}")
                return None

    def recover_orphaned_external_delivery_requests(self) -> int:
        """将异常崩溃残留的 processing 外部发货请求转为 unknown 待核查状态。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, '''
                UPDATE external_delivery_requests
                SET status = 'unknown',
                    requires_manual_review = 1,
                    error_code = COALESCE(NULLIF(error_code, ''), 'INTERRUPTED_BY_RESTART'),
                    message = '服务重启中断了处理中的外部授权发货请求，结果不确定已自动转入待核查',
                    response_snapshot = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE status = 'processing'
                ''')
                recovered = int(cursor.rowcount or 0)
                if recovered > 0:
                    self.conn.commit()
                    logger.warning(f"已将 {recovered} 条残留 processing 外部发货请求转为 unknown 待核查")
                return recovered
            except Exception as e:
                logger.error(f"恢复残留外部发货请求失败: {e}")
                self.conn.rollback()
                return 0

    def create_external_delivery_request(self, user_id: int, order_id: str, delivery_request_id: str,
                                         idempotency_key: str, token_id: int = None, cookie_id: str = None,
                                         status: str = 'processing', message: str = '外部发货请求处理中'):
        """原子创建外部发货幂等记录；如幂等键或请求 ID 冲突则返回已有记录。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, '''
                INSERT INTO external_delivery_requests (
                    user_id, cookie_id, order_id, delivery_request_id, idempotency_key,
                    token_id, status, message, delivered, requires_manual_review
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0)
                ''', (
                    user_id,
                    cookie_id,
                    str(order_id),
                    str(delivery_request_id),
                    str(idempotency_key),
                    token_id,
                    status,
                    message,
                ))
                self.conn.commit()
                record_id = cursor.lastrowid
                self._execute_sql(
                    cursor,
                    self._select_external_delivery_request_sql("WHERE id = ? LIMIT 1"),
                    (record_id,),
                )
                return {
                    'created': True,
                    'conflict_field': None,
                    'record': self._serialize_external_delivery_request_row(cursor.fetchone()),
                }
            except sqlite3.IntegrityError:
                self.conn.rollback()
                cursor = self.conn.cursor()
                self._execute_sql(
                    cursor,
                    self._select_external_delivery_request_sql("WHERE user_id = ? AND idempotency_key = ? LIMIT 1"),
                    (user_id, str(idempotency_key)),
                )
                existing_idem = self._serialize_external_delivery_request_row(cursor.fetchone())
                if existing_idem:
                    return {
                        'created': False,
                        'conflict_field': 'idempotency_key',
                        'record': existing_idem,
                    }
                self._execute_sql(
                    cursor,
                    self._select_external_delivery_request_sql("WHERE user_id = ? AND delivery_request_id = ? LIMIT 1"),
                    (user_id, str(delivery_request_id)),
                )
                existing_req = self._serialize_external_delivery_request_row(cursor.fetchone())
                return {
                    'created': False,
                    'conflict_field': 'delivery_request_id',
                    'record': existing_req,
                }
            except Exception as e:
                logger.error(f"创建外部发货请求记录失败: {e}")
                self.conn.rollback()
                raise

    def update_external_delivery_request(self, record_id: int, user_id: int, *, status: str,
                                         cookie_id: str = None, rule_id: int = None, error_code: str = None,
                                         message: str = None, delivered: bool = None,
                                         requires_manual_review: bool = None, response_snapshot: dict = None):
        """更新外部发货请求状态与脱敏快照。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                fields = ["status = ?", "updated_at = CURRENT_TIMESTAMP"]
                params = [status]

                if cookie_id is not None:
                    fields.append("cookie_id = ?")
                    params.append(cookie_id)
                if rule_id is not None:
                    fields.append("rule_id = ?")
                    params.append(rule_id)
                if error_code is not None:
                    fields.append("error_code = ?")
                    params.append(error_code)
                if message is not None:
                    fields.append("message = ?")
                    params.append(message)
                if delivered is not None:
                    fields.append("delivered = ?")
                    params.append(1 if delivered else 0)
                if requires_manual_review is not None:
                    fields.append("requires_manual_review = ?")
                    params.append(1 if requires_manual_review else 0)
                if response_snapshot is not None:
                    fields.append("response_snapshot = ?")
                    params.append(json.dumps(response_snapshot, ensure_ascii=False))

                params.extend([record_id, user_id])
                self._execute_sql(
                    cursor,
                    f"UPDATE external_delivery_requests SET {', '.join(fields)} WHERE id = ? AND user_id = ?",
                    tuple(params),
                )
                self.conn.commit()
                self._execute_sql(
                    cursor,
                    self._select_external_delivery_request_sql("WHERE id = ? AND user_id = ? LIMIT 1"),
                    (record_id, user_id),
                )
                return self._serialize_external_delivery_request_row(cursor.fetchone())
            except Exception as e:
                logger.error(f"更新外部发货请求记录失败: {e}")
                self.conn.rollback()
                raise

    def resolve_external_delivery_review(self, record_id: int, user_id: int, note: str = None):
        """人工核查后解除外部发货请求的待核查锁定（同时支持清理残留 processing）。"""
        clean_note = str(note or '').strip() or '管理员已核对上游发卡状态并放行'
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, '''
                UPDATE external_delivery_requests
                SET requires_manual_review = 0,
                    status = CASE WHEN status = 'processing' THEN 'unknown' ELSE status END,
                    review_resolved_at = CURRENT_TIMESTAMP,
                    review_note = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND user_id = ? AND (requires_manual_review = 1 OR status = 'processing')
                ''', (clean_note, record_id, user_id))
                if cursor.rowcount > 0:
                    self.conn.commit()
                    self._execute_sql(
                        cursor,
                        self._select_external_delivery_request_sql("WHERE id = ? AND user_id = ? LIMIT 1"),
                        (record_id, user_id),
                    )
                    return self._serialize_external_delivery_request_row(cursor.fetchone())
                return None
            except Exception as e:
                logger.error(f"解除外部发货待核查锁定失败: {e}")
                self.conn.rollback()
                raise

    def reserve_batch_data(self, card_id: int, order_id: str, unit_index: int = 1,
                           cookie_id: str = None, buyer_id: str = None, ttl_minutes: int = 30):
        """原子预占一条批量数据，避免并发订单读取到同一条卡密。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, '''
                SELECT id, card_id, order_id, cookie_id, buyer_id, unit_index, reserved_content, status,
                       last_error, created_at, updated_at, sent_at, finalized_at, released_at, expires_at
                FROM data_card_reservations
                WHERE card_id = ? AND order_id = ? AND unit_index = ?
                  AND status IN ('reserved', 'sent', 'consumed')
                ORDER BY id DESC LIMIT 1
                ''', (card_id, order_id, unit_index))
                existing = cursor.fetchone()
                if existing:
                    logger.info(f"复用批量数据预占记录: card_id={card_id}, order_id={order_id}, unit_index={unit_index}, status={existing[7]}")
                    return {
                        'id': existing[0],
                        'card_id': existing[1],
                        'order_id': existing[2],
                        'cookie_id': existing[3],
                        'buyer_id': existing[4],
                        'unit_index': existing[5],
                        'reserved_content': existing[6],
                        'status': existing[7],
                        'last_error': existing[8],
                        'created_at': existing[9],
                        'updated_at': existing[10],
                        'sent_at': existing[11],
                        'finalized_at': existing[12],
                        'released_at': existing[13],
                        'expires_at': existing[14],
                    }

                self._execute_sql(cursor, "SELECT data_content FROM cards WHERE id = ? AND type = 'data'", (card_id,))
                result = cursor.fetchone()
                if not result or not result[0]:
                    logger.warning(f"卡券 {card_id} 没有可预占的批量数据")
                    return None

                lines = [line.strip() for line in str(result[0]).split('\n') if line.strip()]
                if not lines:
                    logger.warning(f"卡券 {card_id} 批量数据为空，无法预占")
                    return None

                reserved_content = lines.pop(0)
                remaining_content = '\n'.join(lines)

                self._execute_sql(cursor, '''
                UPDATE cards
                SET data_content = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                ''', (remaining_content, card_id))

                self._execute_sql(cursor, '''
                INSERT INTO data_card_reservations (
                    card_id, order_id, cookie_id, buyer_id, unit_index, reserved_content, status, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'reserved', datetime('now', ?))
                ''', (card_id, order_id, cookie_id, buyer_id, unit_index, reserved_content, f'+{int(ttl_minutes)} minutes'))

                reservation_id = cursor.lastrowid
                self.conn.commit()
                logger.info(f"批量数据预占成功: card_id={card_id}, order_id={order_id}, unit_index={unit_index}, reservation_id={reservation_id}")
                return {
                    'id': reservation_id,
                    'card_id': card_id,
                    'order_id': order_id,
                    'cookie_id': cookie_id,
                    'buyer_id': buyer_id,
                    'unit_index': unit_index,
                    'reserved_content': reserved_content,
                    'status': 'reserved',
                }
            except Exception as e:
                logger.error(f"预占批量数据失败: card_id={card_id}, order_id={order_id}, error={e}")
                self.conn.rollback()
                return None

    def mark_batch_data_reservation_sent(self, reservation_id: int):
        """标记预占卡密已发送成功。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "SELECT status FROM data_card_reservations WHERE id = ?", (reservation_id,))
                result = cursor.fetchone()
                if not result:
                    return False

                current_status = result[0]
                if current_status in ('sent', 'consumed'):
                    return True
                if current_status != 'reserved':
                    logger.warning(f"批量数据预占状态不允许标记为已发送: reservation_id={reservation_id}, status={current_status}")
                    return False

                self._execute_sql(cursor, '''
                UPDATE data_card_reservations
                SET status = 'sent', sent_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP, expires_at = NULL
                WHERE id = ?
                ''', (reservation_id,))
                self.conn.commit()
                return True
            except Exception as e:
                logger.error(f"标记批量数据预占已发送失败: reservation_id={reservation_id}, error={e}")
                self.conn.rollback()
                return False

    def finalize_batch_data_reservation(self, reservation_id: int):
        """完成批量数据预占，进入 consumed 状态。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "SELECT status FROM data_card_reservations WHERE id = ?", (reservation_id,))
                result = cursor.fetchone()
                if not result:
                    return {'success': False, 'already_finalized': False}

                current_status = result[0]
                if current_status == 'consumed':
                    return {'success': True, 'already_finalized': True}
                if current_status not in ('reserved', 'sent'):
                    logger.warning(f"批量数据预占状态不允许 finalize: reservation_id={reservation_id}, status={current_status}")
                    return {'success': False, 'already_finalized': False}

                self._execute_sql(cursor, '''
                UPDATE data_card_reservations
                SET status = 'consumed', finalized_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP, expires_at = NULL
                WHERE id = ?
                ''', (reservation_id,))
                self.conn.commit()
                return {'success': True, 'already_finalized': False}
            except Exception as e:
                logger.error(f"完成批量数据预占失败: reservation_id={reservation_id}, error={e}")
                self.conn.rollback()
                return {'success': False, 'already_finalized': False}

    def release_batch_data_reservation(self, reservation_id: int, error: str = None, expired: bool = False):
        """释放未发送成功的预占卡密并回滚到卡池头部。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, '''
                SELECT card_id, reserved_content, status
                FROM data_card_reservations
                WHERE id = ?
                ''', (reservation_id,))
                result = cursor.fetchone()
                if not result:
                    return False

                card_id, reserved_content, current_status = result
                if current_status in ('released', 'expired'):
                    return True
                if current_status in ('sent', 'consumed'):
                    logger.warning(f"批量数据预占已发送或已完成，不能释放: reservation_id={reservation_id}, status={current_status}")
                    return False

                self._execute_sql(cursor, "SELECT data_content FROM cards WHERE id = ? AND type = 'data'", (card_id,))
                card_row = cursor.fetchone()
                current_content = card_row[0] if card_row and card_row[0] else ''
                new_content = reserved_content if not current_content else f"{reserved_content}\n{current_content}"

                self._execute_sql(cursor, '''
                UPDATE cards
                SET data_content = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                ''', (new_content, card_id))

                next_status = 'expired' if expired else 'released'
                self._execute_sql(cursor, '''
                UPDATE data_card_reservations
                SET status = ?, last_error = ?, released_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP, expires_at = NULL
                WHERE id = ?
                ''', (next_status, error, reservation_id))
                self.conn.commit()
                logger.info(f"释放批量数据预占成功: reservation_id={reservation_id}, status={next_status}")
                return True
            except Exception as e:
                logger.error(f"释放批量数据预占失败: reservation_id={reservation_id}, error={e}")
                self.conn.rollback()
                return False

    def recover_stale_batch_data_reservations(self, ttl_minutes: int = 30):
        """恢复超时未发送的批量数据预占。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, '''
                SELECT id FROM data_card_reservations
                WHERE status = 'reserved'
                  AND datetime(created_at) <= datetime('now', ?)
                ORDER BY id ASC
                ''', (f'-{int(ttl_minutes)} minutes',))
                stale_ids = [row[0] for row in cursor.fetchall()]

                recovered = 0
                for reservation_id in stale_ids:
                    if self.release_batch_data_reservation(reservation_id, error='预占超时自动回收', expired=True):
                        recovered += 1

                if recovered:
                    logger.info(f"恢复超时批量数据预占完成: {recovered} 条")
                return recovered
            except Exception as e:
                logger.error(f"恢复超时批量数据预占失败: {e}")
                return 0

    def peek_batch_data(self, card_id: int, line_index: int = 0):
        """预览批量数据指定位置的记录，不执行消费。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "SELECT data_content FROM cards WHERE id = ? AND type = 'data'", (card_id,))
                result = cursor.fetchone()

                if not result or not result[0]:
                    logger.warning(f"卡券 {card_id} 没有批量数据")
                    return None

                data_content = result[0]
                lines = [line.strip() for line in data_content.split('\n') if line.strip()]
                if not lines:
                    logger.warning(f"卡券 {card_id} 批量数据为空")
                    return None

                if line_index < 0 or line_index >= len(lines):
                    logger.warning(f"卡券 {card_id} 预览索引越界: index={line_index}, total={len(lines)}")
                    return None

                logger.info(f"预览批量数据成功: 卡券ID={card_id}, index={line_index}, 剩余={len(lines)}条")
                return lines[line_index]
            except Exception as e:
                logger.error(f"预览批量数据失败: {e}")
                return None

    def consume_specific_batch_data(self, card_id: int, expected_line: str):
        """仅当第一条记录与预期一致时消费批量数据，避免误删其他卡密。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "SELECT data_content FROM cards WHERE id = ? AND type = 'data'", (card_id,))
                result = cursor.fetchone()

                if not result or not result[0]:
                    logger.warning(f"卡券 {card_id} 没有批量数据，无法消费指定记录")
                    return False

                data_content = result[0]
                lines = [line.strip() for line in data_content.split('\n') if line.strip()]
                if not lines:
                    logger.warning(f"卡券 {card_id} 批量数据为空，无法消费指定记录")
                    return False

                first_line = lines[0]
                expected_line = (expected_line or '').strip()
                if not expected_line:
                    logger.warning(f"卡券 {card_id} 缺少预期批量数据内容，拒绝消费")
                    return False

                if first_line != expected_line:
                    logger.warning(
                        f"卡券 {card_id} 批量数据首条与预期不一致，拒绝消费: "
                        f"expected={expected_line!r}, actual={first_line!r}"
                    )
                    return False

                remaining_lines = lines[1:]
                new_data_content = '\n'.join(remaining_lines)

                self._execute_sql(cursor, '''
                UPDATE cards
                SET data_content = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                ''', (new_data_content, card_id))

                self.conn.commit()
                logger.info(f"消费指定批量数据成功: 卡券ID={card_id}, 剩余={len(remaining_lines)}条")
                return True
            except Exception as e:
                logger.error(f"消费指定批量数据失败: {e}")
                self.conn.rollback()
                return False

    def consume_batch_data(self, card_id: int):
        """消费批量数据的第一条记录（线程安全）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()

                # 获取卡券的批量数据
                self._execute_sql(cursor, "SELECT data_content FROM cards WHERE id = ? AND type = 'data'", (card_id,))
                result = cursor.fetchone()

                if not result or not result[0]:
                    logger.warning(f"卡券 {card_id} 没有批量数据")
                    return None

                data_content = result[0]
                lines = [line.strip() for line in data_content.split('\n') if line.strip()]

                if not lines:
                    logger.warning(f"卡券 {card_id} 批量数据为空")
                    return None

                # 获取第一条数据
                first_line = lines[0]

                # 移除第一条数据，更新数据库
                remaining_lines = lines[1:]
                new_data_content = '\n'.join(remaining_lines)

                cursor.execute('''
                UPDATE cards
                SET data_content = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                ''', (new_data_content, card_id))

                self.conn.commit()

                logger.info(f"消费批量数据成功: 卡券ID={card_id}, 剩余={len(remaining_lines)}条")
                return first_line

            except Exception as e:
                logger.error(f"消费批量数据失败: {e}")
                self.conn.rollback()
                return None

    # ==================== 商品信息管理 ====================

    def save_item_basic_info(self, cookie_id: str, item_id: str, item_title: str = None,
                            item_description: str = None, item_category: str = None,
                            item_price: str = None, item_detail: str = None) -> bool:
        """保存或更新商品基本信息，使用原子操作避免并发问题

        Args:
            cookie_id: Cookie ID
            item_id: 商品ID
            item_title: 商品标题
            item_description: 商品描述
            item_category: 商品分类
            item_price: 商品价格
            item_detail: 商品详情JSON

        Returns:
            bool: 操作是否成功
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()

                # 使用 INSERT OR IGNORE + UPDATE 的原子操作模式
                # 首先尝试插入，如果已存在则忽略
                cursor.execute('''
                INSERT OR IGNORE INTO item_info (cookie_id, item_id, item_title, item_description,
                                               item_category, item_price, item_detail, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ''', (cookie_id, item_id, item_title or '', item_description or '',
                      item_category or '', item_price or '', item_detail or ''))

                # 如果是新插入的记录，直接返回成功
                if cursor.rowcount > 0:
                    self.conn.commit()
                    logger.info(f"新增商品基本信息: {item_id} - {item_title}")
                    return True

                # 记录已存在，使用原子UPDATE操作，只更新非空字段且不覆盖现有非空值
                update_parts = []
                params = []

                # 使用 CASE WHEN 语句进行条件更新，避免覆盖现有数据
                if item_title:
                    update_parts.append("item_title = CASE WHEN (item_title IS NULL OR item_title = '') THEN ? ELSE item_title END")
                    params.append(item_title)

                if item_description:
                    update_parts.append("item_description = CASE WHEN (item_description IS NULL OR item_description = '') THEN ? ELSE item_description END")
                    params.append(item_description)

                if item_category:
                    update_parts.append("item_category = CASE WHEN (item_category IS NULL OR item_category = '') THEN ? ELSE item_category END")
                    params.append(item_category)

                if item_price:
                    update_parts.append("item_price = CASE WHEN (item_price IS NULL OR item_price = '') THEN ? ELSE item_price END")
                    params.append(item_price)

                # 对于item_detail，只有在现有值为空时才更新
                if item_detail:
                    update_parts.append("item_detail = CASE WHEN (item_detail IS NULL OR item_detail = '' OR TRIM(item_detail) = '') THEN ? ELSE item_detail END")
                    params.append(item_detail)

                if update_parts:
                    update_parts.append("updated_at = CURRENT_TIMESTAMP")
                    params.extend([cookie_id, item_id])

                    sql = f"UPDATE item_info SET {', '.join(update_parts)} WHERE cookie_id = ? AND item_id = ?"
                    self._execute_sql(cursor, sql, params)

                    if cursor.rowcount > 0:
                        logger.info(f"更新商品基本信息: {item_id} - {item_title}")
                    else:
                        logger.debug(f"商品信息无需更新: {item_id}")

                self.conn.commit()
                return True

        except Exception as e:
            logger.error(f"保存商品基本信息失败: {e}")
            self.conn.rollback()
            return False

    def save_item_info(self, cookie_id: str, item_id: str, item_data = None) -> bool:
        """保存或更新商品信息

        Args:
            cookie_id: Cookie ID
            item_id: 商品ID
            item_data: 商品详情数据，可以是字符串或字典，也可以为None

        Returns:
            bool: 操作是否成功
        """
        try:
            # 验证：如果只有商品ID，没有商品详情数据，则不插入数据库
            if not item_data:
                logger.debug(f"跳过保存商品信息：缺少商品详情数据 - {item_id}")
                return False

            # 如果是字典类型，检查是否有标题信息
            if isinstance(item_data, dict):
                title = item_data.get('title', '').strip()
                if not title:
                    logger.debug(f"跳过保存商品信息：缺少商品标题 - {item_id}")
                    return False

            # 如果是字符串类型，检查是否为空
            if isinstance(item_data, str) and not item_data.strip():
                logger.debug(f"跳过保存商品信息：商品详情为空 - {item_id}")
                return False

            with self.lock:
                cursor = self.conn.cursor()

                # 检查商品是否已存在
                cursor.execute('''
                SELECT id, item_detail FROM item_info
                WHERE cookie_id = ? AND item_id = ?
                ''', (cookie_id, item_id))

                existing = cursor.fetchone()

                if existing:
                    # 如果传入的商品详情有值，则用最新数据覆盖
                    if item_data is not None and item_data:
                        # 处理字符串类型的详情数据
                        if isinstance(item_data, str):
                            cursor.execute('''
                            UPDATE item_info SET
                                item_detail = ?, updated_at = CURRENT_TIMESTAMP
                            WHERE cookie_id = ? AND item_id = ?
                            ''', (item_data, cookie_id, item_id))
                        else:
                            # 处理字典类型的详情数据（向后兼容）
                            cursor.execute('''
                            UPDATE item_info SET
                                item_title = ?, item_description = ?, item_category = ?,
                                item_price = ?, item_detail = ?, updated_at = CURRENT_TIMESTAMP
                            WHERE cookie_id = ? AND item_id = ?
                            ''', (
                                item_data.get('title', ''),
                                item_data.get('description', ''),
                                item_data.get('category', ''),
                                item_data.get('price', ''),
                                json.dumps(item_data, ensure_ascii=False),
                                cookie_id, item_id
                            ))
                        logger.info(f"更新商品信息（覆盖）: {item_id}")
                    else:
                        # 如果商品详情没有数据，则不更新，只记录存在
                        logger.debug(f"商品信息已存在，无新数据，跳过更新: {item_id}")
                        return True
                else:
                    # 新增商品信息
                    if isinstance(item_data, str):
                        # 直接保存字符串详情
                        cursor.execute('''
                        INSERT INTO item_info (cookie_id, item_id, item_detail)
                        VALUES (?, ?, ?)
                        ''', (cookie_id, item_id, item_data))
                    else:
                        # 处理字典类型的详情数据（向后兼容）
                        cursor.execute('''
                        INSERT INTO item_info (cookie_id, item_id, item_title, item_description,
                                             item_category, item_price, item_detail)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ''', (
                            cookie_id, item_id,
                            item_data.get('title', '') if item_data else '',
                            item_data.get('description', '') if item_data else '',
                            item_data.get('category', '') if item_data else '',
                            item_data.get('price', '') if item_data else '',
                            json.dumps(item_data, ensure_ascii=False) if item_data else ''
                        ))
                    logger.info(f"新增商品信息: {item_id}")

                self.conn.commit()
                return True

        except Exception as e:
            logger.error(f"保存商品信息失败: {e}")
            self.conn.rollback()
            return False

    def get_item_info(self, cookie_id: str, item_id: str) -> Optional[Dict]:
        """获取商品信息

        Args:
            cookie_id: Cookie ID
            item_id: 商品ID

        Returns:
            Dict: 商品信息，如果不存在返回None
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT * FROM item_info
                WHERE cookie_id = ? AND item_id = ?
                ''', (cookie_id, item_id))

                row = cursor.fetchone()
                if row:
                    columns = [description[0] for description in cursor.description]
                    item_info = dict(zip(columns, row))

                    # 解析item_detail JSON
                    if item_info.get('item_detail'):
                        try:
                            item_info['item_detail_parsed'] = json.loads(item_info['item_detail'])
                        except:
                            item_info['item_detail_parsed'] = {}
                    logger.info(f"item_info: {item_info}")
                    return item_info
                return None

        except Exception as e:
            logger.error(f"获取商品信息失败: {e}")
            return None

    def get_latest_chat_item_id(self, cookie_id: str, chat_id: str) -> Optional[str]:
        """按会话ID回查最近一次记录的有效商品ID（过滤auto_占位ID）。"""
        normalized_chat_id = str(chat_id or '').strip().split('@')[0]
        if not cookie_id or not normalized_chat_id:
            return None
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT item_id FROM chat_messages
                WHERE cookie_id = ? AND chat_id = ?
                  AND item_id IS NOT NULL AND TRIM(item_id) != ''
                  AND item_id NOT LIKE 'auto_%' AND item_id != '未知商品'
                ORDER BY id DESC LIMIT 1
                ''', (cookie_id, normalized_chat_id))
                row = cursor.fetchone()
                if row and row[0]:
                    return str(row[0]).strip()

                cursor.execute('''
                SELECT item_id FROM ai_conversations
                WHERE cookie_id = ? AND chat_id = ?
                  AND item_id IS NOT NULL AND TRIM(item_id) != ''
                  AND item_id NOT LIKE 'auto_%' AND item_id NOT IN ('未知商品', 'test_item')
                ORDER BY id DESC LIMIT 1
                ''', (cookie_id, normalized_chat_id))
                row = cursor.fetchone()
                if row and row[0]:
                    return str(row[0]).strip()
                return None
        except Exception as e:
            logger.debug(f"回查会话商品ID失败: cookie_id={cookie_id}, chat_id={normalized_chat_id}, error={e}")
            return None

    def upsert_item_context_from_api(self, cookie_id: str, item_id: str, fields: dict, overwrite_detail: bool = False) -> bool:
        """从商品详情API提取的字段安全写入或补全 item_info，仅写入 item_detail（避免 item_description 遮蔽后续编辑/强制刷新）且不覆盖 ai_prompt。"""
        normalized_item_id = str(item_id or '').strip()
        if not cookie_id or not normalized_item_id or normalized_item_id.startswith('auto_'):
            return False
        if not isinstance(fields, dict):
            return False

        new_title = str(fields.get('item_title') or '').strip()
        new_desc = str(fields.get('item_description') or '').strip()
        new_price = str(fields.get('item_price') or '').strip()
        new_category = str(fields.get('item_category') or '').strip()
        new_detail = str(fields.get('item_detail') or '').strip() or new_desc
        new_is_multi_spec = bool(fields.get('is_multi_spec'))

        if not new_title and not new_detail:
            return False

        try:
            from utils.ai_item_context import readable_description

            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT item_title, item_description, item_category, item_price, item_detail, is_multi_spec
                FROM item_info
                WHERE cookie_id = ? AND item_id = ?
                ''', (cookie_id, normalized_item_id))
                existing = cursor.fetchone()

                if not existing:
                    cursor.execute('''
                    INSERT INTO item_info (
                        cookie_id, item_id, item_title, item_description,
                        item_category, item_price, item_detail, is_multi_spec,
                        created_at, updated_at
                    )
                    VALUES (?, ?, ?, '', ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    ''', (
                        cookie_id,
                        normalized_item_id,
                        new_title,
                        new_category,
                        new_price,
                        new_detail,
                        1 if new_is_multi_spec else 0,
                    ))
                    self.conn.commit()
                    logger.info(f"API补充新增商品信息: {normalized_item_id} - {new_title}")
                    return True

                old_title, old_desc, old_cat, old_price, old_detail, old_multi_spec = existing
                update_parts = []
                params = []

                if new_title and not str(old_title or '').strip():
                    update_parts.append("item_title = ?")
                    params.append(new_title)
                if new_category and not str(old_cat or '').strip():
                    update_parts.append("item_category = ?")
                    params.append(new_category)
                if new_price and not str(old_price or '').strip():
                    update_parts.append("item_price = ?")
                    params.append(new_price)

                old_detail_str = str(old_detail or '').strip()
                should_update_detail = bool(
                    new_detail and (
                        overwrite_detail
                        or not old_detail_str
                        or readable_description(old_detail_str) == '暂无商品描述'
                    )
                )
                if should_update_detail:
                    if new_detail != old_detail_str:
                        update_parts.append("item_detail = ?")
                        params.append(new_detail)
                    if str(old_desc or '').strip():
                        update_parts.append("item_description = ''")

                if new_is_multi_spec and not bool(old_multi_spec):
                    update_parts.append("is_multi_spec = 1")

                if update_parts:
                    update_parts.append("updated_at = CURRENT_TIMESTAMP")
                    params.extend([cookie_id, normalized_item_id])
                    sql = f"UPDATE item_info SET {', '.join(update_parts)} WHERE cookie_id = ? AND item_id = ?"
                    self._execute_sql(cursor, sql, params)
                    self.conn.commit()
                    logger.info(f"API补全商品上下文: {normalized_item_id}")
                return True
        except Exception as e:
            logger.error(f"API写入商品上下文失败: {e}")
            try:
                self.conn.rollback()
            except Exception:
                pass
            return False

    def update_item_multi_spec_status(self, cookie_id: str, item_id: str, is_multi_spec: bool) -> bool:
        """更新商品的多规格状态"""
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('''
                UPDATE item_info
                SET is_multi_spec = ?, updated_at = CURRENT_TIMESTAMP
                WHERE cookie_id = ? AND item_id = ?
                ''', (is_multi_spec, cookie_id, item_id))

                if cursor.rowcount > 0:
                    self.conn.commit()
                    logger.info(f"更新商品多规格状态成功: {item_id} -> {is_multi_spec}")
                    return True
                else:
                    logger.warning(f"商品不存在，无法更新多规格状态: {item_id}")
                    return False

        except Exception as e:
            logger.error(f"更新商品多规格状态失败: {e}")
            self.conn.rollback()
            return False

    def get_item_multi_spec_status(self, cookie_id: str, item_id: str) -> bool:
        """获取商品的多规格状态"""
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT is_multi_spec FROM item_info
                WHERE cookie_id = ? AND item_id = ?
                ''', (cookie_id, item_id))

                row = cursor.fetchone()
                if row:
                    return bool(row[0]) if row[0] is not None else False
                return False

        except Exception as e:
            logger.error(f"获取商品多规格状态失败: {e}")
            return False

    def update_item_sku_specs(
        self,
        cookie_id: str,
        item_id: str,
        sku_specs: List[Dict[str, Any]],
        *,
        auto_mark_multi_spec: bool = True,
        sync_multi_spec: bool = False,
    ) -> bool:
        """保存商品缓存的真实 SKU 规格列表；支持按当前规格结果自动开启或同步关闭商品多规格标记。"""
        from utils.delivery_spec import normalize_item_sku_specs

        normalized = normalize_item_sku_specs(sku_specs, default_source='cache')
        serialized = json.dumps(normalized, ensure_ascii=False)
        try:
            with self.lock:
                cursor = self.conn.cursor()
                if sync_multi_spec:
                    cursor.execute('''
                    UPDATE item_info
                    SET sku_specs_json = ?, is_multi_spec = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE cookie_id = ? AND item_id = ?
                    ''', (serialized, 1 if normalized else 0, cookie_id, item_id))
                elif auto_mark_multi_spec and normalized:
                    cursor.execute('''
                    UPDATE item_info
                    SET sku_specs_json = ?, is_multi_spec = 1, updated_at = CURRENT_TIMESTAMP
                    WHERE cookie_id = ? AND item_id = ?
                    ''', (serialized, cookie_id, item_id))
                else:
                    cursor.execute('''
                    UPDATE item_info
                    SET sku_specs_json = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE cookie_id = ? AND item_id = ?
                    ''', (serialized, cookie_id, item_id))

                if cursor.rowcount > 0:
                    self.conn.commit()
                    logger.info(f"更新商品SKU规格缓存成功: item_id={item_id}, count={len(normalized)}")
                    return True
                return False
        except Exception as e:
            logger.error(f"更新商品SKU规格缓存失败: {e}")
            self.conn.rollback()
            return False

    def get_item_sku_specs(
        self,
        item_id: str,
        *,
        user_id: int = None,
        cookie_id: str = None,
    ) -> Dict[str, Any]:
        """获取商品可用 SKU 规格列表（优先 item_info 缓存，自动合并历史订单规格作为兜底）。"""
        from utils.delivery_spec import normalize_item_sku_specs, normalize_spec_text

        clean_item_id = str(item_id or '').strip()
        if not clean_item_id:
            return {
                'item_id': '',
                'cookie_id': '',
                'item_title': '',
                'is_multi_spec': False,
                'source': 'empty',
                'specs': [],
            }

        try:
            with self.lock:
                cursor = self.conn.cursor()
                conditions = ["ii.item_id = ?"]
                params: List[Any] = [clean_item_id]
                if cookie_id:
                    conditions.append("ii.cookie_id = ?")
                    params.append(cookie_id)
                if user_id is not None:
                    conditions.append("ck.user_id = ?")
                    params.append(user_id)

                cursor.execute(f'''
                SELECT ii.cookie_id, ii.item_title, ii.is_multi_spec, ii.sku_specs_json
                FROM item_info ii
                LEFT JOIN cookies ck ON ck.id = ii.cookie_id
                WHERE {' AND '.join(conditions)}
                ORDER BY ii.updated_at DESC
                LIMIT 1
                ''', params)
                row = cursor.fetchone()

                resolved_cookie_id = row[0] if row else (cookie_id or '')
                item_title = (row[1] or '') if row else ''
                is_multi_spec = bool(row[2]) if (row and row[2] is not None) else False
                cached_raw = row[3] if row else None
                cached_specs = normalize_item_sku_specs(cached_raw, default_source='cache')

                # 合并历史订单中出现过的规格（仅补充缓存里没有的组合）
                order_conditions = [
                    "o.item_id = ?",
                    "TRIM(COALESCE(o.spec_name, '')) != ''",
                    "TRIM(COALESCE(o.spec_value, '')) != ''",
                ]
                order_params: List[Any] = [clean_item_id]
                if resolved_cookie_id:
                    order_conditions.append("o.cookie_id = ?")
                    order_params.append(resolved_cookie_id)
                elif user_id is not None:
                    order_conditions.append("ck.user_id = ?")
                    order_params.append(user_id)

                cursor.execute(f'''
                SELECT DISTINCT o.spec_name, o.spec_value, o.spec_name_2, o.spec_value_2
                FROM orders o
                LEFT JOIN cookies ck ON ck.id = o.cookie_id
                WHERE {' AND '.join(order_conditions)}
                ORDER BY o.updated_at DESC
                LIMIT 50
                ''', order_params)
                order_specs = []
                for o_row in cursor.fetchall():
                    order_specs.append({
                        'sku_id': '',
                        'spec_name': str(o_row[0] or '').strip(),
                        'spec_value': str(o_row[1] or '').strip(),
                        'spec_name_2': str(o_row[2] or '').strip(),
                        'spec_value_2': str(o_row[3] or '').strip(),
                        'price': '',
                        'quantity': None,
                        'source': 'orders',
                    })

                merged = list(cached_specs)
                seen_keys = {
                    (
                        normalize_spec_text(s['spec_name']),
                        normalize_spec_text(s['spec_value']),
                        normalize_spec_text(s.get('spec_name_2')),
                        normalize_spec_text(s.get('spec_value_2')),
                    )
                    for s in merged
                }
                for o_spec in normalize_item_sku_specs(order_specs, default_source='orders'):
                    key = (
                        normalize_spec_text(o_spec['spec_name']),
                        normalize_spec_text(o_spec['spec_value']),
                        normalize_spec_text(o_spec.get('spec_name_2')),
                        normalize_spec_text(o_spec.get('spec_value_2')),
                    )
                    if key not in seen_keys:
                        seen_keys.add(key)
                        merged.append(o_spec)

                if cached_specs:
                    source = 'cache'
                elif merged:
                    source = 'orders'
                elif cached_raw is not None:
                    source = 'cache_empty'
                else:
                    source = 'empty'

                return {
                    'item_id': clean_item_id,
                    'cookie_id': resolved_cookie_id,
                    'item_title': item_title,
                    'is_multi_spec': is_multi_spec or bool(merged),
                    'source': source,
                    'specs': merged,
                }
        except Exception as e:
            logger.error(f"获取商品SKU规格失败: {e}")
            return {
                'item_id': clean_item_id,
                'cookie_id': cookie_id or '',
                'item_title': '',
                'is_multi_spec': False,
                'source': 'error',
                'specs': [],
            }

    def get_items_sku_specs_batch(self, item_ids: List[str], *, user_id: int = None) -> Dict[str, Dict[str, Any]]:
        """批量查询多个商品的可用 SKU 规格列表。"""
        from utils.delivery_spec import split_bound_item_ids

        clean_ids = split_bound_item_ids(item_ids)
        return {
            item_id: self.get_item_sku_specs(item_id, user_id=user_id)
            for item_id in clean_ids
        }

    def update_item_multi_quantity_delivery_status(self, cookie_id: str, item_id: str, multi_quantity_delivery: bool) -> bool:
        """更新商品的多数量发货状态"""
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('''
                UPDATE item_info
                SET multi_quantity_delivery = ?, updated_at = CURRENT_TIMESTAMP
                WHERE cookie_id = ? AND item_id = ?
                ''', (multi_quantity_delivery, cookie_id, item_id))

                if cursor.rowcount > 0:
                    self.conn.commit()
                    logger.info(f"更新商品多数量发货状态成功: {item_id} -> {multi_quantity_delivery}")
                    return True
                else:
                    logger.warning(f"未找到要更新的商品: {item_id}")
                    return False

        except Exception as e:
            logger.error(f"更新商品多数量发货状态失败: {e}")
            self.conn.rollback()
            return False

    def get_item_multi_quantity_delivery_status(self, cookie_id: str, item_id: str) -> bool:
        """获取商品的多数量发货状态"""
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT multi_quantity_delivery FROM item_info
                WHERE cookie_id = ? AND item_id = ?
                ''', (cookie_id, item_id))

                row = cursor.fetchone()
                if row:
                    return bool(row[0]) if row[0] is not None else False
                return False

        except Exception as e:
            logger.error(f"获取商品多数量发货状态失败: {e}")
            return False

    def mark_items_listed(self, cookie_id: str, item_ids) -> int:
        """仅将实际在平台列表中见到的商品恢复为在售，不影响其他账号。"""
        with self.lock, self.conn:
            cursor = self.conn.cursor()
            seen_ns = time.time_ns()
            updated = 0
            for item_id in set(item_ids):
                cursor.execute('''
                    UPDATE item_info SET is_listed = 1, last_listing_seen_ns = ?
                    WHERE cookie_id = ? AND item_id = ?
                ''', (seen_ns, cookie_id, str(item_id)))
                updated += cursor.rowcount
            return updated

    def reconcile_item_listing(self, cookie_id: str, item_ids, started_ns: int) -> int:
        """完整同步后软下架缺失商品；保留同步期间新观察到的记录及历史关联。"""
        with self.lock, self.conn:
            cursor = self.conn.cursor()
            cursor.execute('CREATE TEMP TABLE IF NOT EXISTS item_listing_snapshot (item_id TEXT PRIMARY KEY)')
            cursor.execute('DELETE FROM item_listing_snapshot')
            cursor.executemany('INSERT INTO item_listing_snapshot VALUES (?)', ((str(x),) for x in set(item_ids)))
            # 边界用严格小于：last_listing_seen_ns == started_ns 表示"与同步起点同一时刻
            # 观察到"，属于同步期间的新观察，必须保留。
            # 原来写 <= 会把它当成"同步前"而下架 —— time.time_ns() 在快速连续调用时
            # 可能取到相同值，于是同一份数据时而保留时而误下架（表现为测试偶发失败）。
            cursor.execute('''
                UPDATE item_info SET is_listed = 0, updated_at = CURRENT_TIMESTAMP
                WHERE cookie_id = ? AND is_listed != 0
                  AND last_listing_seen_ns < ?
                  AND item_id NOT IN (SELECT item_id FROM item_listing_snapshot)
            ''', (cookie_id, started_ns))
            unlisted_count = cursor.rowcount
            cursor.execute('''
                UPDATE item_info SET is_listed = 1
                WHERE cookie_id = ? AND item_id IN (SELECT item_id FROM item_listing_snapshot)
            ''', (cookie_id,))
            cursor.execute('DELETE FROM item_listing_snapshot')
            return unlisted_count

    def get_items_by_cookie(self, cookie_id: str, listed_only: bool = False) -> List[Dict]:
        """获取指定Cookie的所有商品信息

        Args:
            cookie_id: Cookie ID

        Returns:
            List[Dict]: 商品信息列表
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT * FROM item_info
                WHERE cookie_id = ? AND (? = 0 OR is_listed != 0)
                ORDER BY updated_at DESC
                ''', (cookie_id, int(listed_only)))

                columns = [description[0] for description in cursor.description]
                items = []

                for row in cursor.fetchall():
                    item_info = dict(zip(columns, row))

                    # 解析item_detail JSON
                    if item_info.get('item_detail'):
                        try:
                            item_info['item_detail_parsed'] = json.loads(item_info['item_detail'])
                        except:
                            item_info['item_detail_parsed'] = {}

                    items.append(item_info)

                return items

        except Exception as e:
            logger.error(f"获取Cookie商品信息失败: {e}")
            return []

    def get_all_items(self) -> List[Dict]:
        """获取所有商品信息

        Returns:
            List[Dict]: 所有商品信息列表
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT * FROM item_info
                ORDER BY updated_at DESC
                ''')

                columns = [description[0] for description in cursor.description]
                items = []

                for row in cursor.fetchall():
                    item_info = dict(zip(columns, row))

                    # 解析item_detail JSON
                    if item_info.get('item_detail'):
                        try:
                            item_info['item_detail_parsed'] = json.loads(item_info['item_detail'])
                        except:
                            item_info['item_detail_parsed'] = {}

                    items.append(item_info)

                return items

        except Exception as e:
            logger.error(f"获取所有商品信息失败: {e}")
            return []

    def update_item_detail(self, cookie_id: str, item_id: str, item_detail: str, ai_prompt: Optional[str] = None) -> bool:
        """更新商品详情（不覆盖商品标题等基本信息）

        Args:
            cookie_id: Cookie ID
            item_id: 商品ID
            item_detail: 商品详情JSON字符串

        Returns:
            bool: 操作是否成功
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()
                # 更新 item_detail 时同步清空历史遗留的 item_description，避免遮蔽最新编辑或强制刷新内容
                fields = ['item_detail = ?', "item_description = ''", 'updated_at = CURRENT_TIMESTAMP']
                values = [item_detail]
                if ai_prompt is not None:
                    fields.append('ai_prompt = ?')
                    values.append(ai_prompt)
                cursor.execute(
                    f"UPDATE item_info SET {', '.join(fields)} WHERE cookie_id = ? AND item_id = ?",
                    (*values, cookie_id, item_id),
                )

                if cursor.rowcount > 0:
                    self.conn.commit()
                    logger.info(f"更新商品详情成功: {item_id}")
                    return True
                else:
                    logger.warning(f"未找到要更新的商品: {item_id}")
                    return False

        except Exception as e:
            logger.error(f"更新商品详情失败: {e}")
            self.conn.rollback()
            return False

    def update_item_title_only(self, cookie_id: str, item_id: str, item_title: str) -> bool:
        """仅更新商品标题（并发安全）

        Args:
            cookie_id: Cookie ID
            item_id: 商品ID
            item_title: 商品标题

        Returns:
            bool: 操作是否成功
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()
                # 使用 INSERT OR REPLACE 确保记录存在，但只更新标题字段
                cursor.execute('''
                INSERT INTO item_info (cookie_id, item_id, item_title, item_description,
                                     item_category, item_price, item_detail, created_at, updated_at)
                VALUES (?, ?, ?,
                       COALESCE((SELECT item_description FROM item_info WHERE cookie_id = ? AND item_id = ?), ''),
                       COALESCE((SELECT item_category FROM item_info WHERE cookie_id = ? AND item_id = ?), ''),
                       COALESCE((SELECT item_price FROM item_info WHERE cookie_id = ? AND item_id = ?), ''),
                       COALESCE((SELECT item_detail FROM item_info WHERE cookie_id = ? AND item_id = ?), ''),
                       COALESCE((SELECT created_at FROM item_info WHERE cookie_id = ? AND item_id = ?), CURRENT_TIMESTAMP),
                       CURRENT_TIMESTAMP)
                ON CONFLICT(cookie_id, item_id) DO UPDATE SET
                    item_title = excluded.item_title,
                    updated_at = CURRENT_TIMESTAMP
                ''', (cookie_id, item_id, item_title,
                      cookie_id, item_id, cookie_id, item_id, cookie_id, item_id,
                      cookie_id, item_id, cookie_id, item_id))

                self.conn.commit()
                logger.info(f"更新商品标题成功: {item_id} - {item_title}")
                return True

        except Exception as e:
            logger.error(f"更新商品标题失败: {e}")
            self.conn.rollback()
            return False

    def batch_save_item_basic_info(self, items_data: list) -> int:
        """批量保存商品基本信息（并发安全）

        Args:
            items_data: 商品数据列表，每个元素包含 cookie_id, item_id, item_title 等字段

        Returns:
            int: 成功保存的商品数量
        """
        if not items_data:
            return 0

        success_count = 0
        try:
            with self.lock:
                cursor = self.conn.cursor()

                # 使用事务批量处理
                cursor.execute('BEGIN TRANSACTION')

                for item_data in items_data:
                    try:
                        cookie_id = item_data.get('cookie_id')
                        item_id = item_data.get('item_id')
                        item_title = item_data.get('item_title', '')
                        item_description = item_data.get('item_description', '')
                        item_category = item_data.get('item_category', '')
                        item_price = item_data.get('item_price', '')
                        item_detail = item_data.get('item_detail', '')
                        raw_multi_spec = item_data.get('is_multi_spec')
                        has_multi_spec_flag = raw_multi_spec is not None
                        multi_spec_int = 1 if bool(raw_multi_spec) else 0

                        if not cookie_id or not item_id:
                            continue

                        # 验证：如果没有商品标题，则跳过保存
                        if not item_title or not item_title.strip():
                            logger.debug(f"跳过批量保存商品信息：缺少商品标题 - {item_id}")
                            continue

                        # 使用 INSERT OR IGNORE + UPDATE 模式
                        cursor.execute('''
                        INSERT OR IGNORE INTO item_info (cookie_id, item_id, item_title, item_description,
                                                       item_category, item_price, item_detail, is_multi_spec, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                        ''', (cookie_id, item_id, item_title, item_description,
                              item_category, item_price, item_detail, multi_spec_int))

                        if cursor.rowcount == 0:
                            # 记录已存在，进行条件更新（若平台携带当前多规格状态，则按最新状态同步）
                            if has_multi_spec_flag:
                                update_sql = '''
                                UPDATE item_info SET
                                    item_title = CASE WHEN (item_title IS NULL OR item_title = '') AND ? != '' THEN ? ELSE item_title END,
                                    item_description = CASE WHEN (item_description IS NULL OR item_description = '') AND ? != '' THEN ? ELSE item_description END,
                                    item_category = CASE WHEN (item_category IS NULL OR item_category = '') AND ? != '' THEN ? ELSE item_category END,
                                    item_price = CASE WHEN (item_price IS NULL OR item_price = '') AND ? != '' THEN ? ELSE item_price END,
                                    item_detail = CASE WHEN (item_detail IS NULL OR item_detail = '' OR TRIM(item_detail) = '') AND ? != '' THEN ? ELSE item_detail END,
                                    is_multi_spec = ?,
                                    sku_specs_json = CASE WHEN ? = 0 THEN '[]' ELSE sku_specs_json END,
                                    updated_at = CURRENT_TIMESTAMP
                                WHERE cookie_id = ? AND item_id = ?
                                '''
                                self._execute_sql(cursor, update_sql, (
                                    item_title, item_title,
                                    item_description, item_description,
                                    item_category, item_category,
                                    item_price, item_price,
                                    item_detail, item_detail,
                                    multi_spec_int, multi_spec_int,
                                    cookie_id, item_id
                                ))
                            else:
                                update_sql = '''
                                UPDATE item_info SET
                                    item_title = CASE WHEN (item_title IS NULL OR item_title = '') AND ? != '' THEN ? ELSE item_title END,
                                    item_description = CASE WHEN (item_description IS NULL OR item_description = '') AND ? != '' THEN ? ELSE item_description END,
                                    item_category = CASE WHEN (item_category IS NULL OR item_category = '') AND ? != '' THEN ? ELSE item_category END,
                                    item_price = CASE WHEN (item_price IS NULL OR item_price = '') AND ? != '' THEN ? ELSE item_price END,
                                    item_detail = CASE WHEN (item_detail IS NULL OR item_detail = '' OR TRIM(item_detail) = '') AND ? != '' THEN ? ELSE item_detail END,
                                    updated_at = CURRENT_TIMESTAMP
                                WHERE cookie_id = ? AND item_id = ?
                                '''
                                self._execute_sql(cursor, update_sql, (
                                    item_title, item_title,
                                    item_description, item_description,
                                    item_category, item_category,
                                    item_price, item_price,
                                    item_detail, item_detail,
                                    cookie_id, item_id
                                ))

                        success_count += 1

                    except Exception as item_e:
                        logger.warning(f"批量保存单个商品失败 {item_data.get('item_id', 'unknown')}: {item_e}")
                        continue

                cursor.execute('COMMIT')
                logger.info(f"批量保存商品信息完成: {success_count}/{len(items_data)} 个商品")
                return success_count

        except Exception as e:
            logger.error(f"批量保存商品信息失败: {e}")
            try:
                cursor.execute('ROLLBACK')
            except:
                pass
            return success_count

    def batch_update_item_title_price(self, items_data: list) -> int:
        """批量更新商品标题和价格（不更新商品详情）
        
        Args:
            items_data: 商品数据列表，每个元素包含 cookie_id, item_id, item_title, item_price
        
        Returns:
            int: 成功更新的商品数量
        """
        if not items_data:
            return 0
        
        success_count = 0
        try:
            with self.lock:
                cursor = self.conn.cursor()
                
                # 使用事务批量处理
                cursor.execute('BEGIN TRANSACTION')
                
                for item_data in items_data:
                    try:
                        cookie_id = item_data.get('cookie_id')
                        item_id = item_data.get('item_id')
                        item_title = item_data.get('item_title', '')
                        item_price = item_data.get('item_price', '')
                        item_category = item_data.get('item_category', '')
                        raw_multi_spec = item_data.get('is_multi_spec')

                        if not cookie_id or not item_id:
                            continue

                        # 更新标题、价格和分类；若同步结果包含当前多规格状态，则按最新状态同步
                        if raw_multi_spec is not None:
                            multi_spec_int = 1 if bool(raw_multi_spec) else 0
                            update_sql = '''
                            UPDATE item_info SET
                                item_title = ?,
                                item_price = ?,
                                item_category = ?,
                                is_multi_spec = ?,
                                sku_specs_json = CASE WHEN ? = 0 THEN '[]' ELSE sku_specs_json END,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE cookie_id = ? AND item_id = ?
                            '''
                            cursor.execute(update_sql, (
                                item_title,
                                item_price,
                                item_category,
                                multi_spec_int,
                                multi_spec_int,
                                cookie_id,
                                item_id
                            ))
                        else:
                            update_sql = '''
                            UPDATE item_info SET
                                item_title = ?,
                                item_price = ?,
                                item_category = ?,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE cookie_id = ? AND item_id = ?
                            '''
                            cursor.execute(update_sql, (
                                item_title,
                                item_price,
                                item_category,
                                cookie_id,
                                item_id
                            ))
                        
                        if cursor.rowcount > 0:
                            success_count += 1
                    
                    except Exception as item_e:
                        logger.warning(f"批量更新单个商品失败 {item_data.get('item_id', 'unknown')}: {item_e}")
                        continue
                
                cursor.execute('COMMIT')
                logger.info(f"批量更新商品标题和价格完成: {success_count}/{len(items_data)} 个商品")
                return success_count
        
        except Exception as e:
            logger.error(f"批量更新商品标题和价格失败: {e}")
            try:
                cursor.execute('ROLLBACK')
            except:
                pass
            return success_count

    def delete_item_info(self, cookie_id: str, item_id: str) -> bool:
        """删除商品信息

        Args:
            cookie_id: Cookie ID
            item_id: 商品ID

        Returns:
            bool: 操作是否成功
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('DELETE FROM item_info WHERE cookie_id = ? AND item_id = ?',
                             (cookie_id, item_id))

                if cursor.rowcount > 0:
                    self.conn.commit()
                    logger.info(f"删除商品信息成功: {cookie_id} - {item_id}")
                    return True
                else:
                    logger.warning(f"未找到要删除的商品信息: {cookie_id} - {item_id}")
                    return False

        except Exception as e:
            logger.error(f"删除商品信息失败: {e}")
            self.conn.rollback()
            return False

    def batch_delete_item_info(self, items_to_delete: list) -> int:
        """批量删除商品信息

        Args:
            items_to_delete: 要删除的商品列表，每个元素包含 cookie_id 和 item_id

        Returns:
            int: 成功删除的商品数量
        """
        if not items_to_delete:
            return 0

        success_count = 0
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('BEGIN TRANSACTION')

                for item_data in items_to_delete:
                    try:
                        cookie_id = item_data.get('cookie_id')
                        item_id = item_data.get('item_id')

                        if not cookie_id or not item_id:
                            continue

                        cursor.execute('DELETE FROM item_info WHERE cookie_id = ? AND item_id = ?',
                                     (cookie_id, item_id))

                        if cursor.rowcount > 0:
                            success_count += 1
                            logger.debug(f"删除商品信息: {cookie_id} - {item_id}")

                    except Exception as item_e:
                        logger.warning(f"删除单个商品失败 {item_data.get('item_id', 'unknown')}: {item_e}")
                        continue

                cursor.execute('COMMIT')
                logger.info(f"批量删除商品信息完成: {success_count}/{len(items_to_delete)} 个商品")
                return success_count

        except Exception as e:
            logger.error(f"批量删除商品信息失败: {e}")
            try:
                cursor.execute('ROLLBACK')
            except:
                pass
            return success_count

    # ==================== 用户设置管理方法 ====================

    def get_user_settings(self, user_id: int):
        """获取用户的所有设置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT key, value, description, updated_at
                FROM user_settings
                WHERE user_id = ?
                ORDER BY key
                ''', (user_id,))

                settings = {}
                for row in cursor.fetchall():
                    settings[row[0]] = {
                        'value': row[1],
                        'description': row[2],
                        'updated_at': row[3]
                    }

                return settings
            except Exception as e:
                logger.error(f"获取用户设置失败: {e}")
                return {}

    def get_user_setting(self, user_id: int, key: str):
        """获取用户的特定设置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT value, description, updated_at
                FROM user_settings
                WHERE user_id = ? AND key = ?
                ''', (user_id, key))

                row = cursor.fetchone()
                if row:
                    return {
                        'key': key,
                        'value': row[0],
                        'description': row[1],
                        'updated_at': row[2]
                    }
                return None
            except Exception as e:
                logger.error(f"获取用户设置失败: {e}")
                return None

    def set_user_setting(self, user_id: int, key: str, value: str, description: str = None):
        """设置用户配置"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                INSERT OR REPLACE INTO user_settings (user_id, key, value, description, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ''', (user_id, key, value, description))

                self.conn.commit()
                logger.info(f"用户设置更新成功: user_id={user_id}, key={key}")
                return True
            except Exception as e:
                logger.error(f"设置用户配置失败: {e}")
                self.conn.rollback()
                return False

    # ==================== 管理员专用方法 ====================

    def get_all_users(self):
        """获取所有用户信息（管理员专用）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                # 检查is_admin列是否存在
                cursor.execute("PRAGMA table_info(users)")
                columns = [col[1] for col in cursor.fetchall()]
                has_is_admin = 'is_admin' in columns

                if has_is_admin:
                    cursor.execute('''
                    SELECT id, username, email, created_at, updated_at, is_admin
                    FROM users
                    ORDER BY created_at DESC
                    ''')
                else:
                    cursor.execute('''
                    SELECT id, username, email, created_at, updated_at
                    FROM users
                    ORDER BY created_at DESC
                    ''')

                users = []
                for row in cursor.fetchall():
                    user_data = {
                        'id': row[0],
                        'username': row[1],
                        'email': row[2],
                        'created_at': row[3],
                        'updated_at': row[4],
                    }
                    # 设置is_admin: 如果有该列则使用，否则admin用户名默认为管理员
                    if has_is_admin:
                        user_data['is_admin'] = bool(row[5]) if row[5] is not None else (row[1] == 'admin')
                    else:
                        user_data['is_admin'] = (row[1] == 'admin')
                    users.append(user_data)

                return users
            except Exception as e:
                logger.error(f"获取所有用户失败: {e}")
                return []

    def get_user_by_id(self, user_id: int):
        """根据ID获取用户信息"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                # 检查is_admin列是否存在
                cursor.execute("PRAGMA table_info(users)")
                columns = [col[1] for col in cursor.fetchall()]
                has_is_admin = 'is_admin' in columns

                if has_is_admin:
                    cursor.execute('''
                    SELECT id, username, email, created_at, updated_at, is_admin
                    FROM users
                    WHERE id = ?
                    ''', (user_id,))
                else:
                    cursor.execute('''
                    SELECT id, username, email, created_at, updated_at
                    FROM users
                    WHERE id = ?
                    ''', (user_id,))

                row = cursor.fetchone()
                if row:
                    user_data = {
                        'id': row[0],
                        'username': row[1],
                        'email': row[2],
                        'created_at': row[3],
                        'updated_at': row[4],
                    }
                    if has_is_admin:
                        user_data['is_admin'] = bool(row[5]) if row[5] is not None else (row[1] == 'admin')
                    else:
                        user_data['is_admin'] = (row[1] == 'admin')
                    return user_data
                return None
            except Exception as e:
                logger.error(f"获取用户信息失败: {e}")
                return None

    def update_user_admin_status(self, user_id: int, is_admin: bool) -> bool:
        """更新用户管理员状态"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                UPDATE users SET is_admin = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                ''', (1 if is_admin else 0, user_id))

                self.conn.commit()
                logger.info(f"用户管理员状态更新成功: user_id={user_id}, is_admin={is_admin}")
                return cursor.rowcount > 0
            except Exception as e:
                logger.error(f"更新用户管理员状态失败: {e}")
                self.conn.rollback()
                return False

    def delete_user_and_data(self, user_id: int):
        """删除用户及其所有相关数据（先收集 cookie_id/card_id 并清理全部子表，再删除主表，避免孤儿残留）"""
        with self.lock:
            cursor = self.conn.cursor()
            try:
                # 开始事务
                cursor.execute('BEGIN TRANSACTION')

                cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
                existing_tables = {row[0] for row in cursor.fetchall()}

                def _delete_where(table_name: str, column_name: str, value: Any) -> None:
                    if table_name not in existing_tables:
                        return
                    cursor.execute(f'DELETE FROM {table_name} WHERE {column_name} = ?', (value,))

                def _delete_in_chunks(table_name: str, column_name: str, values: List[Any], chunk_size: int = 400) -> None:
                    if table_name not in existing_tables or not values:
                        return
                    for idx in range(0, len(values), chunk_size):
                        batch = values[idx:idx + chunk_size]
                        placeholders = ','.join(['?'] * len(batch))
                        cursor.execute(
                            f'DELETE FROM {table_name} WHERE {column_name} IN ({placeholders})',
                            batch,
                        )

                # 先查询用户归属的邮箱、Cookie ID 与卡券 ID，再按依赖顺序清理，避免先删 cookies 导致子查询为空
                user_email = None
                if 'users' in existing_tables:
                    cursor.execute('SELECT email FROM users WHERE id = ?', (user_id,))
                    user_row = cursor.fetchone()
                    if user_row and user_row[0]:
                        user_email = user_row[0]

                user_cookie_ids: List[str] = []
                if 'cookies' in existing_tables:
                    cursor.execute('SELECT id FROM cookies WHERE user_id = ?', (user_id,))
                    user_cookie_ids = [row[0] for row in cursor.fetchall() if row and row[0] is not None]

                user_card_ids: List[int] = []
                if 'cards' in existing_tables:
                    cursor.execute('SELECT id FROM cards WHERE user_id = ?', (user_id,))
                    user_card_ids = [row[0] for row in cursor.fetchall() if row and row[0] is not None]

                # 1. 清理按 cookie_id / account_id 归属的全部业务表与日志表
                for table_name in (
                    'keywords',
                    'default_replies',
                    'default_reply_records',
                    'item_replay',
                    'ai_reply_settings',
                    'ai_conversations',
                    'ai_manual_pause_settings',
                    'ai_reply_pauses',
                    'message_notifications',
                    'cookie_status',
                    'orders',
                    'item_info',
                    'chat_messages',
                    'comment_templates',
                    'risk_control_logs',
                    'rate_thanks_messages',
                    'scheduled_rate_logs',
                    'scheduled_red_flower_logs',
                    'scheduled_task_logs',
                    'delivery_finalization_states',
                    'data_card_reservations',
                    'delivery_logs',
                    'external_delivery_requests',
                    'auto_relist_events',
                    'auto_relist_rules',
                    'xy_personal_blacklist',
                    'xy_message_filter_rules',
                ):
                    _delete_in_chunks(table_name, 'cookie_id', user_cookie_ids)

                for table_name in ('publish_logs', 'scheduled_tasks'):
                    _delete_in_chunks(table_name, 'account_id', user_cookie_ids)

                # 2. 清理按 card_id 归属的关联表
                for table_name in ('data_card_reservations', 'delivery_rules', 'auto_relist_rules'):
                    _delete_in_chunks(table_name, 'card_id', user_card_ids)

                # 3. 清理按 user_id 归属的全部业务表（注意 ai_conversations.user_id 是买家ID，仅按 cookie_id 删除）
                for table_name in (
                    'ai_config_presets',
                    'product_materials',
                    'publish_logs',
                    'scheduled_tasks',
                    'auto_relist_events',
                    'auto_relist_rules',
                    'xy_personal_blacklist',
                    'xy_platform_blacklist',
                    'xy_message_filter_rules',
                    'user_login_audit',
                    'user_settings',
                    'delivery_logs',
                    'external_delivery_requests',
                    'external_api_tokens',
                    'delivery_rules',
                    'cards',
                    'notification_channels',
                ):
                    _delete_where(table_name, 'user_id', user_id)

                # 4. 清理邮箱验证码记录
                if user_email:
                    _delete_where('email_verifications', 'email', user_email)

                # 5. 最后删除 cookies 主表与用户主表
                _delete_where('cookies', 'user_id', user_id)
                _delete_where('users', 'id', user_id)

                # 提交事务
                cursor.execute('COMMIT')

                logger.info(
                    f"用户及相关数据删除成功: user_id={user_id}, cookies={len(user_cookie_ids)}, cards={len(user_card_ids)}"
                )
                return True

            except Exception as e:
                # 回滚事务
                try:
                    if self.conn.in_transaction:
                        cursor.execute('ROLLBACK')
                except Exception:
                    pass
                logger.error(f"删除用户及相关数据失败: {e}")
                return False

    def get_table_data(self, table_name: str):
        """获取指定表的所有数据"""
        with self.lock:
            try:
                cursor = self.conn.cursor()

                # 获取表结构
                cursor.execute(f"PRAGMA table_info({table_name})")
                columns_info = cursor.fetchall()
                columns = [col[1] for col in columns_info]  # 列名

                # 获取表数据
                cursor.execute(f"SELECT * FROM {table_name}")
                rows = cursor.fetchall()

                # 转换为字典列表
                data = []
                for row in rows:
                    row_dict = {}
                    for i, value in enumerate(row):
                        row_dict[columns[i]] = value
                    data.append(row_dict)

                return data, columns

            except Exception as e:
                logger.error(f"获取表数据失败: {table_name} - {e}")
                return [], []

    # 已知的无效 buyer_id 占位值
    _INVALID_BUYER_IDS = {"unknown_user", "unknown", "", "None", "null", "0", "-", "-1"}

    @staticmethod
    def _is_valid_buyer_id(buyer_id) -> bool:
        """检查 buyer_id 是否为有效值（非占位符）"""
        if not buyer_id:
            return False
        normalized_buyer_id = str(buyer_id).strip()
        if normalized_buyer_id.endswith('@goofish'):
            normalized_buyer_id = normalized_buyer_id.split('@')[0].strip()
        if normalized_buyer_id in DBManager._INVALID_BUYER_IDS:
            return False
        if normalized_buyer_id.isdigit() and len(normalized_buyer_id) <= 2:
            return False
        return True

    def _sanitize_order_buyer_nick(self, buyer_nick: str = None) -> str:
        """过滤订单买家昵称中的系统通知标题，避免订单列表展示“工作台通知”等文案。"""
        if buyer_nick is None:
            return None

        text = str(buyer_nick).strip()
        if not text:
            return None

        invalid_exact_titles = {
            "订单",
            "全部",
            "交易消息",
            "等待你发货",
            "买家",
            "工作台通知",
            "我完成了评价",
            "你人真不错，送你闲鱼小红花",
            "卖家人不错？送Ta闲鱼小红花",
            "快给ta一个评价吧～",
            "快给ta一个评价吧~",
        }
        if text in invalid_exact_titles:
            logger.info(f"忽略系统标题型订单买家昵称: {text}")
            return None

        invalid_keywords = (
            "小红花", "待付款", "待发货", "待刀成", "成功小刀", "闲鱼",
            "交易", "收货", "退款", "评价", "发货", "付款", "拍下",
            "确认", "关闭", "鼓励", "真不错", "全部", "订单",
        )
        if any(keyword in text for keyword in invalid_keywords):
            logger.info(f"忽略系统关键词型订单买家昵称: {text}")
            return None

        return text

    def _resolve_order_buyer_nick_for_write(self, order_id: str, buyer_nick: str = None, existing_buyer_nick: str = None) -> str:
        sanitized_incoming = self._sanitize_order_buyer_nick(buyer_nick)
        if sanitized_incoming:
            return sanitized_incoming

        sanitized_existing = self._sanitize_order_buyer_nick(existing_buyer_nick)
        if sanitized_existing:
            return sanitized_existing

        return None

    def insert_or_update_order(self, order_id: str, item_id: str = None, buyer_id: str = None,
                              spec_name: str = None, spec_value: str = None, quantity: str = None,
                              amount: str = None, order_status: str = None, cookie_id: str = None,
                              sid: str = None, spec_name_2: str = None, spec_value_2: str = None,
                              buyer_nick: str = None, pre_refund_status=..., clear_pre_refund_status: bool = False,
                              bargain_flow_detected=..., bargain_success_detected=...,
                              platform_created_at: str = None, platform_paid_at: str = None,
                              platform_completed_at: str = None):
        """插入或更新订单信息

        Args:
            order_id: 订单ID
            item_id: 商品ID
            buyer_id: 买家ID
            buyer_nick: 买家昵称
            spec_name: 规格名称
            spec_value: 规格值
            spec_name_2: 规格2名称
            spec_value_2: 规格2值
            quantity: 数量
            amount: 金额
            order_status: 订单状态
            cookie_id: Cookie ID
            sid: 会话ID（如 56226853668@goofish 或 56226853668），用于简化消息匹配订单
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()
                normalized_order_status = self._normalize_order_status(order_status)
                has_pre_refund_status = pre_refund_status is not ...
                normalized_pre_refund_status = None
                if has_pre_refund_status:
                    normalized_pre_refund_status = self._normalize_order_status(pre_refund_status)

                # 检查cookie_id是否在cookies表中存在（如果提供了cookie_id）
                if cookie_id:
                    cursor.execute("SELECT id FROM cookies WHERE id = ?", (cookie_id,))
                    cookie_exists = cursor.fetchone()
                    if not cookie_exists:
                        logger.warning(f"Cookie ID {cookie_id} 不存在于cookies表中，拒绝插入订单 {order_id}")
                        return False

                # 检查订单是否已存在
                cursor.execute("SELECT order_id, buyer_nick FROM orders WHERE order_id = ?", (order_id,))
                existing = cursor.fetchone()
                existing_buyer_nick = existing[1] if existing else None
                resolved_buyer_nick = self._resolve_order_buyer_nick_for_write(order_id, buyer_nick, existing_buyer_nick)

                if existing:
                    # 更新现有订单
                    update_fields = []
                    update_values = []

                    if item_id is not None:
                        update_fields.append("item_id = ?")
                        update_values.append(item_id)
                    if buyer_id is not None:
                        if self._is_valid_buyer_id(buyer_id):
                            update_fields.append("buyer_id = ?")
                            update_values.append(buyer_id)
                        else:
                            logger.debug(f"跳过无效buyer_id覆盖: order_id={order_id}, invalid_buyer_id={buyer_id}")
                    if buyer_nick is not None:
                        if resolved_buyer_nick is not None:
                            update_fields.append("buyer_nick = ?")
                            update_values.append(resolved_buyer_nick)
                        elif existing_buyer_nick and self._sanitize_order_buyer_nick(existing_buyer_nick) is None:
                            update_fields.append("buyer_nick = NULL")
                    if sid is not None:
                        update_fields.append("sid = ?")
                        update_values.append(sid)
                    if spec_name is not None:
                        update_fields.append("spec_name = ?")
                        update_values.append(spec_name)
                    if spec_value is not None:
                        update_fields.append("spec_value = ?")
                        update_values.append(spec_value)
                    if spec_name_2 is not None:
                        update_fields.append("spec_name_2 = ?")
                        update_values.append(spec_name_2)
                    if spec_value_2 is not None:
                        update_fields.append("spec_value_2 = ?")
                        update_values.append(spec_value_2)
                    if quantity is not None:
                        update_fields.append("quantity = ?")
                        update_values.append(quantity)
                    if amount is not None:
                        update_fields.append("amount = ?")
                        update_values.append(amount)
                    if bargain_flow_detected is not ...:
                        update_fields.append("bargain_flow_detected = ?")
                        update_values.append(1 if bargain_flow_detected else 0)
                    if bargain_success_detected is not ...:
                        update_fields.append("bargain_success_detected = ?")
                        update_values.append(1 if bargain_success_detected else 0)
                    if order_status is not None:
                        update_fields.append("order_status = ?")
                        update_values.append(normalized_order_status or 'unknown')
                    if clear_pre_refund_status:
                        update_fields.append("pre_refund_status = NULL")
                    elif has_pre_refund_status:
                        update_fields.append("pre_refund_status = ?")
                        update_values.append(normalized_pre_refund_status)
                    if cookie_id is not None:
                        update_fields.append("cookie_id = ?")
                        update_values.append(cookie_id)
                    if platform_created_at is not None:
                        update_fields.append("platform_created_at = ?")
                        update_values.append(platform_created_at)
                    if platform_paid_at is not None:
                        update_fields.append("platform_paid_at = ?")
                        update_values.append(platform_paid_at)
                    if platform_completed_at is not None:
                        update_fields.append("platform_completed_at = ?")
                        update_values.append(platform_completed_at)

                    if update_fields:
                        update_fields.append("updated_at = CURRENT_TIMESTAMP")
                        update_values.append(order_id)

                        sql = f"UPDATE orders SET {', '.join(update_fields)} WHERE order_id = ?"
                        cursor.execute(sql, update_values)
                        logger.info(f"更新订单信息: {order_id}")
                else:
                    # 插入新订单时，净化无效 buyer_id
                    sanitized_buyer_id = buyer_id if self._is_valid_buyer_id(buyer_id) else None
                    insert_fields = [
                        'order_id', 'item_id', 'buyer_id', 'buyer_nick', 'sid', 'spec_name', 'spec_value',
                        'spec_name_2', 'spec_value_2', 'quantity', 'amount', 'order_status', 'cookie_id'
                    ]
                    insert_values = [
                        order_id, item_id, sanitized_buyer_id, resolved_buyer_nick, sid, spec_name, spec_value,
                        spec_name_2, spec_value_2, quantity, amount, normalized_order_status or 'unknown', cookie_id
                    ]

                    if bargain_flow_detected is not ...:
                        insert_fields.append('bargain_flow_detected')
                        insert_values.append(1 if bargain_flow_detected else 0)
                    if bargain_success_detected is not ...:
                        insert_fields.append('bargain_success_detected')
                        insert_values.append(1 if bargain_success_detected else 0)
                    if platform_created_at is not None:
                        insert_fields.append('platform_created_at')
                        insert_values.append(platform_created_at)
                    if platform_paid_at is not None:
                        insert_fields.append('platform_paid_at')
                        insert_values.append(platform_paid_at)
                    if platform_completed_at is not None:
                        insert_fields.append('platform_completed_at')
                        insert_values.append(platform_completed_at)

                    if has_pre_refund_status and not clear_pre_refund_status:
                        insert_fields.append('pre_refund_status')
                        insert_values.append(normalized_pre_refund_status)

                    insert_placeholders = ', '.join(['?'] * len(insert_fields))
                    sql = f"INSERT INTO orders ({', '.join(insert_fields)}) VALUES ({insert_placeholders})"
                    cursor.execute(sql, insert_values)
                    logger.info(f"插入新订单: {order_id}")

                self.conn.commit()
                return True

            except Exception as e:
                logger.error(f"插入或更新订单失败: {order_id} - {e}")
                self.conn.rollback()
                return False

    def get_order_by_id(self, order_id: str):
        """根据订单ID获取订单信息"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT order_id, item_id, buyer_id, buyer_nick, sid, spec_name, spec_value,
                       spec_name_2, spec_value_2, quantity, amount, bargain_flow_detected, bargain_success_detected,
                       order_status, pre_refund_status, cookie_id, platform_created_at, platform_paid_at,
                       platform_completed_at, is_rated, rated_at, rate_error,
                       is_red_flower, red_flower_at, red_flower_error, created_at, updated_at
                FROM orders WHERE order_id = ?
                ''', (order_id,))

                row = cursor.fetchone()
                if row:
                    return {
                        'order_id': row[0],
                        'item_id': row[1],
                        'buyer_id': row[2],
                        'buyer_nick': row[3],
                        'sid': row[4],
                        'spec_name': row[5],
                        'spec_value': row[6],
                        'spec_name_2': row[7],
                        'spec_value_2': row[8],
                        'quantity': row[9],
                        'amount': row[10],
                        'bargain_flow_detected': bool(row[11]),
                        'bargain_success_detected': bool(row[12]),
                        'order_status': row[13],
                        'pre_refund_status': row[14],
                        'cookie_id': row[15],
                        'platform_created_at': row[16],
                        'platform_paid_at': row[17],
                        'platform_completed_at': row[18],
                        'is_rated': bool(row[19]),
                        'rated_at': row[20],
                        'rate_error': row[21],
                        'is_red_flower': bool(row[22]),
                        'red_flower_at': row[23],
                        'red_flower_error': row[24],
                        'created_at': row[25],
                        'updated_at': row[26]
                    }
                return None

            except Exception as e:
                logger.error(f"获取订单信息失败: {order_id} - {e}")
                return None

    VALID_PAID_ORDER_STATUSES = (
        'pending_ship',
        'partial_success',
        'partial_pending_finalize',
        'shipped',
        'completed',
    )

    def count_valid_orders_by_item_buyer(self, cookie_id: str, item_id: str, buyer_id: str):
        """统计某买家在某商品下的已付款有效订单数（排除待付款/处理中/退款中/已取消/未知）。返回 (订单数, 总数量)。"""
        placeholders = ', '.join(['?'] * len(self.VALID_PAID_ORDER_STATUSES))
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    "SELECT COUNT(*), "
                    "COALESCE(SUM(CASE WHEN CAST(quantity AS INTEGER) > 0 THEN CAST(quantity AS INTEGER) ELSE 1 END), 0) "
                    "FROM orders WHERE cookie_id = ? AND item_id = ? AND buyer_id = ? "
                    f"AND order_status IN ({placeholders}) "
                    "AND (pre_refund_status IS NULL OR pre_refund_status = '')",
                    (cookie_id, item_id, buyer_id, *self.VALID_PAID_ORDER_STATUSES),
                )
                row = cursor.fetchone()
                return (int(row[0] or 0), int(row[1] or 0))
            except Exception as e:
                logger.error(f"统计有效订单数失败: cookie_id={cookie_id}, item_id={item_id}, buyer_id={buyer_id} - {e}")
                raise

    def get_order_pre_refund_status(self, order_id: str) -> str:
        """获取订单退款前状态，用于退款撤销时跨重启回退。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute("SELECT pre_refund_status FROM orders WHERE order_id = ?", (order_id,))
                row = cursor.fetchone()
                if not row:
                    return None
                return self._normalize_order_status(row[0]) if row[0] else None
            except Exception as e:
                logger.error(f"获取订单退款前状态失败: {order_id} - {e}")
                return None

    def _lookup_buyer_nick_from_chat_messages(self, cookie_id: str, sid: str = None, buyer_id: str = None) -> str:
        chat_id = str(sid or '').strip().split('@')[0]
        normalized_buyer_id = str(buyer_id or '').strip()
        if not chat_id:
            return None

        try:
            cursor = self.conn.cursor()
            params = [cookie_id, chat_id]
            buyer_filter = ''
            if normalized_buyer_id:
                buyer_filter = ' AND sender_id = ?'
                params.append(normalized_buyer_id)

            cursor.execute(f'''
                SELECT sender_name
                FROM chat_messages
                WHERE cookie_id = ? AND chat_id = ? AND direction = 2
                  AND sender_name IS NOT NULL AND sender_name != ''{buyer_filter}
                ORDER BY id DESC
                LIMIT 80
            ''', params)
            for row in cursor.fetchall():
                buyer_nick = self._sanitize_order_buyer_nick(row[0])
                if buyer_nick:
                    return buyer_nick
        except Exception as e:
            logger.debug(f"从聊天记录兜底买家昵称失败: cookie_id={cookie_id}, sid={sid}, buyer_id={buyer_id}, error={e}")

        return None

    def get_orders_by_cookie(
        self,
        cookie_id: str,
        limit: int = 100,
        *,
        by_platform_time: bool = False,
        require_sid: bool = False,
    ):
        """订单管理按平台下单时间取最近订单，默认保留会话回退使用的入库顺序。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                where_clause = "cookie_id = ?"
                if require_sid:
                    where_clause += " AND sid IS NOT NULL AND TRIM(sid) != ''"
                order_by = "created_at DESC"
                if by_platform_time:
                    order_by = "COALESCE(NULLIF(TRIM(platform_created_at), ''), created_at) DESC, created_at DESC"
                cursor.execute(f'''
                SELECT order_id, item_id, buyer_id, buyer_nick, sid, spec_name, spec_value,
                       spec_name_2, spec_value_2, quantity, amount, order_status,
                       platform_created_at, platform_paid_at, platform_completed_at,
                       is_rated, rated_at, rate_error,
                       is_red_flower, red_flower_at, red_flower_error, created_at, updated_at
                FROM orders WHERE {where_clause}
                ORDER BY {order_by} LIMIT ?
                ''', (cookie_id, limit))

                orders = []
                for row in cursor.fetchall():
                    buyer_nick = self._sanitize_order_buyer_nick(row[3])
                    if not buyer_nick:
                        buyer_nick = self._lookup_buyer_nick_from_chat_messages(cookie_id, row[4], row[2])
                    orders.append({
                        'order_id': row[0],
                        'item_id': row[1],
                        'buyer_id': row[2],
                        'buyer_nick': buyer_nick,
                        'sid': row[4],
                        'spec_name': row[5],
                        'spec_value': row[6],
                        'spec_name_2': row[7],
                        'spec_value_2': row[8],
                        'quantity': row[9],
                        'amount': row[10],
                        'order_status': row[11],
                        'platform_created_at': row[12],
                        'platform_paid_at': row[13],
                        'platform_completed_at': row[14],
                        'is_rated': bool(row[15]),
                        'rated_at': row[16],
                        'rate_error': row[17],
                        'is_red_flower': bool(row[18]),
                        'red_flower_at': row[19],
                        'red_flower_error': row[20],
                        'created_at': row[21],
                        'updated_at': row[22]
                    })

                return orders

            except Exception as e:
                logger.error(f"获取Cookie订单列表失败: {cookie_id} - {e}")
                return []

    def mark_order_rated(self, order_id: str, is_rated: bool = True, error_message: str = None) -> bool:
        """更新订单评价状态。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if is_rated:
                    cursor.execute('''
                    UPDATE orders
                    SET is_rated = 1, rated_at = CURRENT_TIMESTAMP, rate_error = NULL, updated_at = CURRENT_TIMESTAMP
                    WHERE order_id = ?
                    ''', (order_id,))
                else:
                    cursor.execute('''
                    UPDATE orders
                    SET rate_error = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE order_id = ?
                    ''', (str(error_message or '')[:1000], order_id))
                self.conn.commit()
                return cursor.rowcount > 0
            except Exception as e:
                logger.error(f"更新订单评价状态失败: order_id={order_id}, error={e}")
                self.conn.rollback()
                return False

    def mark_order_red_flower(self, order_id: str, is_red_flower: bool = True, error_message: str = None) -> bool:
        """更新订单求小红花状态。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if is_red_flower:
                    cursor.execute('''
                    UPDATE orders
                    SET is_red_flower = 1, red_flower_at = CURRENT_TIMESTAMP, red_flower_error = NULL, updated_at = CURRENT_TIMESTAMP
                    WHERE order_id = ?
                    ''', (order_id,))
                else:
                    cursor.execute('''
                    UPDATE orders
                    SET red_flower_error = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE order_id = ?
                    ''', (str(error_message or '')[:1000], order_id))
                self.conn.commit()
                return cursor.rowcount > 0
            except Exception as e:
                logger.error(f"更新订单求小红花状态失败: order_id={order_id}, error={e}")
                self.conn.rollback()
                return False

    def add_scheduled_rate_log(self, batch_id: str, cookie_id: str, order_id: str = None,
                               item_id: str = None, buyer_id: str = None, buyer_nick: str = None,
                               comment: str = None, status: str = 'failed', message: str = None,
                               raw_response: Any = None) -> Optional[int]:
        """写入自动评价执行日志。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if raw_response is None:
                    raw_text = None
                elif isinstance(raw_response, str):
                    raw_text = raw_response
                else:
                    raw_text = json.dumps(raw_response, ensure_ascii=False, default=str)
                cursor.execute('''
                INSERT INTO scheduled_rate_logs (
                    batch_id, cookie_id, order_id, item_id, buyer_id, buyer_nick,
                    comment, status, message, raw_response
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    batch_id, cookie_id, order_id, item_id, buyer_id, buyer_nick,
                    comment, status, message, raw_text
                ))
                log_id = cursor.lastrowid
                self.conn.commit()
                return log_id
            except Exception as e:
                logger.error(f"写入自动评价日志失败: {e}")
                self.conn.rollback()
                return None

    def get_scheduled_rate_logs(self, user_id: int = None, cookie_id: str = None,
                                limit: int = 100, offset: int = 0) -> List[Dict]:
        """查询自动评价日志。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                conditions = []
                params = []
                if user_id is not None:
                    conditions.append("c.user_id = ?")
                    params.append(user_id)
                if cookie_id:
                    conditions.append("l.cookie_id = ?")
                    params.append(cookie_id)
                where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
                params.extend([max(1, min(int(limit or 100), 500)), max(0, int(offset or 0))])
                cursor.execute(f'''
                SELECT l.id, l.batch_id, l.cookie_id, l.order_id, l.item_id, l.buyer_id,
                       l.buyer_nick, l.comment, l.status, l.message, l.raw_response, l.created_at
                FROM scheduled_rate_logs l
                LEFT JOIN cookies c ON c.id = l.cookie_id
                {where_sql}
                ORDER BY l.created_at DESC, l.id DESC
                LIMIT ? OFFSET ?
                ''', params)
                logs = []
                for row in cursor.fetchall():
                    logs.append({
                        'id': row[0],
                        'batch_id': row[1],
                        'cookie_id': row[2],
                        'order_id': row[3],
                        'item_id': row[4],
                        'buyer_id': row[5],
                        'buyer_nick': row[6],
                        'comment': row[7],
                        'status': row[8],
                        'message': row[9],
                        'raw_response': row[10],
                        'created_at': row[11],
                    })
                return logs
            except Exception as e:
                logger.error(f"查询自动评价日志失败: {e}")
                return []

    def get_pending_auto_comment_orders(self, cookie_id: str, limit: int = 5,
                                        days: int = 10, cooldown_minutes: int = 30) -> List[Dict]:
        """获取待自动补评价订单。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                -- 时间窗只认「平台完成时间 / 记录创建时间」，不能带 updated_at：
                -- 它是记录最后修改时间，订单同步或状态更新都会刷新（update_order_* 里
                -- 就会写 updated_at = CURRENT_TIMESTAMP）。带上它会让几个月前完成的老订单
                -- 一直留在窗口内，days 参数形同虚设。
                SELECT o.order_id, o.item_id, o.buyer_id, o.buyer_nick, o.sid,
                       o.order_status, o.cookie_id, o.platform_completed_at, o.created_at, o.updated_at,
                       o.is_rated, o.rated_at, o.rate_error
                FROM orders o
                WHERE o.cookie_id = ?
                  AND o.order_status = 'completed'
                  AND COALESCE(o.is_rated, 0) = 0
                  AND datetime(COALESCE(o.platform_completed_at, o.created_at)) >= datetime('now', ?)
                  AND NOT EXISTS (
                      SELECT 1 FROM scheduled_rate_logs l
                      WHERE l.order_id = o.order_id
                        AND l.status IN ('failed', 'cookie_expired')
                        AND datetime(l.created_at) >= datetime('now', ?)
                  )
                ORDER BY datetime(COALESCE(o.platform_completed_at, o.created_at)) DESC
                LIMIT ?
                ''', (cookie_id, f'-{max(1, int(days or 10))} days', f'-{max(1, int(cooldown_minutes or 30))} minutes', max(1, min(int(limit or 5), 50))))
                orders = []
                for row in cursor.fetchall():
                    buyer_nick = self._sanitize_order_buyer_nick(row[3])
                    if not buyer_nick:
                        buyer_nick = self._lookup_buyer_nick_from_chat_messages(cookie_id, row[4], row[2])
                    orders.append({
                        'order_id': row[0],
                        'item_id': row[1],
                        'buyer_id': row[2],
                        'buyer_nick': buyer_nick,
                        'sid': row[4],
                        'order_status': row[5],
                        'cookie_id': row[6],
                        'platform_completed_at': row[7],
                        'created_at': row[8],
                        'updated_at': row[9],
                        'is_rated': bool(row[10]),
                        'rated_at': row[11],
                        'rate_error': row[12],
                    })
                return orders
            except Exception as e:
                logger.error(f"查询待自动评价订单失败: cookie_id={cookie_id}, error={e}")
                return []

    def add_scheduled_red_flower_log(self, batch_id: str, cookie_id: str, order_id: str = None,
                                     item_id: str = None, buyer_id: str = None, buyer_nick: str = None,
                                     status: str = 'failed', message: str = None,
                                     raw_response: Any = None) -> Optional[int]:
        """写入求小红花执行日志。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if raw_response is None:
                    raw_text = None
                elif isinstance(raw_response, str):
                    raw_text = raw_response
                else:
                    raw_text = json.dumps(raw_response, ensure_ascii=False, default=str)
                cursor.execute('''
                INSERT INTO scheduled_red_flower_logs (
                    batch_id, cookie_id, order_id, item_id, buyer_id, buyer_nick,
                    status, message, raw_response
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    batch_id, cookie_id, order_id, item_id, buyer_id, buyer_nick,
                    status, message, raw_text
                ))
                log_id = cursor.lastrowid
                self.conn.commit()
                return log_id
            except Exception as e:
                logger.error(f"写入求小红花日志失败: {e}")
                self.conn.rollback()
                return None

    def get_scheduled_red_flower_logs(self, user_id: int = None, cookie_id: str = None,
                                      limit: int = 100, offset: int = 0) -> List[Dict]:
        """查询求小红花日志。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                conditions = []
                params = []
                if user_id is not None:
                    conditions.append("c.user_id = ?")
                    params.append(user_id)
                if cookie_id:
                    conditions.append("l.cookie_id = ?")
                    params.append(cookie_id)
                where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
                params.extend([max(1, min(int(limit or 100), 500)), max(0, int(offset or 0))])
                cursor.execute(f'''
                SELECT l.id, l.batch_id, l.cookie_id, l.order_id, l.item_id, l.buyer_id,
                       l.buyer_nick, l.status, l.message, l.raw_response, l.created_at
                FROM scheduled_red_flower_logs l
                LEFT JOIN cookies c ON c.id = l.cookie_id
                {where_sql}
                ORDER BY l.created_at DESC, l.id DESC
                LIMIT ? OFFSET ?
                ''', params)
                logs = []
                for row in cursor.fetchall():
                    logs.append({
                        'id': row[0],
                        'batch_id': row[1],
                        'cookie_id': row[2],
                        'order_id': row[3],
                        'item_id': row[4],
                        'buyer_id': row[5],
                        'buyer_nick': row[6],
                        'status': row[7],
                        'message': row[8],
                        'raw_response': row[9],
                        'created_at': row[10],
                    })
                return logs
            except Exception as e:
                logger.error(f"查询求小红花日志失败: {e}")
                return []

    def add_scheduled_task_log(self, batch_id: str = None, task_type: str = 'other_task',
                               cookie_id: str = None, object_id: str = None,
                               order_id: str = None, item_id: str = None,
                               buyer_id: str = None, buyer_nick: str = None,
                               status: str = 'failed', message: str = None,
                               raw_response: Any = None) -> Optional[int]:
        """写入通用任务执行日志。"""
        safe_task_type = str(task_type or 'other_task').strip() or 'other_task'
        safe_batch_id = str(batch_id or f"{safe_task_type}_{int(time.time() * 1000)}")
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if raw_response is None:
                    raw_text = None
                elif isinstance(raw_response, str):
                    raw_text = raw_response
                else:
                    raw_text = json.dumps(raw_response, ensure_ascii=False, default=str)
                cursor.execute('''
                INSERT INTO scheduled_task_logs (
                    batch_id, task_type, cookie_id, object_id, order_id, item_id,
                    buyer_id, buyer_nick, status, message, raw_response
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    safe_batch_id, safe_task_type, cookie_id, object_id, order_id, item_id,
                    buyer_id, buyer_nick, status, message, raw_text
                ))
                log_id = cursor.lastrowid
                self.conn.commit()
                return log_id
            except Exception as e:
                logger.error(f"写入通用任务日志失败: {e}")
                self.conn.rollback()
                return None

    def get_scheduled_task_logs(self, user_id: int = None, cookie_id: str = None,
                                task_type: str = None, limit: int = 100,
                                offset: int = 0) -> List[Dict]:
        """查询通用任务日志。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                conditions = []
                params = []
                if user_id is not None:
                    conditions.append("c.user_id = ?")
                    params.append(user_id)
                if cookie_id:
                    conditions.append("l.cookie_id = ?")
                    params.append(cookie_id)
                if task_type and task_type != 'all':
                    conditions.append("l.task_type = ?")
                    params.append(task_type)
                where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
                params.extend([max(1, min(int(limit or 100), 500)), max(0, int(offset or 0))])
                cursor.execute(f'''
                SELECT l.id, l.batch_id, l.task_type, l.cookie_id, l.object_id,
                       l.order_id, l.item_id, l.buyer_id, l.buyer_nick,
                       l.status, l.message, l.raw_response, l.created_at
                FROM scheduled_task_logs l
                LEFT JOIN cookies c ON c.id = l.cookie_id
                {where_sql}
                ORDER BY l.created_at DESC, l.id DESC
                LIMIT ? OFFSET ?
                ''', params)
                logs = []
                for row in cursor.fetchall():
                    logs.append({
                        'id': row[0],
                        'batch_id': row[1],
                        'task_type': row[2],
                        'cookie_id': row[3],
                        'object_id': row[4],
                        'order_id': row[5],
                        'item_id': row[6],
                        'buyer_id': row[7],
                        'buyer_nick': row[8],
                        'status': row[9],
                        'message': row[10],
                        'raw_response': row[11],
                        'created_at': row[12],
                    })
                return logs
            except Exception as e:
                logger.error(f"查询通用任务日志失败: {e}")
                return []

    def get_pending_red_flower_orders(self, cookie_id: str, limit: int = 5,
                                      days: int = 10, cooldown_minutes: int = 30) -> List[Dict]:
        """获取待自动求小红花订单。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT o.order_id, o.item_id, o.buyer_id, o.buyer_nick, o.sid,
                       o.order_status, o.cookie_id, o.platform_completed_at, o.created_at, o.updated_at,
                       o.is_red_flower, o.red_flower_at, o.red_flower_error
                FROM orders o
                WHERE o.cookie_id = ?
                  AND o.order_status NOT IN ('cancelled', 'processing', 'pending_payment')
                  AND COALESCE(o.is_red_flower, 0) = 0
                  AND datetime(COALESCE(o.platform_completed_at, o.platform_created_at, o.platform_paid_at, o.created_at)) >= datetime('now', ?)
                  AND NOT EXISTS (
                      SELECT 1 FROM scheduled_red_flower_logs l
                      WHERE l.order_id = o.order_id
                        AND l.status IN ('failed', 'cookie_expired')
                        AND datetime(l.created_at) >= datetime('now', ?)
                  )
                ORDER BY datetime(COALESCE(o.platform_completed_at, o.platform_created_at, o.platform_paid_at, o.created_at)) ASC
                LIMIT ?
                ''', (cookie_id, f'-{max(1, int(days or 10))} days', f'-{max(1, int(cooldown_minutes or 30))} minutes', max(1, min(int(limit or 5), 50))))
                orders = []
                for row in cursor.fetchall():
                    buyer_nick = self._sanitize_order_buyer_nick(row[3])
                    if not buyer_nick:
                        buyer_nick = self._lookup_buyer_nick_from_chat_messages(cookie_id, row[4], row[2])
                    orders.append({
                        'order_id': row[0],
                        'item_id': row[1],
                        'buyer_id': row[2],
                        'buyer_nick': buyer_nick,
                        'sid': row[4],
                        'order_status': row[5],
                        'cookie_id': row[6],
                        'platform_completed_at': row[7],
                        'created_at': row[8],
                        'updated_at': row[9],
                        'is_red_flower': bool(row[10]),
                        'red_flower_at': row[11],
                        'red_flower_error': row[12],
                    })
                return orders
            except Exception as e:
                logger.error(f"查询待求小红花订单失败: cookie_id={cookie_id}, error={e}")
                return []

    def delete_order(self, order_id: str, cookie_id: str = None) -> bool:
        """删除订单，可选限定所属账号。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if cookie_id is not None:
                    cursor.execute("DELETE FROM orders WHERE order_id = ? AND cookie_id = ?", (order_id, cookie_id))
                else:
                    cursor.execute("DELETE FROM orders WHERE order_id = ?", (order_id,))

                if cursor.rowcount > 0:
                    self.conn.commit()
                    logger.info(f"删除订单成功: {order_id}")
                    return True

                logger.warning(f"删除订单失败，订单不存在或无权限: {order_id}")
                return False
            except Exception as e:
                logger.error(f"删除订单失败: {order_id} - {e}")
                self.conn.rollback()
                return False

    def update_buyer_nick_by_buyer_id(self, buyer_id: str, buyer_nick: str, cookie_id: str = None):
        """根据买家ID更新所有相关订单的买家昵称

        当收到买家消息时调用此方法，自动更新该买家所有订单的昵称
        允许覆盖已有昵称，以便使用更准确的昵称替换可能不准确的值

        Args:
            buyer_id: 买家用户ID
            buyer_nick: 买家昵称
            cookie_id: Cookie ID（可选，用于限定账号）

        Returns:
            int: 更新的订单数量
        """
        if not buyer_id or not buyer_nick:
            return 0

        sanitized_buyer_nick = self._sanitize_order_buyer_nick(buyer_nick)
        if not sanitized_buyer_nick:
            return 0

        with self.lock:
            try:
                cursor = self.conn.cursor()

                # 更新该买家所有订单的昵称（允许覆盖已有值）
                if cookie_id:
                    cursor.execute('''
                    UPDATE orders SET buyer_nick = ?
                    WHERE buyer_id = ? AND cookie_id = ?
                    ''', (sanitized_buyer_nick, buyer_id, cookie_id))
                else:
                    cursor.execute('''
                    UPDATE orders SET buyer_nick = ?
                    WHERE buyer_id = ?
                    ''', (sanitized_buyer_nick, buyer_id))

                updated_count = cursor.rowcount
                self.conn.commit()

                if updated_count > 0:
                    logger.info(f"已更新买家 {buyer_id} 的 {updated_count} 个订单昵称为: {sanitized_buyer_nick}")

                return updated_count

            except Exception as e:
                logger.error(f"更新买家昵称失败: buyer_id={buyer_id} - {e}")
                self.conn.rollback()
                return 0

    def get_recent_order_by_buyer_id(self, buyer_id: str, cookie_id: str = None, status: str = None, minutes: int = 10):
        """根据买家ID获取最近的订单信息
        
        Args:
            buyer_id: 买家用户ID
            cookie_id: Cookie ID（可选，用于限定账号）
            status: 订单状态过滤（可选，如'processing'）
            minutes: 查询最近多少分钟内的订单，默认10分钟
        
        Returns:
            Dict: 订单信息，包含order_id, item_id等
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()
                
                # 构建查询条件
                conditions = ["buyer_id = ?"]
                params = [buyer_id]
                
                if cookie_id:
                    conditions.append("cookie_id = ?")
                    params.append(cookie_id)
                
                if status:
                    normalized_status = self._normalize_order_status(status) or status
                    # 兼容历史数据：待发货状态可能仍保留为 pending_delivery
                    if normalized_status == 'pending_ship':
                        conditions.append("(order_status = ? OR order_status = ? OR order_status = ? OR order_status = ?)")
                        params.extend(['pending_ship', 'pending_delivery', 'partial_success', 'partial_pending_finalize'])
                    else:
                        conditions.append("order_status = ?")
                        params.append(normalized_status)
                
                # 添加时间限制
                conditions.append("datetime(created_at) >= datetime('now', ?)")
                params.append(f'-{minutes} minutes')
                
                where_clause = " AND ".join(conditions)
                
                cursor.execute(f'''
                SELECT order_id, item_id, buyer_id, buyer_nick, sid, spec_name, spec_value,
                       spec_name_2, spec_value_2, quantity, amount, order_status, cookie_id, created_at, updated_at
                FROM orders
                WHERE {where_clause}
                ORDER BY created_at DESC
                LIMIT 1
                ''', params)

                row = cursor.fetchone()
                if row:
                    logger.info(f"根据买家ID找到最近订单: buyer_id={buyer_id}, order_id={row[0]}, item_id={row[1]}")
                    return {
                        'order_id': row[0],
                        'item_id': row[1],
                        'buyer_id': row[2],
                        'buyer_nick': row[3],
                        'sid': row[4],
                        'spec_name': row[5],
                        'spec_value': row[6],
                        'spec_name_2': row[7],
                        'spec_value_2': row[8],
                        'quantity': row[9],
                        'amount': row[10],
                        'order_status': row[11],
                        'cookie_id': row[12],
                        'created_at': row[13],
                        'updated_at': row[14]
                    }
                
                logger.warning(f"未找到买家 {buyer_id} 的最近订单 (cookie_id={cookie_id}, status={status}, minutes={minutes})")
                return None
                
            except Exception as e:
                logger.error(f"根据买家ID获取订单失败: buyer_id={buyer_id} - {e}")
                return None

    def get_recent_order_by_sid(self, sid: str, cookie_id: str = None, status: str = None, minutes: int = 10):
        """根据会话ID(sid)获取最近的订单信息
        
        用于简化消息场景：当ws消息只包含sid（如56226853668@goofish）而无法获取buyer_id时，
        通过sid查找对应的订单。
        
        Args:
            sid: 会话ID（如 56226853668@goofish 或 56226853668）
            cookie_id: Cookie ID（可选，用于限定账号）
            status: 订单状态过滤（可选，如'pending_ship'）
            minutes: 查询最近多少分钟内的订单，默认10分钟
        
        Returns:
            Dict: 订单信息，包含order_id, item_id, sid等
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()
                
                # 处理sid格式：可能是 "56226853668@goofish" 或 "56226853668"
                # 数据库中存储的可能是完整格式或纯数字格式，需要同时匹配
                sid_clean = sid.split('@')[0] if '@' in sid else sid
                
                # 构建查询条件：同时匹配完整sid和纯数字sid
                conditions = ["(sid = ? OR sid = ? OR sid LIKE ?)"]
                params = [sid, sid_clean, f"{sid_clean}@%"]
                
                if cookie_id:
                    conditions.append("cookie_id = ?")
                    params.append(cookie_id)
                
                if status:
                    normalized_status = self._normalize_order_status(status) or status
                    if normalized_status == 'pending_ship':
                        conditions.append("(order_status = ? OR order_status = ? OR order_status = ? OR order_status = ?)")
                        params.extend(['pending_ship', 'pending_delivery', 'partial_success', 'partial_pending_finalize'])
                    else:
                        conditions.append("order_status = ?")
                        params.append(normalized_status)
                
                # 添加时间限制
                conditions.append("datetime(COALESCE(updated_at, created_at)) >= datetime('now', ?)")
                params.append(f'-{minutes} minutes')
                
                where_clause = " AND ".join(conditions)
                
                sql = f'''
                SELECT order_id, item_id, buyer_id, buyer_nick, sid, spec_name, spec_value,
                       spec_name_2, spec_value_2, quantity, amount, order_status, cookie_id, created_at, updated_at
                FROM orders
                WHERE {where_clause}
                ORDER BY datetime(COALESCE(updated_at, created_at)) DESC
                LIMIT 1
                '''

                # 打印可直接执行的完整SQL语句，方便调试
                debug_sql = sql
                for param in params:
                    if param is None:
                        debug_sql = debug_sql.replace('?', 'NULL', 1)
                    elif isinstance(param, str):
                        debug_sql = debug_sql.replace('?', f"'{param}'", 1)
                    else:
                        debug_sql = debug_sql.replace('?', str(param), 1)
                logger.info(f"[get_recent_order_by_sid] 可执行SQL: {debug_sql.strip()}")

                cursor.execute(sql, params)

                row = cursor.fetchone()
                if row:
                    logger.info(f"根据sid找到最近订单: sid={sid}, order_id={row[0]}, item_id={row[1]}")
                    return {
                        'order_id': row[0],
                        'item_id': row[1],
                        'buyer_id': row[2],
                        'buyer_nick': row[3],
                        'sid': row[4],
                        'spec_name': row[5],
                        'spec_value': row[6],
                        'spec_name_2': row[7],
                        'spec_value_2': row[8],
                        'quantity': row[9],
                        'amount': row[10],
                        'order_status': row[11],
                        'cookie_id': row[12],
                        'created_at': row[13],
                        'updated_at': row[14]
                    }
                
                logger.warning(f"未找到sid {sid} 的最近订单 (cookie_id={cookie_id}, status={status}, minutes={minutes})")
                return None
                
            except Exception as e:
                logger.error(f"根据sid获取订单失败: sid={sid} - {e}")
                return None

    def find_recent_orders_by_match_context(self, sid: str = None, buyer_id: str = None, item_id: str = None,
                                            cookie_id: str = None, statuses: List[str] = None,
                                            exclude_order_id: str = None, minutes: int = 30, limit: int = 10):
        """根据会话/买家/商品匹配键获取最近订单列表。

        主要用于同一 sid 下短时间连续产生多个订单号时，做更稳妥的状态回填。
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()

                conditions = []
                params = []

                if sid:
                    sid_clean = sid.split('@')[0] if '@' in sid else sid
                    conditions.append("(sid = ? OR sid = ? OR sid LIKE ?)")
                    params.extend([sid, sid_clean, f"{sid_clean}@%"])

                if buyer_id:
                    conditions.append("buyer_id = ?")
                    params.append(buyer_id)

                if item_id:
                    conditions.append("item_id = ?")
                    params.append(item_id)

                if cookie_id:
                    conditions.append("cookie_id = ?")
                    params.append(cookie_id)

                if exclude_order_id:
                    conditions.append("order_id != ?")
                    params.append(exclude_order_id)

                if statuses:
                    normalized_statuses = []
                    for status in statuses:
                        normalized_status = self._normalize_order_status(status) or status
                        if normalized_status not in normalized_statuses:
                            normalized_statuses.append(normalized_status)

                    if normalized_statuses:
                        placeholders = ",".join(["?"] * len(normalized_statuses))
                        conditions.append(f"order_status IN ({placeholders})")
                        params.extend(normalized_statuses)

                if not conditions:
                    logger.warning("find_recent_orders_by_match_context 缺少有效查询条件，拒绝全表扫描")
                    return []

                conditions.append("datetime(COALESCE(updated_at, created_at)) >= datetime('now', ?)")
                params.append(f'-{minutes} minutes')

                sql = f'''
                SELECT order_id, item_id, buyer_id, buyer_nick, sid, spec_name, spec_value,
                       spec_name_2, spec_value_2, quantity, amount, bargain_flow_detected, bargain_success_detected, order_status, cookie_id, created_at, updated_at
                FROM orders
                WHERE {" AND ".join(conditions)}
                ORDER BY datetime(COALESCE(updated_at, created_at)) DESC, created_at DESC
                LIMIT ?
                '''
                params.append(limit)

                cursor.execute(sql, params)
                rows = cursor.fetchall()
                if not rows:
                    logger.info(
                        "根据匹配键未找到最近订单: "
                        f"sid={sid}, buyer_id={buyer_id}, item_id={item_id}, "
                        f"cookie_id={cookie_id}, statuses={statuses}, minutes={minutes}"
                    )
                    return []

                logger.info(
                    "根据匹配键找到最近订单: "
                    f"sid={sid}, buyer_id={buyer_id}, item_id={item_id}, "
                    f"count={len(rows)}, statuses={statuses}, minutes={minutes}"
                )

                orders = []
                for row in rows:
                    orders.append({
                        'order_id': row[0],
                        'item_id': row[1],
                        'buyer_id': row[2],
                        'buyer_nick': row[3],
                        'sid': row[4],
                        'spec_name': row[5],
                        'spec_value': row[6],
                        'spec_name_2': row[7],
                        'spec_value_2': row[8],
                        'quantity': row[9],
                        'amount': row[10],
                        'bargain_flow_detected': bool(row[11]),
                        'bargain_success_detected': bool(row[12]),
                        'order_status': row[13],
                        'cookie_id': row[14],
                        'created_at': row[15],
                        'updated_at': row[16],
                    })

                return orders

            except Exception as e:
                logger.error(
                    "根据匹配键获取最近订单失败: "
                    f"sid={sid}, buyer_id={buyer_id}, item_id={item_id}, error={e}"
                )
                return []

    def update_order_yifan_status(self, order_id: str, yifan_orderno: str = None,
                                  delivery_status: str = None, callback_data: str = None):
        """
        更新订单的亦凡API状态
        
        Args:
            order_id: 订单ID（用户订单号）
            yifan_orderno: 亦凡平台订单号
            delivery_status: 发货状态（delivered/processing/failed等）
            callback_data: 回调原始数据（JSON字符串）
        
        Returns:
            bool: 是否更新成功
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()
                
                # 首先检查订单是否存在
                cursor.execute("SELECT order_id, order_status FROM orders WHERE order_id = ?", (order_id,))
                existing_order = cursor.fetchone()
                if not existing_order:
                    logger.warning(f"订单不存在: {order_id}")
                    return False
                current_order_status = existing_order[1] if len(existing_order) > 1 else None
                
                # 检查是否存在yifan相关字段，如果不存在则添加
                try:
                    cursor.execute("SELECT yifan_orderno FROM orders LIMIT 1")
                except:
                    # 字段不存在，需要添加
                    logger.info("为orders表添加亦凡回调相关字段...")
                    cursor.execute("ALTER TABLE orders ADD COLUMN yifan_orderno TEXT")
                    cursor.execute("ALTER TABLE orders ADD COLUMN delivery_status TEXT")
                    cursor.execute("ALTER TABLE orders ADD COLUMN callback_data TEXT")
                    cursor.execute("ALTER TABLE orders ADD COLUMN chat_id TEXT")
                    self.conn.commit()
                    logger.info("亦凡回调字段添加完成")
                
                # 构建更新语句
                update_fields = []
                update_values = []
                
                if yifan_orderno is not None:
                    update_fields.append("yifan_orderno = ?")
                    update_values.append(yifan_orderno)
                
                if delivery_status is not None:
                    update_fields.append("delivery_status = ?")
                    update_values.append(delivery_status)

                    merged_order_status = self.resolve_external_order_status(
                        current_order_status,
                        delivery_status,
                        source='yifan_status'
                    )
                    normalized_current_status = self._normalize_order_status(current_order_status)
                    if merged_order_status and merged_order_status != normalized_current_status:
                        update_fields.append("order_status = ?")
                        update_values.append(merged_order_status)
                
                if callback_data is not None:
                    update_fields.append("callback_data = ?")
                    update_values.append(callback_data)
                
                update_fields.append("updated_at = CURRENT_TIMESTAMP")
                update_values.append(order_id)
                
                # 执行更新
                sql = f"UPDATE orders SET {', '.join(update_fields)} WHERE order_id = ?"
                cursor.execute(sql, update_values)
                
                self.conn.commit()
                logger.info(f"更新订单亦凡状态成功: {order_id} -> {delivery_status}")
                return True
                
            except Exception as e:
                logger.error(f"更新订单亦凡状态失败: {order_id} - {e}")
                self.conn.rollback()
                return False

    def get_order_info(self, order_id: str):
        """
        获取订单完整信息（包括亦凡回调相关信息）
        
        Args:
            order_id: 订单ID
        
        Returns:
            Dict: 订单信息
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()
                
                # 检查是否存在yifan相关字段
                has_yifan_fields = False
                try:
                    cursor.execute("SELECT yifan_orderno FROM orders LIMIT 1")
                    has_yifan_fields = True
                except:
                    pass
                
                if has_yifan_fields:
                    cursor.execute('''
                    SELECT order_id, item_id, buyer_id, spec_name, spec_value,
                           quantity, amount, order_status, cookie_id,
                           platform_created_at, platform_paid_at, platform_completed_at,
                           created_at, updated_at,
                           yifan_orderno, delivery_status, callback_data, chat_id
                    FROM orders WHERE order_id = ?
                    ''', (order_id,))
                    
                    row = cursor.fetchone()
                    if row:
                        return {
                            'order_id': row[0],
                            'item_id': row[1],
                            'buyer_id': row[2],
                            'spec_name': row[3],
                            'spec_value': row[4],
                            'quantity': row[5],
                            'amount': row[6],
                            'order_status': row[7],
                            'cookie_id': row[8],
                            'platform_created_at': row[9],
                            'platform_paid_at': row[10],
                            'platform_completed_at': row[11],
                            'created_at': row[12],
                            'updated_at': row[13],
                            'yifan_orderno': row[14],
                            'delivery_status': row[15],
                            'callback_data': row[16],
                            'chat_id': row[17]
                        }
                else:
                    # 使用旧的查询方式
                    cursor.execute('''
                    SELECT order_id, item_id, buyer_id, spec_name, spec_value,
                           quantity, amount, order_status, cookie_id,
                           platform_created_at, platform_paid_at, platform_completed_at,
                           created_at, updated_at
                    FROM orders WHERE order_id = ?
                    ''', (order_id,))
                    
                    row = cursor.fetchone()
                    if row:
                        return {
                            'order_id': row[0],
                            'item_id': row[1],
                            'buyer_id': row[2],
                            'spec_name': row[3],
                            'spec_value': row[4],
                            'quantity': row[5],
                            'amount': row[6],
                            'order_status': row[7],
                            'cookie_id': row[8],
                            'platform_created_at': row[9],
                            'platform_paid_at': row[10],
                            'platform_completed_at': row[11],
                            'created_at': row[12],
                            'updated_at': row[13]
                        }
                
                return None
                
            except Exception as e:
                logger.error(f"获取订单信息失败: {order_id} - {e}")
                return None

    def get_order_by_yifan_orderno(self, yifan_orderno: str):
        """
        根据亦凡订单号查找订单信息
        
        Args:
            yifan_orderno: 亦凡平台订单号
        
        Returns:
            Dict: 订单信息，如果未找到返回None
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()
                
                # 检查是否存在yifan相关字段
                try:
                    cursor.execute("SELECT yifan_orderno FROM orders LIMIT 1")
                except:
                    logger.warning("orders表不包含yifan_orderno字段")
                    return None
                
                cursor.execute('''
                SELECT order_id, item_id, buyer_id, spec_name, spec_value,
                       quantity, amount, order_status, cookie_id, created_at, updated_at,
                       yifan_orderno, delivery_status, callback_data, chat_id
                FROM orders WHERE yifan_orderno = ?
                ''', (yifan_orderno,))
                
                row = cursor.fetchone()
                if row:
                    return {
                        'order_id': row[0],
                        'item_id': row[1],
                        'buyer_id': row[2],
                        'spec_name': row[3],
                        'spec_value': row[4],
                        'quantity': row[5],
                        'amount': row[6],
                        'order_status': row[7],
                        'cookie_id': row[8],
                        'created_at': row[9],
                        'updated_at': row[10],
                        'yifan_orderno': row[11],
                        'delivery_status': row[12],
                        'callback_data': row[13],
                        'chat_id': row[14]
                    }
                
                return None
                
            except Exception as e:
                logger.error(f"根据亦凡订单号查找订单失败: {yifan_orderno} - {e}")
                return None

    def update_order_chat_id(self, order_id: str, chat_id: str):
        """
        更新订单的chat_id（用于后续回调通知）
        
        Args:
            order_id: 订单ID
            chat_id: 聊天ID
        
        Returns:
            bool: 是否更新成功
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()
                
                # 检查是否存在chat_id字段，如果不存在则添加
                try:
                    cursor.execute("SELECT chat_id FROM orders LIMIT 1")
                except:
                    logger.info("为orders表添加chat_id字段...")
                    cursor.execute("ALTER TABLE orders ADD COLUMN chat_id TEXT")
                    self.conn.commit()
                
                cursor.execute("UPDATE orders SET chat_id = ? WHERE order_id = ?", (chat_id, order_id))
                self.conn.commit()
                return True
                
            except Exception as e:
                logger.error(f"更新订单chat_id失败: {order_id} - {e}")
                return False

    def delete_table_record(self, table_name: str, record_id: str):
        """删除指定表的指定记录"""
        with self.lock:
            try:
                cursor = self.conn.cursor()

                # 根据表名确定主键字段
                primary_key_map = {
                    'users': 'id',
                    'cookies': 'id',
                    'cookie_status': 'id',
                    'keywords': 'id',
                    'default_replies': 'id',
                    'default_reply_records': 'id',
                    'item_replay': 'item_id',
                    'ai_reply_settings': 'id',
                    'ai_conversations': 'id',
                    'ai_item_cache': 'id',
                    'item_info': 'id',
                    'message_notifications': 'id',
                    'cards': 'id',
                    'delivery_rules': 'id',
                    'notification_channels': 'id',
                    'user_settings': 'id',
                    'system_settings': 'id',
                    'email_verifications': 'id',
                    'captcha_codes': 'id',
                    'orders': 'order_id'
                }

                primary_key = primary_key_map.get(table_name, 'id')

                # 删除记录
                cursor.execute(f"DELETE FROM {table_name} WHERE {primary_key} = ?", (record_id,))

                if cursor.rowcount > 0:
                    self.conn.commit()
                    logger.info(f"删除表记录成功: {table_name}.{record_id}")
                    return True
                else:
                    logger.warning(f"删除表记录失败，记录不存在: {table_name}.{record_id}")
                    return False

            except Exception as e:
                logger.error(f"删除表记录失败: {table_name}.{record_id} - {e}")
                self.conn.rollback()
                return False

    def clear_table_data(self, table_name: str):
        """清空指定表的所有数据"""
        with self.lock:
            try:
                cursor = self.conn.cursor()

                # 清空表数据
                cursor.execute(f"DELETE FROM {table_name}")

                # 重置自增ID（如果有的话）
                cursor.execute(f"DELETE FROM sqlite_sequence WHERE name = ?", (table_name,))

                self.conn.commit()
                logger.info(f"清空表数据成功: {table_name}")
                return True

            except Exception as e:
                logger.error(f"清空表数据失败: {table_name} - {e}")
                self.conn.rollback()
                return False

    def upgrade_keywords_table_for_image_support(self, cursor):
        """升级keywords表以支持图片关键词"""
        try:
            logger.info("开始升级keywords表以支持图片关键词...")

            # 检查是否已经有type字段
            cursor.execute("PRAGMA table_info(keywords)")
            columns = [column[1] for column in cursor.fetchall()]

            if 'type' not in columns:
                logger.info("添加type字段到keywords表...")
                cursor.execute("ALTER TABLE keywords ADD COLUMN type TEXT DEFAULT 'text'")

            if 'image_url' not in columns:
                logger.info("添加image_url字段到keywords表...")
                cursor.execute("ALTER TABLE keywords ADD COLUMN image_url TEXT")

            # 为现有记录设置默认类型
            cursor.execute("UPDATE keywords SET type = 'text' WHERE type IS NULL")

            logger.info("keywords表升级完成")
            return True

        except Exception as e:
            logger.error(f"升级keywords表失败: {e}")
            raise
    def get_item_replay(self, item_id: str) -> Optional[Dict[str, Any]]:
        """
        根据商品ID获取商品回复信息，并返回统一格式

        Args:
            item_id (str): 商品ID

        Returns:
            Optional[Dict[str, Any]]: 商品回复信息字典（统一格式），找不到返回 None
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('''
                    SELECT reply_content FROM item_replay
                    WHERE item_id = ?
                ''', (item_id,))

                row = cursor.fetchone()
                if row:
                    (reply_content,) = row
                    return {
                        'reply_content': reply_content or ''
                    }
                return None
        except Exception as e:
            logger.error(f"获取商品回复失败: {e}")
            return None

    def get_item_reply(self, cookie_id: str, item_id: str) -> Optional[Dict[str, Any]]:
        """
        获取指定账号和商品的回复内容

        Args:
            cookie_id (str): 账号ID
            item_id (str): 商品ID

        Returns:
            Dict: 包含回复内容的字典，如果不存在返回None
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('''
                    SELECT reply_content, created_at, updated_at
                    FROM item_replay
                    WHERE cookie_id = ? AND item_id = ?
                ''', (cookie_id, item_id))

                row = cursor.fetchone()
                if row:
                    return {
                        'reply_content': row[0] or '',
                        'created_at': row[1],
                        'updated_at': row[2]
                    }
                return None
        except Exception as e:
            logger.error(f"获取指定商品回复失败: {e}")
            return None

    def get_item_auto_reply_context(self, cookie_id: str, item_id: str) -> str:
        """获取指定商品的自动回复内容与商品专用关键词，整理为 AI 提示词参考文本。"""
        normalized_item_id = str(item_id or '').strip()
        if (
            not cookie_id
            or not normalized_item_id
            or normalized_item_id.startswith('auto_')
            or normalized_item_id in ('未知商品', 'test_item')
        ):
            return ''
        try:
            from utils.ai_item_context import format_item_auto_reply_context

            item_reply = self.get_item_reply(cookie_id, normalized_item_id)
            reply_content = item_reply.get('reply_content', '') if item_reply else ''
            item_keywords = self.get_keywords_by_item_id(cookie_id, normalized_item_id)
            return format_item_auto_reply_context(reply_content, item_keywords)
        except Exception as e:
            logger.debug(f"获取商品自动回复上下文失败: cookie_id={cookie_id}, item_id={normalized_item_id}, error={e}")
            return ''

    def get_item_chat_history_context(
        self,
        cookie_id: str,
        item_id: str,
        exclude_chat_id: str = None,
        max_pairs: int = 8,
        max_chars: int = 1200,
        scan_limit: int = 200,
    ) -> str:
        """从同账号同商品的历史会话中提取去噪脱敏后的问答摘要（排除当前会话）。"""
        normalized_item_id = str(item_id or '').strip()
        if (
            not cookie_id
            or not normalized_item_id
            or normalized_item_id.startswith('auto_')
            or normalized_item_id in ('未知商品', 'test_item')
        ):
            return ''

        norm_exclude_chat = str(exclude_chat_id or '').strip().split('@')[0]
        try:
            from utils.ai_item_context import build_item_chat_history_context

            # 先在锁内读取原始记录，释放锁后再执行正则去噪与脱敏清洗，避免长时间持锁
            with self.lock:
                cursor = self.conn.cursor()
                if norm_exclude_chat:
                    cursor.execute('''
                        SELECT id, chat_id, content, content_type, direction, reply_source
                        FROM chat_messages
                        WHERE cookie_id = ? AND item_id = ? AND chat_id != ?
                        ORDER BY id DESC LIMIT ?
                    ''', (cookie_id, normalized_item_id, norm_exclude_chat, scan_limit))
                else:
                    cursor.execute('''
                        SELECT id, chat_id, content, content_type, direction, reply_source
                        FROM chat_messages
                        WHERE cookie_id = ? AND item_id = ?
                        ORDER BY id DESC LIMIT ?
                    ''', (cookie_id, normalized_item_id, scan_limit))
                chat_rows = cursor.fetchall()

            if chat_rows:
                ordered_msgs = [
                    {
                        'chat_id': row[1],
                        'content': row[2],
                        'content_type': row[3],
                        'direction': row[4],
                        'reply_source': row[5],
                    }
                    for row in reversed(chat_rows)
                ]
                summary = build_item_chat_history_context(
                    ordered_msgs, max_pairs=max_pairs, max_chars=max_chars
                )
                if summary:
                    return summary

            # 兜底：若 chat_messages 暂无有效记录，则回查 ai_conversations（同样释放锁后再清洗）
            with self.lock:
                cursor = self.conn.cursor()
                if norm_exclude_chat:
                    cursor.execute('''
                        SELECT id, chat_id, role, content
                        FROM ai_conversations
                        WHERE cookie_id = ? AND item_id = ?
                          AND chat_id NOT LIKE 'test_%' AND chat_id != ?
                        ORDER BY id DESC LIMIT ?
                    ''', (cookie_id, normalized_item_id, norm_exclude_chat, scan_limit))
                else:
                    cursor.execute('''
                        SELECT id, chat_id, role, content
                        FROM ai_conversations
                        WHERE cookie_id = ? AND item_id = ?
                          AND chat_id NOT LIKE 'test_%'
                        ORDER BY id DESC LIMIT ?
                    ''', (cookie_id, normalized_item_id, scan_limit))
                ai_rows = cursor.fetchall()

            if ai_rows:
                ordered_ai_msgs = [
                    {
                        'chat_id': row[1],
                        'direction': 2 if row[2] == 'user' else 1,
                        'content': row[3],
                        'content_type': 1,
                        'reply_source': 'AI' if row[2] != 'user' else '',
                    }
                    for row in reversed(ai_rows)
                ]
                return build_item_chat_history_context(
                    ordered_ai_msgs, max_pairs=max_pairs, max_chars=max_chars
                )
            return ''
        except Exception as e:
            logger.debug(
                f"获取同商品历史聊天摘要失败: cookie_id={cookie_id}, item_id={normalized_item_id}, error={e}"
            )
            return ''

    def get_item_chat_counts_by_cookie(self, cookie_id: str) -> Dict[str, int]:
        """按商品统计当前账号下 chat_messages 的历史消息条数。"""
        if not cookie_id:
            return {}
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('''
                    SELECT item_id, COUNT(*)
                    FROM chat_messages
                    WHERE cookie_id = ?
                      AND item_id IS NOT NULL AND TRIM(item_id) != ''
                      AND item_id NOT LIKE 'auto_%'
                    GROUP BY item_id
                ''', (cookie_id,))
                return {
                    str(row[0]).strip(): int(row[1] or 0)
                    for row in cursor.fetchall()
                    if row[0]
                }
        except Exception as e:
            logger.debug(f"统计商品历史聊天数失败: cookie_id={cookie_id}, error={e}")
            return {}

    def update_item_reply(self, cookie_id: str, item_id: str, reply_content: str) -> bool:
        """
        更新指定cookie和item的回复内容及更新时间

        Args:
            cookie_id (str): 账号ID
            item_id (str): 商品ID
            reply_content (str): 回复内容

        Returns:
            bool: 更新成功返回True，失败返回False
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('''
                    UPDATE item_replay
                    SET reply_content = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE cookie_id = ? AND item_id = ?
                ''', (reply_content, cookie_id, item_id))

                if cursor.rowcount == 0:
                    # 如果没更新到，说明该条记录不存在，可以考虑插入
                    cursor.execute('''
                        INSERT INTO item_replay (item_id, cookie_id, reply_content, created_at, updated_at)
                        VALUES (?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    ''', (item_id, cookie_id, reply_content))

                self.conn.commit()
            return True
        except Exception as e:
            logger.error(f"更新商品回复失败: {e}")
            return False

    def get_itemReplays_by_cookie(self, cookie_id: str) -> List[Dict]:
        """获取指定Cookie的所有商品信息

        Args:
            cookie_id: Cookie ID

        Returns:
            List[Dict]: 商品信息列表
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('''
                SELECT r.item_id, r.cookie_id, r.reply_content, r.created_at, r.updated_at, i.item_title, i.item_detail
                    FROM item_replay r
                    LEFT JOIN item_info i ON i.item_id = r.item_id
                    WHERE r.cookie_id = ?
                    ORDER BY r.updated_at DESC
                ''', (cookie_id,))

                columns = [description[0] for description in cursor.description]
                items = []

                for row in cursor.fetchall():
                    item_info = dict(zip(columns, row))

                    items.append(item_info)

                return items

        except Exception as e:
            logger.error(f"获取Cookie商品信息失败: {e}")
            return []

    def delete_item_reply(self, cookie_id: str, item_id: str) -> bool:
        """
        删除指定 cookie_id 和 item_id 的商品回复

        Args:
            cookie_id: Cookie ID
            item_id: 商品ID

        Returns:
            bool: 删除成功返回 True，失败返回 False
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('''
                    DELETE FROM item_replay
                    WHERE cookie_id = ? AND item_id = ?
                ''', (cookie_id, item_id))
                self.conn.commit()
                # 判断是否有删除行
                return cursor.rowcount > 0
        except Exception as e:
            logger.error(f"删除商品回复失败: {e}")
            return False

    def batch_delete_item_replies(self, items: List[Dict[str, str]]) -> Dict[str, int]:
        """
        批量删除商品回复

        Args:
            items: List[Dict] 每个字典包含 cookie_id 和 item_id

        Returns:
            Dict[str, int]: 返回成功和失败的数量，例如 {"success_count": 3, "failed_count": 1}
        """
        success_count = 0
        failed_count = 0

        try:
            with self.lock:
                cursor = self.conn.cursor()
                for item in items:
                    cookie_id = item.get('cookie_id')
                    item_id = item.get('item_id')
                    if not cookie_id or not item_id:
                        failed_count += 1
                        continue
                    cursor.execute('''
                        DELETE FROM item_replay
                        WHERE cookie_id = ? AND item_id = ?
                    ''', (cookie_id, item_id))
                    if cursor.rowcount > 0:
                        success_count += 1
                    else:
                        failed_count += 1
                self.conn.commit()
        except Exception as e:
            logger.error(f"批量删除商品回复失败: {e}")
            # 整体失败则视为全部失败
            return {"success_count": 0, "failed_count": len(items)}

        return {"success_count": success_count, "failed_count": failed_count}

    # ==================== 风控日志管理 ====================

    def _serialize_risk_control_event_meta(self, event_meta: Any) -> Optional[str]:
        if event_meta is None:
            return None
        if isinstance(event_meta, str):
            text = event_meta.strip()
            return text or None
        try:
            return json.dumps(event_meta, ensure_ascii=False, sort_keys=True)
        except Exception as e:
            logger.warning(f"序列化风控日志event_meta失败: {e}")
            return None

    def _decode_risk_control_event_meta(self, event_meta: Any) -> Optional[Any]:
        if event_meta is None:
            return None
        if isinstance(event_meta, (dict, list)):
            return event_meta
        if not isinstance(event_meta, str):
            return None
        text = event_meta.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except Exception:
            return text

    def _extract_legacy_risk_duration_ms(self, *values: Any) -> Optional[int]:
        duration_pattern = re.compile(r'耗时[:：]\s*([0-9]+(?:\.[0-9]+)?)\s*秒')
        for value in values:
            text = str(value or '').strip()
            if not text:
                continue
            match = duration_pattern.search(text)
            if not match:
                continue
            try:
                return max(0, int(float(match.group(1)) * 1000))
            except Exception:
                continue
        return None

    def _extract_legacy_verification_url(self, *values: Any) -> Optional[str]:
        url_pattern = re.compile(r'https?://\S+')
        for value in values:
            text = str(value or '').strip()
            if not text:
                continue
            match = url_pattern.search(text)
            if match:
                return match.group(0).rstrip('),，。；;')
        return None

    def _build_legacy_verification_meta(self, verification_url: str = None) -> Optional[Dict[str, Any]]:
        text = str(verification_url or '').strip()
        if not text:
            return None

        try:
            parsed = urlparse(text)
            if not parsed.scheme and not parsed.netloc:
                return {'verification_source': text[:120]}

            meta: Dict[str, Any] = {
                'verification_host': parsed.netloc or None,
                'verification_path': parsed.path or None,
            }
            query = parse_qs(parsed.query or '')
            x5secdata = query.get('x5secdata', [None])[0]
            if x5secdata:
                meta['verification_token_hash'] = hashlib.sha256(x5secdata.encode('utf-8')).hexdigest()[:16]
            action = query.get('action', [None])[0]
            if action:
                meta['verification_action'] = action
            step = query.get('x5step', [None])[0]
            if step:
                meta['verification_step'] = step
            return {key: value for key, value in meta.items() if value is not None}
        except Exception:
            return {'verification_source': text[:120]}

    def _infer_legacy_risk_trigger_scene(self, log_info: Dict[str, Any]) -> Optional[str]:
        existing = str(log_info.get('trigger_scene') or '').strip()
        if existing:
            return existing

        event_type = str(log_info.get('event_type') or '').strip()
        description = str(log_info.get('event_description') or '').strip()
        processing_result = str(log_info.get('processing_result') or '').strip()
        error_message = str(log_info.get('error_message') or '').strip()
        combined_text = ' '.join(part for part in (description, processing_result, error_message) if part)
        lower_text = combined_text.lower()

        if '手动触发账密cookie刷新' in description or '账密登录方式' in description:
            return 'manual_password_refresh'
        if '手动触发扫码cookie刷新' in description:
            return 'manual_qr_refresh'
        if '扫码登录获取真实cookie' in description:
            return 'qr_login'

        if event_type in {'face_verify', 'sms_verify', 'qr_verify', 'unknown', 'password_error'}:
            return 'password_login'

        if '连续失败5次' in description or '关键api不可用' in lower_text or 'cookie验证失败' in description:
            return 'auto_cookie_refresh'

        if 'token刷新' in combined_text or '令牌' in combined_text or 'session过期' in lower_text or 'token' in lower_text:
            return 'token_refresh'

        if event_type == 'cookie_refresh':
            return 'auto_cookie_refresh'

        return None

    def _get_risk_trigger_scene_label(self, trigger_scene: Optional[str]) -> Optional[str]:
        scene = str(trigger_scene or '').strip()
        if not scene:
            return None
        scene_labels = {
            'token_refresh': 'Token刷新',
            'auto_cookie_refresh': '自动Cookie刷新',
            'manual_password_refresh': '手动账密刷新',
            'manual_qr_refresh': '手动扫码刷新',
            'password_login': '密码登录',
            'qr_login': '扫码登录',
        }
        return scene_labels.get(scene, scene)

    def _compact_legacy_risk_description(self, log_info: Dict[str, Any]) -> str:
        description = str(log_info.get('event_description') or '').strip()
        if not description:
            return ''

        event_type = str(log_info.get('event_type') or '').strip()
        trigger_scene = self._get_risk_trigger_scene_label(log_info.get('trigger_scene'))
        lower_description = description.lower()

        if event_type == 'slider_captcha' and ('滑块验证' in description or 'url:' in lower_description):
            return f"检测到滑块验证（{trigger_scene}）" if trigger_scene else '检测到滑块验证'

        if event_type == 'token_expired':
            if 'session过期' in lower_description:
                return '检测到Session过期'
            if '令牌过期' in description:
                return '检测到令牌过期'
            return '检测到令牌/Session过期'

        if event_type == 'cookie_refresh':
            replacements = {
                '手动触发Cookie刷新（账密登录方式）': '手动触发账密Cookie刷新',
                '手动触发Cookie刷新（扫码登录方式）': '手动触发扫码Cookie刷新',
                '令牌/Session过期触发Cookie刷新和实例重启': '令牌/Session过期触发Cookie刷新',
                '连续失败5次触发Cookie刷新和实例重启': '连续失败5次触发Cookie刷新',
                'Cookie验证失败(关键API不可用)触发Cookie刷新和实例重启': 'Cookie验证失败（关键API不可用）触发Cookie刷新',
                '滑块成功后Token预热失败触发Cookie刷新和实例重启': '滑块成功后Token预热失败，触发Cookie刷新',
            }
            if description in replacements:
                return replacements[description]

        compacted = re.sub(r'[，,]?\s*URL[:：]\s*https?://\S+', '', description, flags=re.IGNORECASE)
        compacted = re.sub(r'https?://\S+', '', compacted)
        compacted = compacted.replace('准备刷新Cookie并重启实例', '准备刷新Cookie')
        compacted = compacted.replace('触发Cookie刷新和实例重启', '触发Cookie刷新')
        compacted = compacted.replace('  ', ' ')
        compacted = compacted.strip(' ，,;；')
        return compacted or description

    def _compact_legacy_risk_processing_result(self, log_info: Dict[str, Any]) -> str:
        processing_result = str(log_info.get('processing_result') or '').strip()
        if not processing_result:
            return ''

        event_type = str(log_info.get('event_type') or '').strip()
        error_message = str(log_info.get('error_message') or '').strip()
        lower_result = processing_result.lower()

        if event_type == 'slider_captcha':
            if '滑块验证成功' in processing_result:
                return '滑块验证成功，已获取新Cookie'

            reason_match = re.search(r'原因[:：]\s*(.+)$', processing_result)
            if reason_match:
                reason = reason_match.group(1).strip(' ，,;；')
                if '未获取到新cookies' in reason or '未获取到新cookie' in reason.lower():
                    reason = '未获取到新Cookie'
                elif '触发闲鱼风控验证' in reason:
                    reason = '触发闲鱼风控验证'
                return f'滑块验证失败（{reason}）'

            if '触发闲鱼风控验证' in processing_result or '触发闲鱼风控验证' in error_message:
                return '滑块验证失败（触发闲鱼风控验证）'

        if event_type == 'cookie_refresh':
            if '扫码登录真实Cookie获取成功，账号任务已启动' in processing_result:
                if 'Token预热未完成' in processing_result:
                    return '真实Cookie获取成功，Token预热待重试'
                return '真实Cookie获取成功，账号任务已启动'

            cookie_refresh_result_map = {
                'Cookie刷新成功': 'Cookie刷新成功',
                '扫码登录真实Cookie获取成功，但未切换到新任务': '真实Cookie获取成功，但未切换到新任务',
                '密码登录刷新Cookie成功，实例已重启': '密码登录刷新Cookie成功，实例已重启',
            }
            if processing_result in cookie_refresh_result_map:
                return cookie_refresh_result_map[processing_result]

        compacted = re.sub(r'[，,]\s*耗时[:：]\s*[0-9]+(?:\.[0-9]+)?\s*秒', '', processing_result)
        compacted = re.sub(r'[，,]\s*cookies?长度[:：]?\s*\d+', '', compacted, flags=re.IGNORECASE)
        compacted = compacted.replace('未获取到新cookies', '未获取到新Cookie')
        compacted = compacted.replace('未获取到新cookie', '未获取到新Cookie')
        compacted = compacted.replace('  ', ' ')
        compacted = compacted.strip(' ，,;；')
        return compacted or processing_result

    def _compact_legacy_risk_error_message(self, log_info: Dict[str, Any]) -> str:
        error_message = str(log_info.get('error_message') or '').strip()
        if not error_message:
            return ''

        compact_mappings = {
            "cannot access local variable 'is_refresh_mode' where it is not associated with a value": '账密刷新流程变量异常',
            '真实Cookie已获取，但首次Token初始化失败，未切换到新的账号任务': '真实Cookie已获取，但首次Token初始化失败',
            '当前登录页被风控拦截，出现前置滑块，请稍后重试': '当前登录页被风控拦截',
        }
        if error_message in compact_mappings:
            return compact_mappings[error_message]

        if 'No space left on device' in error_message:
            return '磁盘空间不足'

        if '触发闲鱼风控验证' in error_message:
            return '触发闲鱼风控验证'

        if error_message.startswith('触发场景:') and 'URL:' in error_message:
            if '密码登录' in error_message:
                return '密码登录触发验证'
            if '扫码登录' in error_message:
                return '扫码登录触发验证'
            return '触发身份验证'

        if error_message.startswith('滑块验证失败：'):
            reason = error_message.split('：', 1)[1].strip()
            return f'滑块验证失败（{reason}）' if reason else '滑块验证失败'

        compacted = re.sub(r'[，,]?\s*URL[:：]\s*https?://\S+', '', error_message, flags=re.IGNORECASE)
        compacted = re.sub(r'https?://\S+', '', compacted)
        compacted = compacted.replace('  ', ' ')
        compacted = compacted.strip(' ，,;；')
        return compacted or error_message

    def _normalize_legacy_risk_log(self, log_info: Dict[str, Any]) -> Dict[str, Any]:
        normalized = dict(log_info)
        session_id = str(normalized.get('session_id') or '').strip()
        trigger_scene = str(normalized.get('trigger_scene') or '').strip()
        result_code = str(normalized.get('result_code') or '').strip()
        raw_meta = normalized.get('event_meta')
        duration_ms = normalized.get('duration_ms')

        is_legacy = not any([session_id, trigger_scene, result_code, raw_meta, duration_ms])

        inferred_trigger_scene = self._infer_legacy_risk_trigger_scene(normalized)
        if inferred_trigger_scene and not trigger_scene:
            normalized['trigger_scene'] = inferred_trigger_scene

        if duration_ms in (None, ''):
            inferred_duration_ms = self._extract_legacy_risk_duration_ms(
                normalized.get('processing_result'),
                normalized.get('error_message'),
                normalized.get('event_description'),
            )
            if inferred_duration_ms is not None:
                normalized['duration_ms'] = inferred_duration_ms

        if not raw_meta:
            verification_url = self._extract_legacy_verification_url(
                normalized.get('event_description'),
                normalized.get('error_message'),
            )
            legacy_meta = self._build_legacy_verification_meta(verification_url)
            if legacy_meta:
                legacy_meta['legacy_record'] = True
                if normalized.get('trigger_scene'):
                    legacy_meta['trigger_scene'] = normalized.get('trigger_scene')
                normalized['event_meta'] = legacy_meta
        elif isinstance(raw_meta, dict) and is_legacy:
            legacy_meta = dict(raw_meta)
            legacy_meta.setdefault('legacy_record', True)
            if normalized.get('trigger_scene'):
                legacy_meta.setdefault('trigger_scene', normalized.get('trigger_scene'))
            normalized['event_meta'] = legacy_meta

        normalized['event_description_display'] = self._compact_legacy_risk_description(normalized) or normalized.get('event_description') or '-'
        if is_legacy:
            normalized['processing_result_display'] = self._compact_legacy_risk_processing_result(normalized) or normalized.get('processing_result') or ''
            normalized['error_message_display'] = self._compact_legacy_risk_error_message(normalized) or normalized.get('error_message') or ''
        else:
            normalized['processing_result_display'] = normalized.get('processing_result') or ''
            normalized['error_message_display'] = normalized.get('error_message') or ''
        normalized['is_legacy'] = is_legacy
        normalized['session_display'] = session_id or ('历史记录' if is_legacy else '--')
        return normalized

    def _normalize_risk_log_datetime_param(self, value: Any, end_of_day: bool = False) -> Optional[str]:
        text = str(value or '').strip()
        if not text:
            return None
        if len(text) == 10 and text.count('-') == 2:
            suffix = '23:59:59' if end_of_day else '00:00:00'
            return f"{text} {suffix}"
        return text[:19]

    def _build_risk_control_log_filters(
        self,
        alias: str = '',
        cookie_id: str = None,
        processing_status: str = None,
        event_type: str = None,
        trigger_scene: str = None,
        session_id: str = None,
        result_code: str = None,
        date_from: str = None,
        date_to: str = None,
    ) -> Tuple[List[str], List[Any]]:
        prefix = ''
        if alias:
            prefix = alias if alias.endswith('.') else f"{alias}."

        conditions: List[str] = []
        params: List[Any] = []

        filter_specs = [
            ('cookie_id', cookie_id),
            ('processing_status', processing_status),
            ('event_type', event_type),
            ('trigger_scene', trigger_scene),
            ('session_id', session_id),
            ('result_code', result_code),
        ]
        for column_name, raw_value in filter_specs:
            value = str(raw_value or '').strip()
            if not value:
                continue
            conditions.append(f"{prefix}{column_name} = ?")
            params.append(value)

        normalized_from = self._normalize_risk_log_datetime_param(date_from, end_of_day=False)
        if normalized_from:
            conditions.append(f"datetime({prefix}created_at) >= datetime(?)")
            params.append(normalized_from)

        normalized_to = self._normalize_risk_log_datetime_param(date_to, end_of_day=True)
        if normalized_to:
            conditions.append(f"datetime({prefix}created_at) <= datetime(?)")
            params.append(normalized_to)

        return conditions, params

    def add_risk_control_log(self, cookie_id: str, event_type: str = 'slider_captcha',
                           event_description: str = None, processing_result: str = None,
                           processing_status: str = 'processing', error_message: str = None,
                           session_id: str = None, trigger_scene: str = None,
                           result_code: str = None, captcha_engine: str = None,
                           event_meta: Any = None,
                           duration_ms: Optional[int] = None):
        """
        添加风控日志记录

        Args:
            cookie_id: Cookie ID
            event_type: 事件类型，默认为'slider_captcha'
            event_description: 事件描述
            processing_result: 处理结果
            processing_status: 处理状态 ('processing', 'success', 'failed')
            error_message: 错误信息
            session_id: 事件链路ID
            trigger_scene: 触发场景
            result_code: 结果代码
            event_meta: 结构化扩展信息
            duration_ms: 处理耗时（毫秒）

        Returns:
            int or None: 添加成功返回日志ID，失败返回None
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('''
                    INSERT INTO risk_control_logs
                    (cookie_id, event_type, session_id, trigger_scene, result_code, captcha_engine, event_description,
                     event_meta, processing_result, processing_status, error_message, duration_ms)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    cookie_id,
                    event_type,
                    session_id,
                    trigger_scene,
                    result_code,
                    captcha_engine,
                    event_description,
                    self._serialize_risk_control_event_meta(event_meta),
                    processing_result,
                    processing_status,
                    error_message,
                    int(duration_ms) if duration_ms is not None else None,
                ))
                self.conn.commit()
                return cursor.lastrowid
        except Exception as e:
            logger.error(f"添加风控日志失败: {e}")
            return None

    def update_risk_control_log(self, log_id: int, event_description: str = None,
                              processing_result: str = None, processing_status: str = None,
                              error_message: str = None, session_id: str = None,
                              trigger_scene: str = None, result_code: str = None,
                              captcha_engine: str = None,
                              event_meta: Any = None, duration_ms: Optional[int] = None) -> bool:
        """
        更新风控日志记录

        Args:
            log_id: 日志ID
            event_description: 事件描述
            processing_result: 处理结果
            processing_status: 处理状态
            error_message: 错误信息
            session_id: 事件链路ID
            trigger_scene: 触发场景
            result_code: 结果代码
            event_meta: 结构化扩展信息
            duration_ms: 处理耗时（毫秒）

        Returns:
            bool: 更新成功返回True，失败返回False
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()

                # 构建更新语句
                update_fields = []
                params = []

                if event_description is not None:
                    update_fields.append("event_description = ?")
                    params.append(event_description)

                if processing_result is not None:
                    update_fields.append("processing_result = ?")
                    params.append(processing_result)

                if processing_status is not None:
                    update_fields.append("processing_status = ?")
                    params.append(processing_status)

                if error_message is not None:
                    update_fields.append("error_message = ?")
                    params.append(error_message)

                if session_id is not None:
                    update_fields.append("session_id = ?")
                    params.append(session_id)

                if trigger_scene is not None:
                    update_fields.append("trigger_scene = ?")
                    params.append(trigger_scene)

                if result_code is not None:
                    update_fields.append("result_code = ?")
                    params.append(result_code)

                if captcha_engine is not None:
                    update_fields.append("captcha_engine = ?")
                    params.append(captcha_engine)

                if event_meta is not None:
                    update_fields.append("event_meta = ?")
                    params.append(self._serialize_risk_control_event_meta(event_meta))

                if duration_ms is not None:
                    update_fields.append("duration_ms = ?")
                    params.append(int(duration_ms))

                if update_fields:
                    update_fields.append("updated_at = CURRENT_TIMESTAMP")
                    params.append(log_id)

                    sql = f"UPDATE risk_control_logs SET {', '.join(update_fields)} WHERE id = ?"
                    cursor.execute(sql, params)
                    self.conn.commit()
                    return cursor.rowcount > 0

                return False
        except Exception as e:
            logger.error(f"更新风控日志失败: {e}")
            return False

    def resolve_pending_verification_risk_logs(self, cookie_id: str,
                                               processing_result: str = '验证已完成',
                                               result_code: str = 'verification_resolved') -> int:
        """将指定账号所有悬挂在 processing/pending 状态的验证类风控日志批量置为成功。

        人脸/扫码等验证在检测阶段会写入 processing 状态日志，验证完成后若不回填，
        前端"查看验证截图"会一直把历史截图当成待处理验证展示。

        Returns:
            int: 更新的记录数
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute(
                    """
                    UPDATE risk_control_logs
                    SET processing_status = 'success',
                        processing_result = ?,
                        result_code = ?,
                        error_message = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE cookie_id = ?
                      AND event_type IN ('face_verify', 'qr_verify', 'sms_verify', 'unknown')
                      AND processing_status IN ('processing', 'pending')
                    """,
                    (processing_result, result_code, str(cookie_id)),
                )
                self.conn.commit()
                return cursor.rowcount
        except Exception as e:
            logger.error(f"批量回填验证风控日志状态失败: {e}")
            return 0

    def get_risk_control_logs(self, cookie_id: str = None, processing_status: str = None,
                              event_type: str = None, trigger_scene: str = None,
                              session_id: str = None, result_code: str = None,
                              date_from: str = None, date_to: str = None,
                              limit: int = 100, offset: int = 0) -> List[Dict]:
        """
        获取风控日志列表

        Args:
            cookie_id: Cookie ID，为None时获取所有日志
            processing_status: 处理状态，为None时不过滤状态
            event_type: 事件类型
            trigger_scene: 触发场景
            session_id: 事件链路ID
            result_code: 结果代码
            date_from: 开始时间
            date_to: 结束时间
            limit: 限制返回数量
            offset: 偏移量

        Returns:
            List[Dict]: 风控日志列表
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()

                query = '''
                    SELECT r.*, c.id as cookie_name
                    FROM risk_control_logs r
                    LEFT JOIN cookies c ON r.cookie_id = c.id
                '''
                conditions, params = self._build_risk_control_log_filters(
                    alias='r',
                    cookie_id=cookie_id,
                    processing_status=processing_status,
                    event_type=event_type,
                    trigger_scene=trigger_scene,
                    session_id=session_id,
                    result_code=result_code,
                    date_from=date_from,
                    date_to=date_to,
                )

                if conditions:
                    query += ' WHERE ' + ' AND '.join(conditions)

                query += ' ORDER BY datetime(COALESCE(r.updated_at, r.created_at)) DESC, r.id DESC LIMIT ? OFFSET ?'
                params.extend([limit, offset])
                cursor.execute(query, params)

                columns = [description[0] for description in cursor.description]
                logs = []

                for row in cursor.fetchall():
                    log_info = dict(zip(columns, row))
                    log_info['event_meta'] = self._decode_risk_control_event_meta(log_info.get('event_meta'))
                    logs.append(self._normalize_legacy_risk_log(log_info))

                return logs
        except Exception as e:
            logger.error(f"获取风控日志失败: {e}")
            return []

    def get_risk_control_logs_count(self, cookie_id: str = None, processing_status: str = None,
                                    event_type: str = None, trigger_scene: str = None,
                                    session_id: str = None, result_code: str = None,
                                    date_from: str = None, date_to: str = None) -> int:
        """
        获取风控日志总数

        Args:
            cookie_id: Cookie ID，为None时获取所有日志数量
            processing_status: 处理状态，为None时不过滤状态
            event_type: 事件类型
            trigger_scene: 触发场景
            session_id: 事件链路ID
            result_code: 结果代码
            date_from: 开始时间
            date_to: 结束时间

        Returns:
            int: 日志总数
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()

                query = 'SELECT COUNT(*) FROM risk_control_logs'
                conditions, params = self._build_risk_control_log_filters(
                    cookie_id=cookie_id,
                    processing_status=processing_status,
                    event_type=event_type,
                    trigger_scene=trigger_scene,
                    session_id=session_id,
                    result_code=result_code,
                    date_from=date_from,
                    date_to=date_to,
                )

                if conditions:
                    query += ' WHERE ' + ' AND '.join(conditions)

                cursor.execute(query, params)

                return cursor.fetchone()[0]
        except Exception as e:
            logger.error(f"获取风控日志数量失败: {e}")
            return 0

    def get_slider_verification_session_stats(self, cookie_ids: Optional[List[str]] = None, range_key: str = 'all') -> Dict[str, Any]:
        """获取滑块验证会话级统计数据。"""
        empty_stats = {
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

        def _normalize_cookie_ids(values: Optional[List[str]]) -> Optional[List[str]]:
            if values is None:
                return None
            normalized = []
            for value in values:
                text = str(value or '').strip()
                if text:
                    normalized.append(text)
            return normalized

        def _format_datetime_text(value: Any) -> Optional[str]:
            if not isinstance(value, str):
                return None
            text = value.strip()
            if not text:
                return None
            return text[:16]

        def _normalize_range(value: Any) -> str:
            text = str(value or '').strip().lower()
            if text in {'today', '7d', 'all'}:
                return text
            return 'all'

        def _build_range_filter(value: str) -> Tuple[List[str], List[Any], str]:
            normalized = _normalize_range(value)
            label_map = {
                'today': '当日',
                '7d': '近 7 天',
                'all': '所有',
            }
            if normalized == 'all':
                return [], [], label_map[normalized]

            beijing_tz = timezone(timedelta(hours=8))
            now_local = datetime.now(beijing_tz)
            days_back = 0 if normalized == 'today' else 6
            start_local = (now_local - timedelta(days=days_back)).replace(hour=0, minute=0, second=0, microsecond=0)
            start_utc = start_local.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
            return ["datetime(created_at) >= datetime(?)"], [start_utc], label_map[normalized]

        try:
            normalized_cookie_ids = _normalize_cookie_ids(cookie_ids)
            normalized_range = _normalize_range(range_key)
            if cookie_ids is not None and not normalized_cookie_ids:
                empty_result = dict(empty_stats)
                empty_result.update({
                    'selected_range': normalized_range,
                    'range_label': _build_range_filter(normalized_range)[2],
                })
                return empty_result

            with self.lock:
                cursor = self.conn.cursor()

                scope_conditions: List[str] = []
                scope_params: List[Any] = []

                if normalized_cookie_ids is not None:
                    placeholders = ', '.join(['?'] * len(normalized_cookie_ids))
                    scope_conditions.append(f"cookie_id IN ({placeholders})")
                    scope_params.extend(normalized_cookie_ids)

                range_conditions, range_params, range_label = _build_range_filter(normalized_range)
                scope_conditions.extend(range_conditions)
                scope_params.extend(range_params)

                where_clause = ''
                if scope_conditions:
                    where_clause = ' WHERE ' + ' AND '.join(scope_conditions)

                cursor.execute(
                    f'''
                    SELECT
                        COALESCE(SUM(CASE WHEN event_type = 'slider_captcha' AND processing_status = 'success' THEN 1 ELSE 0 END), 0) AS success_count,
                        COALESCE(SUM(CASE WHEN ((event_type = 'slider_captcha' AND processing_status = 'failed') OR result_code = 'password_login_slider_failed') THEN 1 ELSE 0 END), 0) AS failure_count,
                        COALESCE(SUM(CASE WHEN event_type = 'slider_captcha' AND processing_status = 'processing' THEN 1 ELSE 0 END), 0) AS processing_count,
                        COUNT(DISTINCT CASE WHEN (event_type = 'slider_captcha' OR result_code = 'password_login_slider_failed') THEN cookie_id END) AS accounts_with_sessions
                    FROM risk_control_logs
                    {where_clause}
                    ''',
                    scope_params,
                )
                row = cursor.fetchone() or (0, 0, 0, 0)

                success_count = int(row[0] or 0)
                failure_count = int(row[1] or 0)
                processing_count = int(row[2] or 0)
                accounts_with_sessions = int(row[3] or 0)
                completed_sessions = success_count + failure_count
                total_sessions = completed_sessions + processing_count
                success_rate = round((success_count / completed_sessions) * 100, 1) if completed_sessions > 0 else 0.0

                def _fetch_recent_datetime(extra_condition: str, extra_params: List[Any]) -> Optional[str]:
                    conditions = list(scope_conditions)
                    params = list(scope_params)
                    conditions.append(extra_condition)
                    params.extend(extra_params)
                    recent_where = ' WHERE ' + ' AND '.join(conditions)

                    cursor.execute(
                        f'''
                        SELECT COALESCE(updated_at, created_at)
                        FROM risk_control_logs
                        {recent_where}
                        ORDER BY datetime(COALESCE(updated_at, created_at)) DESC, id DESC
                        LIMIT 1
                        ''',
                        params,
                    )
                    row = cursor.fetchone()
                    return _format_datetime_text(row[0] if row else None)

                if total_sessions > 0:
                    if normalized_range == 'all':
                        summary_text = '已包含全部时间的滑块成功/失败，并将账密刷新中的滑块失败计入失败次数'
                    else:
                        summary_text = f'已按{range_label}范围统计滑块成功/失败，并将账密刷新中的滑块失败计入失败次数'
                else:
                    summary_text = '暂无滑块验证记录' if normalized_range == 'all' else f'{range_label}暂无滑块验证记录'

                return {
                    'has_data': total_sessions > 0,
                    'total_sessions': total_sessions,
                    'total_attempts': total_sessions,
                    'success_count': success_count,
                    'failure_count': failure_count,
                    'processing_count': processing_count,
                    'completed_sessions': completed_sessions,
                    'success_rate': success_rate,
                    'recent_success': _fetch_recent_datetime("event_type = ? AND processing_status = ?", ['slider_captcha', 'success']),
                    'recent_failure': _fetch_recent_datetime("((event_type = ? AND processing_status = ?) OR result_code = ?)", ['slider_captcha', 'failed', 'password_login_slider_failed']),
                    'accounts_with_sessions': accounts_with_sessions,
                    'accounts_with_failures': accounts_with_sessions,
                    'stats_mode': 'session',
                    'summary_text': summary_text,
                    'selected_range': normalized_range,
                    'range_label': range_label,
                }
        except Exception as e:
            logger.error(f"获取滑块验证统计失败: {e}")
            empty_result = dict(empty_stats)
            normalized_range = str(range_key or '').strip().lower()
            if normalized_range in {'today', '7d'}:
                empty_result.update({
                    'selected_range': normalized_range,
                    'range_label': '当日' if normalized_range == 'today' else '近 7 天',
                    'summary_text': '当日暂无滑块验证记录' if normalized_range == 'today' else '近 7 天暂无滑块验证记录',
                })
            return empty_result

    def delete_risk_control_log(self, log_id: int) -> bool:
        """
        删除风控日志记录

        Args:
            log_id: 日志ID

        Returns:
            bool: 删除成功返回True，失败返回False
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()
                cursor.execute('DELETE FROM risk_control_logs WHERE id = ?', (log_id,))
                self.conn.commit()
                return cursor.rowcount > 0
        except Exception as e:
            logger.error(f"删除风控日志失败: {e}")
            return False

    def mark_stale_risk_control_logs_failed(self, timeout_minutes: int = 15, cookie_id: str = None) -> int:
        """将超时仍为processing的风控日志标记为failed

        Args:
            timeout_minutes: 超时分钟数
            cookie_id: 可选，指定cookie_id范围

        Returns:
            int: 更新的记录数
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()

                if cookie_id:
                    cursor.execute(
                        '''
                        UPDATE risk_control_logs
                        SET
                            processing_status = 'failed',
                            error_message = COALESCE(error_message, ?),
                            processing_result = COALESCE(processing_result, ?),
                            updated_at = CURRENT_TIMESTAMP
                        WHERE processing_status = 'processing'
                          AND cookie_id = ?
                          AND datetime(created_at) <= datetime('now', '-' || ? || ' minutes')
                        ''',
                        (
                            f'处理超时（>{timeout_minutes}分钟），系统自动关闭',
                            '处理超时，自动标记失败',
                            cookie_id,
                            timeout_minutes
                        )
                    )
                else:
                    cursor.execute(
                        '''
                        UPDATE risk_control_logs
                        SET
                            processing_status = 'failed',
                            error_message = COALESCE(error_message, ?),
                            processing_result = COALESCE(processing_result, ?),
                            updated_at = CURRENT_TIMESTAMP
                        WHERE processing_status = 'processing'
                          AND datetime(created_at) <= datetime('now', '-' || ? || ' minutes')
                        ''',
                        (
                            f'处理超时（>{timeout_minutes}分钟），系统自动关闭',
                            '处理超时，自动标记失败',
                            timeout_minutes
                        )
                    )

                self.conn.commit()
                return cursor.rowcount
        except Exception as e:
            logger.error(f"标记超时风控日志失败: {e}")
            return 0
    
    def cleanup_old_data(self, days: int = 90) -> dict:
        """清理过期的历史数据，防止数据库无限增长
        
        Args:
            days: 保留最近N天的数据，默认90天
            
        Returns:
            清理统计信息
        """
        try:
            with self.lock:
                cursor = self.conn.cursor()
                stats = {}
                
                # 清理AI对话历史（保留最近90天）
                try:
                    cursor.execute(
                        "DELETE FROM ai_conversations WHERE created_at < datetime('now', '-' || ? || ' days')",
                        (days,)
                    )
                    stats['ai_conversations'] = cursor.rowcount
                    if cursor.rowcount > 0:
                        logger.info(f"清理了 {cursor.rowcount} 条过期的AI对话记录（{days}天前）")
                except Exception as e:
                    logger.warning(f"清理AI对话历史失败: {e}")
                    stats['ai_conversations'] = 0
                
                # 清理风控日志（保留最近90天）
                try:
                    cursor.execute(
                        "DELETE FROM risk_control_logs WHERE created_at < datetime('now', '-' || ? || ' days')",
                        (days,)
                    )
                    stats['risk_control_logs'] = cursor.rowcount
                    if cursor.rowcount > 0:
                        logger.info(f"清理了 {cursor.rowcount} 条过期的风控日志（{days}天前）")
                except Exception as e:
                    logger.warning(f"清理风控日志失败: {e}")
                    stats['risk_control_logs'] = 0
                
                # 清理AI商品缓存（保留最近30天）
                cache_days = min(days, 30)  # AI商品缓存最多保留30天
                try:
                    cursor.execute(
                        "DELETE FROM ai_item_cache WHERE last_updated < datetime('now', '-' || ? || ' days')",
                        (cache_days,)
                    )
                    stats['ai_item_cache'] = cursor.rowcount
                    if cursor.rowcount > 0:
                        logger.info(f"清理了 {cursor.rowcount} 条过期的AI商品缓存（{cache_days}天前）")
                except Exception as e:
                    logger.warning(f"清理AI商品缓存失败: {e}")
                    stats['ai_item_cache'] = 0
                
                # 清理验证码记录（保留最近1天）
                try:
                    cursor.execute(
                        "DELETE FROM captcha_codes WHERE created_at < datetime('now', '-1 day')"
                    )
                    stats['captcha_codes'] = cursor.rowcount
                    if cursor.rowcount > 0:
                        logger.info(f"清理了 {cursor.rowcount} 条过期的验证码记录")
                except Exception as e:
                    logger.warning(f"清理验证码记录失败: {e}")
                    stats['captcha_codes'] = 0
                
                # 清理邮箱验证记录（保留最近7天）
                try:
                    cursor.execute(
                        "DELETE FROM email_verifications WHERE created_at < datetime('now', '-7 days')"
                    )
                    stats['email_verifications'] = cursor.rowcount
                    if cursor.rowcount > 0:
                        logger.info(f"清理了 {cursor.rowcount} 条过期的邮箱验证记录")
                except Exception as e:
                    logger.warning(f"清理邮箱验证记录失败: {e}")
                    stats['email_verifications'] = 0
                
                # 提交更改
                self.conn.commit()
                
                # 执行VACUUM以释放磁盘空间（仅当清理了大量数据时）
                total_cleaned = sum(stats.values())
                if total_cleaned > 100:
                    logger.info(f"共清理了 {total_cleaned} 条记录，执行VACUUM以释放磁盘空间...")
                    cursor.execute("VACUUM")
                    logger.info("VACUUM执行完成")
                    stats['vacuum_executed'] = True
                else:
                    stats['vacuum_executed'] = False
                
                stats['total_cleaned'] = total_cleaned
                return stats
                
        except Exception as e:
            logger.error(f"清理历史数据时出错: {e}")
            return {'error': str(e)}

    # ==================== 定时任务管理 ====================

    def calculate_next_daily_run(self, run_hour, random_delay_max=10, include_today=True):
        """计算每日定时任务的下次运行时间"""
        from datetime import datetime, timedelta
        import random

        now = datetime.now()
        safe_hour = max(0, min(23, int(run_hour)))
        safe_random_max = max(0, int(random_delay_max or 0))
        random_min = random.randint(0, safe_random_max) if safe_random_max > 0 else 0

        next_run = now.replace(hour=safe_hour, minute=random_min, second=0, microsecond=0)
        if not include_today or next_run <= now:
            next_run += timedelta(days=1)

        return next_run.strftime('%Y-%m-%d %H:%M:%S')

    def create_scheduled_task(self, name, task_type, account_id, user_id=None,
                              interval_hours=24, delay_minutes=0, random_delay_max=10,
                              next_run_at=None, enabled=1):
        """创建定时任务

        Args:
            delay_minutes: 用作每日运行的目标小时 (0-23)
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()
                next_run_value = next_run_at or self.calculate_next_daily_run(
                    delay_minutes,
                    random_delay_max,
                    include_today=True
                )

                self._execute_sql(cursor, """
                    INSERT INTO scheduled_tasks (name, task_type, account_id, user_id,
                        enabled, interval_hours, delay_minutes, random_delay_max, next_run_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (name, task_type, account_id, user_id,
                      1 if enabled else 0, interval_hours, delay_minutes, random_delay_max,
                      next_run_value))
                self.conn.commit()
                task_id = cursor.lastrowid
                logger.info(f"创建定时任务成功: {name} (ID: {task_id})")
                return task_id
            except Exception as e:
                logger.error(f"创建定时任务失败: {e}")
                self.conn.rollback()
                return None

    def get_scheduled_tasks(self, user_id=None):
        """获取定时任务列表"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if user_id is not None:
                    self._execute_sql(cursor, """
                        SELECT id, name, task_type, account_id, enabled, interval_hours,
                               delay_minutes, random_delay_max, next_run_at, last_run_at,
                               last_run_result, user_id, created_at, updated_at
                        FROM scheduled_tasks WHERE user_id = ?
                        ORDER BY id DESC
                    """, (user_id,))
                else:
                    self._execute_sql(cursor, """
                        SELECT id, name, task_type, account_id, enabled, interval_hours,
                               delay_minutes, random_delay_max, next_run_at, last_run_at,
                               last_run_result, user_id, created_at, updated_at
                        FROM scheduled_tasks ORDER BY id DESC
                    """)
                rows = cursor.fetchall()
                tasks = []
                for row in rows:
                    tasks.append({
                        'id': row[0], 'name': row[1], 'task_type': row[2],
                        'account_id': row[3], 'enabled': bool(row[4]),
                        'interval_hours': row[5], 'delay_minutes': row[6],
                        'random_delay_max': row[7], 'next_run_at': row[8],
                        'last_run_at': row[9], 'last_run_result': row[10],
                        'user_id': row[11], 'created_at': row[12], 'updated_at': row[13]
                    })
                return tasks
            except Exception as e:
                logger.error(f"获取定时任务列表失败: {e}")
                return []

    def get_scheduled_task(self, task_id):
        """获取单个定时任务"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, """
                    SELECT id, name, task_type, account_id, enabled, interval_hours,
                           delay_minutes, random_delay_max, next_run_at, last_run_at,
                           last_run_result, user_id, created_at, updated_at
                    FROM scheduled_tasks WHERE id = ?
                """, (task_id,))
                row = cursor.fetchone()
                if row:
                    return {
                        'id': row[0], 'name': row[1], 'task_type': row[2],
                        'account_id': row[3], 'enabled': bool(row[4]),
                        'interval_hours': row[5], 'delay_minutes': row[6],
                        'random_delay_max': row[7], 'next_run_at': row[8],
                        'last_run_at': row[9], 'last_run_result': row[10],
                        'user_id': row[11], 'created_at': row[12], 'updated_at': row[13]
                    }
                return None
            except Exception as e:
                logger.error(f"获取定时任务失败: {e}")
                return None

    def get_scheduled_task_by_account(self, account_id, user_id=None, task_type=None):
        """按账号获取最新的定时任务"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                params = [account_id]
                sql = """
                    SELECT id, name, task_type, account_id, enabled, interval_hours,
                           delay_minutes, random_delay_max, next_run_at, last_run_at,
                           last_run_result, user_id, created_at, updated_at
                    FROM scheduled_tasks
                    WHERE account_id = ?
                """

                if user_id is not None:
                    sql += " AND user_id = ?"
                    params.append(user_id)

                if task_type is not None:
                    sql += " AND task_type = ?"
                    params.append(task_type)

                sql += " ORDER BY enabled DESC, id DESC LIMIT 1"
                self._execute_sql(cursor, sql, tuple(params))
                row = cursor.fetchone()
                if row:
                    return {
                        'id': row[0], 'name': row[1], 'task_type': row[2],
                        'account_id': row[3], 'enabled': bool(row[4]),
                        'interval_hours': row[5], 'delay_minutes': row[6],
                        'random_delay_max': row[7], 'next_run_at': row[8],
                        'last_run_at': row[9], 'last_run_result': row[10],
                        'user_id': row[11], 'created_at': row[12], 'updated_at': row[13]
                    }
                return None
            except Exception as e:
                logger.error(f"按账号获取定时任务失败: {e}")
                return None

    def update_scheduled_task(self, task_id, **kwargs):
        """更新定时任务"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                allowed_fields = {'name', 'task_type', 'account_id', 'enabled',
                                  'interval_hours', 'delay_minutes', 'random_delay_max',
                                  'next_run_at', 'user_id'}
                update_fields = []
                params = []
                for key, value in kwargs.items():
                    if key in allowed_fields:
                        update_fields.append(f"{key} = ?")
                        params.append(value)

                if not update_fields:
                    return False

                update_fields.append("updated_at = CURRENT_TIMESTAMP")
                params.append(task_id)
                sql = f"UPDATE scheduled_tasks SET {', '.join(update_fields)} WHERE id = ?"
                self._execute_sql(cursor, sql, tuple(params))
                self.conn.commit()
                return cursor.rowcount > 0
            except Exception as e:
                logger.error(f"更新定时任务失败: {e}")
                self.conn.rollback()
                return False

    def delete_scheduled_task(self, task_id):
        """删除定时任务"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, "DELETE FROM scheduled_tasks WHERE id = ?", (task_id,))
                self.conn.commit()
                return cursor.rowcount > 0
            except Exception as e:
                logger.error(f"删除定时任务失败: {e}")
                self.conn.rollback()
                return False

    def get_due_tasks(self):
        """获取到期需要执行的任务"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                from datetime import datetime
                now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                self._execute_sql(cursor, """
                    SELECT id, name, task_type, account_id, enabled, interval_hours,
                           delay_minutes, random_delay_max, next_run_at, last_run_at,
                           last_run_result, user_id, created_at, updated_at
                    FROM scheduled_tasks
                    WHERE enabled = 1 AND next_run_at <= ?
                    ORDER BY next_run_at ASC
                """, (now,))
                rows = cursor.fetchall()
                tasks = []
                for row in rows:
                    tasks.append({
                        'id': row[0], 'name': row[1], 'task_type': row[2],
                        'account_id': row[3], 'enabled': bool(row[4]),
                        'interval_hours': row[5], 'delay_minutes': row[6],
                        'random_delay_max': row[7], 'next_run_at': row[8],
                        'last_run_at': row[9], 'last_run_result': row[10],
                        'user_id': row[11], 'created_at': row[12], 'updated_at': row[13]
                    })
                return tasks
            except Exception as e:
                logger.error(f"获取到期任务失败: {e}")
                return []

    def update_task_run_result(self, task_id, result, next_run_at):
        """更新任务执行结果和下次运行时间"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                from datetime import datetime
                now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                result_str = json.dumps(result, ensure_ascii=False) if isinstance(result, dict) else str(result)
                self._execute_sql(cursor, """
                    UPDATE scheduled_tasks
                    SET last_run_at = ?, last_run_result = ?, next_run_at = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                """, (now, result_str, next_run_at, task_id))
                self.conn.commit()
                return cursor.rowcount > 0
            except Exception as e:
                logger.error(f"更新任务执行结果失败: {e}")
                self.conn.rollback()
                return False

    # ==================== 商品发布素材与日志 ====================

    @staticmethod
    def _json_dumps_safe(value: Any) -> Optional[str]:
        if value is None:
            return None
        if isinstance(value, str):
            return value
        try:
            return json.dumps(value, ensure_ascii=False, default=str)
        except Exception:
            return str(value)

    @staticmethod
    def _json_loads_safe(value: Any, default: Any = None) -> Any:
        if value in (None, ''):
            return default
        if isinstance(value, (dict, list)):
            return value
        try:
            return json.loads(value)
        except Exception:
            return default

    def add_product_material(self, user_id: int, data: Dict[str, Any]) -> Optional[int]:
        """新增商品发布素材。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                images_text = self._json_dumps_safe(data.get('images') or [])
                sku_config_text = self._json_dumps_safe(data.get('sku_config'))
                cursor.execute('''
                    INSERT INTO product_materials (
                        user_id, title, description, price, original_price, category, images,
                        delivery_method, postage, can_self_pickup, brand, condition, remark, sku_config, quantity
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    user_id,
                    str(data.get('title') or '').strip(),
                    str(data.get('description') or '').strip(),
                    data.get('price'),
                    data.get('original_price'),
                    data.get('category'),
                    images_text,
                    data.get('delivery_method') or '包邮',
                    data.get('postage') or 0,
                    1 if data.get('can_self_pickup') else 0,
                    data.get('brand'),
                    data.get('condition') or '全新',
                    data.get('remark'),
                    sku_config_text,
                    data.get('quantity'),
                ))
                material_id = cursor.lastrowid
                self.conn.commit()
                return material_id
            except Exception as e:
                logger.error(f"新增商品发布素材失败: {e}")
                self.conn.rollback()
                return None

    def _row_to_product_material(self, row) -> Dict[str, Any]:
        return {
            'id': row[0],
            'user_id': row[1],
            'title': row[2],
            'description': row[3],
            'price': row[4],
            'original_price': row[5],
            'category': row[6],
            'images': self._json_loads_safe(row[7], []),
            'delivery_method': row[8],
            'postage': row[9],
            'can_self_pickup': bool(row[10]),
            'brand': row[11],
            'condition': row[12],
            'remark': row[13],
            'sku_config': self._json_loads_safe(row[14], None),
            'quantity': row[15],
            'created_at': row[16],
            'updated_at': row[17],
        }

    def get_product_material(self, material_id: int, user_id: int = None) -> Optional[Dict[str, Any]]:
        """获取单条商品发布素材。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                params = [material_id]
                sql = '''
                    SELECT id, user_id, title, description, price, original_price, category, images,
                           delivery_method, postage, can_self_pickup, brand, condition, remark, sku_config,
                           quantity, created_at, updated_at
                    FROM product_materials
                    WHERE id = ?
                '''
                if user_id is not None:
                    sql += ' AND user_id = ?'
                    params.append(user_id)
                cursor.execute(sql, tuple(params))
                row = cursor.fetchone()
                return self._row_to_product_material(row) if row else None
            except Exception as e:
                logger.error(f"获取商品发布素材失败: {e}")
                return None

    def list_product_materials(self, user_id: int = None, page: int = 1, page_size: int = 20) -> Dict[str, Any]:
        """分页查询商品发布素材。"""
        with self.lock:
            try:
                safe_page = max(1, int(page or 1))
                safe_page_size = max(1, min(int(page_size or 20), 100))
                offset = (safe_page - 1) * safe_page_size
                cursor = self.conn.cursor()
                conditions = []
                params = []
                if user_id is not None:
                    conditions.append('user_id = ?')
                    params.append(user_id)
                where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ''
                cursor.execute(f"SELECT COUNT(*) FROM product_materials {where_sql}", tuple(params))
                total = int(cursor.fetchone()[0] or 0)
                cursor.execute(f'''
                    SELECT id, user_id, title, description, price, original_price, category, images,
                           delivery_method, postage, can_self_pickup, brand, condition, remark, sku_config,
                           quantity, created_at, updated_at
                    FROM product_materials
                    {where_sql}
                    ORDER BY datetime(created_at) DESC, id DESC
                    LIMIT ? OFFSET ?
                ''', tuple(params + [safe_page_size, offset]))
                rows = [self._row_to_product_material(row) for row in cursor.fetchall()]
                return {
                    'list': rows,
                    'total': total,
                    'page': safe_page,
                    'page_size': safe_page_size,
                    'total_pages': (total + safe_page_size - 1) // safe_page_size if total else 0,
                }
            except Exception as e:
                logger.error(f"查询商品发布素材失败: {e}")
                return {'list': [], 'total': 0, 'page': page, 'page_size': page_size, 'total_pages': 0}

    def list_product_materials_by_ids(self, material_ids: List[int], user_id: int = None) -> List[Dict[str, Any]]:
        """按ID列表查询素材。"""
        ids = []
        for material_id in material_ids or []:
            try:
                mid = int(material_id)
            except Exception:
                continue
            if mid not in ids:
                ids.append(mid)
        if not ids:
            return []
        with self.lock:
            try:
                cursor = self.conn.cursor()
                placeholders = ','.join(['?'] * len(ids))
                params: List[Any] = list(ids)
                sql = f'''
                    SELECT id, user_id, title, description, price, original_price, category, images,
                           delivery_method, postage, can_self_pickup, brand, condition, remark, sku_config,
                           quantity, created_at, updated_at
                    FROM product_materials
                    WHERE id IN ({placeholders})
                '''
                if user_id is not None:
                    sql += ' AND user_id = ?'
                    params.append(user_id)
                cursor.execute(sql, tuple(params))
                material_map = {row[0]: self._row_to_product_material(row) for row in cursor.fetchall()}
                return [material_map[mid] for mid in ids if mid in material_map]
            except Exception as e:
                logger.error(f"按ID查询商品发布素材失败: {e}")
                return []

    def update_product_material(self, material_id: int, user_id: int, data: Dict[str, Any]) -> bool:
        """更新商品发布素材。"""
        allowed_fields = {
            'title', 'description', 'price', 'original_price', 'category', 'images',
            'delivery_method', 'postage', 'can_self_pickup', 'brand', 'condition', 'remark',
            'sku_config', 'quantity'
        }
        update_fields = []
        params = []
        for key, value in (data or {}).items():
            if key not in allowed_fields:
                continue
            if key == 'images':
                value = self._json_dumps_safe(value or [])
            elif key == 'sku_config':
                value = self._json_dumps_safe(value) if value else None
            elif key == 'can_self_pickup':
                value = 1 if value else 0
            update_fields.append(f"{key} = ?")
            params.append(value)
        if not update_fields:
            return False
        with self.lock:
            try:
                cursor = self.conn.cursor()
                update_fields.append('updated_at = CURRENT_TIMESTAMP')
                params.extend([material_id, user_id])
                cursor.execute(
                    f"UPDATE product_materials SET {', '.join(update_fields)} WHERE id = ? AND user_id = ?",
                    tuple(params),
                )
                self.conn.commit()
                return cursor.rowcount > 0
            except Exception as e:
                logger.error(f"更新商品发布素材失败: {e}")
                self.conn.rollback()
                return False

    def delete_product_material(self, material_id: int, user_id: int) -> bool:
        """删除商品发布素材。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute("DELETE FROM product_materials WHERE id = ? AND user_id = ?", (material_id, user_id))
                self.conn.commit()
                return cursor.rowcount > 0
            except Exception as e:
                logger.error(f"删除商品发布素材失败: {e}")
                self.conn.rollback()
                return False

    def add_publish_log(self, user_id: int, account_id: str, title: str, description: str = None,
                        price: str = None, material_id: int = None, batch_id: str = None,
                        status: str = 'pending', error_message: str = None,
                        raw_response: Any = None) -> Optional[int]:
        """创建商品发布日志。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                    INSERT INTO publish_logs (
                        user_id, account_id, title, description, price, material_id,
                        batch_id, status, error_message, raw_response
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    user_id, account_id, title, description, price, material_id, batch_id,
                    status, str(error_message)[:1000] if error_message else None,
                    self._json_dumps_safe(raw_response),
                ))
                log_id = cursor.lastrowid
                self.conn.commit()
                return log_id
            except Exception as e:
                logger.error(f"创建商品发布日志失败: {e}")
                self.conn.rollback()
                return None

    def update_publish_log(self, log_id: int, status: str = None, item_url: str = None,
                           item_id: str = None, error_message: str = None,
                           sync_status: str = None, sync_message: str = None,
                           sync_total_count: int = None, sync_saved_count: int = None,
                           raw_response: Any = None) -> bool:
        """更新商品发布日志。"""
        update_fields = []
        params = []
        for key, value in {
            'status': status,
            'item_url': item_url,
            'item_id': item_id,
            'error_message': str(error_message)[:1000] if error_message is not None else None,
            'sync_status': sync_status,
            'sync_message': sync_message,
            'sync_total_count': sync_total_count,
            'sync_saved_count': sync_saved_count,
            'raw_response': self._json_dumps_safe(raw_response) if raw_response is not None else None,
        }.items():
            if value is not None:
                update_fields.append(f"{key} = ?")
                params.append(value)
        if not update_fields:
            return False
        with self.lock:
            try:
                cursor = self.conn.cursor()
                update_fields.append('updated_at = CURRENT_TIMESTAMP')
                params.append(log_id)
                cursor.execute(f"UPDATE publish_logs SET {', '.join(update_fields)} WHERE id = ?", tuple(params))
                self.conn.commit()
                return cursor.rowcount > 0
            except Exception as e:
                logger.error(f"更新商品发布日志失败: {e}")
                self.conn.rollback()
                return False

    def _row_to_publish_log(self, row) -> Dict[str, Any]:
        return {
            'id': row[0],
            'user_id': row[1],
            'account_id': row[2],
            'title': row[3],
            'description': row[4],
            'price': row[5],
            'material_id': row[6],
            'batch_id': row[7],
            'status': row[8],
            'item_url': row[9],
            'item_id': row[10],
            'error_message': row[11],
            'sync_status': row[12],
            'sync_message': row[13],
            'sync_total_count': row[14],
            'sync_saved_count': row[15],
            'raw_response': self._json_loads_safe(row[16], row[16]),
            'created_at': row[17],
            'updated_at': row[18],
        }

    def get_publish_log(self, log_id: int, user_id: int = None) -> Optional[Dict[str, Any]]:
        """按主键查询单条商品发布日志。"""
        with self.lock:
            try:
                conditions = ['id = ?']
                params: List[Any] = [int(log_id)]
                if user_id is not None:
                    conditions.append('user_id = ?')
                    params.append(user_id)
                cursor = self.conn.cursor()
                cursor.execute(f'''
                    SELECT id, user_id, account_id, title, description, price, material_id, batch_id,
                           status, item_url, item_id, error_message, sync_status, sync_message,
                           sync_total_count, sync_saved_count, raw_response, created_at, updated_at
                    FROM publish_logs
                    WHERE {' AND '.join(conditions)}
                    LIMIT 1
                ''', tuple(params))
                row = cursor.fetchone()
                return self._row_to_publish_log(row) if row else None
            except Exception as e:
                logger.error(f"查询单条商品发布日志失败: {e}")
                return None

    def list_publish_logs(self, user_id: int = None, account_id: str = None, status: str = None,
                          batch_id: str = None, page: int = 1, page_size: int = 20) -> Dict[str, Any]:
        """分页查询商品发布日志。"""
        with self.lock:
            try:
                safe_page = max(1, int(page or 1))
                safe_page_size = max(1, min(int(page_size or 20), 100))
                offset = (safe_page - 1) * safe_page_size
                conditions = []
                params = []
                if user_id is not None:
                    conditions.append('user_id = ?')
                    params.append(user_id)
                if account_id:
                    conditions.append('account_id = ?')
                    params.append(account_id)
                if status:
                    conditions.append('status = ?')
                    params.append(status)
                if batch_id:
                    conditions.append('batch_id = ?')
                    params.append(batch_id)
                where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ''
                cursor = self.conn.cursor()
                cursor.execute(f"SELECT COUNT(*) FROM publish_logs {where_sql}", tuple(params))
                total = int(cursor.fetchone()[0] or 0)
                cursor.execute(f'''
                    SELECT id, user_id, account_id, title, description, price, material_id, batch_id,
                           status, item_url, item_id, error_message, sync_status, sync_message,
                           sync_total_count, sync_saved_count, raw_response, created_at, updated_at
                    FROM publish_logs
                    {where_sql}
                    ORDER BY datetime(created_at) DESC, id DESC
                    LIMIT ? OFFSET ?
                ''', tuple(params + [safe_page_size, offset]))
                logs = [self._row_to_publish_log(row) for row in cursor.fetchall()]
                return {
                    'list': logs,
                    'total': total,
                    'page': safe_page,
                    'page_size': safe_page_size,
                    'total_pages': (total + safe_page_size - 1) // safe_page_size if total else 0,
                }
            except Exception as e:
                logger.error(f"查询商品发布日志失败: {e}")
                return {'list': [], 'total': 0, 'page': page, 'page_size': page_size, 'total_pages': 0}

    def get_publish_logs_stats(self, user_id: int = None, account_id: str = None, days: int = 7) -> Dict[str, Any]:
        """发布记录统计：按账号/状态/日期聚合。"""
        with self.lock:
            try:
                conditions = []
                params = []
                if user_id is not None:
                    conditions.append('user_id = ?')
                    params.append(user_id)
                if account_id:
                    conditions.append('account_id = ?')
                    params.append(account_id)
                where = f"WHERE {' AND '.join(conditions)}" if conditions else ''
                cursor = self.conn.cursor()
                self._execute_sql(
                    cursor,
                    f"SELECT account_id, COUNT(*) FROM publish_logs {where} GROUP BY account_id ORDER BY COUNT(*) DESC",
                    tuple(params),
                )
                by_account = [{'account_id': r[0], 'count': r[1]} for r in cursor.fetchall()]
                self._execute_sql(
                    cursor,
                    f"SELECT status, COUNT(*) FROM publish_logs {where} GROUP BY status",
                    tuple(params),
                )
                by_status = [{'status': r[0], 'count': r[1]} for r in cursor.fetchall()]
                self._execute_sql(
                    cursor,
                    f"SELECT account_id, status, COUNT(*) FROM publish_logs {where} GROUP BY account_id, status",
                    tuple(params),
                )
                by_account_status = {}
                for account_id, status, cnt in cursor.fetchall():
                    by_account_status.setdefault(account_id, {})[status] = cnt
                safe_days = max(1, min(365, int(days or 7)))
                date_conditions = [*conditions, "created_at >= datetime('now', ?)"]
                date_where = f"WHERE {' AND '.join(date_conditions)}"
                self._execute_sql(
                    cursor,
                    f"SELECT substr(created_at, 1, 10) AS d, COUNT(*) FROM publish_logs {date_where} GROUP BY d ORDER BY d",
                    tuple(params + [f'-{safe_days} days']),
                )
                by_date = [{'date': r[0], 'count': r[1]} for r in cursor.fetchall()]
                self._execute_sql(
                    cursor,
                    f"SELECT account_id, substr(created_at, 1, 10) AS d, COUNT(*) FROM publish_logs {date_where} GROUP BY account_id, d ORDER BY d",
                    tuple(params + [f'-{safe_days} days']),
                )
                by_account_date = {}
                for account_id, d, cnt in cursor.fetchall():
                    by_account_date.setdefault(account_id, {})[d] = cnt
                return {
                    'by_account': by_account,
                    'by_status': by_status,
                    'by_date': by_date,
                    'by_account_status': by_account_status,
                    'by_account_date': by_account_date,
                }
            except Exception as e:
                logger.error(f"查询发布日志统计失败: {e}")
                return {
                    'by_account': [],
                    'by_status': [],
                    'by_date': [],
                    'by_account_status': {},
                    'by_account_date': {},
                }

    def get_publish_batch_status(self, batch_id: str, user_id: int) -> Dict[str, Any]:
        """查询批量发布状态。"""
        logs_data = self.list_publish_logs(user_id=user_id, batch_id=batch_id, page=1, page_size=100)
        logs = logs_data.get('list') or []
        counts = {'success': 0, 'failed': 0, 'publishing': 0, 'pending': 0, 'pending_retry': 0}
        account_map: Dict[str, Dict[str, int]] = {}
        for log in logs:
            status = log.get('status') or 'pending'
            counts[status] = counts.get(status, 0) + 1
            account_id = log.get('account_id') or ''
            account_counts = account_map.setdefault(account_id, {'success': 0, 'failed': 0, 'publishing': 0, 'pending': 0, 'pending_retry': 0, 'total': 0})
            account_counts[status] = account_counts.get(status, 0) + 1
            account_counts['total'] += 1
        total = len(logs)
        return {
            'batch_id': batch_id,
            'total': total,
            'success': counts.get('success', 0),
            'failed': counts.get('failed', 0),
            'publishing': counts.get('publishing', 0),
            'pending': counts.get('pending', 0),
            'pending_retry': counts.get('pending_retry', 0),
            'finished': total > 0 and (counts.get('publishing', 0) + counts.get('pending', 0) + counts.get('pending_retry', 0)) == 0,
            'account_statuses': [
                {
                    'account_id': account_id,
                    **status_map,
                }
                for account_id, status_map in account_map.items()
            ],
            'logs': logs,
        }

    def clear_old_publish_logs(self, user_id: int, days: int = 30) -> int:
        """清理指定用户N天前的发布日志。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                    DELETE FROM publish_logs
                    WHERE user_id = ? AND datetime(created_at) < datetime('now', ?)
                ''', (user_id, f'-{max(1, int(days or 30))} days'))
                deleted = cursor.rowcount
                self.conn.commit()
                return deleted
            except Exception as e:
                logger.error(f"清理商品发布日志失败: {e}")
                self.conn.rollback()
                return 0

    def cleanup_orphaned_publish_logs(self) -> int:
        """启动时清理遗留的待发布/发布中/待重试记录。

        发布队列是内存态，进程重启后队列丢失。统一标记为失败；「发布中」可能已在
        闲鱼侧发布成功，标「可能已发布，请核对商品是否在售」，随后由启动快照对账任务
        按在售列表确认并回填 item_id（见 snapshot_interrupted_publish_logs）。
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    """
                    UPDATE publish_logs
                    SET status = 'failed',
                        error_message = CASE
                            WHEN status = 'publishing' THEN '服务重启，发布中断，可能已发布，请核对商品是否在售'
                            ELSE '服务重启，发布中断，未执行'
                        END
                    WHERE status IN ('pending', 'publishing', 'pending_retry')
                    """
                )
                self.conn.commit()
                return cursor.rowcount
            except Exception as e:
                logger.error(f"清理遗留发布记录失败: {e}")
                self.conn.rollback()
                return 0

    def snapshot_interrupted_publish_logs(self) -> List[Dict[str, Any]]:
        """启动时快照重启前遗留的「发布中且无 item_id」记录，供对账任务有限次只读对账。

        必须在 cleanup_orphaned_publish_logs 之前调用（后者会把这些记录标 failed）。
        排除自动续售（batch_id 以 relist_ 开头）——续售有自己的状态机，不在此对账。
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    """
                    SELECT id, account_id, user_id, title FROM publish_logs
                    WHERE status = 'publishing'
                      AND (item_id IS NULL OR item_id = '')
                      AND (batch_id IS NULL OR substr(batch_id, 1, 7) != 'relist_')
                    ORDER BY id ASC
                    """
                )
                return [
                    {'log_id': row[0], 'account_id': row[1], 'user_id': row[2], 'title': row[3]}
                    for row in cursor.fetchall()
                ]
            except Exception as e:
                logger.error(f"快照中断发布记录失败: {e}")
                return []

    def get_listed_item_ids(self, cookie_id: str) -> Set[str]:
        """返回账号当前在售（is_listed != 0）的 item_id 集合，用于发布前后差集比对。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    """
                    SELECT item_id FROM item_info
                    WHERE cookie_id = ? AND is_listed != 0 AND item_id IS NOT NULL AND item_id != ''
                    """,
                    (cookie_id,),
                )
                return {row[0] for row in cursor.fetchall()}
            except Exception as e:
                logger.error(f"获取在售商品ID失败: {e}")
                return set()

    def get_listed_item_title(self, cookie_id: str, item_id: str) -> Optional[str]:
        """返回指定在售商品的标题（用于差集比对确认新商品）。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    "SELECT item_title FROM item_info WHERE cookie_id = ? AND item_id = ?",
                    (cookie_id, item_id),
                )
                row = cursor.fetchone()
                return str(row[0] or '').strip() if row else None
            except Exception as e:
                logger.error(f"获取在售商品标题失败: {e}")
                return None

    def get_bound_publish_item_ids(self, account_id: str) -> Set[str]:
        """返回该账号已被 publish_logs 绑定过的 item_id 集合，用于对账防误回填旧商品。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    """
                    SELECT DISTINCT item_id FROM publish_logs
                    WHERE account_id = ? AND item_id IS NOT NULL AND item_id != ''
                    """,
                    (account_id,),
                )
                return {str(row[0]) for row in cursor.fetchall() if row and row[0]}
            except Exception as e:
                logger.error(f"获取已绑定发布商品ID失败: {e}")
                return set()

    @staticmethod
    def _parse_sqlite_utc_timestamp(value: Any) -> Optional[datetime]:
        if not value:
            return None
        text = str(value).strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(text[:19], fmt)
            except ValueError:
                continue
        return None

    def reconcile_interrupted_publish_logs(self, log_ids: List[int]) -> Dict[str, int]:
        """对启动快照中的中断发布记录做只读对账：命中唯一同名在售商品才回填 item_id 标成功。

        调用前须先同步对应账号在售列表（item_info 的 is_listed/title 已刷新）。
        只处理传入的 log_ids 中仍处于 failed 且未回填 item_id 的记录，不扫描新的 publishing；不自动重发。
        排除已被其他 publish_logs 绑定的 item_id 及明显早于本条发布日志的既有旧商品；
        同一账号快照中若存在多条同名中断记录，一律保持 failed 待人工确认，避免多个记录串填同一 item_id。
        """
        if not log_ids:
            return {'success': 0, 'ambiguous': 0, 'kept_failed': 0}
        with self.lock:
            try:
                cursor = self.conn.cursor()
                placeholders = ','.join('?' for _ in log_ids)
                cursor.execute(
                    f"""
                    SELECT id, account_id, title, created_at FROM publish_logs
                    WHERE id IN ({placeholders})
                      AND status = 'failed'
                      AND (item_id IS NULL OR item_id = '')
                    ORDER BY id ASC
                    """,
                    log_ids,
                )
                rows = cursor.fetchall()
                if not rows:
                    return {'success': 0, 'ambiguous': 0, 'kept_failed': 0}

                # 统计同账号、同标题在本次快照中出现的次数；多条同名中断不自动归属
                snapshot_title_counts: Dict[Tuple[str, str], int] = {}
                for _, account_id, title, _ in rows:
                    acct = str(account_id or '')
                    key = str(title or '').strip()
                    if key:
                        snapshot_title_counts[(acct, key)] = snapshot_title_counts.get((acct, key), 0) + 1

                # 按账号聚合未被其他发布日志占用的在售候选商品 (item_id, created_at)
                accounts = {str(row[1] or '') for row in rows}
                title_to_candidates: Dict[Tuple[str, str], List[Tuple[str, Optional[datetime]]]] = {}
                for account_id in accounts:
                    cursor.execute(
                        """
                        SELECT DISTINCT item_id FROM publish_logs
                        WHERE account_id = ? AND item_id IS NOT NULL AND item_id != ''
                        """,
                        (account_id,),
                    )
                    bound_ids = {str(r[0]) for r in cursor.fetchall() if r and r[0]}

                    cursor.execute(
                        """
                        SELECT item_id, item_title, created_at FROM item_info
                        WHERE cookie_id = ? AND is_listed != 0 AND item_id IS NOT NULL AND item_id != ''
                        """,
                        (account_id,),
                    )
                    for item_id, item_title, item_created_at in cursor.fetchall():
                        item_id_str = str(item_id)
                        if item_id_str in bound_ids:
                            continue
                        key = str(item_title or '').strip()
                        if key:
                            title_to_candidates.setdefault((account_id, key), []).append(
                                (item_id_str, self._parse_sqlite_utc_timestamp(item_created_at))
                            )

                success = ambiguous = kept_failed = 0
                claimed_item_ids: Set[Tuple[str, str]] = set()
                for log_id, account_id, title, log_created_at in rows:
                    acct = str(account_id or '')
                    key = str(title or '').strip()
                    if not key:
                        kept_failed += 1
                        continue

                    if snapshot_title_counts.get((acct, key), 0) > 1:
                        self._execute_sql(cursor, """
                            UPDATE publish_logs
                            SET status = 'failed',
                                error_message = '重启对账：存在多条同名中断发布记录，请人工确认实际在售商品'
                            WHERE id = ? AND status = 'failed' AND (item_id IS NULL OR item_id = '')
                        """, (log_id,))
                        ambiguous += 1
                        continue

                    log_dt = self._parse_sqlite_utc_timestamp(log_created_at)
                    raw_candidates = title_to_candidates.get((acct, key)) or []
                    candidates = []
                    for item_id_str, item_dt in raw_candidates:
                        if (acct, item_id_str) in claimed_item_ids:
                            continue
                        if log_dt is not None and item_dt is not None and item_dt < (log_dt - timedelta(seconds=5)):
                            continue
                        candidates.append(item_id_str)

                    if len(candidates) == 1:
                        item_id = candidates[0]
                        self._execute_sql(cursor, """
                            UPDATE publish_logs
                            SET status = 'success', item_id = ?, item_url = ?,
                                sync_status = 'success',
                                sync_message = '重启对账：已在在售列表确认发布成功',
                                error_message = NULL
                            WHERE id = ? AND status = 'failed' AND (item_id IS NULL OR item_id = '')
                        """, (item_id, f"https://www.goofish.com/item?id={item_id}", log_id))
                        if cursor.rowcount > 0:
                            claimed_item_ids.add((acct, item_id))
                            success += 1
                    elif len(candidates) > 1:
                        self._execute_sql(cursor, """
                            UPDATE publish_logs
                            SET status = 'failed',
                                error_message = '重启对账：发现多个同名在售商品，请人工确认是否重复发布'
                            WHERE id = ? AND status = 'failed' AND (item_id IS NULL OR item_id = '')
                        """, (log_id,))
                        ambiguous += 1
                    else:
                        kept_failed += 1
                self.conn.commit()
                return {'success': success, 'ambiguous': ambiguous, 'kept_failed': kept_failed}
            except Exception as e:
                logger.error(f"对账中断发布记录失败: {e}")
                self.conn.rollback()
                return {'success': 0, 'ambiguous': 0, 'kept_failed': 0}

    # ==================== 聊天消息 ====================

    def save_chat_message(self, cookie_id: str, chat_id: str, sender_id: str,
                          sender_name: str, content: str, content_type: int = 1,
                          image_url: str = None, item_id: str = None,
                          direction: int = 2, reply_source: str = None,
                          media_url: str = None, link_url: str = None,
                          extra_json: str = None,
                          created_at: str = None) -> Optional[int]:
        """保存聊天消息"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if created_at:
                    self._execute_sql(cursor, """
                        INSERT INTO chat_messages (cookie_id, chat_id, sender_id, sender_name,
                            content, content_type, image_url, item_id, direction, reply_source,
                            media_url, link_url, extra_json, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (cookie_id, chat_id, sender_id, sender_name, content,
                          content_type, image_url, item_id, direction, reply_source,
                          media_url, link_url, extra_json, created_at))
                else:
                    self._execute_sql(cursor, """
                        INSERT INTO chat_messages (cookie_id, chat_id, sender_id, sender_name,
                            content, content_type, image_url, item_id, direction, reply_source,
                            media_url, link_url, extra_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (cookie_id, chat_id, sender_id, sender_name, content,
                          content_type, image_url, item_id, direction, reply_source,
                          media_url, link_url, extra_json))
                self.conn.commit()
                return cursor.lastrowid
            except Exception as e:
                logger.error(f"保存聊天消息失败: {e}")
                self.conn.rollback()
                return None

    def get_chat_sessions(self, cookie_id: str, limit: int = 50) -> list:
        """获取指定账号的会话列表（按最新消息排序），包含买家名称"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                # 过滤 sender_name 中混入的系统文案/订单状态文本，避免污染 buyer_name
                # （例如 "买家已拍下，待付款"、"工作台通知" 等会被当成买家昵称显示）
                # SQLite 的 CURRENT_TIMESTAMP 落库为 UTC，对外统一转换为北京时间（UTC+8）给前端展示
                self._execute_sql(cursor, """
                    SELECT m.chat_id, m.sender_name, m.content, m.content_type,
                           m.item_id, datetime(m.created_at, '+8 hours') AS created_at,
                           m.direction, m.sender_id,
                           buyer.buyer_name, buyer.buyer_id
                    FROM chat_messages m
                    INNER JOIN (
                        SELECT chat_id, MAX(id) AS max_id
                        FROM chat_messages
                        WHERE cookie_id = ?
                        GROUP BY chat_id
                    ) latest ON m.chat_id = latest.chat_id AND m.id = latest.max_id
                    LEFT JOIN (
                        SELECT chat_id, sender_name AS buyer_name, sender_id AS buyer_id
                        FROM chat_messages
                        WHERE cookie_id = ? AND direction = 2
                          AND sender_name IS NOT NULL AND sender_name != ''
                          AND sender_name NOT IN ('未知用户', '工作台通知', '订单', '交易消息', '买家', '全部')
                          AND sender_name NOT LIKE '%待付款%'
                          AND sender_name NOT LIKE '%待发货%'
                          AND sender_name NOT LIKE '%已发货%'
                          AND sender_name NOT LIKE '%拍下%'
                          AND sender_name NOT LIKE '%付款%'
                          AND sender_name NOT LIKE '%发货%'
                          AND sender_name NOT LIKE '%收货%'
                          AND sender_name NOT LIKE '%退款%'
                          AND sender_name NOT LIKE '%评价%'
                          AND sender_name NOT LIKE '%交易%'
                          AND sender_name NOT LIKE '%关闭%'
                          AND sender_name NOT LIKE '%确认%'
                          AND sender_name NOT LIKE '%小红花%'
                          AND sender_name NOT LIKE '%等待%'
                        GROUP BY chat_id
                    ) buyer ON m.chat_id = buyer.chat_id
                    WHERE m.cookie_id = ?
                    ORDER BY m.created_at DESC
                    LIMIT ?
                """, (cookie_id, cookie_id, cookie_id, limit))
                rows = cursor.fetchall()
                columns = [desc[0] for desc in cursor.description]
                return [dict(zip(columns, row)) for row in rows]
            except Exception as e:
                logger.error(f"获取会话列表失败: {e}")
                return []

    def get_chat_messages(self, cookie_id: str, chat_id: str, limit: int = 50, before_id: int = None) -> list:
        """获取指定会话的消息列表"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if before_id:
                    self._execute_sql(cursor, """
                        SELECT id, cookie_id, chat_id, sender_id, sender_name, content,
                               content_type, image_url, item_id, direction, reply_source,
                               media_url, link_url, extra_json,
                               datetime(created_at, '+8 hours') AS created_at
                        FROM chat_messages
                        WHERE cookie_id = ? AND chat_id = ? AND id < ?
                        ORDER BY id DESC
                        LIMIT ?
                    """, (cookie_id, chat_id, before_id, limit))
                else:
                    self._execute_sql(cursor, """
                        SELECT id, cookie_id, chat_id, sender_id, sender_name, content,
                               content_type, image_url, item_id, direction, reply_source,
                               media_url, link_url, extra_json,
                               datetime(created_at, '+8 hours') AS created_at
                        FROM chat_messages
                        WHERE cookie_id = ? AND chat_id = ?
                        ORDER BY id DESC
                        LIMIT ?
                    """, (cookie_id, chat_id, limit))
                rows = cursor.fetchall()
                columns = [desc[0] for desc in cursor.description]
                result = [dict(zip(columns, row)) for row in rows]
                result.reverse()
                return result
            except Exception as e:
                logger.error(f"获取聊天消息失败: {e}")
                return []

    def cleanup_old_chat_messages(self, days: int = 30) -> int:
        """清理指定天数前的聊天消息"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, """
                    DELETE FROM chat_messages
                    WHERE created_at < datetime('now', ?)
                """, (f'-{days} days',))
                deleted = cursor.rowcount
                self.conn.commit()
                if deleted > 0:
                    logger.info(f"清理了 {deleted} 条过期聊天消息（{days}天前）")
                return deleted
            except Exception as e:
                logger.error(f"清理聊天消息失败: {e}")
                self.conn.rollback()
                return 0

    def delete_chat_messages_by_session(self, cookie_id: str, chat_id: str) -> int:
        """删除指定会话的聊天消息，用于历史补拉重建。"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, """
                    DELETE FROM chat_messages
                    WHERE cookie_id = ? AND chat_id = ?
                """, (cookie_id, chat_id))
                deleted = cursor.rowcount
                self.conn.commit()
                logger.info(f"删除会话聊天消息成功: cookie_id={cookie_id}, chat_id={chat_id}, deleted={deleted}")
                return deleted
            except Exception as e:
                logger.error(f"删除会话聊天消息失败: cookie_id={cookie_id}, chat_id={chat_id}, error={e}")
                self.conn.rollback()
                return 0

    def get_keywords_by_item_id(self, cookie_id: str, item_id: str) -> list:
        """获取指定商品的关键词列表"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if item_id:
                    self._execute_sql(cursor, """
                        SELECT k.keyword, k.reply, k.item_id, k.type, k.image_url,
                               i.item_title
                        FROM keywords k
                        LEFT JOIN item_info i ON k.item_id = i.item_id AND k.cookie_id = i.cookie_id
                        WHERE k.cookie_id = ? AND k.item_id = ?
                        ORDER BY k.rowid
                    """, (cookie_id, item_id))
                else:
                    self._execute_sql(cursor, """
                        SELECT k.keyword, k.reply, k.item_id, k.type, k.image_url,
                               NULL as item_title
                        FROM keywords k
                        WHERE k.cookie_id = ? AND (k.item_id IS NULL OR k.item_id = '')
                        ORDER BY k.rowid
                    """, (cookie_id,))
                rows = cursor.fetchall()
                columns = [desc[0] for desc in cursor.description]
                return [dict(zip(columns, row)) for row in rows]
            except Exception as e:
                logger.error(f"获取商品关键词失败: {e}")
                return []

    def save_keywords_for_item(self, cookie_id: str, item_id: str, keywords: list) -> bool:
        """保存指定商品的关键词（仅影响该 item_id 的记录）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if item_id:
                    self._execute_sql(cursor,
                        "DELETE FROM keywords WHERE cookie_id = ? AND item_id = ?",
                        (cookie_id, item_id))
                else:
                    self._execute_sql(cursor,
                        "DELETE FROM keywords WHERE cookie_id = ? AND (item_id IS NULL OR item_id = '')",
                        (cookie_id,))

                for kw in keywords:
                    kw_type = kw.get('type', 'text')
                    self._execute_sql(cursor, """
                        INSERT INTO keywords (cookie_id, keyword, reply, item_id, type, image_url)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (cookie_id, kw['keyword'], kw.get('reply', ''),
                          item_id or None, kw_type, kw.get('image_url')))
                self.conn.commit()
                return True
            except Exception as e:
                logger.error(f"保存商品关键词失败: {e}")
                self.conn.rollback()
                return False

    def copy_keywords_to_item(self, cookie_id: str, source_item_id: str, target_item_id: str) -> int:
        """将源商品的关键词复制到目标商品（覆盖目标商品已有关键词）"""
        try:
            source_kws = self.get_keywords_by_item_id(cookie_id, source_item_id)
            if not source_kws:
                return 0
            kw_list = [{
                'keyword': kw['keyword'],
                'reply': kw.get('reply', ''),
                'type': kw.get('type', 'text'),
                'image_url': kw.get('image_url'),
            } for kw in source_kws]
            self.save_keywords_for_item(cookie_id, target_item_id, kw_list)
            return len(kw_list)
        except Exception as e:
            logger.error(f"复制关键词失败: {e}")
            return 0

    def get_all_chat_sessions(self, user_id: int, limit: int = 200) -> list:
        """获取用户所有账号的会话列表（三栏布局用）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                self._execute_sql(cursor, """
                    SELECT m.cookie_id, m.chat_id, m.sender_name, m.content,
                           m.content_type, m.item_id, m.created_at, m.direction, m.sender_id
                    FROM chat_messages m
                    INNER JOIN (
                        SELECT cookie_id, chat_id, MAX(id) AS max_id
                        FROM chat_messages
                        WHERE cookie_id IN (SELECT id FROM cookies WHERE user_id = ?)
                        GROUP BY cookie_id, chat_id
                    ) latest ON m.cookie_id = latest.cookie_id
                               AND m.chat_id = latest.chat_id
                               AND m.id = latest.max_id
                    ORDER BY m.created_at DESC
                    LIMIT ?
                """, (user_id, limit))
                rows = cursor.fetchall()
                columns = [desc[0] for desc in cursor.description]
                return [dict(zip(columns, row)) for row in rows]
            except Exception as e:
                logger.error(f"获取全量会话列表失败: {e}")
                return []

    def _normalize_blacklist_scope_value(self, value: Any) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    def _normalize_blacklist_buyer_ids(self, buyer_ids: Any) -> List[str]:
        if buyer_ids is None:
            return []
        if isinstance(buyer_ids, str):
            raw_values = re.split(r'[\n,，]+', buyer_ids)
        else:
            raw_values = list(buyer_ids)

        normalized = []
        seen = set()
        for raw_value in raw_values:
            buyer_id = str(raw_value or '').strip()
            if not buyer_id or buyer_id in seen:
                continue
            normalized.append(buyer_id)
            seen.add(buyer_id)
        return normalized

    def _personal_blacklist_row_to_dict(self, row: tuple, columns: List[str]) -> Dict[str, Any]:
        record = dict(zip(columns, row))
        record['is_enabled'] = bool(record.get('is_enabled'))
        scope = 'user'
        if self._normalize_blacklist_scope_value(record.get('item_id')):
            scope = 'item'
        elif self._normalize_blacklist_scope_value(record.get('cookie_id')):
            scope = 'account'
        record['scope'] = scope
        return record

    def create_personal_blacklist(
        self,
        user_id: int,
        buyer_ids: List[str],
        cookie_id: str = None,
        item_id: str = None,
        reason: str = "",
        is_enabled: bool = True,
        buyer_nick: str = "",
    ) -> Dict[str, Any]:
        """创建个人黑名单记录，重复 scope 会跳过。"""
        normalized_buyer_ids = self._normalize_blacklist_buyer_ids(buyer_ids)
        normalized_cookie_id = self._normalize_blacklist_scope_value(cookie_id)
        normalized_item_id = self._normalize_blacklist_scope_value(item_id)
        normalized_reason = str(reason or '').strip()
        normalized_buyer_nick = str(buyer_nick or '').strip()

        result = {
            'created': 0,
            'skipped': 0,
            'records': [],
            'skipped_buyer_ids': [],
        }
        if not user_id or not normalized_buyer_ids:
            return result

        with self.lock:
            cursor = self.conn.cursor()
            try:
                if normalized_cookie_id:
                    self._execute_sql(cursor, "SELECT user_id FROM cookies WHERE id = ?", (normalized_cookie_id,))
                    cookie_owner = cursor.fetchone()
                    if not cookie_owner or int(cookie_owner[0]) != int(user_id):
                        result['skipped'] = len(normalized_buyer_ids)
                        result['skipped_buyer_ids'] = normalized_buyer_ids
                        return result

                for buyer_id in normalized_buyer_ids:
                    self._execute_sql(cursor, """
                        SELECT id FROM xy_personal_blacklist
                        WHERE user_id = ?
                          AND buyer_id = ?
                          AND COALESCE(cookie_id, '') = ?
                          AND COALESCE(item_id, '') = ?
                        LIMIT 1
                    """, (
                        user_id,
                        buyer_id,
                        normalized_cookie_id or '',
                        normalized_item_id or '',
                    ))
                    if cursor.fetchone():
                        result['skipped'] += 1
                        result['skipped_buyer_ids'].append(buyer_id)
                        continue

                    self._execute_sql(cursor, """
                        INSERT INTO xy_personal_blacklist
                            (user_id, cookie_id, buyer_id, buyer_nick, item_id, reason, is_enabled, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    """, (
                        user_id,
                        normalized_cookie_id,
                        buyer_id,
                        normalized_buyer_nick,
                        normalized_item_id,
                        normalized_reason,
                        1 if is_enabled else 0,
                    ))
                    record_id = cursor.lastrowid
                    self._execute_sql(cursor, """
                        SELECT * FROM xy_personal_blacklist WHERE id = ?
                    """, (record_id,))
                    columns = [desc[0] for desc in cursor.description]
                    row = cursor.fetchone()
                    if row:
                        result['records'].append(self._personal_blacklist_row_to_dict(row, columns))
                    result['created'] += 1

                self.conn.commit()
                return result
            except Exception as e:
                self.conn.rollback()
                logger.error(f"创建个人黑名单失败: {e}")
                return result

    def list_personal_blacklist(
        self,
        user_id: int,
        buyer_id: str = None,
        buyer_nick: str = None,
        page: int = 1,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        """分页查询个人黑名单。"""
        safe_page = max(int(page or 1), 1)
        safe_page_size = min(max(int(page_size or 20), 1), 200)
        offset = (safe_page - 1) * safe_page_size
        where_clauses = ["user_id = ?"]
        params: List[Any] = [user_id]

        normalized_buyer_id = self._normalize_blacklist_scope_value(buyer_id)
        if normalized_buyer_id:
            where_clauses.append("buyer_id LIKE ?")
            params.append(f"%{normalized_buyer_id}%")

        normalized_buyer_nick = self._normalize_blacklist_scope_value(buyer_nick)
        if normalized_buyer_nick:
            where_clauses.append("buyer_nick LIKE ?")
            params.append(f"%{normalized_buyer_nick}%")

        where_sql = " AND ".join(where_clauses)

        with self.lock:
            cursor = self.conn.cursor()
            try:
                self._execute_sql(cursor, f"SELECT COUNT(*) FROM xy_personal_blacklist WHERE {where_sql}", tuple(params))
                total = int(cursor.fetchone()[0] or 0)

                self._execute_sql(cursor, f"""
                    SELECT * FROM xy_personal_blacklist
                    WHERE {where_sql}
                    ORDER BY created_at DESC, id DESC
                    LIMIT ? OFFSET ?
                """, tuple(params + [safe_page_size, offset]))
                rows = cursor.fetchall()
                columns = [desc[0] for desc in cursor.description]
                data = [self._personal_blacklist_row_to_dict(row, columns) for row in rows]
                return {
                    'data': data,
                    'total': total,
                    'page': safe_page,
                    'page_size': safe_page_size,
                }
            except Exception as e:
                logger.error(f"查询个人黑名单失败: {e}")
                return {'data': [], 'total': 0, 'page': safe_page, 'page_size': safe_page_size}

    def delete_personal_blacklist(self, record_id: int, user_id: int) -> bool:
        """删除单条个人黑名单。"""
        with self.lock:
            cursor = self.conn.cursor()
            try:
                self._execute_sql(cursor, "DELETE FROM xy_personal_blacklist WHERE id = ? AND user_id = ?", (record_id, user_id))
                deleted = cursor.rowcount > 0
                self.conn.commit()
                return deleted
            except Exception as e:
                self.conn.rollback()
                logger.error(f"删除个人黑名单失败: {e}")
                return False

    def batch_delete_personal_blacklist(self, ids: List[int], user_id: int) -> int:
        """批量删除个人黑名单，返回删除数量。"""
        safe_ids = []
        for raw_id in ids or []:
            try:
                record_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if record_id > 0 and record_id not in safe_ids:
                safe_ids.append(record_id)

        if not safe_ids:
            return 0

        placeholders = ','.join(['?'] * len(safe_ids))
        with self.lock:
            cursor = self.conn.cursor()
            try:
                self._execute_sql(
                    cursor,
                    f"DELETE FROM xy_personal_blacklist WHERE user_id = ? AND id IN ({placeholders})",
                    tuple([user_id] + safe_ids),
                )
                deleted = cursor.rowcount
                self.conn.commit()
                return deleted
            except Exception as e:
                self.conn.rollback()
                logger.error(f"批量删除个人黑名单失败: {e}")
                return 0

    def toggle_personal_blacklist(self, record_id: int, user_id: int, is_enabled: bool) -> bool:
        """启用或禁用个人黑名单。"""
        with self.lock:
            cursor = self.conn.cursor()
            try:
                self._execute_sql(cursor, """
                    UPDATE xy_personal_blacklist
                    SET is_enabled = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND user_id = ?
                """, (1 if is_enabled else 0, record_id, user_id))
                updated = cursor.rowcount > 0
                self.conn.commit()
                return updated
            except Exception as e:
                self.conn.rollback()
                logger.error(f"更新个人黑名单状态失败: {e}")
                return False

    def is_buyer_blacklisted(
        self,
        user_id: int,
        buyer_id: str,
        cookie_id: str = None,
        item_id: str = None,
    ) -> Optional[Dict[str, Any]]:
        """按商品级 > 账号级 > 用户级匹配个人黑名单。"""
        normalized_buyer_id = self._normalize_blacklist_scope_value(buyer_id)
        if not user_id or not normalized_buyer_id:
            return None

        normalized_cookie_id = self._normalize_blacklist_scope_value(cookie_id)
        normalized_item_id = self._normalize_blacklist_scope_value(item_id)

        with self.lock:
            cursor = self.conn.cursor()
            try:
                self._execute_sql(cursor, """
                    SELECT * FROM xy_personal_blacklist
                    WHERE user_id = ?
                      AND buyer_id = ?
                      AND is_enabled = 1
                      AND (
                        (COALESCE(cookie_id, '') = '' AND COALESCE(item_id, '') = '')
                        OR (COALESCE(cookie_id, '') = ? AND COALESCE(item_id, '') = '')
                        OR (COALESCE(item_id, '') = ? AND (COALESCE(cookie_id, '') = '' OR COALESCE(cookie_id, '') = ?))
                      )
                    ORDER BY
                      CASE
                        WHEN COALESCE(item_id, '') != '' THEN 3
                        WHEN COALESCE(cookie_id, '') != '' THEN 2
                        ELSE 1
                      END DESC,
                      updated_at DESC,
                      id DESC
                    LIMIT 1
                """, (
                    user_id,
                    normalized_buyer_id,
                    normalized_cookie_id or '',
                    normalized_item_id or '',
                    normalized_cookie_id or '',
                ))
                row = cursor.fetchone()
                if not row:
                    return None
                columns = [desc[0] for desc in cursor.description]
                return self._personal_blacklist_row_to_dict(row, columns)
            except Exception as e:
                logger.error(f"匹配个人黑名单失败: {e}")
                return None

    def list_platform_blacklist(self, user_id: int, page: int = 1, page_size: int = 20) -> Dict[str, Any]:
        """分页查询平台黑名单（当前仅预留展示）。"""
        safe_page = max(int(page or 1), 1)
        safe_page_size = min(max(int(page_size or 20), 1), 200)
        offset = (safe_page - 1) * safe_page_size

        with self.lock:
            cursor = self.conn.cursor()
            try:
                self._execute_sql(cursor, "SELECT COUNT(*) FROM xy_platform_blacklist WHERE user_id = ?", (user_id,))
                total = int(cursor.fetchone()[0] or 0)
                self._execute_sql(cursor, """
                    SELECT id, user_id, buyer_id, buyer_nick, created_at, updated_at
                    FROM xy_platform_blacklist
                    WHERE user_id = ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT ? OFFSET ?
                """, (user_id, safe_page_size, offset))
                rows = cursor.fetchall()
                columns = [desc[0] for desc in cursor.description]
                return {
                    'data': [dict(zip(columns, row)) for row in rows],
                    'total': total,
                    'page': safe_page,
                    'page_size': safe_page_size,
                }
            except Exception as e:
                logger.error(f"查询平台黑名单失败: {e}")
                return {'data': [], 'total': 0, 'page': safe_page, 'page_size': safe_page_size}

    def _message_filter_row_to_dict(self, row: tuple, columns: List[str]) -> Dict[str, Any]:
        record = dict(zip(columns, row))
        for field_name in ['is_enabled', 'action_skip_auto_reply', 'action_skip_ai_reply', 'action_notify']:
            record[field_name] = bool(record.get(field_name))
        try:
            patterns = json.loads(record.get('patterns') or '[]')
        except Exception:
            patterns = []
        if not isinstance(patterns, list):
            patterns = []
        record['patterns'] = [str(pattern or '').strip() for pattern in patterns if str(pattern or '').strip()]
        record['patterns_text'] = '\n'.join(record['patterns'])
        scope = 'user'
        if self._normalize_blacklist_scope_value(record.get('item_id')):
            scope = 'item'
        elif self._normalize_blacklist_scope_value(record.get('cookie_id')):
            scope = 'account'
        record['scope'] = scope
        try:
            record['action_pause_minutes'] = max(0, int(record.get('action_pause_minutes') or 0))
        except (TypeError, ValueError):
            record['action_pause_minutes'] = 0
        return record

    def _ensure_message_filter_cookie_owner(self, cookie_id: Optional[str], user_id: int) -> bool:
        normalized_cookie_id = self._normalize_blacklist_scope_value(cookie_id)
        if not normalized_cookie_id:
            return True
        cursor = self.conn.cursor()
        self._execute_sql(cursor, "SELECT user_id FROM cookies WHERE id = ?", (normalized_cookie_id,))
        row = cursor.fetchone()
        return bool(row and int(row[0]) == int(user_id))

    def create_message_filter_rule(
        self,
        user_id: int,
        name: str,
        patterns: str,
        cookie_id: str = None,
        item_id: str = None,
        match_type: str = 'contains',
        message_source: str = 'user',
        is_enabled: bool = True,
        action_skip_auto_reply: bool = True,
        action_skip_ai_reply: bool = False,
        action_pause_minutes: int = 0,
        action_notify: bool = False,
    ) -> Dict[str, Any]:
        """创建消息过滤规则。"""
        normalized_cookie_id = self._normalize_blacklist_scope_value(cookie_id)
        normalized_item_id = self._normalize_blacklist_scope_value(item_id)
        with self.lock:
            cursor = self.conn.cursor()
            try:
                if not self._ensure_message_filter_cookie_owner(normalized_cookie_id, user_id):
                    raise ValueError('无权限操作该账号')
                self._execute_sql(cursor, """
                    INSERT INTO xy_message_filter_rules
                        (user_id, cookie_id, item_id, name, match_type, patterns, message_source,
                         is_enabled, action_skip_auto_reply, action_skip_ai_reply,
                         action_pause_minutes, action_notify, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """, (
                    user_id,
                    normalized_cookie_id,
                    normalized_item_id,
                    str(name or '').strip(),
                    str(match_type or 'contains').strip(),
                    patterns,
                    str(message_source or 'user').strip(),
                    1 if is_enabled else 0,
                    1 if action_skip_auto_reply else 0,
                    1 if action_skip_ai_reply else 0,
                    max(0, int(action_pause_minutes or 0)),
                    1 if action_notify else 0,
                ))
                record_id = cursor.lastrowid
                self._execute_sql(cursor, "SELECT * FROM xy_message_filter_rules WHERE id = ? AND user_id = ?", (record_id, user_id))
                row = cursor.fetchone()
                columns = [desc[0] for desc in cursor.description]
                record = self._message_filter_row_to_dict(row, columns) if row else {}
                self.conn.commit()
                return record
            except Exception as e:
                self.conn.rollback()
                logger.error(f"创建消息过滤规则失败: {e}")
                raise

    def update_message_filter_rule(
        self,
        rule_id: int,
        user_id: int,
        name: str,
        patterns: str,
        cookie_id: str = None,
        item_id: str = None,
        match_type: str = 'contains',
        message_source: str = 'user',
        is_enabled: bool = True,
        action_skip_auto_reply: bool = True,
        action_skip_ai_reply: bool = False,
        action_pause_minutes: int = 0,
        action_notify: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """更新消息过滤规则。"""
        normalized_cookie_id = self._normalize_blacklist_scope_value(cookie_id)
        normalized_item_id = self._normalize_blacklist_scope_value(item_id)
        with self.lock:
            cursor = self.conn.cursor()
            try:
                if not self._ensure_message_filter_cookie_owner(normalized_cookie_id, user_id):
                    raise ValueError('无权限操作该账号')
                self._execute_sql(cursor, """
                    UPDATE xy_message_filter_rules
                    SET cookie_id = ?, item_id = ?, name = ?, match_type = ?, patterns = ?,
                        message_source = ?, is_enabled = ?, action_skip_auto_reply = ?,
                        action_skip_ai_reply = ?, action_pause_minutes = ?, action_notify = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND user_id = ?
                """, (
                    normalized_cookie_id,
                    normalized_item_id,
                    str(name or '').strip(),
                    str(match_type or 'contains').strip(),
                    patterns,
                    str(message_source or 'user').strip(),
                    1 if is_enabled else 0,
                    1 if action_skip_auto_reply else 0,
                    1 if action_skip_ai_reply else 0,
                    max(0, int(action_pause_minutes or 0)),
                    1 if action_notify else 0,
                    rule_id,
                    user_id,
                ))
                if cursor.rowcount <= 0:
                    self.conn.rollback()
                    return None
                self._execute_sql(cursor, "SELECT * FROM xy_message_filter_rules WHERE id = ? AND user_id = ?", (rule_id, user_id))
                row = cursor.fetchone()
                columns = [desc[0] for desc in cursor.description]
                record = self._message_filter_row_to_dict(row, columns) if row else None
                self.conn.commit()
                return record
            except Exception as e:
                self.conn.rollback()
                logger.error(f"更新消息过滤规则失败: {e}")
                raise

    def get_message_filter_rule(self, rule_id: int, user_id: int) -> Optional[Dict[str, Any]]:
        """按 ID 查询消息过滤规则。"""
        with self.lock:
            cursor = self.conn.cursor()
            try:
                self._execute_sql(cursor, "SELECT * FROM xy_message_filter_rules WHERE id = ? AND user_id = ?", (rule_id, user_id))
                row = cursor.fetchone()
                if not row:
                    return None
                columns = [desc[0] for desc in cursor.description]
                return self._message_filter_row_to_dict(row, columns)
            except Exception as e:
                logger.error(f"查询消息过滤规则失败: {e}")
                return None

    def list_message_filter_rules(
        self,
        user_id: int,
        keyword: str = None,
        page: int = 1,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        """分页查询消息过滤规则。"""
        safe_page = max(int(page or 1), 1)
        safe_page_size = min(max(int(page_size or 20), 1), 200)
        offset = (safe_page - 1) * safe_page_size
        where_clauses = ["user_id = ?"]
        params: List[Any] = [user_id]
        normalized_keyword = self._normalize_blacklist_scope_value(keyword)
        if normalized_keyword:
            where_clauses.append("(name LIKE ? OR patterns LIKE ? OR item_id LIKE ? OR cookie_id LIKE ?)")
            like_value = f"%{normalized_keyword}%"
            params.extend([like_value, like_value, like_value, like_value])
        where_sql = " AND ".join(where_clauses)

        with self.lock:
            cursor = self.conn.cursor()
            try:
                self._execute_sql(cursor, f"SELECT COUNT(*) FROM xy_message_filter_rules WHERE {where_sql}", tuple(params))
                total = int(cursor.fetchone()[0] or 0)
                self._execute_sql(cursor, f"""
                    SELECT * FROM xy_message_filter_rules
                    WHERE {where_sql}
                    ORDER BY updated_at DESC, id DESC
                    LIMIT ? OFFSET ?
                """, tuple(params + [safe_page_size, offset]))
                rows = cursor.fetchall()
                columns = [desc[0] for desc in cursor.description]
                return {
                    'data': [self._message_filter_row_to_dict(row, columns) for row in rows],
                    'total': total,
                    'page': safe_page,
                    'page_size': safe_page_size,
                }
            except Exception as e:
                logger.error(f"查询消息过滤规则列表失败: {e}")
                return {'data': [], 'total': 0, 'page': safe_page, 'page_size': safe_page_size}

    def delete_message_filter_rule(self, rule_id: int, user_id: int) -> bool:
        """删除消息过滤规则。"""
        with self.lock:
            cursor = self.conn.cursor()
            try:
                self._execute_sql(cursor, "DELETE FROM xy_message_filter_rules WHERE id = ? AND user_id = ?", (rule_id, user_id))
                deleted = cursor.rowcount > 0
                self.conn.commit()
                return deleted
            except Exception as e:
                self.conn.rollback()
                logger.error(f"删除消息过滤规则失败: {e}")
                return False

    def toggle_message_filter_rule(self, rule_id: int, user_id: int, is_enabled: bool) -> bool:
        """启用或禁用消息过滤规则。"""
        with self.lock:
            cursor = self.conn.cursor()
            try:
                self._execute_sql(cursor, """
                    UPDATE xy_message_filter_rules
                    SET is_enabled = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND user_id = ?
                """, (1 if is_enabled else 0, rule_id, user_id))
                updated = cursor.rowcount > 0
                self.conn.commit()
                return updated
            except Exception as e:
                self.conn.rollback()
                logger.error(f"更新消息过滤规则状态失败: {e}")
                return False

    def get_message_filter_rules_for_context(
        self,
        user_id: int,
        cookie_id: str = None,
        item_id: str = None,
    ) -> List[Dict[str, Any]]:
        """按用户/账号/商品上下文读取启用的过滤规则。"""
        normalized_cookie_id = self._normalize_blacklist_scope_value(cookie_id) or ''
        normalized_item_id = self._normalize_blacklist_scope_value(item_id) or ''
        with self.lock:
            cursor = self.conn.cursor()
            try:
                self._execute_sql(cursor, """
                    SELECT * FROM xy_message_filter_rules
                    WHERE user_id = ?
                      AND is_enabled = 1
                      AND (
                        (COALESCE(cookie_id, '') = '' AND COALESCE(item_id, '') = '')
                        OR (? != '' AND COALESCE(cookie_id, '') = ? AND COALESCE(item_id, '') = '')
                        OR (? != '' AND COALESCE(item_id, '') = ? AND (COALESCE(cookie_id, '') = '' OR COALESCE(cookie_id, '') = ?))
                      )
                    ORDER BY
                      CASE
                        WHEN COALESCE(item_id, '') != '' THEN 3
                        WHEN COALESCE(cookie_id, '') != '' THEN 2
                        ELSE 1
                      END DESC,
                      updated_at DESC,
                      id DESC
                """, (
                    user_id,
                    normalized_cookie_id,
                    normalized_cookie_id,
                    normalized_item_id,
                    normalized_item_id,
                    normalized_cookie_id,
                ))
                rows = cursor.fetchall()
                columns = [desc[0] for desc in cursor.description]
                return [self._message_filter_row_to_dict(row, columns) for row in rows]
            except Exception as e:
                logger.error(f"查询上下文消息过滤规则失败: {e}")
                return []


# 全局单例
db_manager = DBManager()

# 确保进程结束时关闭数据库连接
import atexit
atexit.register(db_manager.close)
