"""PR #155 改造回归测试：发布管理统计接口、UTC+8/XSS 前端渲染辅助函数与 xyext_ 外部 Token 商品发布最小权限隔离。"""

from contextlib import ExitStack, chdir
import importlib
import io
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from loguru import logger


class PublishManageAndExternalScopesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = ExitStack()
        cls.addClassCleanup(cls.stack.close)
        cls.repo_root = Path(__file__).resolve().parents[1]
        cache_dir = cls.repo_root / '.agent-cache' / 'test'
        cache_dir.mkdir(parents=True, exist_ok=True)
        cls.temp_dir = cls.stack.enter_context(tempfile.TemporaryDirectory(dir=str(cache_dir)))

        cls.stack.enter_context(mock.patch.object(sys, 'path', [str(cls.repo_root), *sys.path]))
        cls.stack.enter_context(chdir(cls.temp_dir))
        cls.stack.enter_context(mock.patch.dict(os.environ, {
            'DB_PATH': str(Path(cls.temp_dir) / 'init-pr155.db'),
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode('ascii'),
            'SQL_LOG_ENABLED': 'false',
        }, clear=False))
        cls.stack.enter_context(mock.patch.object(logger, '_log'))
        cls.stack.enter_context(mock.patch('file_log_collector.setup_file_logging'))
        cls.stack.enter_context(mock.patch('utils.node_runtime.configure_playwright_node'))

        cls.db_module = importlib.import_module('db_manager')
        cls.server = importlib.import_module('reply_server')

    def setUp(self):
        self.db_path = str(Path(self.temp_dir) / f'pr155-{secrets.token_hex(6)}.db')
        self.db = self.db_module.DBManager(self.db_path)
        self.addCleanup(self.db.close)
        self.enterContext(mock.patch.object(self.db_module, 'db_manager', self.db))
        self.enterContext(mock.patch.object(self.server, 'db_manager', self.db))

        self.client = TestClient(self.server.app)
        self.addCleanup(self.client.close)

        self.admin = self.db.get_user_by_username('admin')
        self.db.create_user('luna_user', 'luna@example.invalid', 'LunaPass123!')
        self.db.create_user('other_seller', 'other@example.invalid', 'OtherPass123!')
        self.luna = self.db.get_user_by_username('luna_user')
        self.other = self.db.get_user_by_username('other_seller')

        self.admin_session = 'sess-admin-155'
        self.luna_session = 'sess-luna-155'
        self.other_session = 'sess-other-155'
        self.enterContext(mock.patch.object(self.server, 'SESSION_TOKENS', {
            self.admin_session: {
                'user_id': self.admin['id'],
                'username': 'admin',
                'is_admin': True,
                'timestamp': time.time(),
            },
            self.luna_session: {
                'user_id': self.luna['id'],
                'username': 'luna_user',
                'is_admin': False,
                'timestamp': time.time(),
            },
            self.other_session: {
                'user_id': self.other['id'],
                'username': 'other_seller',
                'is_admin': False,
                'timestamp': time.time(),
            },
        }))

        self.db.save_cookie('admin_acc_1', 'unb=1001; _m_h5_tk=adm_secret', user_id=self.admin['id'])
        self.db.save_cookie('luna_acc_1', 'unb=2001; _m_h5_tk=luna_secret', user_id=self.luna['id'])
        self.db.save_cookie('luna_acc_2', 'unb=2002; _m_h5_tk=luna_secret2', user_id=self.luna['id'])
        self.db.save_cookie('other_acc_1', 'unb=3001; _m_h5_tk=other_secret', user_id=self.other['id'])

    def _bearer(self, token: str) -> dict:
        return {'Authorization': f'Bearer {token}'}

    def test_publish_logs_stats_sql_empty_and_filtered_and_user_isolated(self):
        """get_publish_logs_stats 在无筛选条件与带账号条件下均正常聚合，不产生 SQL WHERE 拼接错误，且严格按用户隔离。"""
        # 空库 & 无 user_id 参数直调（验证原先无 WHERE 时拼出 FROM publish_logs AND ... 的 SQL Bug 已修复）
        empty_stats = self.db.get_publish_logs_stats(user_id=None, account_id=None, days=7)
        self.assertEqual(
            empty_stats,
            {'by_account': [], 'by_status': [], 'by_date': [], 'by_account_status': {}, 'by_account_date': {}},
        )

        l1 = self.db.add_publish_log(self.luna['id'], 'luna_acc_1', '测试商品A', price='19.9', status='pending')
        self.db.update_publish_log(l1, status='success', item_id='88001')
        l2 = self.db.add_publish_log(self.luna['id'], 'luna_acc_1', '测试商品B', price='29.9', status='pending')
        self.db.update_publish_log(l2, status='failed', error_message='分类不匹配')
        l3 = self.db.add_publish_log(self.luna['id'], 'luna_acc_2', '测试商品C', price='39.9', status='publishing')
        self.db.add_publish_log(self.other['id'], 'other_acc_1', '他人商品X', price='99.0', status='success')
        self.assertIsNotNone(l3)

        # 无条件全库聚合 SQL 也必须可执行
        global_stats = self.db.get_publish_logs_stats(user_id=None, account_id=None, days=7)
        self.assertEqual(sum(x['count'] for x in global_stats['by_account']), 4)
        self.assertTrue(len(global_stats['by_date']) >= 1)

        # HTTP 接口严格隔离到当前用户
        resp_all = self.client.get('/publish-logs/stats?days=7', headers=self._bearer(self.luna_session))
        self.assertEqual(resp_all.status_code, 200)
        body = resp_all.json()
        self.assertTrue(body['success'])
        self.assertEqual(body['account_ids'], ['luna_acc_1', 'luna_acc_2'])
        by_acc = {x['account_id']: x['count'] for x in body['by_account']}
        self.assertEqual(by_acc, {'luna_acc_1': 2, 'luna_acc_2': 1})
        by_st = {x['status']: x['count'] for x in body['by_status']}
        self.assertEqual(by_st, {'success': 1, 'failed': 1, 'publishing': 1})

        # 按单个账号过滤
        resp_acc1 = self.client.get('/publish-logs/stats?account_id=luna_acc_1', headers=self._bearer(self.luna_session))
        self.assertEqual(resp_acc1.status_code, 200)
        self.assertEqual(resp_acc1.json()['by_account'], [{'account_id': 'luna_acc_1', 'count': 2}])

        # 越权筛选他人账号被拒
        resp_forbidden = self.client.get('/publish-logs/stats?account_id=other_acc_1', headers=self._bearer(self.luna_session))
        self.assertIn(resp_forbidden.status_code, {403, 404})

    def test_unified_external_token_product_scopes_least_privilege_and_isolation(self):
        """统一 xyext_ 外部 Token 支持 products:publish / products:read，与高危管理接口严格隔离且不存明文表。"""
        # 1) 确认未创建明文 api_tokens 表与旧 /api-token 接口
        tables = {
            r[0] for r in self.db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        self.assertNotIn('api_tokens', tables)
        self.assertEqual(self.client.get('/api-token', headers=self._bearer(self.admin_session)).status_code, 404)

        # 2) 创建只读发品 Token（仅 products:read）与读写发品 Token（管理员创建，验证也不会泄露超管权限）
        r_ro = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.luna_session),
            json={'name': '只读发布统计脚本', 'scopes': ['products:read']},
        )
        self.assertEqual(r_ro.status_code, 200, r_ro.text)
        ro_id = r_ro.json()['token_info']['id']
        ro_token = r_ro.json()['token_info']['token']

        r_rw = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.admin_session),
            json={'name': '自动发品脚本', 'scopes': ['products:publish', 'products:read']},
        )
        self.assertEqual(r_rw.status_code, 200, r_rw.text)
        rw_id = r_rw.json()['token_info']['id']
        rw_token = r_rw.json()['token_info']['token']

        # Token 自检接口
        info_resp = self.client.get('/api/external/token-info', headers=self._bearer(rw_token))
        self.assertEqual(info_resp.status_code, 200)
        self.assertEqual(set(info_resp.json()['scopes']), {'products:publish', 'products:read'})
        self.assertNotIn(rw_token, info_resp.text)

        # 3) 只读 Token 可查统计、记录与账号 ID 列表，但写素材/发品/发货一律 403
        with mock.patch.object(self.server.cookie_manager, 'manager', object()):
            ck_resp = self.client.get('/cookies', headers=self._bearer(ro_token))
            self.assertEqual(ck_resp.status_code, 200)
            self.assertEqual(set(ck_resp.json()), {'luna_acc_1', 'luna_acc_2'})
            self.assertNotIn('luna_secret', ck_resp.text)

        self.assertEqual(self.client.get('/publish-logs/stats', headers=self._bearer(ro_token)).status_code, 200)
        self.assertEqual(self.client.get('/publish-logs', headers=self._bearer(ro_token)).status_code, 200)
        self.assertEqual(self.client.get('/product-materials', headers=self._bearer(ro_token)).status_code, 200)

        self.assertEqual(
            self.client.post(
                '/product-materials',
                headers=self._bearer(ro_token),
                json={'title': '未授权写入', 'description': 'desc', 'price': '10.0', 'images': ['https://img.example.test/a.jpg']},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete('/publish-logs/old?days=30', headers=self._bearer(ro_token)).status_code,
            403,
        )

        # 4) 管理员生成的 products:publish Token 可以正常管理本人素材、上传图片、触发发品，
        #    但绝不能访问只认后台会话的接口（如 /backup/export）或跨租户操作其他用户账号！
        #    /cookies/details、/system-settings、/cards、/delivery-rules 已开放给外部 Token，
        #    但需对应最小权限 scope，本 Token（仅 products:publish+products:read）缺 scope 应返回 403。
        self.assertEqual(
            self.client.get('/backup/export', headers=self._bearer(rw_token)).status_code,
            401,
        )
        for forbidden_admin_path in ('/cookies/details', '/system-settings', '/cards', '/delivery-rules'):
            with self.subTest(path=forbidden_admin_path):
                self.assertEqual(
                    self.client.get(forbidden_admin_path, headers=self._bearer(rw_token)).status_code,
                    403,
                )
        verify_resp = self.client.get('/verify', headers=self._bearer(rw_token))
        self.assertFalse(verify_resp.json().get('authenticated', False))

        # 即使由 admin 创建，外部 Token 的 is_admin 也强制为 False，绝不能越权读取或发品到 luna_acc_1
        self.assertIn(
            self.client.get('/publish-logs?account_id=luna_acc_1', headers=self._bearer(rw_token)).status_code,
            {403, 404},
        )

        # 正常创建素材 + 上传图片 + 调用单商品 JSON 发布接口
        png_1x1 = (
            b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
            b'\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc`\x00\x00'
            b'\x00\x02\x00\x01\xe5\'\xde\xfc\x00\x00\x00\x00IEND\xaeB`\x82'
        )
        up_resp = self.client.post(
            '/upload-image',
            headers=self._bearer(rw_token),
            files={'image': ('demo.png', io.BytesIO(png_1x1), 'image/png')},
        )
        self.assertEqual(up_resp.status_code, 200, up_resp.text)
        img_url = up_resp.json()['image_url']

        mat_resp = self.client.post(
            '/product-materials',
            headers=self._bearer(rw_token),
            json={
                'title': '外部脚本发布素材',
                'description': '自动同步描述',
                'price': '59.00',
                'images': [img_url],
                'delivery_method': '包邮',
            },
        )
        self.assertEqual(mat_resp.status_code, 200, mat_resp.text)
        mat_id = mat_resp.json()['material']['id']

        with mock.patch.object(
            self.server,
            '_publish_product_to_account',
            new=mock.AsyncMock(return_value={
                'success': True,
                'published_item_id': '99001122',
                'item_url': 'https://www.goofish.com/item?id=99001122',
                'log_id': 1,
            }),
        ) as mocked_pub:
            pub_resp = self.client.post(
                '/product-publish',
                headers=self._bearer(rw_token),
                json={
                    'account_id': 'admin_acc_1',
                    'title': '外部脚本发布商品',
                    'description': '商品详情',
                    'price': '59.00',
                    'images': [img_url],
                    'delivery_method': '包邮',
                },
            )
            self.assertEqual(pub_resp.status_code, 200, pub_resp.text)
            self.assertEqual(pub_resp.json()['published_item_id'], '99001122')
            mocked_pub.assert_awaited_once()

        self.assertEqual(
            self.client.delete(f'/product-materials/{mat_id}', headers=self._bearer(rw_token)).status_code,
            200,
        )

        # 5) 吊销后立即失效
        self.assertEqual(
            self.client.post(f'/api/external-tokens/{ro_id}/revoke', headers=self._bearer(self.luna_session)).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(f'/api/external-tokens/{rw_id}/revoke', headers=self._bearer(self.admin_session)).status_code,
            200,
        )
        self.assertEqual(self.client.get('/publish-logs/stats', headers=self._bearer(ro_token)).status_code, 401)
        self.assertEqual(self.client.get('/api/external/token-info', headers=self._bearer(rw_token)).status_code, 401)

    def test_new_least_privilege_scopes_for_accounts_cards_delivery_and_send_message(self):
        """新增 accounts:read / cards:read / delivery:read / messages:send 最小权限：
        拥有对应 scope 的 Token 可访问对应接口且敏感字段脱敏；缺 scope 返回 403；
        外部 Token 调 send-message 不再要求 api_key。"""
        r = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.luna_session),
            json={'name': '新权限脚本', 'scopes': ['accounts:read', 'cards:read', 'delivery:read', 'messages:send']},
        )
        self.assertEqual(r.status_code, 200, r.text)
        tok = r.json()['token_info']['token']

        # accounts:read → /cookies/details 可访问，且外部 Token 不返回 Cookie 片段与 username 明文
        fake_manager = mock.MagicMock()
        fake_manager.get_cookie_status.return_value = True
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager), \
             mock.patch.object(self.server, '_build_live_runtime_status', return_value={'instance_exists': False}):
            ck = self.client.get('/cookies/details', headers=self._bearer(tok))
            self.assertEqual(ck.status_code, 200, ck.text)
            luna_entry = next(item for item in ck.json() if item.get('id') == 'luna_acc_1')
            self.assertEqual(luna_entry.get('value'), '')
            self.assertEqual(luna_entry.get('username'), '')
            self.assertNotIn('luna_secret', ck.text)

        # cards:read → /cards 可访问，且外部 Token 剥离卡密正文，仅返回库存摘要
        card_id = self.db.create_card(name='测试卡', card_type='text', text_content='secret-content', user_id=self.luna['id'])
        cards = self.client.get('/cards', headers=self._bearer(tok))
        self.assertEqual(cards.status_code, 200, cards.text)
        card_entry = next(c for c in cards.json() if c.get('id') == card_id)
        self.assertNotIn('text_content', card_entry)
        self.assertNotIn('data_content', card_entry)
        self.assertTrue(card_entry.get('has_text_content'))
        self.assertEqual(card_entry.get('remaining_stock'), 1)

        # delivery:read → /delivery-rules 可访问
        self.db.create_delivery_rule(keyword='测试规则', card_id=card_id, user_id=self.luna['id'])
        rules = self.client.get('/delivery-rules', headers=self._bearer(tok))
        self.assertEqual(rules.status_code, 200, rules.text)
        self.assertTrue(any(rule.get('keyword') == '测试规则' for rule in rules.json()))

        # 缺 scope 的 Token（仅 products:read）访问新接口 → 403
        r_ro = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.luna_session),
            json={'name': '只读发品脚本', 'scopes': ['products:read']},
        )
        ro_tok = r_ro.json()['token_info']['token']
        for path in ('/cookies/details', '/cards', '/delivery-rules'):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path, headers=self._bearer(ro_tok)).status_code, 403)

        # messages:send → /send-message 不再要求 api_key（走到账号实例校验，而非「API秘钥不能为空」）
        resp = self.client.post(
            '/send-message',
            headers=self._bearer(tok),
            json={'cookie_id': 'luna_acc_1', 'chat_id': 'c1', 'to_user_id': 'buyer1', 'message': 'hi'},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn(resp.json().get('message'), ('API秘钥不能为空', 'API秘钥验证失败'))

        # 缺少 messages:send 的外部 Token 调 /send-message → 403
        resp_no_scope = self.client.post(
            '/send-message',
            headers=self._bearer(ro_tok),
            json={'cookie_id': 'luna_acc_1', 'chat_id': 'c1', 'to_user_id': 'buyer1', 'message': 'hi'},
        )
        self.assertEqual(resp_no_scope.status_code, 403)

        # 外部 Token 跨用户传入他人 cookie_id → 403
        resp_cross = self.client.post(
            '/send-message',
            headers=self._bearer(tok),
            json={'cookie_id': 'other_acc_1', 'chat_id': 'c1', 'to_user_id': 'buyer1', 'message': 'hi'},
        )
        self.assertEqual(resp_cross.status_code, 403)

        # 后台会话 Token 省略 api_key → 仍被拦截（返回「API秘钥不能为空」）
        resp_session = self.client.post(
            '/send-message',
            headers=self._bearer(self.luna_session),
            json={'cookie_id': 'luna_acc_1', 'chat_id': 'c1', 'to_user_id': 'buyer1', 'message': 'hi'},
        )
        self.assertEqual(resp_session.status_code, 200)
        self.assertIn('API秘钥不能为空', resp_session.json().get('message', ''))

    def test_item_sync_endpoints_accept_products_read_scope(self):
        """商品同步/读取接口应接受 products:read 外部 Token，缺 scope 返回 403。"""
        r = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.luna_session),
            json={'name': '商品同步脚本', 'scopes': ['products:read']},
        )
        self.assertEqual(r.status_code, 200, r.text)
        tok = r.json()['token_info']['token']

        # /items：纯读，返回当前用户商品（空列表）
        resp = self.client.get('/items', headers=self._bearer(tok))
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn('items', resp.json())

        # /items/{cid}：归属检查通过后返回空列表
        with mock.patch.object(self.server.cookie_manager, 'manager', mock.MagicMock()):
            resp = self.client.get('/items/luna_acc_1', headers=self._bearer(tok))
            self.assertEqual(resp.status_code, 200, resp.text)

        # 缺 products:read scope 的 Token（仅 products:publish）访问商品读取接口 → 403
        r_w = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.luna_session),
            json={'name': '仅发布脚本', 'scopes': ['products:publish']},
        )
        w_tok = r_w.json()['token_info']['token']
        for path, method in [
            ('/items', 'GET'),
            ('/items/luna_acc_1', 'GET'),
            ('/items/get-all-from-account', 'POST'),
            ('/items/sync-jobs/luna_acc_1/j1', 'GET'),
            ('/items/get-by-page', 'POST'),
        ]:
            with self.subTest(path=path):
                if method == 'GET':
                    resp = self.client.get(path, headers=self._bearer(w_tok))
                else:
                    resp = self.client.post(path, headers=self._bearer(w_tok), json={})
                self.assertEqual(resp.status_code, 403)

    def test_external_token_system_settings_write_scopes_items_and_chat_sessions(self):
        """验证 admin 外部 Token 读 /system-settings 不泄露管理员敏感项，
        以及 cards:write / delivery:write / products:publish(items) / messages:read 的权限与隔离。"""
        # 1) 管理员创建的 accounts:read 外部 Token 调 /system-settings 必须走公开白名单，绝不泄露敏感设置
        self.db.set_system_setting('qq_reply_secret_key', 'super-secret-qq-key')
        self.db.set_system_setting('smtp_server', 'smtp.internal.invalid')
        self.db.set_system_setting('smtp_user', 'ops@internal.invalid')
        self.db.set_system_setting('smtp_password', 'smtp-super-secret')
        self.db.set_system_setting('auto_comment_api_url', 'http://127.0.0.1:9999/comment')
        self.db.set_system_setting('risk_control_night_mode_enabled', 'true')
        self.db.set_system_setting('risk_control_night_start_hour', '23')
        self.db.set_system_setting('risk_control_night_end_hour', '7')

        admin_acct_tok = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.admin_session),
            json={'name': '管理员账号状态只读', 'scopes': ['accounts:read']},
        ).json()['token_info']['token']

        ext_settings_resp = self.client.get('/system-settings', headers=self._bearer(admin_acct_tok))
        self.assertEqual(ext_settings_resp.status_code, 200, ext_settings_resp.text)
        ext_settings = ext_settings_resp.json()
        self.assertEqual(ext_settings.get('risk_control_night_mode_enabled'), 'true')
        self.assertEqual(ext_settings.get('risk_control_night_start_hour'), '23')
        self.assertEqual(ext_settings.get('risk_control_night_end_hour'), '7')
        for secret_key in ('qq_reply_secret_key', 'smtp_server', 'smtp_user', 'smtp_password', 'auto_comment_api_url'):
            self.assertNotIn(secret_key, ext_settings)
        self.assertNotIn('super-secret-qq-key', ext_settings_resp.text)
        self.assertNotIn('smtp-super-secret', ext_settings_resp.text)

        # 2) cards:write 读写与跨权限/跨租户隔离
        other_card_id = self.db.create_card(
            name='他人卡券', card_type='text', text_content='other-secret', user_id=self.other['id']
        )
        other_rule_id = self.db.create_delivery_rule(
            keyword='他人规则', card_id=other_card_id, user_id=self.other['id']
        )

        cards_w_tok = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.luna_session),
            json={'name': '仅写卡券', 'scopes': ['cards:write']},
        ).json()['token_info']['token']
        cards_ro_tok = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.luna_session),
            json={'name': '仅读卡券', 'scopes': ['cards:read', 'delivery:read']},
        ).json()['token_info']['token']
        cards_and_delivery_w_tok = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.luna_session),
            json={'name': '写卡券与规则', 'scopes': ['cards:write', 'delivery:write']},
        ).json()['token_info']['token']

        # 仅持 cards:write 时传 generate_delivery_rule=true 必须被 403 拦截，且不能落库卡券或规则
        r_cross_scope = self.client.post(
            '/cards',
            headers=self._bearer(cards_w_tok),
            json={'name': '跨权卡', 'type': 'text', 'text_content': 'abc', 'generate_delivery_rule': True},
        )
        self.assertEqual(r_cross_scope.status_code, 403, r_cross_scope.text)
        self.assertFalse(any(c.get('name') == '跨权卡' for c in self.db.get_all_cards(self.luna['id'])))

        # 正常创建 / 修改 / 删除本人卡券
        r_create_card = self.client.post(
            '/cards',
            headers=self._bearer(cards_w_tok),
            json={'name': '外部创建卡', 'type': 'text', 'text_content': 'hello'},
        )
        self.assertEqual(r_create_card.status_code, 200, r_create_card.text)
        my_card_id = r_create_card.json()['id']
        self.assertEqual(
            self.client.put(
                f'/cards/{my_card_id}',
                headers=self._bearer(cards_w_tok),
                json={'name': '外部更新卡', 'type': 'text', 'text_content': 'hello2'},
            ).status_code,
            200,
        )
        # 跨租户改删他人卡券返回 404，缺 cards:write 返回 403
        self.assertEqual(
            self.client.put(
                f'/cards/{other_card_id}',
                headers=self._bearer(cards_w_tok),
                json={'name': '篡改他人', 'type': 'text'},
            ).status_code,
            404,
        )
        self.assertEqual(self.client.delete(f'/cards/{other_card_id}', headers=self._bearer(cards_w_tok)).status_code, 404)
        self.assertEqual(
            self.client.post(
                '/cards',
                headers=self._bearer(cards_ro_tok),
                json={'name': '无权创建', 'type': 'text'},
            ).status_code,
            403,
        )

        # 同时持有 cards:write + delivery:write 时允许 generate_delivery_rule=true
        r_auto_rule_card = self.client.post(
            '/cards',
            headers=self._bearer(cards_and_delivery_w_tok),
            json={'name': '联建卡', 'type': 'text', 'text_content': 'ok', 'generate_delivery_rule': True},
        )
        self.assertEqual(r_auto_rule_card.status_code, 200, r_auto_rule_card.text)
        self.assertTrue(any(r.get('keyword') == '联建卡' for r in self.db.get_all_delivery_rules(self.luna['id'])))

        # 3) delivery:write 读写与跨租户隔离
        r_rule = self.client.post(
            '/delivery-rules',
            headers=self._bearer(cards_and_delivery_w_tok),
            json={'keyword': '外部规则', 'card_id': my_card_id},
        )
        self.assertEqual(r_rule.status_code, 200, r_rule.text)
        my_rule_id = r_rule.json()['id']
        self.assertEqual(
            self.client.put(
                f'/delivery-rules/{my_rule_id}',
                headers=self._bearer(cards_and_delivery_w_tok),
                json={'keyword': '外部规则更新', 'card_id': my_card_id},
            ).status_code,
            200,
        )
        # 不能绑定他人卡券，不能改删他人规则，缺 delivery:write 返回 403
        self.assertEqual(
            self.client.post(
                '/delivery-rules',
                headers=self._bearer(cards_and_delivery_w_tok),
                json={'keyword': '绑他人卡', 'card_id': other_card_id},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.put(
                f'/delivery-rules/{other_rule_id}',
                headers=self._bearer(cards_and_delivery_w_tok),
                json={'keyword': '改他人规则'},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.delete(f'/delivery-rules/{other_rule_id}', headers=self._bearer(cards_and_delivery_w_tok)).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                '/delivery-rules',
                headers=self._bearer(cards_ro_tok),
                json={'keyword': '无权建规则', 'card_id': my_card_id},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(f'/delivery-rules/{my_rule_id}', headers=self._bearer(cards_and_delivery_w_tok)).status_code,
            200,
        )
        self.assertEqual(self.client.delete(f'/cards/{my_card_id}', headers=self._bearer(cards_w_tok)).status_code, 200)

        # 4) products:publish 操作 PUT/DELETE /items/{cookie_id}/{item_id}
        with self.db.lock:
            self.db.conn.execute(
                "INSERT INTO item_info (cookie_id, item_id, item_title, is_listed) VALUES (?, ?, ?, 1)",
                ('luna_acc_1', 'it_166', '测试商品'),
            )
            self.db.conn.execute(
                "INSERT INTO item_info (cookie_id, item_id, item_title, is_listed) VALUES (?, ?, ?, 1)",
                ('other_acc_1', 'it_other', '他人商品'),
            )
            self.db.conn.commit()

        pub_tok = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.luna_session),
            json={'name': '发品写商品', 'scopes': ['products:publish']},
        ).json()['token_info']['token']
        prod_ro_tok = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.luna_session),
            json={'name': '只读商品', 'scopes': ['products:read']},
        ).json()['token_info']['token']

        self.assertEqual(
            self.client.put(
                '/items/luna_acc_1/it_166',
                headers=self._bearer(pub_tok),
                json={'item_detail': '新详情'},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.put(
                '/items/other_acc_1/it_other',
                headers=self._bearer(pub_tok),
                json={'item_detail': '越权'},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.put(
                '/items/luna_acc_1/it_166',
                headers=self._bearer(prod_ro_tok),
                json={'item_detail': '无权限'},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete('/items/luna_acc_1/it_166', headers=self._bearer(prod_ro_tok)).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete('/items/other_acc_1/it_other', headers=self._bearer(pub_tok)).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete('/items/luna_acc_1/it_166', headers=self._bearer(pub_tok)).status_code,
            200,
        )

        # 5) messages:read 查询 /api/chat/sessions 权限与隔离
        msg_ro_tok = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.luna_session),
            json={'name': '会话只读', 'scopes': ['messages:read']},
        ).json()['token_info']['token']
        self.assertEqual(
            self.client.get(
                '/api/chat/sessions?cookie_id=luna_acc_1&remote=false',
                headers=self._bearer(msg_ro_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                '/api/chat/sessions?cookie_id=other_acc_1&remote=false',
                headers=self._bearer(msg_ro_tok),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(
                '/api/chat/sessions?cookie_id=luna_acc_1&remote=false',
                headers=self._bearer(prod_ro_tok),
            ).status_code,
            403,
        )

    def test_frontend_publish_manage_helpers_xss_and_utc8_time(self):
        """前端 pmStatusBadge、pmFormatTime 与 pmFormatItemIdCell 转义与 UTC+8 转换验证。"""
        node_script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');

function extractFn(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`missing function ${name}`);
  let i = src.indexOf('{', start);
  let depth = 0;
  for (; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') {
      depth--;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error(`unterminated function ${name}`);
}

const sandbox = { window: { location: { origin: 'https://panel.example.test' } }, URL };
vm.createContext(sandbox);
vm.runInContext(
  extractFn('escapeHtml') + '\n' +
  extractFn('sanitizeExternalUrl') + '\n' +
  extractFn('pmStatusText') + '\n' +
  extractFn('pmStatusBadge') + '\n' +
  extractFn('pmFormatTime') + '\n' +
  extractFn('pmFormatItemIdCell'),
  sandbox
);

const xssBadge = sandbox.pmStatusBadge('<img src=x onerror=alert(1)>');
if (xssBadge.includes('<img')) {
  throw new Error('XSS leaked in pmStatusBadge: ' + xssBadge);
}
const bjTime = sandbox.pmFormatTime('2026-12-17 05:25:00');
if (bjTime !== '2026-12-17 13:25') {
  throw new Error('UTC+8 conversion mismatch: ' + bjTime);
}
const badLinkCell = sandbox.pmFormatItemIdCell({ item_id: '12345', item_url: 'javascript:alert(1)' });
if (badLinkCell.includes('javascript:') || badLinkCell.includes('<a ')) {
  throw new Error('unsafe item_url not blocked: ' + badLinkCell);
}
const okLinkCell = sandbox.pmFormatItemIdCell({ item_id: '12345', item_url: 'https://www.goofish.com/item?id=12345' });
if (!okLinkCell.includes('href="https://www.goofish.com/item?id=12345"')) {
  throw new Error('valid item_url not rendered: ' + okLinkCell);
}
console.log('PM_FRONTEND_OK');
"""
        proc = subprocess.run(
            ['node', '-e', node_script, str(self.repo_root / 'static' / 'js' / 'app.js')],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn('PM_FRONTEND_OK', proc.stdout)

    def test_external_orders_count_least_privilege_and_isolation(self):
        """orders:read → /api/external/orders/count 只返回有效订单数；缺 scope 403；跨账号 403。"""
        r = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.luna_session),
            json={'name': '订单数查询', 'scopes': ['orders:read']},
        )
        self.assertEqual(r.status_code, 200, r.text)
        tok = r.json()['token_info']['token']

        # 有效订单（待发货数量=2 + 已发货无数量兜底按1计）
        # 无效订单（待付款、处理中、未知、退款中(无pre_refund_status)、退款中(有pre_refund_status)、已取消）均不计入
        self.db.insert_or_update_order(order_id='o_valid_pending_ship', item_id='it1', buyer_id='buyer1',
                                       quantity='2', order_status='pending_ship', cookie_id='luna_acc_1')
        self.db.insert_or_update_order(order_id='o_valid_empty_qty', item_id='it1', buyer_id='buyer1',
                                       quantity='', order_status='shipped', cookie_id='luna_acc_1')
        self.db.insert_or_update_order(order_id='o_unpaid', item_id='it1', buyer_id='buyer1',
                                       quantity='3', order_status='pending_payment', cookie_id='luna_acc_1')
        self.db.insert_or_update_order(order_id='o_processing', item_id='it1', buyer_id='buyer1',
                                       quantity='1', order_status='processing', cookie_id='luna_acc_1')
        self.db.insert_or_update_order(order_id='o_unknown', item_id='it1', buyer_id='buyer1',
                                       quantity='1', order_status='unknown', cookie_id='luna_acc_1')
        self.db.insert_or_update_order(order_id='o_refunding_no_pre', item_id='it1', buyer_id='buyer1',
                                       quantity='1', order_status='refunding', cookie_id='luna_acc_1')
        self.db.insert_or_update_order(order_id='o_cancel', item_id='it1', buyer_id='buyer1',
                                       quantity='1', order_status='cancelled', cookie_id='luna_acc_1')
        self.db.insert_or_update_order(order_id='o_refund_legacy', item_id='it1', buyer_id='buyer1',
                                       quantity='1', order_status='completed', pre_refund_status='shipped',
                                       cookie_id='luna_acc_1')

        c = self.client.get(
            '/api/external/orders/count?cookie_id=luna_acc_1&item_id=it1&buyer_id=buyer1',
            headers=self._bearer(tok),
        )
        self.assertEqual(c.status_code, 200, c.text)
        self.assertEqual(c.json()['order_count'], 2)
        self.assertEqual(c.json()['quantity'], 3)

        # 空参数（仅空白）→ 400
        self.assertEqual(
            self.client.get('/api/external/orders/count?cookie_id=luna_acc_1&item_id=%20&buyer_id=buyer1',
                            headers=self._bearer(tok)).status_code,
            400,
        )

        # 缺 scope（仅 products:read）→ 403
        r_ro = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.luna_session),
            json={'name': '只读发品', 'scopes': ['products:read']},
        )
        ro_tok = r_ro.json()['token_info']['token']
        self.assertEqual(
            self.client.get('/api/external/orders/count?cookie_id=luna_acc_1&item_id=it1&buyer_id=buyer1',
                            headers=self._bearer(ro_tok)).status_code,
            403,
        )

        # 跨账号（查 other 的账号）→ 403
        self.assertEqual(
            self.client.get('/api/external/orders/count?cookie_id=other_acc_1&item_id=it1&buyer_id=buyer1',
                            headers=self._bearer(tok)).status_code,
            403,
        )

if __name__ == '__main__':
    unittest.main()
