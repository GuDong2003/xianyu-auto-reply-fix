"""历史订单补录后，订单列表应先按下单时间排序，再截取最近的记录。"""

import unittest

from support import IsolatedDatabaseMixin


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
                    ('empty-time', '2026-11-01 12:00:00', ''),
                ],
            )

    def test_backfill_does_not_displace_recent_orders(self):
        orders = self.db.get_orders_by_cookie('shop', limit=3, by_platform_time=True)
        self.assertEqual(['recent', 'no-time', 'empty-time'], [o['order_id'] for o in orders])

    def test_default_chat_lookup_keeps_insertion_order(self):
        orders = self.db.get_orders_by_cookie('shop', limit=1)
        self.assertEqual(['backfilled'], [o['order_id'] for o in orders])
