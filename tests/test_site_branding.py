"""站点品牌设置（站点名称、自定义 Logo、网页 Favicon）回归测试。"""

from contextlib import ExitStack, chdir
import importlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from PIL import Image


def _make_png_bytes(color=(79, 70, 229, 255), size=(32, 32)) -> bytes:
    buf = io.BytesIO()
    Image.new('RGBA', size, color).save(buf, format='PNG')
    return buf.getvalue()


class SiteBrandingRouteTests(unittest.TestCase):
    def setUp(self):
        self.repo_root = Path(__file__).resolve().parents[1]
        cache_tmp = self.repo_root / '.agent-cache' / 'test'
        cache_tmp.mkdir(parents=True, exist_ok=True)
        self.temp_dir = Path(self.enterContext(tempfile.TemporaryDirectory(dir=str(cache_tmp))))
        self.db_path = self.temp_dir / 'branding_test.db'
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

        self.stack.enter_context(chdir(self.repo_root))
        self.stack.enter_context(mock.patch.dict(os.environ, {
            'DB_PATH': str(self.db_path),
            'ADMIN_USERNAME': 'admin',
            'ADMIN_PASSWORD': 'AdminPassword123!',
            'USER_REGISTRATION_ENABLED': 'true',
            'SHOW_DEFAULT_LOGIN_INFO': 'false',
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode('utf-8'),
            'SQL_LOG_ENABLED': 'false',
        }, clear=False))
        self.stack.enter_context(mock.patch('file_log_collector.setup_file_logging'))
        self.stack.enter_context(mock.patch('utils.node_runtime.configure_playwright_node'))

        for mod_name in ('reply_server', 'db_manager'):
            sys.modules.pop(mod_name, None)

        self.db_module = importlib.import_module('db_manager')
        self.server = importlib.import_module('reply_server')
        self.db = self.db_module.db_manager
        self.addCleanup(self.db.close)

        self.client = TestClient(self.server.app)
        self.addCleanup(self.client.close)

        # 注册管理员与普通用户会话
        admin_user = self.db.get_user_by_username('admin')
        self.admin_token = 'test_admin_branding_token'
        self.server.SESSION_TOKENS[self.admin_token] = {
            'user_id': admin_user['id'],
            'username': admin_user['username'],
            'is_admin': True,
            'timestamp': 10**12,
        }
        self.db.create_user('normal_branding_user', 'normal_branding@example.invalid', 'NormalPass123!')
        normal_user = self.db.get_user_by_username('normal_branding_user')
        self.user_token = 'test_normal_branding_token'
        self.server.SESSION_TOKENS[self.user_token] = {
            'user_id': normal_user['id'],
            'username': normal_user['username'],
            'is_admin': False,
            'timestamp': 10**12,
        }

    def _admin_headers(self):
        return {'Authorization': f'Bearer {self.admin_token}'}

    def _user_headers(self):
        return {'Authorization': f'Bearer {self.user_token}'}

    def test_default_branding_uses_builtin_favicon_and_default_name(self):
        resp = self.client.get('/api/branding')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['site_name'], '闲鱼管理系统')
        self.assertEqual(data['logo_url'], '/static/favicon.png')
        self.assertEqual(data['favicon_url'], '/static/favicon.png')
        self.assertFalse(data['has_custom_logo'])
        self.assertFalse(data['has_custom_favicon'])
        self.assertFalse(data['favicon_follows_logo'])

    def test_logo_upload_favicon_fallback_override_reset_and_html_injection(self):
        logo_png = _make_png_bytes((37, 99, 235, 255), (64, 64))
        favicon_png = _make_png_bytes((16, 185, 129, 255), (32, 32))

        # 非管理员不可上传
        forbidden = self.client.post(
            '/api/admin/branding/logo',
            files={'file': ('logo.png', logo_png, 'image/png')},
            headers=self._user_headers(),
        )
        self.assertEqual(forbidden.status_code, 403)

        # 管理员上传 Logo 后，Favicon 自动跟随 Logo
        upload_logo = self.client.post(
            '/api/admin/branding/logo',
            files={'file': ('logo.png', logo_png, 'image/png')},
            headers=self._admin_headers(),
        )
        self.assertEqual(upload_logo.status_code, 200)
        branding = upload_logo.json()['branding']
        self.assertTrue(branding['has_custom_logo'])
        self.assertFalse(branding['has_custom_favicon'])
        self.assertTrue(branding['favicon_follows_logo'])
        self.assertTrue(branding['logo_url'].startswith('/api/branding/logo?v='))
        self.assertEqual(branding['favicon_url'], branding['logo_url'])

        # 校验资源读取与 /favicon.ico 均返回自定义内容
        asset_resp = self.client.get(branding['logo_url'])
        self.assertEqual(asset_resp.status_code, 200)
        self.assertEqual(asset_resp.content, logo_png)
        self.assertEqual(asset_resp.headers.get('x-content-type-options'), 'nosniff')
        self.assertIn('immutable', asset_resp.headers.get('cache-control', ''))

        ico_resp = self.client.get('/favicon.ico')
        self.assertEqual(ico_resp.status_code, 200)
        self.assertEqual(ico_resp.content, logo_png)

        # HTML 路由均首屏直出自定义 Logo 与 Favicon
        for route in ('/admin', '/', '/login.html', '/register.html'):
            page = self.client.get(route)
            self.assertEqual(page.status_code, 200)
            self.assertIn(branding['favicon_url'], page.text)

        # 单独上传 Favicon 后独立生效
        upload_fav = self.client.post(
            '/api/admin/branding/favicon',
            files={'file': ('fav.png', favicon_png, 'image/png')},
            headers=self._admin_headers(),
        )
        self.assertEqual(upload_fav.status_code, 200)
        branding_fav = upload_fav.json()['branding']
        self.assertTrue(branding_fav['has_custom_favicon'])
        self.assertFalse(branding_fav['favicon_follows_logo'])
        self.assertTrue(branding_fav['favicon_url'].startswith('/api/branding/favicon?v='))
        self.assertEqual(self.client.get('/favicon.ico').content, favicon_png)

        # 重置 Favicon 回退到跟随自定义 Logo
        reset_fav = self.client.delete('/api/admin/branding/favicon', headers=self._admin_headers())
        self.assertEqual(reset_fav.status_code, 200)
        after_fav_reset = reset_fav.json()['branding']
        self.assertFalse(after_fav_reset['has_custom_favicon'])
        self.assertTrue(after_fav_reset['favicon_follows_logo'])
        self.assertEqual(after_fav_reset['favicon_url'], after_fav_reset['logo_url'])

        # 磁盘文件意外缺失时优雅回退内置默认图标，不裂图
        for file_path in (self.temp_dir / 'branding').glob('logo_*'):
            file_path.unlink()
        fallback_state = self.client.get('/api/branding').json()
        self.assertEqual(fallback_state['logo_url'], '/static/favicon.png')
        self.assertEqual(fallback_state['favicon_url'], '/static/favicon.png')
        self.assertEqual(self.client.get('/api/branding/logo').status_code, 200)

        # 重置 Logo 彻底回到默认
        reset_logo = self.client.delete('/api/admin/branding/logo', headers=self._admin_headers())
        self.assertEqual(reset_logo.status_code, 200)
        self.assertFalse(reset_logo.json()['branding']['has_custom_logo'])

    def test_rejects_svg_oversize_and_supports_escaped_site_name(self):
        # 拒绝 SVG 防 XSS
        svg_resp = self.client.post(
            '/api/admin/branding/logo',
            files={'file': ('evil.svg', b'<svg onload="alert(1)"></svg>', 'image/svg+xml')},
            headers=self._admin_headers(),
        )
        self.assertEqual(svg_resp.status_code, 400)

        # 拒绝超 2MB 文件
        oversize_resp = self.client.post(
            '/api/admin/branding/logo',
            files={'file': ('big.png', b'0' * (2 * 1024 * 1024 + 10), 'image/png')},
            headers=self._admin_headers(),
        )
        self.assertEqual(oversize_resp.status_code, 400)

        # 站点名称超长拒绝
        too_long = self.client.put(
            '/api/admin/branding/name',
            json={'site_name': '这' * 25},
            headers=self._admin_headers(),
        )
        self.assertEqual(too_long.status_code, 400)

        # 正常修改并转义特殊字符
        update_name = self.client.put(
            '/api/admin/branding/name',
            json={'site_name': '我的小店 <Alpha>'},
            headers=self._admin_headers(),
        )
        self.assertEqual(update_name.status_code, 200)
        self.assertEqual(update_name.json()['branding']['site_name'], '我的小店 <Alpha>')

        admin_html = self.client.get('/admin').text
        self.assertIn('<title>我的小店 &lt;Alpha&gt;</title>', admin_html)
        self.assertNotIn('<Alpha>', admin_html)

        login_html = self.client.get('/login.html').text
        self.assertIn('<title>登录 - 我的小店 &lt;Alpha&gt;</title>', login_html)

        # 传空字符串恢复默认名称
        reset_name = self.client.put(
            '/api/admin/branding/name',
            json={'site_name': ''},
            headers=self._admin_headers(),
        )
        self.assertEqual(reset_name.status_code, 200)
        self.assertEqual(reset_name.json()['branding']['site_name'], '闲鱼管理系统')
        self.assertFalse(reset_name.json()['branding']['has_custom_site_name'])


if __name__ == '__main__':
    unittest.main()
