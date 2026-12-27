"""自动更新器语义化版本比较、降级拦截与检查失败状态回归测试。"""

import asyncio
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from auto_updater import AutoUpdater, FileUpdate, UpdateManifest, compare_versions, parse_semver


class _FakeResponse:
    def __init__(self, status: int, body, headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    async def json(self):
        if isinstance(self._body, str):
            return json.loads(self._body)
        return self._body

    async def text(self):
        if isinstance(self._body, str):
            return self._body
        return json.dumps(self._body, ensure_ascii=False)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSession:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append(url)
        return self._responses.pop(0)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class AutoUpdaterVersioningTests(unittest.TestCase):
    def setUp(self):
        repo_root = Path(__file__).resolve().parents[1]
        cache_tmp = repo_root / '.agent-cache' / 'test'
        cache_tmp.mkdir(parents=True, exist_ok=True)
        self.temp_dir = Path(self.enterContext(tempfile.TemporaryDirectory(dir=str(cache_tmp))))
        (self.temp_dir / 'static').mkdir(parents=True, exist_ok=True)
        (self.temp_dir / 'static' / 'version.txt').write_text('v2.2.1\n', encoding='utf-8')

    def test_semver_parsing_and_comparison(self):
        self.assertIsNotNone(parse_semver('v2.2.1'))
        self.assertEqual(compare_versions('v2.2.2', 'v2.2.1'), 1)
        self.assertEqual(compare_versions('v2.2.1', 'v2.0.17'), 1)
        self.assertEqual(compare_versions('v2.2.1', '2.2.1'), 0)
        self.assertEqual(compare_versions('v2.2', 'v2.2.0'), 0)
        self.assertEqual(compare_versions('v2.2.1', 'v2.2.2'), -1)
        self.assertEqual(compare_versions('v2.2.2', 'v2.2.2-beta.1'), 1)
        self.assertEqual(compare_versions('v2.2.2-rc.1', 'v2.2.2-beta.2'), 1)
        self.assertIsNone(compare_versions('invalid', 'v2.2.1'))

    def test_same_version_does_not_flag_update_even_with_local_changes(self):
        (self.temp_dir / 'app.py').write_text('print("local custom edit")\n', encoding='utf-8')
        updater = AutoUpdater(app_dir=str(self.temp_dir), current_version='v2.2.1')
        fake_session = _FakeSession([
            _FakeResponse(200, {'tag_name': 'v2.2.1', 'assets': []}),
        ])

        with mock.patch('auto_updater.aiohttp.ClientSession', return_value=fake_session):
            manifest = asyncio.run(updater.check_for_updates())

        self.assertIsNone(manifest)
        self.assertEqual(updater.last_version_relation, 'up_to_date')
        self.assertEqual(updater.last_remote_version, 'v2.2.1')
        # 同版本在拉取清单前就已短路返回，只发起 1 次 release API 请求
        self.assertEqual(len(fake_session.calls), 1)

    def test_local_ahead_version_rejected_and_cannot_downgrade(self):
        (self.temp_dir / 'static' / 'version.txt').write_text('v2.2.2\n', encoding='utf-8')
        updater = AutoUpdater(app_dir=str(self.temp_dir), current_version='v2.2.2')
        fake_session = _FakeSession([
            _FakeResponse(200, {'tag_name': 'v2.2.1', 'assets': []}),
        ])

        with mock.patch('auto_updater.aiohttp.ClientSession', return_value=fake_session):
            manifest = asyncio.run(updater.check_for_updates())

        self.assertIsNone(manifest)
        self.assertEqual(updater.last_version_relation, 'local_ahead')
        self.assertEqual(updater.last_remote_version, 'v2.2.1')

        # 即使直接传入旧版清单给 perform_update，也必须拦截降级覆盖
        old_manifest = UpdateManifest(
            version='v2.2.1',
            release_date='2026-12-21',
            description='old',
            files=[FileUpdate('app.py', '', 10, 'https://example.invalid/app.py', 'v2.2.1', True, sha256='0' * 64)],
        )
        res = asyncio.run(updater.perform_update(manifest=old_manifest))
        self.assertFalse(res['success'])
        self.assertIn('拒绝降级覆盖', res['message'])

    def test_newer_release_fetches_manifest_and_returns_update(self):
        payload = b'print("v2.2.2")\n'
        sha = hashlib.sha256(payload).hexdigest()
        updater = AutoUpdater(app_dir=str(self.temp_dir), current_version='v2.2.1')
        fake_session = _FakeSession([
            _FakeResponse(200, {
                'tag_name': 'v2.2.2',
                'published_at': '2026-12-24T10:00:00Z',
                'assets': [{'name': 'update_files.json', 'browser_download_url': 'https://example.invalid/update_files.json'}],
            }),
            _FakeResponse(200, {
                'version': 'v2.2.2',
                'description': '新版本',
                'files': [{'path': 'app.py', 'sha256': sha, 'size': len(payload)}],
                'deleted_files': [],
            }),
        ])

        with mock.patch('auto_updater.aiohttp.ClientSession', return_value=fake_session):
            manifest = asyncio.run(updater.check_for_updates())

        self.assertIsNotNone(manifest)
        self.assertEqual(manifest.version, 'v2.2.2')
        self.assertEqual(updater.last_version_relation, 'update_available')
        self.assertEqual(len(fake_session.calls), 2)

    def test_rate_limit_403_sets_check_failed_instead_of_up_to_date(self):
        updater = AutoUpdater(app_dir=str(self.temp_dir), current_version='v2.2.1')
        fake_session = _FakeSession([
            _FakeResponse(403, {'message': 'API rate limit exceeded'}, headers={'X-RateLimit-Remaining': '0'}),
        ])

        with mock.patch('auto_updater.aiohttp.ClientSession', return_value=fake_session):
            manifest = asyncio.run(updater.check_for_updates())

        self.assertIsNone(manifest)
        self.assertEqual(updater.last_version_relation, 'check_failed')
        self.assertIn('403', updater.last_check_error)

    def test_reads_local_git_short_commit_without_subprocess(self):
        git_dir = self.temp_dir / '.git' / 'refs' / 'heads'
        git_dir.mkdir(parents=True, exist_ok=True)
        (self.temp_dir / '.git' / 'HEAD').write_text('ref: refs/heads/main\n', encoding='utf-8')
        (git_dir / 'main').write_text('e9631a0123456789abcdef\n', encoding='utf-8')

        updater = AutoUpdater(app_dir=str(self.temp_dir), current_version='v2.2.1')
        self.assertEqual(updater.get_local_git_commit(), 'e9631a0')


if __name__ == '__main__':
    unittest.main()
