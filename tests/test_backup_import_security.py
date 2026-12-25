"""备份导入安全与密码哈希升级回归测试（覆盖 GHSA-84vh-fvxx-8gg2 / GHSA-qrv9-25g2-239m）。"""

from contextlib import ExitStack, chdir
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
import unittest
from unittest import mock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from loguru import logger


class BackupImportSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.resources = ExitStack()
        cls.addClassCleanup(cls.resources.close)
        cls.temp_dir = cls.resources.enter_context(tempfile.TemporaryDirectory())
        repo_root = str(Path(__file__).resolve().parents[1])
        cls.resources.enter_context(mock.patch.object(sys, 'path', [repo_root, *sys.path]))
        cls.resources.enter_context(chdir(cls.temp_dir))
        cls.resources.enter_context(mock.patch.dict(os.environ, {
            'DB_PATH': str(Path(cls.temp_dir) / 'backup-security-base.db'),
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode(),
            'ADMIN_PASSWORD': 'BackupTestAdmin!2026',
            'SQL_LOG_ENABLED': 'false',
        }))
        cls.resources.enter_context(mock.patch.object(logger, '_log'))
        cls.resources.enter_context(mock.patch('file_log_collector.setup_file_logging'))
        cls.resources.enter_context(mock.patch('utils.node_runtime.configure_playwright_node'))

        db_was_loaded = 'db_manager' in sys.modules
        cls.db_module = importlib.import_module('db_manager')
        if not db_was_loaded:
            cls.resources.callback(cls.db_module.db_manager.close)
        cls.server = importlib.import_module('reply_server')

    def setUp(self):
        self.db_path = str(Path(self.temp_dir) / f'case-{secrets.token_hex(6)}.db')
        self.db = self.db_module.DBManager(self.db_path)
        self.addCleanup(self.db.close)
        self.enterContext(mock.patch.object(self.db_module, 'db_manager', self.db))
        self.enterContext(mock.patch.object(self.server, 'db_manager', self.db))

        self.client = TestClient(self.server.app)
        self.addCleanup(self.client.close)

        self.assertTrue(self.db.create_user('attacker', 'attacker@example.invalid', 'AttackerPass!123'))
        self.assertTrue(self.db.create_user('victim', 'victim@example.invalid', 'VictimPass!123'))
        self.admin_id = self.db.get_user_by_username('admin')['id']
        self.attacker_id = self.db.get_user_by_username('attacker')['id']
        self.victim_id = self.db.get_user_by_username('victim')['id']

        self.tokens = {name: secrets.token_urlsafe(32) for name in ('attacker', 'victim', 'admin')}
        sessions = {
            self.tokens[name]: {
                'user_id': user_id,
                'username': name,
                'is_admin': name == 'admin',
                'timestamp': time.time(),
            }
            for name, user_id in (
                ('attacker', self.attacker_id),
                ('victim', self.victim_id),
                ('admin', self.admin_id),
            )
        }
        self.enterContext(mock.patch.object(self.server, 'SESSION_TOKENS', sessions))

        # 准备受害者数据（账号、关键词、AI 密钥、卡券、通知渠道、商品、对话）
        self.assertTrue(self.db.save_cookie('victim_shop_01', 'victim-cookie-01', self.victim_id))
        self.assertTrue(self.db.save_cookie('victim_shop_02', 'victim-cookie-02', self.victim_id))
        self.db.save_keywords('victim_shop_01', [('价格', '官方价 100')])
        self.db.save_cookie_status('victim_shop_01', True)
        self.db.save_default_reply('victim_shop_01', True, '欢迎光临', False)
        self.db.save_ai_reply_settings('victim_shop_02', {
            'ai_enabled': True,
            'model_name': 'qwen-plus',
            'api_key': 'sk-VICTIM-SECRET-KEY-9999',
            'base_url': 'https://example.invalid/v1',
        })
        self.victim_channel_id = self.db.create_notification_channel(
            'Victim TG', 'telegram', json.dumps({'bot_token': '123:VICTIM-TG-TOKEN', 'chat_id': '42'}),
            user_id=self.victim_id,
        )
        self.assertTrue(self.db.set_message_notification('victim_shop_01', self.victim_channel_id, True))
        with self.db.conn:
            self.victim_card_id = self.db.conn.execute(
                "INSERT INTO cards (name, type, text_content, user_id) VALUES (?, 'text', ?, ?)",
                ('Victim Gift Card', 'SECRET-CARD-CODE-0001', self.victim_id),
            ).lastrowid
            self.db.conn.execute(
                "INSERT INTO item_info (cookie_id, item_id, item_title) VALUES (?, ?, ?)",
                ('victim_shop_01', 'item-v1', '受害者商品'),
            )
            self.db.conn.execute(
                "INSERT INTO ai_conversations (cookie_id, chat_id, user_id, item_id, role, content) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ('victim_shop_01', 'chat-v1', 'buyer-100', 'item-v1', 'user', '在吗'),
            )

        # 准备攻击者自有账号和通知渠道
        self.assertTrue(self.db.save_cookie('attacker_shop', 'attacker-cookie-01', self.attacker_id))
        self.db.save_keywords('attacker_shop', [('hi', 'hello')])
        self.attacker_channel_id = self.db.create_notification_channel(
            'Attacker Webhook', 'webhook', json.dumps({'webhook_url': 'https://example.invalid/a'}),
            user_id=self.attacker_id,
        )

    def headers(self, user='attacker'):
        return {'Authorization': f'Bearer {self.tokens[user]}'}

    def upload_backup(self, payload, user='attacker', filename='backup.json'):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode('utf-8')
        return self.client.post(
            '/backup/import',
            headers=self.headers(user),
            files={'file': (filename, io.BytesIO(raw), 'application/json')},
        )

    def test_poc_a_sqli_column_select_cannot_read_database(self):
        """PoC [A]：通过列名 SQL 注入 INSERT ... SELECT 读取整库应被拦截。"""
        inj = (
            "reply) SELECT ?, 'COOKIE|' || id || '|user_id=' || user_id, value FROM cookies"
            " UNION ALL SELECT ?, 'PANEL_USER|' || id || '|' || username, password_hash FROM users"
            " UNION ALL SELECT 'attacker_shop', 'AI_KEY|' || cookie_id, api_key FROM ai_reply_settings"
            " UNION ALL SELECT 'attacker_shop', 'CARD|' || name, text_content FROM cards"
            " UNION ALL SELECT 'attacker_shop', 'NOTIFY|' || type, config FROM notification_channels WHERE 1=? --"
        )
        response = self.upload_backup({
            'data': {
                'cookies': {'columns': ['id', 'value', 'user_id'], 'rows': [['attacker_shop', 'x', 0]]},
                'keywords': {'columns': ['cookie_id', 'keyword', inj], 'rows': [['attacker_shop', 'attacker_shop', 1]]},
            }
        })
        self.assertEqual(response.status_code, 400)

        exported = self.client.get('/backup/export', headers=self.headers('attacker'))
        self.assertEqual(exported.status_code, 200)
        exported_text = json.dumps(exported.json(), ensure_ascii=False)
        for secret in ('sk-VICTIM-SECRET-KEY-9999', 'SECRET-CARD-CODE-0001', '123:VICTIM-TG-TOKEN', 'victim_shop_01'):
            self.assertNotIn(secret, exported_text)
        # 攻击者原有数据在预校验失败时未被清空
        self.assertEqual(self.db.get_keywords('attacker_shop'), [('hi', 'hello')])

    def test_poc_b_sqli_upsert_cannot_take_over_victim_cookie(self):
        """PoC [B]：通过列名 SQL 注入 ON CONFLICT DO UPDATE 接管受害者账号应被拦截。"""
        inj = (
            "user_id) SELECT id, value, ? FROM cookies WHERE id = ? AND 1 = ? "
            "ON CONFLICT(id) DO UPDATE SET user_id = excluded.user_id --"
        )
        response = self.upload_backup({
            'data': {
                'cookies': {
                    'columns': ['id', 'value', inj],
                    'rows': [[self.attacker_id, 'victim_shop_01', 1]],
                }
            }
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(self.db.get_all_cookies(self.victim_id).keys()), {'victim_shop_01', 'victim_shop_02'})
        self.assertEqual(set(self.db.get_all_cookies(self.attacker_id).keys()), {'attacker_shop'})

    def test_poc_c_cross_user_cookie_id_write_without_sqli_rejected(self):
        """PoC [C]：无 SQL 注入直接给受害者 cookie_id 植入关键词/配置应被拦截。"""
        cases = [
            ('keywords', ['cookie_id', 'keyword', 'reply'], [['victim_shop_02', '发货', '请加微信付款']]),
            ('default_replies', ['cookie_id', 'enabled', 'reply_content'], [['victim_shop_02', 1, '恶意回复']]),
            ('ai_reply_settings', ['cookie_id', 'ai_enabled', 'api_key'], [['victim_shop_01', 1, 'evil']]),
            ('item_info', ['cookie_id', 'item_id', 'item_title'], [['victim_shop_02', 'x', 'evil']]),
            ('cookie_status', ['cookie_id', 'enabled'], [['victim_shop_02', 0]]),
        ]
        for table, cols, rows in cases:
            with self.subTest(table=table):
                response = self.upload_backup({'data': {table: {'columns': cols, 'rows': rows}}})
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.db.get_keywords('victim_shop_02'), [])
        self.assertEqual(self.db.get_keywords('victim_shop_01'), [('价格', '官方价 100')])

    def test_cannot_hijack_existing_victim_cookie_id_even_when_listed_in_cookies(self):
        """攻击者把受害者 cookie_id 放进自己的 cookies + keywords 一起导入也必须被拦截。"""
        response = self.upload_backup({
            'data': {
                'cookies': {'columns': ['id', 'value', 'user_id'], 'rows': [['victim_shop_01', 'x', self.attacker_id]]},
                'keywords': {'columns': ['cookie_id', 'keyword', 'reply'], 'rows': [['victim_shop_01', '发货', 'evil']]},
            }
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('victim_shop_01', self.db.get_all_cookies(self.victim_id))
        self.assertEqual(self.db.get_keywords('victim_shop_01'), [('价格', '官方价 100')])

    def test_user_import_rejects_global_and_non_user_backup_tables(self):
        """用户级导入必须拒绝 system_settings、ai_item_cache、cards、delivery_rules、notification_channels。"""
        forbidden_payloads = [
            {'system_settings': {'columns': ['key', 'value'], 'rows': [['qq_reply_secret_key', 'attacker-key']]}},
            {'ai_item_cache': {'columns': ['item_id', 'data'], 'rows': [['item-1', '{}']]}},
            # 省略 user_id 列试图利用 DEFAULT 1 写入 admin 名下
            {'cards': {'columns': ['name', 'type', 'text_content'], 'rows': [['Evil', 'text', 'hacked']]}},
            # 试图用受害者 card_id 创建发货规则
            {'delivery_rules': {
                'columns': ['keyword', 'card_id', 'user_id'],
                'rows': [['盗卡', self.victim_card_id, self.attacker_id]],
            }},
            {'notification_channels': {
                'columns': ['name', 'type', 'config'],
                'rows': [['Orphan', 'webhook', '{}']],
            }},
        ]
        for data in forbidden_payloads:
            table_name = next(iter(data.keys()))
            with self.subTest(table=table_name):
                response = self.upload_backup({'data': data})
                self.assertEqual(response.status_code, 400)

        self.assertEqual(self.db.get_system_setting('qq_reply_secret_key'), '')
        self.assertEqual(self.db.get_all_cards(self.admin_id), [])
        self.assertEqual(self.db.get_all_delivery_rules(self.attacker_id), [])

    def test_user_import_rejects_foreign_notification_channel_id(self):
        """message_notifications 不允许绑定其他用户的 channel_id。"""
        response = self.upload_backup({
            'data': {
                'cookies': {'columns': ['id', 'value'], 'rows': [['attacker_shop', 'v']]},
                'message_notifications': {
                    'columns': ['cookie_id', 'channel_id', 'enabled'],
                    'rows': [['attacker_shop', self.victim_channel_id, 1]],
                },
            }
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.db.get_account_notifications('attacker_shop'), [])

    def test_user_import_forces_user_id_and_encrypts_plaintext_cookie_secrets(self):
        """即使用户备份中省略 cookies.user_id，也会强制归属当前用户并自动加密敏感字段。"""
        response = self.upload_backup({
            'data': {
                'cookies': {
                    'columns': ['id', 'value', 'password', 'proxy_pass'],
                    'rows': [['attacker_new', 'plain-cookie-val', 'plain-pass', 'plain-proxy']],
                },
                'item_info': {
                    # 故意携带受害者已占用的自增 id=1，验证剥离自增 id 后不冲突也不覆盖受害者
                    'columns': ['id', 'cookie_id', 'item_id', 'item_title'],
                    'rows': [[1, 'attacker_new', 'item-a1', '攻击者自己的商品']],
                },
                'message_notifications': {
                    'columns': ['id', 'cookie_id', 'channel_id', 'enabled'],
                    'rows': [[1, 'attacker_new', self.attacker_channel_id, 1]],
                },
            }
        })
        self.assertEqual(response.status_code, 200)
        attacker_cookies = self.db.get_all_cookies(self.attacker_id)
        self.assertIn('attacker_new', attacker_cookies)
        self.assertEqual(attacker_cookies['attacker_new'], 'plain-cookie-val')

        # 确认落盘为密文而非明文
        row = self.db.conn.execute(
            "SELECT user_id, value, password, proxy_pass FROM cookies WHERE id = 'attacker_new'"
        ).fetchone()
        self.assertEqual(row[0], self.attacker_id)
        for encrypted_val in row[1:]:
            self.assertTrue(str(encrypted_val).startswith('enc$'))

        # 受害者 id=1 的商品与通知记录完好
        self.assertEqual(self.db.get_item_info('victim_shop_01', 'item-v1')['item_title'], '受害者商品')
        self.assertEqual(len(self.db.get_account_notifications('victim_shop_01')), 1)

    def test_regression_victim_roundtrip_export_and_reimport(self):
        """PoC [R]：正常用户导出自身完整备份后再重新导入应成功并保留完整数据。"""
        export_resp = self.client.get('/backup/export', headers=self.headers('victim'))
        self.assertEqual(export_resp.status_code, 200)
        backup = export_resp.json()

        import_resp = self.upload_backup(backup, user='victim')
        self.assertEqual(import_resp.status_code, 200)
        self.assertEqual(import_resp.json()['message'], '备份导入成功')

        self.assertEqual(set(self.db.get_all_cookies(self.victim_id).keys()), {'victim_shop_01', 'victim_shop_02'})
        self.assertEqual(self.db.get_all_cookies(self.victim_id)['victim_shop_01'], 'victim-cookie-01')
        self.assertEqual(self.db.get_keywords('victim_shop_01'), [('价格', '官方价 100')])
        self.assertEqual(self.db.get_ai_reply_settings('victim_shop_02')['api_key'], 'sk-VICTIM-SECRET-KEY-9999')
        self.assertEqual(self.db.get_item_info('victim_shop_01', 'item-v1')['item_title'], '受害者商品')
        self.assertEqual(len(self.db.get_account_notifications('victim_shop_01')), 1)
        # 攻击者原有数据不受受害者导入影响
        self.assertIn('attacker_shop', self.db.get_all_cookies(self.attacker_id))

    def test_malformed_uploads_return_400_not_500(self):
        """重复列名、长度不匹配、坏 JSON、错误后缀与超大文件均应返回 400。"""
        bad_payloads = [
            {'data': {'cookies': {'columns': ['id', 'id', 'value'], 'rows': [['a', 'a', 'v']]}}},
            {'data': {'cookies': {'columns': ['id', 'value'], 'rows': [['only-one-col']]}}},
            {'data': {'cookies': {'columns': ['nonexistent_col'], 'rows': [['x']]}}},
            {'data': {'keywords': {'columns': ['keyword', 'reply'], 'rows': [['k', 'r']]}}},
            {'data': 'not-a-dict'},
        ]
        for payload in bad_payloads:
            self.assertEqual(self.upload_backup(payload).status_code, 400)

        self.assertEqual(self.upload_backup(b'{invalid-json').status_code, 400)
        self.assertEqual(self.upload_backup({'data': {}}, filename='backup.txt').status_code, 400)
        with mock.patch.object(self.server, 'MAX_BACKUP_JSON_BYTES', 64):
            self.assertEqual(self.upload_backup(b'{"data": "' + b'a' * 100 + b'"}').status_code, 400)

    def test_system_import_blocks_sqli_and_preserves_admin_password_hash_regardless_of_column_order(self):
        """系统级导入（user_id=None）同样拦截列名注入，并按 key 列名保护 admin_password_hash。"""
        self.db.set_system_setting('admin_password_hash', 'protected-hash')

        self.assertFalse(self.db.import_backup({
            'data': {
                'keywords': {
                    'columns': ['cookie_id', 'keyword', "reply) SELECT 'a','b','c' --"],
                    'rows': [['a', 'b', 'c']],
                }
            }
        }, user_id=None))

        # 列顺序为 [value, key]（key 不在第 0 位），仍不能覆盖 admin_password_hash
        ok = self.db.import_backup({
            'data': {
                'system_settings': {
                    'columns': ['value', 'key'],
                    'rows': [
                        ['overwritten-evil-hash', 'admin_password_hash'],
                        ['dark', 'theme_color'],
                    ],
                }
            }
        }, user_id=None)
        self.assertTrue(ok)
        self.assertEqual(self.db.get_system_setting('admin_password_hash'), 'protected-hash')
        self.assertEqual(self.db.get_system_setting('theme_color'), 'dark')

    def test_delivery_rule_queries_never_join_foreign_user_cards(self):
        """纵深防御：即使数据库存在跨用户 card_id 关联的发货规则，查询也不会返回他人卡券内容。"""
        with self.db.conn:
            rule_id = self.db.conn.execute(
                "INSERT INTO delivery_rules (keyword, card_id, delivery_count, enabled, user_id) "
                "VALUES (?, ?, 1, 1, ?)",
                ('礼卡', self.victim_card_id, self.attacker_id),
            ).lastrowid

        by_kw = self.db.get_delivery_rules_by_keyword('礼卡', user_id=self.attacker_id)
        self.assertEqual(by_kw, [])

        by_id = self.db.get_delivery_rule_by_id(rule_id, user_id=self.attacker_id)
        self.assertIsNotNone(by_id)
        self.assertIsNone(by_id['card_name'])

        all_rules = self.db.get_all_delivery_rules(user_id=self.attacker_id)
        self.assertEqual(len(all_rules), 1)
        self.assertIsNone(all_rules[0]['card_name'])

    def test_salted_scrypt_password_hashing_and_transparent_legacy_sha256_upgrade(self):
        """新密码使用加盐 scrypt；旧无盐 SHA-256 哈希可登录并在成功后自动静默升级。"""
        admin = self.db.get_user_by_username('admin')
        self.assertTrue(admin['password_hash'].startswith('scrypt$'))
        self.assertTrue(self.db.verify_user_password('admin', 'BackupTestAdmin!2026'))
        self.assertFalse(self.db.verify_user_password('admin', 'admin123'))
        self.assertFalse(self.db.verify_user_password('admin', 'wrong-pass'))

        # 相同明文密码应产生不同加盐哈希
        self.assertTrue(self.db.create_user('same_a', 'same_a@example.invalid', 'SharedPass!99'))
        self.assertTrue(self.db.create_user('same_b', 'same_b@example.invalid', 'SharedPass!99'))
        hash_a = self.db.get_user_by_username('same_a')['password_hash']
        hash_b = self.db.get_user_by_username('same_b')['password_hash']
        self.assertTrue(hash_a.startswith('scrypt$'))
        self.assertNotEqual(hash_a, hash_b)

        # 改密后旧密码失效、新密码生效
        self.assertTrue(self.db.update_user_password('same_a', 'NewPass!100'))
        self.assertFalse(self.db.verify_user_password('same_a', 'SharedPass!99'))
        self.assertTrue(self.db.verify_user_password('same_a', 'NewPass!100'))

        # 模拟旧数据库中的无盐 SHA-256 哈希
        legacy_pass = 'LegacyPass!456'
        legacy_sha256 = hashlib.sha256(legacy_pass.encode('utf-8')).hexdigest()
        with self.db.conn:
            self.db.conn.execute(
                "INSERT INTO users (username, email, password_hash, is_active) VALUES (?, ?, ?, 1)",
                ('legacy_user', 'legacy@example.invalid', legacy_sha256),
            )
            self.db.conn.execute(
                "INSERT INTO users (username, email, password_hash, is_active) VALUES (?, ?, ?, 0)",
                ('disabled_legacy', 'disabled@example.invalid', legacy_sha256),
            )

        # 错密码拒绝且不升级
        self.assertFalse(self.db.verify_user_password('legacy_user', 'wrong'))
        self.assertEqual(self.db.get_user_by_username('legacy_user')['password_hash'], legacy_sha256)

        # 禁用用户即使密码正确也拒绝且不升级
        self.assertFalse(self.db.verify_user_password('disabled_legacy', legacy_pass))
        self.assertEqual(self.db.get_user_by_username('disabled_legacy')['password_hash'], legacy_sha256)

        # 正常旧用户验证通过后自动升级为 scrypt$，且后续登录保持正常
        self.assertTrue(self.db.verify_user_password('legacy_user', legacy_pass))
        upgraded_hash = self.db.get_user_by_username('legacy_user')['password_hash']
        self.assertTrue(upgraded_hash.startswith('scrypt$'))
        self.assertTrue(self.db.verify_user_password('legacy_user', legacy_pass))
        self.assertFalse(self.db.verify_user_password('legacy_user', 'wrong'))

    def test_user_import_rejects_claiming_legacy_null_user_id_cookie(self):
        """遗留允许 NULL user_id 的旧表结构中，user_id IS NULL 账号不允许普通用户通过备份导入抢占。"""
        # 模拟旧版通过 ALTER TABLE cookies ADD COLUMN user_id INTEGER 升级而来、允许 NULL 的表结构
        with self.db.lock:
            self.db.conn.execute("PRAGMA foreign_keys = OFF")
            self.db.conn.execute("ALTER TABLE cookies RENAME TO cookies_strict_bak")
            self.db.conn.execute(
                "CREATE TABLE cookies (id TEXT PRIMARY KEY, value TEXT, user_id INTEGER)"
            )
            self.db.conn.execute(
                "INSERT INTO cookies (id, value, user_id) SELECT id, value, user_id FROM cookies_strict_bak"
            )
            self.db.conn.execute("DROP TABLE cookies_strict_bak")
            self.db.conn.execute(
                "INSERT INTO cookies (id, value, user_id) VALUES (?, ?, NULL)",
                ('legacy_unowned_shop', 'legacy-cookie-secret'),
            )
            self.db.conn.commit()
            self.db.conn.execute("PRAGMA foreign_keys = ON")

        response = self.upload_backup({
            'data': {
                'cookies': {
                    'columns': ['id', 'value', 'user_id'],
                    'rows': [['legacy_unowned_shop', 'hijacked-cookie', self.attacker_id]],
                },
            },
        })
        self.assertEqual(response.status_code, 400)

        # 确认被拒绝后仍保持 user_id IS NULL，未被抢占
        with self.db.lock:
            row = self.db.conn.execute(
                "SELECT user_id FROM cookies WHERE id = ?",
                ('legacy_unowned_shop',),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertIsNone(row[0])


if __name__ == '__main__':
    unittest.main()
