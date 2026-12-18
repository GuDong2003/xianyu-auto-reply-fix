"""发布对账回归测试：启动快照 + 有限轮只读对账 + 提交阶段差集兜底。"""

from contextlib import ExitStack, chdir
import importlib
import os
from pathlib import Path
import secrets
import sys
import tempfile
import unittest
from unittest import mock

from cryptography.fernet import Fernet
from loguru import logger


class PublishReconcileTests(unittest.TestCase):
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
            'DB_PATH': str(Path(cls.temp_dir) / 'init-publish-reconcile.db'),
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode('ascii'),
            'SQL_LOG_ENABLED': 'false',
        }, clear=False))
        cls.stack.enter_context(mock.patch.object(logger, '_log'))
        cls.stack.enter_context(mock.patch('file_log_collector.setup_file_logging'))
        cls.stack.enter_context(mock.patch('utils.node_runtime.configure_playwright_node'))

        cls.db_module = importlib.import_module('db_manager')

    def setUp(self):
        self.db_path = str(Path(self.temp_dir) / f'publish-reconcile-{secrets.token_hex(6)}.db')
        self.db = self.db_module.DBManager(self.db_path)
        self.addCleanup(self.db.close)

        admin = self.db.get_user_by_username('admin')
        self.admin_id = admin['id']
        self.cookie_id = 'seller_acc_1'
        self.db.save_cookie(self.cookie_id, 'unb=1001; _m_h5_tk=reconcile_token', user_id=self.admin_id)

    def _add_publish(self, title, status='publishing', batch_id=None):
        return self.db.add_publish_log(
            self.admin_id, self.cookie_id, title, batch_id=batch_id, status=status,
        )

    def _add_listed_item(self, item_id, title):
        with self.db.lock:
            self.db.conn.execute(
                "INSERT OR REPLACE INTO item_info (cookie_id, item_id, item_title, is_listed) VALUES (?, ?, ?, 1)",
                (self.cookie_id, item_id, title),
            )
            self.db.conn.commit()

    def test_snapshot_only_unfilled_publishing_and_excludes_relist(self):
        l1 = self._add_publish("商品A", status='publishing')                      # 应纳入
        l2 = self._add_publish("商品B", status='publishing', batch_id='relist_9')  # 续售排除
        l3 = self._add_publish("商品C", status='pending')                          # 非 publishing 排除
        l4 = self._add_publish("商品D", status='publishing')                       # 已有 item_id 排除
        self.db.update_publish_log(l4, item_id='111')

        snapshot = self.db.snapshot_interrupted_publish_logs()
        ids = {s['log_id'] for s in snapshot}
        self.assertIn(l1, ids)
        self.assertNotIn(l2, ids)
        self.assertNotIn(l3, ids)
        self.assertNotIn(l4, ids)

    def test_cleanup_restores_maybe_published_semantics(self):
        l_pending = self._add_publish("商品P", status='pending')
        l_pub = self._add_publish("商品M", status='publishing')
        l_retry = self._add_publish("商品R", status='pending_retry')

        cleaned = self.db.cleanup_orphaned_publish_logs()
        self.assertEqual(cleaned, 3)
        self.assertEqual(self.db.get_publish_log(l_pending)['status'], 'failed')
        self.assertIn("可能已发布", self.db.get_publish_log(l_pub)['error_message'])
        self.assertEqual(self.db.get_publish_log(l_retry)['status'], 'failed')

    def test_reconcile_backfills_only_unique_same_title(self):
        # 唯一同名在售 → 回填 success + item_id
        self._add_listed_item('item_100', '测试商品X')
        l1 = self._add_publish("测试商品X", status='publishing')
        self.db.cleanup_orphaned_publish_logs()
        result = self.db.reconcile_interrupted_publish_logs([l1])
        self.assertEqual(result['success'], 1)
        log = self.db.get_publish_log(l1)
        self.assertEqual(log['status'], 'success')
        self.assertEqual(log['item_id'], 'item_100')

        # 标题不在售 → 保持 failed
        l2 = self._add_publish("不存在的商品Y", status='publishing')
        self.db.cleanup_orphaned_publish_logs()
        result2 = self.db.reconcile_interrupted_publish_logs([l2])
        self.assertEqual(result2['kept_failed'], 1)
        self.assertEqual(self.db.get_publish_log(l2)['status'], 'failed')

        # 多个同名在售 → 保持 failed（ambiguous）
        self._add_listed_item('item_200', '重名商品Z')
        self._add_listed_item('item_201', '重名商品Z')
        l3 = self._add_publish("重名商品Z", status='publishing')
        self.db.cleanup_orphaned_publish_logs()
        result3 = self.db.reconcile_interrupted_publish_logs([l3])
        self.assertEqual(result3['ambiguous'], 1)
        self.assertEqual(self.db.get_publish_log(l3)['status'], 'failed')

    def test_listed_item_id_diff_helpers(self):
        self._add_listed_item('item_300', '在售商品')
        ids = self.db.get_listed_item_ids(self.cookie_id)
        self.assertIn('item_300', ids)
        self.assertEqual(self.db.get_listed_item_title(self.cookie_id, 'item_300'), '在售商品')
        self.assertIsNone(self.db.get_listed_item_title(self.cookie_id, '不存在'))


if __name__ == '__main__':
    unittest.main()
