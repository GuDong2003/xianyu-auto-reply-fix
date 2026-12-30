"""废弃刮刮乐远程控制下线、随机管理员初始密码与验证码限流回归测试。

覆盖：
- GHSA-6hfh-73fq-cmq8：移除废弃刮刮乐远程控制（HTTP/WebSocket）与无入口商品搜索路由，保留 /api/captcha/slider-solve
- GHSA-777v-r3mp-v557：消除硬编码默认密码 admin123，首次初始化优先读取 ADMIN_PASSWORD，未配置时生成随机强密码并仅输出到 stderr，
  以及 GET /captcha/generate 按 IP 滑窗限流与内存容量上限保护
"""

from contextlib import ExitStack, chdir
import importlib
import io
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import unittest
from unittest import mock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from loguru import logger
from starlette.websockets import WebSocketDisconnect


class CaptchaAndAdminBootstrapSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.resources = ExitStack()
        cls.addClassCleanup(cls.resources.close)
        cls.temp_dir = cls.resources.enter_context(tempfile.TemporaryDirectory())
        cls.repo_root = Path(__file__).resolve().parents[1]
        cls.resources.enter_context(mock.patch.object(sys, 'path', [str(cls.repo_root), *sys.path]))
        cls.resources.enter_context(chdir(cls.temp_dir))
        cls.resources.enter_context(mock.patch.dict(os.environ, {
            'DB_PATH': str(Path(cls.temp_dir) / 'captcha-admin-base.db'),
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode(),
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
        self.client = TestClient(self.server.app)
        self.addCleanup(self.client.close)
        self.server.captcha_storage.clear()
        self.server.captcha_generate_rate_tracker.clear()

    # ---------- 废弃刮刮乐远程控制与商品搜索下线（GHSA-6hfh-73fq-cmq8） ----------

    def test_legacy_captcha_remote_control_and_item_search_routes_removed(self):
        registered_paths = {getattr(route, 'path', '') for route in self.server.app.routes}
        for removed_path in (
            '/api/captcha/ws/{session_id}',
            '/api/captcha/sessions',
            '/api/captcha/session/{session_id}',
            '/api/captcha/screenshot/{session_id}',
            '/api/captcha/mouse_event',
            '/api/captcha/check_completion',
            '/api/captcha/status/{session_id}',
            '/api/captcha/control',
            '/api/captcha/control/{session_id}',
            '/items/search',
            '/items/search_multiple',
            '/cookies/check',
        ):
            self.assertNotIn(removed_path, registered_paths, f'{removed_path} 不应再注册')
        self.assertIn('/api/captcha/slider-solve', registered_paths)

        removed_captcha_routes = [
            ('GET', '/api/captcha/sessions', None),
            ('GET', '/api/captcha/session/demo-session', None),
            ('GET', '/api/captcha/screenshot/demo-session', None),
            ('POST', '/api/captcha/mouse_event', {'session_id': 'demo', 'event_type': 'down', 'x': 1, 'y': 2}),
            ('POST', '/api/captcha/check_completion', {'session_id': 'demo'}),
            ('DELETE', '/api/captcha/session/demo-session', None),
            ('GET', '/api/captcha/status/demo-session', None),
            ('GET', '/api/captcha/control', None),
            ('GET', '/api/captcha/control/demo-session', None),
        ]
        for method, path, payload in removed_captcha_routes:
            with self.subTest(method=method, path=path):
                resp = self.client.request(method, path, json=payload)
                self.assertEqual(resp.status_code, 404, f'{method} {path} 应返回 404，实际为 {resp.status_code}')

        # 已下线的商品搜索与 cookies 检查接口不再存在（可能命中同前缀其他 HTTP 方法的参数路由返回 405）
        removed_search_routes = [
            ('POST', '/items/search', {'keyword': 'iphone'}),
            ('POST', '/items/search_multiple', {'keyword': 'iphone', 'total_pages': 1}),
            ('GET', '/cookies/check', None),
        ]
        for method, path, payload in removed_search_routes:
            with self.subTest(method=method, path=path):
                resp = self.client.request(method, path, json=payload)
                self.assertIn(resp.status_code, {404, 405}, f'{method} {path} 应不可用，实际为 {resp.status_code}')

        with self.assertRaises((WebSocketDisconnect, Exception)):
            with self.client.websocket_connect('/api/captcha/ws/demo-session'):
                pass

        for obsolete_relpath in (
            'captcha_control.html',
            'utils/captcha_remote_control.py',
            'utils/item_search.py',
        ):
            self.assertFalse((self.repo_root / obsolete_relpath).exists(), f'{obsolete_relpath} 应已删除')

    def test_slider_solve_endpoint_remains_available_and_secret_protected(self):
        with mock.patch.dict(os.environ, {'XY_SLIDER_REMOTE_SECRET': ''}, clear=False):
            resp = self.client.post('/api/captcha/slider-solve', json={
                'secret_key': 'anything',
                'url': 'https://example.invalid/punish',
            })
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertFalse(body['success'])
            self.assertIn('未启用', body['message'])

        with mock.patch.dict(os.environ, {'XY_SLIDER_REMOTE_SECRET': 'top-secret-key'}, clear=False):
            wrong = self.client.post('/api/captcha/slider-solve', json={
                'secret_key': 'wrong-key',
                'url': 'https://example.invalid/punish',
            })
            self.assertEqual(wrong.status_code, 200)
            self.assertFalse(wrong.json()['success'])
            self.assertIn('无效的秘钥', wrong.json()['message'])

            bad_url = self.client.post('/api/captcha/slider-solve', json={
                'secret_key': 'top-secret-key',
                'url': 'javascript:alert(1)',
            })
            self.assertEqual(bad_url.status_code, 200)
            self.assertFalse(bad_url.json()['success'])
            self.assertIn('http://', bad_url.json()['message'])

    def test_frontend_no_longer_references_removed_captcha_polling_or_item_search(self):
        app_js = (self.repo_root / 'static/js/app.js').read_text(encoding='utf-8')
        index_html = (self.repo_root / 'static/index.html').read_text(encoding='utf-8')

        for removed_ref in (
            '/api/captcha/sessions',
            '/api/captcha/control/',
            '/api/captcha/status/',
            '/items/search_multiple',
            '/cookies/check',
            'startCaptchaSessionMonitor',
            'initItemSearch()',
        ):
            self.assertNotIn(removed_ref, app_js)

        # 商品管理页现有的本地搜索过滤函数必须保留
        self.assertIn('initItemsSearch();', app_js)

        self.assertNotIn('id="item-search-section"', index_html)
        self.assertNotIn('id="captchaVerifyModal"', index_html)

    # ---------- ADMIN_PASSWORD 环境变量与首次随机强密码初始化（GHSA-777v-r3mp-v557） ----------

    def test_admin_bootstrap_generates_random_password_when_unset_and_honors_env(self):
        def init_fresh_db_without_env(tag: str):
            db_path = str(Path(self.temp_dir) / f'{tag}-{secrets.token_hex(4)}.db')
            stderr_buf = io.StringIO()
            captured_logs = []

            def capture_log(level, _from_decorator, _options, message, *args, **kwargs):
                text = str(message)
                if args:
                    try:
                        text = text.format(*args, **kwargs)
                    except Exception:
                        pass
                captured_logs.append(text)

            with (
                mock.patch.dict(os.environ, {'ADMIN_PASSWORD': '   ', 'SHOW_DEFAULT_LOGIN_INFO': ''}, clear=False),
                mock.patch.object(sys, 'stderr', stderr_buf),
                mock.patch.object(self.db_module.logger, '_log', side_effect=capture_log),
            ):
                db_inst = self.db_module.DBManager(db_path)
            self.addCleanup(db_inst.close)
            stderr_text = stderr_buf.getvalue()
            match = re.search(r'初始登录密码:\s*(\S+)', stderr_text)
            self.assertIsNotNone(match, f'stderr 应打印自动生成的初始密码，实际输出: {stderr_text!r}')
            generated = match.group(1)
            return db_inst, generated, '\n'.join(captured_logs)

        db_first, pass_first, logs_first = init_fresh_db_without_env('random-admin-a')
        self.assertGreaterEqual(len(pass_first), 16)
        self.assertFalse(db_first.verify_user_password('admin', 'admin123'))
        self.assertTrue(db_first.verify_user_password('admin', pass_first))
        self.assertNotIn(pass_first, logs_first, '自动生成的初始密码不得写入 loguru 日志文件')
        self.assertEqual(db_first.get_system_setting('show_default_login_info'), 'false')

        db_second, pass_second, _ = init_fresh_db_without_env('random-admin-b')
        self.assertNotEqual(pass_first, pass_second)
        self.assertTrue(db_second.verify_user_password('admin', pass_second))
        self.assertFalse(db_second.verify_user_password('admin', 'admin123'))

        custom_pass = 'CustomAdminEnv!2026'
        custom_db_path = str(Path(self.temp_dir) / f'custom-admin-{secrets.token_hex(4)}.db')
        env_stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, {'ADMIN_PASSWORD': f'  {custom_pass}  '}, clear=False),
            mock.patch.object(sys, 'stderr', env_stderr),
        ):
            db_custom = self.db_module.DBManager(custom_db_path)
            self.assertTrue(db_custom.verify_user_password('admin', custom_pass))
            self.assertFalse(db_custom.verify_user_password('admin', 'admin123'))
            db_custom.close()
        self.assertNotIn('初始登录密码:', env_stderr.getvalue())

        # 已存在的数据库再次启动时，不应被新的环境变量或随机密码覆盖已有管理员密码
        reopen_stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, {'ADMIN_PASSWORD': ''}, clear=False),
            mock.patch.object(sys, 'stderr', reopen_stderr),
        ):
            db_reopened = self.db_module.DBManager(custom_db_path)
            self.addCleanup(db_reopened.close)
            self.assertTrue(db_reopened.verify_user_password('admin', custom_pass))
            self.assertFalse(db_reopened.verify_user_password('admin', 'admin123'))
        self.assertNotIn('初始登录密码:', reopen_stderr.getvalue())

    def test_no_hardcoded_admin123_remains_in_runtime_or_compose_files(self):
        for rel_path in (
            'db_manager.py',
            'reply_server.py',
            'static/login.html',
            'docker-compose.yml',
            'docker-compose-cn.yml',
        ):
            content = (self.repo_root / rel_path).read_text(encoding='utf-8')
            self.assertNotIn('admin123', content, f'{rel_path} 不应再包含硬编码默认密码 admin123')

    def test_login_info_panel_uses_css_class_toggle_and_fails_closed(self):
        login_html = (self.repo_root / 'static/login.html').read_text(encoding='utf-8')
        self.assertIn('<div id="defaultLoginInfo" class="mt-4 p-3 bg-light rounded-3">', login_html)
        self.assertNotIn('id="defaultLoginInfo" class="mt-4 p-3 bg-light rounded-3" style="display: none;"', login_html)

        with mock.patch.object(self.db_module.db_manager, 'get_system_setting', side_effect=RuntimeError('db down')):
            cfg = self.server._get_login_page_public_config()
            self.assertFalse(cfg['showDefaultLoginInfo'])

    # ---------- GET /captcha/generate 限流与内存容量上限 ----------

    def test_captcha_generate_rate_limits_per_ip_and_recovers_after_window(self):
        fake_now = [1000.0]

        def get_now():
            return fake_now[0]

        with (
            mock.patch.dict(os.environ, {'TRUSTED_PROXIES': 'testclient'}, clear=False),
            mock.patch.object(self.server, 'CAPTCHA_GENERATE_MAX_REQUESTS_PER_IP', 3),
            mock.patch.object(self.server, 'CAPTCHA_GENERATE_WINDOW_SECONDS', 60),
            mock.patch.object(self.server.time, 'time', side_effect=get_now),
        ):
            for _ in range(3):
                resp = self.client.get('/captcha/generate', headers={'X-Forwarded-For': '198.51.100.10'})
                self.assertEqual(resp.status_code, 200)
                self.assertTrue(resp.headers.get('X-Captcha-Id'))

            blocked = self.client.get('/captcha/generate', headers={'X-Forwarded-For': '198.51.100.10'})
            self.assertEqual(blocked.status_code, 429)
            self.assertIn('Retry-After', blocked.headers)

            # 其他 IP 不受影响
            other_ip = self.client.get('/captcha/generate', headers={'X-Forwarded-For': '198.51.100.11'})
            self.assertEqual(other_ip.status_code, 200)

            # 滑窗过期后原 IP 恢复可用
            fake_now[0] += 61.0
            recovered = self.client.get('/captcha/generate', headers={'X-Forwarded-For': '198.51.100.10'})
            self.assertEqual(recovered.status_code, 200)

    def test_captcha_storage_respects_max_capacity_limit(self):
        fake_now = [2000.0]

        def get_now():
            fake_now[0] += 1.0
            return fake_now[0]

        with (
            mock.patch.dict(os.environ, {'TRUSTED_PROXIES': 'testclient'}, clear=False),
            mock.patch.object(self.server, 'CAPTCHA_MAX_STORAGE_SIZE', 4),
            mock.patch.object(self.server, 'CAPTCHA_GENERATE_MAX_REQUESTS_PER_IP', 10),
            mock.patch.object(self.server.time, 'time', side_effect=get_now),
        ):
            issued_ids = []
            for idx in range(7):
                resp = self.client.get('/captcha/generate', headers={'X-Forwarded-For': f'203.0.113.{idx + 1}'})
                self.assertEqual(resp.status_code, 200)
                issued_ids.append(resp.headers['X-Captcha-Id'])
                self.assertLessEqual(len(self.server.captcha_storage), 4)

            # 最旧的 3 条应已被淘汰，最新的 4 条仍在内存中
            self.assertEqual(len(self.server.captcha_storage), 4)
            for old_id in issued_ids[:3]:
                self.assertNotIn(old_id, self.server.captcha_storage)
            for fresh_id in issued_ids[3:]:
                self.assertIn(fresh_id, self.server.captcha_storage)


if __name__ == '__main__':
    unittest.main()
