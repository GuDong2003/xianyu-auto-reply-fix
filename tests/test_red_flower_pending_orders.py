"""自动求小红花待处理订单筛选回归测试：时间窗口应基于订单完成时间而非下单时间。"""

from contextlib import ExitStack, chdir
import datetime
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


def _utc_days_ago(days: int) -> str:
    return (datetime.datetime.utcnow() - datetime.timedelta(days=days)).strftime('%Y-%m-%d %H:%M:%S')


class PendingRedFlowerOrdersTests(unittest.TestCase):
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
            'DB_PATH': str(Path(cls.temp_dir) / 'init-red-flower.db'),
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode('ascii'),
            'SQL_LOG_ENABLED': 'false',
        }, clear=False))
        cls.stack.enter_context(mock.patch.object(logger, '_log'))
        cls.stack.enter_context(mock.patch('file_log_collector.setup_file_logging'))
        cls.stack.enter_context(mock.patch('utils.node_runtime.configure_playwright_node'))

        cls.db_module = importlib.import_module('db_manager')

    def setUp(self):
        self.db_path = str(Path(self.temp_dir) / f'red-flower-{secrets.token_hex(6)}.db')
        self.db = self.db_module.DBManager(self.db_path)
        self.addCleanup(self.db.close)

        # 建一个账号，供订单外键与归属使用
        admin = self.db.get_user_by_username('admin')
        self.cookie_id = 'seller_acc_1'
        self.db.save_cookie(self.cookie_id, 'unb=1001; _m_h5_tk=red_flower_token', user_id=admin['id'])

    def _insert_order(self, order_id, *, created_days, completed_days, status='completed', is_red_flower=0):
        with self.db.lock:
            self.db.conn.execute(
                '''
                INSERT OR REPLACE INTO orders
                    (order_id, item_id, buyer_id, buyer_nick, sid, order_status,
                     platform_created_at, platform_completed_at, is_red_flower, cookie_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''',
                (order_id, 'item_1', 'buyer_1', '买家A', 'sid_1', status,
                 _utc_days_ago(created_days), _utc_days_ago(completed_days), is_red_flower, self.cookie_id),
            )
            self.db.conn.commit()

    def test_window_uses_completed_at_not_created_at(self):
        """下单超 10 天、但完成在 10 天内的未求订单，应被纳入；下单与完成都超 10 天的则不应纳入。"""
        # 订单 A：下单 20 天前，完成 5 天前 → 应在 10 天窗口内（修复前用下单时间会漏掉它）
        self._insert_order('order_recent_completed', created_days=20, completed_days=5)
        # 订单 B：下单 20 天前，完成 20 天前 → 不在窗口内
        self._insert_order('order_old_completed', created_days=20, completed_days=20)

        pending = self.db.get_pending_red_flower_orders(
            self.cookie_id, limit=10, days=10, cooldown_minutes=0,
        )
        order_ids = {o['order_id'] for o in pending}

        self.assertIn('order_recent_completed', order_ids)
        self.assertNotIn('order_old_completed', order_ids)

    def test_already_red_flower_and_cancelled_excluded(self):
        """已求小红花与已取消订单都不应纳入待处理列表。"""
        self._insert_order('order_done', created_days=5, completed_days=3, is_red_flower=1)
        self._insert_order('order_cancelled', created_days=5, completed_days=3, status='cancelled')

        pending = self.db.get_pending_red_flower_orders(
            self.cookie_id, limit=10, days=10, cooldown_minutes=0,
        )
        order_ids = {o['order_id'] for o in pending}

        self.assertNotIn('order_done', order_ids)
        self.assertNotIn('order_cancelled', order_ids)


if __name__ == '__main__':
    unittest.main()
