import unittest
from unittest import mock

import order_status_handler


class _FakeDBManager:
    def __init__(self, order):
        self.order = dict(order)

    def get_order_by_id(self, order_id):
        if self.order.get("order_id") != order_id:
            return None
        return dict(self.order)

    def insert_or_update_order(
        self,
        order_id,
        order_status=None,
        cookie_id=None,
        pre_refund_status=...,
        clear_pre_refund_status=False,
        **_kwargs,
    ):
        if self.order.get("order_id") != order_id:
            return False

        if order_status is not None:
            self.order["order_status"] = order_status
        if cookie_id is not None:
            self.order["cookie_id"] = cookie_id

        if clear_pre_refund_status:
            self.order["pre_refund_status"] = None
        elif pre_refund_status is not ...:
            self.order["pre_refund_status"] = pre_refund_status

        return True

    def get_order_pre_refund_status(self, order_id):
        if self.order.get("order_id") != order_id:
            return None
        return self.order.get("pre_refund_status")

    def get_cookie_details(self, cookie_id):
        if self.order.get("cookie_id") != cookie_id:
            return None
        return {"user_id": 1}


class OrderStatusRefundPreStatusTest(unittest.TestCase):
    def test_regular_status_update_does_not_clear_existing_pre_refund_status(self):
        fake_db = _FakeDBManager(
            {
                "order_id": "order_keep_pre_refund_status",
                "order_status": "pending_ship",
                "pre_refund_status": "processing",
                "cookie_id": "cookie_keep_pre_refund_status",
            }
        )
        handler = order_status_handler.OrderStatusHandler()

        with mock.patch("db_manager.db_manager", fake_db):
            result = handler.update_order_status(
                order_id="order_keep_pre_refund_status",
                new_status="shipped",
                cookie_id="cookie_keep_pre_refund_status",
                context="unit test regular transition",
            )

        self.assertTrue(result)
        self.assertEqual(fake_db.order["order_status"], "shipped")
        self.assertEqual(fake_db.order["pre_refund_status"], "processing")

    def test_leaving_refunding_clears_pre_refund_status(self):
        fake_db = _FakeDBManager(
            {
                "order_id": "order_clear_pre_refund_status",
                "order_status": "refunding",
                "pre_refund_status": "pending_ship",
                "cookie_id": "cookie_clear_pre_refund_status",
            }
        )
        handler = order_status_handler.OrderStatusHandler()

        with mock.patch("db_manager.db_manager", fake_db):
            result = handler.update_order_status(
                order_id="order_clear_pre_refund_status",
                new_status="completed",
                cookie_id="cookie_clear_pre_refund_status",
                context="unit test refund exit",
            )

        self.assertTrue(result)
        self.assertEqual(fake_db.order["order_status"], "completed")
        self.assertIsNone(fake_db.order["pre_refund_status"])

    def test_waiting_buyer_receipt_text_maps_to_shipped_not_completed(self):
        handler = order_status_handler.OrderStatusHandler()
        for text in (
            "[你已发货，请等待买家确认收货]",
            "你已发货，请等待买家确认收货",
            "已发货，待买家确认收货",
            "待买家确认收货",
            "等待买家确认收货",
        ):
            with self.subTest(text=text):
                self.assertEqual(handler._match_system_status_from_text(text), "shipped")

        for text in (
            "[买家确认收货，交易成功]",
            "[你已确认收货，交易成功]",
            "买家已确认收货",
            "买家已确认收货，交易成功",
            "已确认收货，交易成功",
            "交易成功",
        ):
            with self.subTest(text=text):
                self.assertEqual(handler._match_system_status_from_text(text), "completed")

        self.assertIsNone(handler._match_system_status_from_text("订单即将自动确认收货"))

    def test_xianyu_live_message_route_and_structured_status_correction(self):
        import ast
        from pathlib import Path
        from types import SimpleNamespace
        from typing import Any, Dict

        source = Path(__file__).parents[1] / "XianyuAutoAsync.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "XianyuLive")
        names = {
            "_should_accept_order_detail_status_correction",
            "_classify_message_route",
        }
        cls.body = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
        fake_db_module = SimpleNamespace(
            _normalize_order_status=lambda value: str(value or "").strip().lower() or None
        )
        namespace = {"Any": Any, "Dict": Dict, "db_manager": fake_db_module}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[cls], type_ignores=[])), str(source), "exec"), namespace)
        live = namespace["XianyuLive"]()
        live._has_delivery_progress_evidence = lambda _order_id: False
        live._load_json_dict = lambda _raw: {}
        live._extract_message_button_text = lambda _msg: ""
        live._extract_message_card_title = lambda _msg: ""

        shipped_route = live._classify_message_route(
            message={},
            message_1={"7": 1},
            message_10={},
            send_message="[你已发货，请等待买家确认收货]",
        )
        self.assertEqual(shipped_route["route"], "order_status")
        self.assertEqual(shipped_route["order_status_signal"], "shipped")

        shipped_route_2 = live._classify_message_route(
            message={},
            message_1={"7": 1},
            message_10={},
            send_message="已发货，待买家确认收货",
        )
        self.assertEqual(shipped_route_2["order_status_signal"], "shipped")

        completed_route = live._classify_message_route(
            message={},
            message_1={"7": 1},
            message_10={},
            send_message="[买家确认收货，交易成功]",
        )
        self.assertEqual(completed_route["order_status_signal"], "completed")

        # 权威结构化接口强刷允许 completed -> shipped 纠偏
        self.assertTrue(
            live._should_accept_order_detail_status_correction(
                "completed", "shipped", "structured_response", force_refresh=True, order_id="o1"
            )
        )
        self.assertFalse(
            live._should_accept_order_detail_status_correction(
                "completed", "shipped", "structured_response", force_refresh=False, order_id="o1"
            )
        )
        self.assertFalse(
            live._should_accept_order_detail_status_correction(
                "completed", "shipped", "body", force_refresh=True, order_id="o1"
            )
        )
        self.assertFalse(
            live._should_accept_order_detail_status_correction(
                "completed", "shipped", "button", force_refresh=True, order_id="o1"
            )
        )
        self.assertTrue(
            live._should_accept_order_detail_status_correction(
                "shipped", "pending_ship", "structured_response", force_refresh=True, order_id="o1"
            )
        )


if __name__ == "__main__":
    unittest.main()
