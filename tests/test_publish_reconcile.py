"""发布对账回归测试：启动快照 + 有限轮只读对账 + 提交阶段差集兜底。"""

import asyncio
from contextlib import ExitStack, chdir
from datetime import datetime, timedelta, timezone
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


class PublishReconcileTests(unittest.IsolatedAsyncioTestCase):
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
        cls.server = importlib.import_module('reply_server')
        cls.pub_module = importlib.import_module('utils.item_publisher')
        cls.reconcile_module = importlib.import_module('publish_reconcile_task')

    def setUp(self):
        self.db_path = str(Path(self.temp_dir) / f'publish-reconcile-{secrets.token_hex(6)}.db')
        self.db = self.db_module.DBManager(self.db_path)
        self.addCleanup(self.db.close)
        self.enterContext(mock.patch.object(self.db_module, 'db_manager', self.db))
        self.enterContext(mock.patch.object(self.server, 'db_manager', self.db))

        admin = self.db.get_user_by_username('admin')
        self.admin_id = admin['id']
        self.admin_user = {'user_id': self.admin_id, 'username': 'admin', 'is_admin': True}
        self.cookie_id = 'seller_acc_1'
        self.db.save_cookie(self.cookie_id, 'unb=1001; _m_h5_tk=reconcile_token', user_id=self.admin_id)

    def _add_publish(self, title, status='publishing', batch_id=None):
        return self.db.add_publish_log(
            self.admin_id, self.cookie_id, title, batch_id=batch_id, status=status,
        )

    def _add_listed_item(self, item_id, title, created_at=None):
        with self.db.lock:
            if created_at is not None:
                self.db.conn.execute(
                    "INSERT OR REPLACE INTO item_info (cookie_id, item_id, item_title, is_listed, created_at) VALUES (?, ?, ?, 1, ?)",
                    (self.cookie_id, item_id, title, created_at),
                )
            else:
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

    def test_reconcile_skips_bound_old_item_and_older_unbound_item(self):
        """已被其他发布日志绑定的旧商品，以及明显早于本次发布日志的既有在售商品，均不得误回填。"""
        # 1) 已被旧成功记录绑定的同名在售商品
        self._add_listed_item('item_old_bound', '既有绑定商品')
        old_log = self._add_publish('既有绑定商品', status='success')
        self.db.update_publish_log(old_log, item_id='item_old_bound')

        new_interrupted = self._add_publish('既有绑定商品', status='publishing')
        self.db.cleanup_orphaned_publish_logs()
        res1 = self.db.reconcile_interrupted_publish_logs([new_interrupted])
        self.assertEqual(res1['success'], 0)
        self.assertEqual(res1['kept_failed'], 1)
        self.assertEqual(self.db.get_publish_log(new_interrupted)['status'], 'failed')
        self.assertFalse(self.db.get_publish_log(new_interrupted)['item_id'])

        # 2) 未绑定 publish_logs，但在本条发布日志创建 1 小时前就已在售的旧商品
        one_hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime('%Y-%m-%d %H:%M:%S')
        self._add_listed_item('item_old_unbound', '历史在售老商品', created_at=one_hour_ago)
        interrupted_2 = self._add_publish('历史在售老商品', status='publishing')
        self.db.cleanup_orphaned_publish_logs()
        res2 = self.db.reconcile_interrupted_publish_logs([interrupted_2])
        self.assertEqual(res2['success'], 0)
        self.assertEqual(res2['kept_failed'], 1)
        self.assertEqual(self.db.get_publish_log(interrupted_2)['status'], 'failed')
        self.assertFalse(self.db.get_publish_log(interrupted_2)['item_id'])

    def test_reconcile_marks_multiple_same_title_interrupted_logs_ambiguous(self):
        """同账号快照中若存在多条同名中断记录，不得把唯一在售 item_id 串填给多条记录。"""
        self._add_listed_item('item_shared_only_one', '同题双中断商品')
        l_a = self._add_publish('同题双中断商品', status='publishing')
        l_b = self._add_publish('同题双中断商品', status='publishing')
        self.db.cleanup_orphaned_publish_logs()

        res = self.db.reconcile_interrupted_publish_logs([l_a, l_b])
        self.assertEqual(res['success'], 0)
        self.assertEqual(res['ambiguous'], 2)
        for lid in (l_a, l_b):
            log = self.db.get_publish_log(lid)
            self.assertEqual(log['status'], 'failed')
            self.assertFalse(log['item_id'])

    async def test_submit_network_error_reconcile_skips_duplicate_sync_and_preserves_message(self):
        """提交阶段网络异常按差集确认成功后，不再二次调用 _sync_items_after_publish，也不覆写对账文案。"""
        self._add_listed_item('item_before_1', '测试网络兜底商品')

        class SubmitTimeoutPublisher:
            def __init__(self, cookies_str, cookie_id='', proxy_config=None):
                self.cookies_str = cookies_str
                self.current_step = None

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                return False

            async def publish_item(self, **kwargs):
                self.current_step = '提交商品发布'
                raise ConnectionError('connection reset during submit')

        async def fake_sync_items(account_id, cookies_str):
            self._add_listed_item('item_after_new', '测试网络兜底商品')
            return True

        sync_after_publish_mock = mock.AsyncMock()
        log_id = self._add_publish('测试网络兜底商品', status='pending')

        with mock.patch.object(self.pub_module, 'ItemPublisher', SubmitTimeoutPublisher), \
             mock.patch.object(self.reconcile_module, '_sync_account_items', side_effect=fake_sync_items), \
             mock.patch.object(self.server, '_sync_items_after_publish', sync_after_publish_mock):
            resp = await self.server._publish_product_to_account(
                current_user=self.admin_user,
                account_id=self.cookie_id,
                title='测试网络兜底商品',
                description='测试描述',
                images=[{'url': 'https://img.alicdn.com/imgextra/i1/a.jpg'}],
                current_price=29.9,
                original_price=None,
                delivery_choice='包邮',
                post_price=None,
                can_self_pickup=False,
                log_id=log_id,
            )

        self.assertTrue(resp['success'])
        self.assertEqual(resp['published_item_id'], 'item_after_new')
        sync_after_publish_mock.assert_not_awaited()
        saved = self.db.get_publish_log(log_id)
        self.assertEqual(saved['status'], 'success')
        self.assertEqual(saved['item_id'], 'item_after_new')
        self.assertEqual(saved['sync_status'], 'success')
        self.assertIn('按在售差集确认发布成功', saved['sync_message'])

    async def test_pre_submit_network_error_does_not_reconcile(self):
        """前置步骤（如准备商品图片）发生网络异常时，不得走差集兜底误判成功。"""
        class PreSubmitTimeoutPublisher:
            def __init__(self, cookies_str, cookie_id='', proxy_config=None):
                self.cookies_str = cookies_str
                self.current_step = None

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                return False

            async def publish_item(self, **kwargs):
                self.current_step = '准备商品图片'
                raise ConnectionError('network down during image upload')

        reconcile_mock = mock.AsyncMock(return_value='should_not_use')
        log_id = self._add_publish('前置断网商品', status='pending')

        with mock.patch.object(self.pub_module, 'ItemPublisher', PreSubmitTimeoutPublisher), \
             mock.patch.object(self.reconcile_module, 'reconcile_publish_log_after_submit_network_error', reconcile_mock):
            with self.assertRaises(Exception):
                await self.server._publish_product_to_account(
                    current_user=self.admin_user,
                    account_id=self.cookie_id,
                    title='前置断网商品',
                    description='测试描述',
                    images=[{'url': 'https://img.alicdn.com/imgextra/i1/a.jpg'}],
                    current_price=19.9,
                    original_price=None,
                    delivery_choice='包邮',
                    post_price=None,
                    can_self_pickup=False,
                    log_id=log_id,
                )

        reconcile_mock.assert_not_awaited()
        saved = self.db.get_publish_log(log_id)
        self.assertEqual(saved['status'], 'failed')
        self.assertFalse(saved['item_id'])


if __name__ == '__main__':
    unittest.main()
