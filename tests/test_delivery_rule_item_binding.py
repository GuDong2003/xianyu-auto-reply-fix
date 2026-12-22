"""PR #160 回归测试：发货规则显式绑定多个商品 item_id 精确匹配、空关键字安全隔离与局部更新。"""

import asyncio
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
from fastapi.testclient import TestClient
from loguru import logger


class DeliveryRuleItemBindingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = ExitStack()
        cls.addClassCleanup(cls.stack.close)
        cls.repo_root = Path(__file__).resolve().parents[1]
        cache_dir = cls.repo_root / ".agent-cache" / "test"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cls.temp_dir = cls.stack.enter_context(tempfile.TemporaryDirectory(dir=str(cache_dir)))

        cls.stack.enter_context(mock.patch.object(sys, "path", [str(cls.repo_root), *sys.path]))
        cls.stack.enter_context(chdir(cls.temp_dir))
        cls.stack.enter_context(mock.patch.dict(os.environ, {
            "DB_PATH": str(Path(cls.temp_dir) / "init-pr160.db"),
            "SECRET_ENCRYPTION_KEY": Fernet.generate_key().decode("ascii"),
            "SQL_LOG_ENABLED": "false",
        }, clear=False))
        cls.stack.enter_context(mock.patch.object(logger, "_log"))
        cls.stack.enter_context(mock.patch("file_log_collector.setup_file_logging"))
        cls.stack.enter_context(mock.patch("utils.node_runtime.configure_playwright_node"))

        cls.db_module = importlib.import_module("db_manager")
        cls.server = importlib.import_module("reply_server")
        cls.xaa = importlib.import_module("XianyuAutoAsync")

    def setUp(self):
        self.db_path = str(Path(self.temp_dir) / f"pr160-{secrets.token_hex(6)}.db")
        self.db = self.db_module.DBManager(self.db_path)
        self.addCleanup(self.db.close)
        self.enterContext(mock.patch.object(self.db_module, "db_manager", self.db))
        self.enterContext(mock.patch.object(self.server, "db_manager", self.db))

        self.db.create_user("alice", "alice@example.invalid", "Pass123456!")
        self.db.create_user("bob", "bob@example.invalid", "Pass123456!")
        self.user_a = self.db.get_user_by_username("alice")["id"]
        self.user_b = self.db.get_user_by_username("bob")["id"]
        self.assertNotEqual(self.user_a, self.user_b)

        self.card_a1 = self.db.create_card(
            name="卡券A1",
            card_type="text",
            text_content="CONTENT-A1",
            user_id=self.user_a,
        )
        self.card_a2 = self.db.create_card(
            name="卡券A2",
            card_type="text",
            text_content="CONTENT-A2",
            user_id=self.user_a,
        )
        self.card_a_multi = self.db.create_card(
            name="多规格卡券A",
            card_type="text",
            text_content="CONTENT-MULTI",
            is_multi_spec=True,
            spec_name="时长",
            spec_value="月卡",
            user_id=self.user_a,
        )

    def test_create_rule_with_only_item_ids_and_empty_keyword_no_wildcard_leak(self):
        """仅绑定商品ID、关键字为空时可正常入库，且不会在关键字模糊匹配中通配误命中其他商品。"""
        rule_id = self.db.create_delivery_rule(
            keyword="",
            card_id=self.card_a1,
            user_id=self.user_a,
            item_id="10001\n10002\n10001",
        )
        self.assertIsNotNone(rule_id)

        fetched = self.db.get_delivery_rule_by_id(rule_id, user_id=self.user_a)
        self.assertEqual(fetched["keyword"], "")
        self.assertEqual(fetched["item_id"], "10001\n10002")

        # 精确匹配绑定的两个商品ID
        hit_1 = self.db.get_delivery_rules_by_item_id("10001", user_id=self.user_a, only_non_multi_spec=True)
        hit_2 = self.db.get_delivery_rules_by_item_id("10002", user_id=self.user_a, only_non_multi_spec=True)
        self.assertEqual([r["id"] for r in hit_1], [rule_id])
        self.assertEqual([r["id"] for r in hit_2], [rule_id])

        # 另一用户不可命中
        hit_other_user = self.db.get_delivery_rules_by_item_id("10001", user_id=self.user_b, only_non_multi_spec=True)
        self.assertEqual(hit_other_user, [])

        # 关键字匹配绝不能因 keyword='' 触发 LIKE '%%' 误命中无关商品
        kw_hits = self.db.get_delivery_rules_by_keyword("完全无关的苹果手机", user_id=self.user_a, only_non_multi_spec=True)
        self.assertEqual(kw_hits, [])

        # 空搜索词也不得通配命中任何规则
        self.db.create_delivery_rule(keyword="游戏点卡", card_id=self.card_a2, user_id=self.user_a)
        self.assertEqual(self.db.get_delivery_rules_by_keyword("", user_id=self.user_a), [])
        self.assertEqual(self.db.get_delivery_rules_by_keyword("   ", user_id=self.user_a), [])

        # 多规格空关键字规则也不得被 keyword='' 通配误命中
        self.db.create_delivery_rule(
            keyword="",
            card_id=self.card_a_multi,
            user_id=self.user_a,
            item_id="20001",
        )
        spec_hits = self.db.get_delivery_rules_by_keyword_and_spec(
            "任意无关商品标题",
            spec_name="时长",
            spec_value="月卡",
            user_id=self.user_a,
            expected_mode="one_spec",
        )
        self.assertEqual(spec_hits, [])

    def test_item_id_exact_match_precedence_and_conflict_blocking(self):
        """无规格订单与单规格兜底订单均优先按 item_id 精确匹配；同商品绑定多条规则时阻断发货。"""
        # 两条关键字都会模糊命中标题 "百度网盘VIP会员"
        rule_bound = self.db.create_delivery_rule(
            keyword="百度网盘",
            card_id=self.card_a1,
            user_id=self.user_a,
            item_id="88001\n88002",
        )
        rule_other = self.db.create_delivery_rule(
            keyword="会员",
            card_id=self.card_a2,
            user_id=self.user_a,
        )
        # 再加一条仅绑商品、空关键字的规则，验证它不会干扰未绑定商品的模糊匹配
        self.db.create_delivery_rule(
            keyword="",
            card_id=self.card_a2,
            user_id=self.user_a,
            item_id="88099",
        )

        self.db.save_cookie("acc_1", "unb=1; _m_h5_tk=abc_1", user_id=self.user_a)
        self.db.insert_or_update_order(
            order_id="ORD-4",
            item_id="88001",
            buyer_id="buyer_4",
            spec_name="版本",
            spec_value="标准版",
            quantity="1",
            amount="10",
            order_status="pending_ship",
            cookie_id="acc_1",
        )

        live = self.xaa.XianyuLive.__new__(self.xaa.XianyuLive)
        live.cookie_id = "acc_1"
        live.user_id = self.user_a
        live._safe_str = lambda v: str(v)

        async def _noop_fetch_order_detail(order_id):
            return None

        live.fetch_order_detail_info = _noop_fetch_order_detail

        # 1. 绑定了 88001 -> 精确命中 rule_bound，不会因为标题同时含“百度网盘”和“会员”而报多规则冲突
        res_exact = asyncio.run(
            live._auto_delivery(
                item_id="88001",
                item_title="百度网盘VIP会员",
                order_id="ORD-1",
                include_meta=True,
            )
        )
        self.assertTrue(res_exact["success"], res_exact)
        self.assertEqual(res_exact["content"], "CONTENT-A1")
        self.assertEqual(res_exact["rule_id"], rule_bound)

        # 2. 未绑定的商品 88777 -> 走关键字匹配，命中“会员”唯一规则，不会被空关键字规则干扰
        res_kw = asyncio.run(
            live._auto_delivery(
                item_id="88777",
                item_title="普通视频会员",
                order_id="ORD-2",
                include_meta=True,
            )
        )
        self.assertTrue(res_kw["success"], res_kw)
        self.assertEqual(res_kw["content"], "CONTENT-A2")
        self.assertEqual(res_kw["rule_id"], rule_other)

        # 3. 同一商品绑定两条规则 -> 精确阻断并上报 blocked_multiple_item_rules
        self.db.update_delivery_rule(rule_other, item_id="88002", user_id=self.user_a)
        res_conflict = asyncio.run(
            live._auto_delivery(
                item_id="88002",
                item_title="百度网盘VIP会员",
                order_id="ORD-3",
                include_meta=True,
            )
        )
        self.assertFalse(res_conflict["success"])
        self.assertEqual(res_conflict["match_mode"], "blocked_multiple_item_rules")

        # 4. 单规格订单未命中多规格规则、降级普通规则时，也优先命中唯一 item_id 绑定规则
        res_one_spec_fallback = asyncio.run(
            live._auto_delivery(
                item_id="88001",
                item_title="百度网盘VIP会员",
                order_id="ORD-4",
                include_meta=True,
            )
        )
        self.assertTrue(res_one_spec_fallback["success"], res_one_spec_fallback)
        self.assertEqual(res_one_spec_fallback["content"], "CONTENT-A1")
        self.assertEqual(res_one_spec_fallback["match_mode"], "one_spec_fallback_no_spec")

    def test_api_create_and_partial_update_delivery_rules(self):
        """API 创建纯商品ID规则、局部更新保留原 item_id 与清空校验均符合预期。"""
        fake_user = {"user_id": self.user_a, "username": "alice", "is_admin": False}
        self.server.app.dependency_overrides[self.server.get_current_user] = lambda: fake_user
        self.addCleanup(lambda: self.server.app.dependency_overrides.pop(self.server.get_current_user, None))

        client = TestClient(self.server.app)
        self.addCleanup(client.close)

        # 1. 空 keyword + 空 item_id -> 400
        r_bad = client.post("/delivery-rules", json={"keyword": "", "card_id": self.card_a1, "item_id": []})
        self.assertEqual(r_bad.status_code, 400)

        # 2. 空 keyword + 多个 item_id（带重复和空白） -> 200
        r_ok = client.post(
            "/delivery-rules",
            json={
                "keyword": "   ",
                "card_id": self.card_a1,
                "item_id": ["5001", "5002, 5001", ""],
                "description": "纯商品绑定",
            },
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        rule_id = r_ok.json()["id"]

        r_get = client.get(f"/delivery-rules/{rule_id}")
        self.assertEqual(r_get.status_code, 200)
        self.assertEqual(r_get.json()["keyword"], "")
        self.assertEqual(r_get.json()["item_id"], "5001\n5002")

        # 3. 局部更新（未传 item_id、也未传 keyword，仅改 enabled/description）-> 必须成功且保留原 item_id
        r_patch = client.put(
            f"/delivery-rules/{rule_id}",
            json={"enabled": False, "description": "已禁用"},
        )
        self.assertEqual(r_patch.status_code, 200, r_patch.text)
        r_after_patch = client.get(f"/delivery-rules/{rule_id}").json()
        self.assertFalse(r_after_patch["enabled"])
        self.assertEqual(r_after_patch["item_id"], "5001\n5002")

        # 4. 显式清空 item_id 且 keyword 为空 -> 400
        r_clear_bad = client.put(
            f"/delivery-rules/{rule_id}",
            json={"keyword": "", "item_id": []},
        )
        self.assertEqual(r_clear_bad.status_code, 400)

        # 5. 填入 keyword 并显式清空 item_id -> 200，item_id 存为 None
        r_clear_ok = client.put(
            f"/delivery-rules/{rule_id}",
            json={"keyword": "改为关键字", "item_id": []},
        )
        self.assertEqual(r_clear_ok.status_code, 200, r_clear_ok.text)
        r_final = client.get(f"/delivery-rules/{rule_id}").json()
        self.assertEqual(r_final["keyword"], "改为关键字")
        self.assertIsNone(r_final["item_id"])


if __name__ == "__main__":
    unittest.main()
