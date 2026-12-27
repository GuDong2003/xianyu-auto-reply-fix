"""更新日志分页解析与时间轴索引 API 回归测试。"""

from contextlib import ExitStack, chdir
import importlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from utils.changelog_loader import get_paginated_changelog, parse_update_log_content


class ChangelogParserUnitTests(unittest.TestCase):
    def test_parses_real_update_log_and_paginates_with_lightweight_index(self):
        repo_root = Path(__file__).resolve().parents[1]
        static_dir = str(repo_root / 'static')

        page1 = get_paginated_changelog(static_dir, offset=0, limit=6, include_index=True)
        self.assertGreaterEqual(page1['total'], 70)
        self.assertEqual(len(page1['items']), 6)
        self.assertTrue(page1['has_more'])
        self.assertEqual(len(page1['timeline_index']), page1['total'])
        self.assertEqual(page1['items'][0]['index'], 0)
        self.assertTrue(page1['items'][0]['version'].startswith('v'))
        self.assertNotIn('changes', page1['timeline_index'][0])

        page2 = get_paginated_changelog(static_dir, offset=6, limit=6, include_index=False)
        self.assertEqual(len(page2['items']), 6)
        self.assertNotIn('timeline_index', page2)
        self.assertEqual(page2['items'][0]['index'], 6)

        tail = get_paginated_changelog(static_dir, offset=page1['total'] - 2, limit=6, include_index=False)
        self.assertEqual(len(tail['items']), 2)
        self.assertFalse(tail['has_more'])

    def test_recognizes_security_and_category_icons_and_stops_at_unversioned_block(self):
        sample = """
'🎉1.发布 v2.2.0（2026-12-18）：主功能发布；',
'🔒2.安全加固内容；',
'🔧3.修复某问题；',
'⚡4.优化性能；',
'1.无版本号的历史旧区块；',
'2.不应混入上一版本；',
"""
        releases = parse_update_log_content(sample)
        self.assertEqual(len(releases), 1)
        rel = releases[0]
        self.assertEqual(rel['version'], 'v2.2.0')
        self.assertEqual(rel['date'], '2026-12-18')
        self.assertEqual(rel['month'], '2026-12')
        self.assertEqual([c['type'] for c in rel['changes']], ['feature', 'security', 'fix', 'optimize'])


class ChangelogRouteTests(unittest.TestCase):
    def test_api_changelog_endpoint_paginates_and_clamps_limit(self):
        repo_root = Path(__file__).resolve().parents[1]
        cache_tmp = repo_root / '.agent-cache' / 'test'
        cache_tmp.mkdir(parents=True, exist_ok=True)
        temp_dir = Path(self.enterContext(tempfile.TemporaryDirectory(dir=str(cache_tmp))))

        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(chdir(repo_root))
        stack.enter_context(mock.patch.dict(os.environ, {
            'DB_PATH': str(temp_dir / 'changelog_test.db'),
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode('utf-8'),
            'SQL_LOG_ENABLED': 'false',
        }, clear=False))
        stack.enter_context(mock.patch('file_log_collector.setup_file_logging'))
        stack.enter_context(mock.patch('utils.node_runtime.configure_playwright_node'))

        for mod_name in ('reply_server', 'db_manager'):
            sys.modules.pop(mod_name, None)

        db_module = importlib.import_module('db_manager')
        server = importlib.import_module('reply_server')
        self.addCleanup(db_module.db_manager.close)

        client = TestClient(server.app)
        self.addCleanup(client.close)

        resp = client.get('/api/changelog?offset=0&limit=6&include_index=true')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(len(data['items']), 6)
        self.assertTrue(data['has_more'])
        self.assertIn('timeline_index', data)
        self.assertEqual(len(data['timeline_index']), data['total'])

        resp_next = client.get('/api/changelog?offset=6&limit=6')
        self.assertEqual(resp_next.status_code, 200)
        self.assertNotIn('timeline_index', resp_next.json())
        self.assertEqual(resp_next.json()['items'][0]['index'], 6)


if __name__ == '__main__':
    unittest.main()
