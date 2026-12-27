"""历史订单补录后，订单列表与会话兜底查询应避免被旧单或无 sid 补录单挤掉近期记录。"""

import ast
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, List
import unittest
from unittest import mock

from fastapi import HTTPException

from support import IsolatedDatabaseMixin


def load_order_reply_functions(db):
    """直接加载 reply_server.py 中的目标函数，避免导入期启动完整服务。"""
    path = Path(__file__).resolve().parents[1] / 'reply_server.py'
    functions = []
    for node in ast.parse(path.read_text(encoding='utf-8')).body:
        if isinstance(node, ast.FunctionDef) and node.name in {
            'get_user_orders',
            '_build_chat_sessions_from_recent_orders',
        }:
            node.decorator_list = []
            if node.name == 'get_user_orders':
                node.args.defaults = [ast.Constant(value=None)]
            functions.append(node)
    module = ModuleType('order_list_server_under_test')
    module.__dict__.update(
        Any=Any,
        Dict=Dict,
        List=List,
        HTTPException=HTTPException,
        db_manager=db,
        log_with_user=lambda *args, **kwargs: None,
        normalize_order_status_value=lambda status: str(status or '').strip().lower(),
    )
    tree = ast.fix_missing_locations(ast.Module(body=functions, type_ignores=[]))
    exec(compile(tree, str(path), 'exec'), module.__dict__)
    return module


class OrderListTests(IsolatedDatabaseMixin, unittest.TestCase):
    def setUp(self):
        with self.db.conn:
            self.db.conn.execute("DELETE FROM orders")
            self.db.conn.executemany(
                """
                INSERT INTO orders (order_id, cookie_id, created_at, platform_created_at)
                VALUES (?, 'shop', ?, ?)
                """,
                [
                    ('recent', '2026-11-03 12:00:00', '2026-11-03 11:59:00'),
                    ('backfilled', '2026-11-04 12:00:00', '2026-10-01 12:00:00'),
                    ('no-time', '2026-11-02 12:00:00', None),
                    ('blank-time', '2026-11-01 18:00:00', '   '),
                    ('empty-time', '2026-11-01 12:00:00', ''),
                ],
            )

    def test_backfill_does_not_displace_recent_orders(self):
        orders = self.db.get_orders_by_cookie('shop', limit=4, by_platform_time=True)
        self.assertEqual(
            ['recent', 'no-time', 'blank-time', 'empty-time'],
            [o['order_id'] for o in orders],
        )

    def test_default_chat_lookup_keeps_insertion_order(self):
        orders = self.db.get_orders_by_cookie('shop', limit=1)
        self.assertEqual(['backfilled'], [o['order_id'] for o in orders])

    def test_chat_session_fallback_skips_backfilled_orders_without_sid(self):
        with self.db.conn:
            self.db.conn.execute("DELETE FROM orders")
            self.db.conn.execute(
                """
                INSERT INTO orders (order_id, cookie_id, buyer_id, buyer_nick, sid, item_id, created_at, updated_at)
                VALUES ('with-sid', 'shop', 'buyer-1', '买家一', 'chat123@goofish', 'item-1', '2026-11-03 10:00:00', '2026-11-03 10:00:00')
                """
            )
            self.db.conn.executemany(
                """
                INSERT INTO orders (order_id, cookie_id, sid, created_at, updated_at, platform_created_at)
                VALUES (?, 'shop', ?, '2026-11-04 12:00:00', '2026-11-04 12:00:00', '2026-10-01 10:00:00')
                """,
                [
                    (f'backfill-{idx}', None if idx % 3 == 0 else ('' if idx % 3 == 1 else '   '))
                    for idx in range(250)
                ],
            )

        orders = self.db.get_orders_by_cookie('shop', limit=1, require_sid=True)
        self.assertEqual(['with-sid'], [o['order_id'] for o in orders])

        server = load_order_reply_functions(self.db)
        sessions = server._build_chat_sessions_from_recent_orders('shop', limit=50)
        self.assertEqual(['chat123'], [s['chat_id'] for s in sessions])

    def test_get_user_orders_keeps_recent_order_across_large_backfill_and_trims_time(self):
        with self.db.conn:
            self.db.conn.execute("DELETE FROM orders")
            self.db.conn.execute(
                """
                INSERT INTO orders (order_id, cookie_id, created_at, platform_created_at)
                VALUES ('recent-a', 'shop-a', '2026-11-03 12:00:00', '2026-11-03 11:59:00')
                """
            )
            self.db.conn.executemany(
                """
                INSERT INTO orders (order_id, cookie_id, created_at, platform_created_at)
                VALUES (?, 'shop-a', '2026-11-04 12:00:00', ?)
                """,
                [
                    (f'old-{idx:04d}', f'2026-10-01 {idx // 3600:02d}:{(idx // 60) % 60:02d}:{idx % 60:02d}')
                    for idx in range(1000)
                ],
            )
            self.db.conn.execute(
                """
                INSERT INTO orders (order_id, cookie_id, created_at, platform_created_at)
                VALUES ('blank-b', 'shop-b', '2026-11-02 12:00:00', '   ')
                """
            )

        server = load_order_reply_functions(self.db)
        with (
            mock.patch('db_manager.db_manager', self.db),
            mock.patch.object(self.db, 'get_all_cookies', return_value={'shop-a': 'ck-a', 'shop-b': 'ck-b'}),
        ):
            result = server.get_user_orders(current_user={'user_id': 1, 'username': 'tester'})

        self.assertTrue(result['success'])
        order_ids = [o['order_id'] for o in result['data']]
        self.assertEqual(1001, len(order_ids))
        self.assertEqual(['recent-a', 'blank-b'], order_ids[:2])
        self.assertNotIn('old-0000', order_ids)
