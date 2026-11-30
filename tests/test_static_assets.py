"""静态样式表合并与内容哈希版本化回归测试。"""

from contextlib import ExitStack, chdir
import importlib
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from loguru import logger

from utils.static_assets import (
    clear_static_asset_caches,
    etag_matches,
    get_bundled_app_css,
    get_file_content_version,
    inject_admin_asset_versions,
)


class StaticAssetUnitTests(unittest.TestCase):
    def setUp(self):
        clear_static_asset_caches()
        self.temp_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.static_dir = self.temp_dir / 'static'
        self.css_dir = self.static_dir / 'css'
        self.js_dir = self.static_dir / 'js'
        self.css_dir.mkdir(parents=True)
        self.js_dir.mkdir(parents=True)

    def tearDown(self):
        clear_static_asset_caches()

    def test_bundles_local_imports_in_order_and_invalidates_on_child_change(self):
        (self.css_dir / 'variables.css').write_text(':root { --c: #111; }\n', encoding='utf-8')
        (self.css_dir / 'dashboard.css').write_text('\ufeff@charset "UTF-8";\n.dash { color: var(--c); }\n', encoding='utf-8')
        (self.css_dir / 'app.css').write_text(
            "@import url('variables.css');\n"
            '@import "dashboard.css";\n'
            "@import url('https://cdn.example.invalid/ext.css');\n"
            "@import url('print.css') print;\n"
            ".inline-rule { display: block; }\n",
            encoding='utf-8',
        )

        first = get_bundled_app_css(self.static_dir)
        self.assertIsNotNone(first)
        text = first.content.decode('utf-8')
        self.assertNotIn("@import url('variables.css')", text)
        self.assertNotIn('@import "dashboard.css"', text)
        self.assertNotIn('@charset', text)
        self.assertNotIn('\ufeff', text)
        self.assertIn("@import url('https://cdn.example.invalid/ext.css');", text)
        self.assertIn("@import url('print.css') print;", text)
        self.assertLess(text.index(':root { --c: #111; }'), text.index('.dash { color: var(--c); }'))
        self.assertLess(text.index('.dash { color: var(--c); }'), text.index('.inline-rule { display: block; }'))

        # 修改任意子样式表后，合并结果与版本号应立即更新。
        (self.css_dir / 'dashboard.css').write_text('.dash { color: #2563eb; background: #fff; }\n', encoding='utf-8')
        second = get_bundled_app_css(self.static_dir)
        self.assertIsNotNone(second)
        self.assertNotEqual(first.version, second.version)
        self.assertIn('#2563eb', second.content.decode('utf-8'))

    def test_rejects_traversal_handles_cycles_and_recovers_missing_import(self):
        (self.temp_dir / 'secret.css').write_text('.secret { content: "nope"; }\n', encoding='utf-8')
        (self.css_dir / 'a.css').write_text("@import url('b.css');\n.a { opacity: 1; }\n", encoding='utf-8')
        (self.css_dir / 'b.css').write_text("@import url('a.css');\n.b { opacity: 0.5; }\n", encoding='utf-8')
        (self.css_dir / 'app.css').write_text(
            "@import url('../secret.css');\n"
            "@import url('/etc/passwd');\n"
            "@import url('a.css');\n"
            "@import url('late.css');\n",
            encoding='utf-8',
        )

        with mock.patch.object(logger, '_log'):
            first = get_bundled_app_css(self.static_dir)
        self.assertIsNotNone(first)
        first_text = first.content.decode('utf-8')
        self.assertNotIn('secret', first_text)
        self.assertNotIn('/etc/passwd', first_text)
        self.assertIn('.a { opacity: 1; }', first_text)
        self.assertIn('.b { opacity: 0.5; }', first_text)

        # 此前缺失的 late.css 补齐后，缓存应自动失效并合入内容。
        (self.css_dir / 'late.css').write_text('.late { display: flex; }\n', encoding='utf-8')
        with mock.patch.object(logger, '_log'):
            second = get_bundled_app_css(self.static_dir)
        self.assertIsNotNone(second)
        self.assertNotEqual(first.version, second.version)
        self.assertIn('.late { display: flex; }', second.content.decode('utf-8'))

    def test_inject_admin_asset_versions_covers_css_and_all_local_js(self):
        (self.css_dir / 'part.css').write_text('.card { padding: 8px; }\n', encoding='utf-8')
        (self.css_dir / 'app.css').write_text("@import url('part.css');\n", encoding='utf-8')
        (self.js_dir / 'app.js').write_text('console.log("app");\n', encoding='utf-8')
        (self.js_dir / 'auto-relist.js').write_text('console.log("relist");\n', encoding='utf-8')

        html = (
            '<link rel="stylesheet" href="/static/lib/bootstrap/bootstrap.min.css">\n'
            '<link rel="stylesheet" href="/static/css/app.css">\n'
            '<script src="/static/lib/bootstrap/bootstrap.bundle.min.js"></script>\n'
            '<script src="/static/js/app.js?v=1.2.10"></script>\n'
            '<script src="/static/js/auto-relist.js?v=1.0.0"></script>\n'
            '<script src="/static/js/missing.js?v=1.0.0"></script>\n'
        )
        rendered = inject_admin_asset_versions(html, self.static_dir)
        css_ver = get_bundled_app_css(self.static_dir).version
        app_js_ver = get_file_content_version(self.js_dir / 'app.js')
        relist_js_ver = get_file_content_version(self.js_dir / 'auto-relist.js')

        self.assertIn(f'/static/css/app.css?v={css_ver}', rendered)
        self.assertIn(f'/static/js/app.js?v={app_js_ver}', rendered)
        self.assertIn(f'/static/js/auto-relist.js?v={relist_js_ver}', rendered)
        self.assertIn('/static/lib/bootstrap/bootstrap.min.css', rendered)
        self.assertIn('/static/lib/bootstrap/bootstrap.bundle.min.js', rendered)
        self.assertIn('/static/js/missing.js?v=1.0.0', rendered)

    def test_etag_matches_weak_multiple_and_wildcard(self):
        self.assertTrue(etag_matches('"abc123"', '"abc123"'))
        self.assertTrue(etag_matches('W/"abc123"', '"abc123"'))
        self.assertTrue(etag_matches('"other", W/"abc123"', '"abc123"'))
        self.assertTrue(etag_matches('*', '"abc123"'))
        self.assertFalse(etag_matches('"different"', '"abc123"'))
        self.assertFalse(etag_matches(None, '"abc123"'))


class StaticAssetRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.resources = ExitStack()
        cls.addClassCleanup(cls.resources.close)
        cls.temp_dir = cls.resources.enter_context(tempfile.TemporaryDirectory())
        repo_root = str(Path(__file__).resolve().parents[1])
        cls.resources.enter_context(mock.patch.object(sys, 'path', [repo_root, *sys.path]))
        cls.resources.enter_context(chdir(cls.temp_dir))
        cls.resources.enter_context(mock.patch.dict(os.environ, {
            'DB_PATH': str(Path(cls.temp_dir) / 'static-assets-tests.db'),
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
        cls.db = cls.db_module.DBManager(str(Path(cls.temp_dir) / 'static-assets-fixtures.db'))
        cls.resources.callback(cls.db.close)
        cls.resources.enter_context(mock.patch.object(cls.db_module, 'db_manager', cls.db))
        cls.server = importlib.import_module('reply_server')
        cls.resources.enter_context(mock.patch.object(cls.server, 'db_manager', cls.db))
        cls.client = TestClient(cls.server.app)
        cls.resources.callback(cls.client.close)

    def test_admin_page_and_bundled_app_css_endpoint(self):
        admin_resp = self.client.get('/admin')
        self.assertEqual(admin_resp.status_code, 200)
        self.assertEqual(admin_resp.headers.get('cache-control'), 'no-cache')

        css_match = re.search(r'/static/css/app\.css\?v=([0-9a-f]{12})', admin_resp.text)
        self.assertIsNotNone(css_match)
        css_version = css_match.group(1)

        for js_name in ('app.js', 'auto-relist.js', 'login-audit.js', 'ai-pause.js'):
            self.assertRegex(
                admin_resp.text,
                rf'/static/js/{re.escape(js_name)}\?v=[0-9a-f]{{12}}',
                msg=f'{js_name} 应注入内容哈希版本参数',
            )

        css_resp = self.client.get(f'/static/css/app.css?v={css_version}')
        self.assertEqual(css_resp.status_code, 200)
        self.assertIn('text/css', css_resp.headers.get('content-type', ''))
        self.assertEqual(css_resp.headers.get('cache-control'), 'public, max-age=31536000, immutable')
        self.assertEqual(css_resp.headers.get('etag'), f'"{css_version}"')
        # 合并结果中不再包含本地 @import，且包含仪表盘与布局关键样式。
        self.assertNotIn("@import url('dashboard.css')", css_resp.text)
        self.assertNotIn('@import', css_resp.text)
        self.assertIn('.dashboard-header-shell', css_resp.text)
        self.assertIn('.dashboard-announcement-card', css_resp.text)
        self.assertIn('.version-pill', css_resp.text)
        self.assertIn('.sidebar', css_resp.text)

        # 未带版本号或版本号过期的请求不返回 immutable，避免污染 CDN 缓存。
        unversioned = self.client.get('/static/css/app.css')
        self.assertEqual(unversioned.status_code, 200)
        self.assertEqual(unversioned.headers.get('cache-control'), 'no-cache')

        stale = self.client.get('/static/css/app.css?v=stale0000000')
        self.assertEqual(stale.status_code, 200)
        self.assertEqual(stale.headers.get('cache-control'), 'no-cache')

        # 支持 ETag 协商缓存与 HEAD 请求。
        not_modified = self.client.get(
            f'/static/css/app.css?v={css_version}',
            headers={'If-None-Match': f'W/"{css_version}"'},
        )
        self.assertEqual(not_modified.status_code, 304)
        self.assertEqual(not_modified.content, b'')

        head_resp = self.client.head(f'/static/css/app.css?v={css_version}')
        self.assertEqual(head_resp.status_code, 200)
        self.assertEqual(head_resp.content, b'')
        self.assertEqual(head_resp.headers.get('etag'), f'"{css_version}"')
        self.assertEqual(int(head_resp.headers.get('content-length', '0')), len(css_resp.content))

        # /static 下的其他静态资源与 /docs 不受影响。
        openapi = self.client.get('/openapi.json')
        self.assertEqual(openapi.status_code, 200)
        self.assertNotIn('/static/css/app.css', openapi.json().get('paths', {}))


if __name__ == '__main__':
    unittest.main()
