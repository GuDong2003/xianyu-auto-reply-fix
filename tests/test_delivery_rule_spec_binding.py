"""回归测试：发货规则承载「商品 + 多选规格」绑定、闲鱼 SKU 解析缓存、旧带规格卡券平滑迁移与自动续售联动。"""

import asyncio
from contextlib import ExitStack, chdir
import importlib
import json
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

from utils.delivery_spec import (
    extract_sku_specs_from_awesome_detail,
    migrate_spec_rules_item_id,
    normalize_spec_rules,
)


class DeliverySpecHelperUnitTests(unittest.TestCase):
    def test_extract_sku_specs_from_awesome_detail_parses_two_spec_and_jsonp(self):
        sample_payload = {
            "ret": ["SUCCESS::调用成功"],
            "data": {
                "itemDO": {
                    "skuList": [
                        {
                            "skuId": 6170571344004,
                            "priceInCent": 990,
                            "quantity": 9999,
                            "propertyList": [
                                {"propertyText": "远程", "valueText": "自行安装", "propertySortOrder": 2},
                                {"propertyText": "款式", "valueText": "win 版", "propertySortOrder": 1},
                            ],
                        },
                        {
                            "skuId": 6170571344005,
                            "priceInCent": 2990,
                            "quantity": 10,
                            "propertyList": [
                                {"propertyText": "款式", "valueText": "win 版", "propertySortOrder": 1},
                                {"propertyText": "远程", "valueText": "需要远程", "propertySortOrder": 2},
                            ],
                        },
                        # 重复规格应去重
                        {
                            "skuId": 6170571344006,
                            "priceInCent": 990,
                            "quantity": 1,
                            "propertyList": [
                                {"propertyText": "款式", "valueText": "WIN版", "propertySortOrder": 1},
                                {"propertyText": "远程", "valueText": "自行安装", "propertySortOrder": 2},
                            ],
                        },
                    ]
                }
            },
        }
        jsonp = f"mtopjsonp1({json.dumps(sample_payload, ensure_ascii=False)})"
        specs = extract_sku_specs_from_awesome_detail(jsonp)
        self.assertEqual(len(specs), 2)
        self.assertEqual(specs[0]["spec_name"], "款式")
        self.assertEqual(specs[0]["spec_value"], "win 版")
        self.assertEqual(specs[0]["spec_name_2"], "远程")
        self.assertEqual(specs[0]["spec_value_2"], "自行安装")
        self.assertEqual(specs[0]["price"], "9.90")
        self.assertEqual(specs[1]["price"], "29.90")

    def test_normalize_spec_rules_validation_and_relist_item_migration(self):
        with self.assertRaises(ValueError):
            normalize_spec_rules([{"item_id": "1", "spec_name": "款式", "spec_value": ""}], strict=True)
        with self.assertRaises(ValueError):
            normalize_spec_rules(
                [{"item_id": "1", "spec_name": "款式", "spec_value": "win", "spec_name_2": "远程", "spec_value_2": ""}],
                strict=True,
            )

        migrated = migrate_spec_rules_item_id(
            json.dumps([
                {"item_id": "1001", "spec_name": "款式", "spec_value": "win 版", "spec_name_2": "远程", "spec_value_2": "自行安装"},
                {"item_id": "1002", "spec_name": "版本选择", "spec_value": "win 版", "spec_name_2": "", "spec_value_2": ""},
            ], ensure_ascii=False),
            "1001",
            "2001",
        )
        parsed = json.loads(migrated)
        self.assertEqual(len(parsed), 3)
        self.assertTrue(any(x["item_id"] == "2001" and x["spec_name"] == "款式" for x in parsed))


class DeliveryRuleSpecBindingIntegrationTests(unittest.TestCase):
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
            "DB_PATH": str(Path(cls.temp_dir) / "init-spec-binding.db"),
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
        self.db_path = str(Path(self.temp_dir) / f"spec-binding-{secrets.token_hex(6)}.db")
        self.db = self.db_module.DBManager(self.db_path)
        self.addCleanup(self.db.close)
        self.enterContext(mock.patch.object(self.db_module, "db_manager", self.db))
        self.enterContext(mock.patch.object(self.server, "db_manager", self.db))

        self.db.create_user("seller_a", "seller_a@example.invalid", "Pass123456!")
        self.db.create_user("seller_b", "seller_b@example.invalid", "Pass123456!")
        self.user_a = self.db.get_user_by_username("seller_a")["id"]
        self.user_b = self.db.get_user_by_username("seller_b")["id"]

        self.db.save_cookie("acc_a", "unb=1; _m_h5_tk=abc_1", user_id=self.user_a)
        self.db.save_item_info("acc_a", "1107562711691", {"title": "Replay9.0.1汉化", "price": "9.90"})
        self.db.save_item_info("acc_a", "1019062144809", {"title": "Replay8.7.0汉化", "price": "9.90"})
        self.db.update_item_multi_spec_status("acc_a", "1107562711691", True)
        self.db.update_item_multi_spec_status("acc_a", "1019062144809", True)

        self.card_win = self.db.create_card(
            name="Replay Win 汉化包",
            card_type="text",
            text_content="WIN-DOWNLOAD-LINK",
            user_id=self.user_a,
        )
        self.card_mac = self.db.create_card(
            name="Replay Mac 汉化包",
            card_type="text",
            text_content="MAC-DOWNLOAD-LINK",
            user_id=self.user_a,
        )

    def _make_live(self):
        live = self.xaa.XianyuLive.__new__(self.xaa.XianyuLive)
        live.cookie_id = "acc_a"
        live.user_id = self.user_a
        live._safe_str = lambda v: str(v)

        async def _noop_fetch_order_detail(order_id, *args, **kwargs):
            return None

        live.fetch_order_detail_info = _noop_fetch_order_detail
        return live

    def test_single_card_reused_across_multiple_items_and_multiple_skus_p1_exact_match(self):
        """1A + 2A 核心场景：单张纯内容卡券通过发货规则绑定多个商品的多个 SKU（规格名不同也能精确命中），同商品不同规格互不冲突。"""
        win_rule_id = self.db.create_delivery_rule(
            keyword="",
            card_id=self.card_win,
            user_id=self.user_a,
            item_id="1107562711691\n1019062144809",
            spec_rules=[
                {"item_id": "1107562711691", "spec_name": "款式", "spec_value": "win 版", "spec_name_2": "远程", "spec_value_2": "自行安装"},
                {"item_id": "1107562711691", "spec_name": "款式", "spec_value": "win 版", "spec_name_2": "远程", "spec_value_2": "需要远程"},
                {"item_id": "1019062144809", "spec_name": "版本选择", "spec_value": "win 版", "spec_name_2": "远程", "spec_value_2": "自行安装"},
            ],
        )
        mac_rule_id = self.db.create_delivery_rule(
            keyword="",
            card_id=self.card_mac,
            user_id=self.user_a,
            item_id="1107562711691",
            spec_rules=[
                {"item_id": "1107562711691", "spec_name": "款式", "spec_value": "mac 版", "spec_name_2": "远程", "spec_value_2": "自行安装"},
            ],
        )

        # 订单1：9.0.1 win 版 + 需要远程 -> 命中 win_rule_id
        self.db.insert_or_update_order(
            order_id="ORD-WIN-901", item_id="1107562711691", buyer_id="b1",
            spec_name="款式", spec_value="win 版", spec_name_2="远程", spec_value_2="需要远程",
            quantity="1", amount="29.90", order_status="pending_ship", cookie_id="acc_a",
        )
        # 订单2：8.7.0 版本选择:win 版 + 远程:自行安装 -> 同样命中同一条 win_rule_id（同一张卡券复用）
        self.db.insert_or_update_order(
            order_id="ORD-WIN-870", item_id="1019062144809", buyer_id="b2",
            spec_name="版本选择", spec_value="win 版", spec_name_2="远程", spec_value_2="自行安装",
            quantity="1", amount="9.90", order_status="pending_ship", cookie_id="acc_a",
        )
        # 订单3：9.0.1 mac 版 + 自行安装 -> 命中 mac_rule_id（同商品多条不同规格规则不会互相冲突）
        self.db.insert_or_update_order(
            order_id="ORD-MAC-901", item_id="1107562711691", buyer_id="b3",
            spec_name="款式", spec_value="mac 版", spec_name_2="远程", spec_value_2="自行安装",
            quantity="1", amount="9.90", order_status="pending_ship", cookie_id="acc_a",
        )
        # 订单4：8.7.0 mac 版 -> 未在任何规则勾选，安全阻断不误发 Win
        self.db.insert_or_update_order(
            order_id="ORD-MAC-870", item_id="1019062144809", buyer_id="b4",
            spec_name="版本选择", spec_value="mac 版", spec_name_2="远程", spec_value_2="自行安装",
            quantity="1", amount="9.90", order_status="pending_ship", cookie_id="acc_a",
        )

        live = self._make_live()
        r1 = asyncio.run(live._auto_delivery("1107562711691", "Replay9.0.1汉化", order_id="ORD-WIN-901", include_meta=True))
        self.assertTrue(r1["success"], r1)
        self.assertEqual(r1["content"], "WIN-DOWNLOAD-LINK")
        self.assertEqual(r1["rule_id"], win_rule_id)

        r2 = asyncio.run(live._auto_delivery("1019062144809", "Replay8.7.0汉化", order_id="ORD-WIN-870", include_meta=True))
        self.assertTrue(r2["success"], r2)
        self.assertEqual(r2["content"], "WIN-DOWNLOAD-LINK")
        self.assertEqual(r2["rule_id"], win_rule_id)

        r3 = asyncio.run(live._auto_delivery("1107562711691", "Replay9.0.1汉化", order_id="ORD-MAC-901", include_meta=True))
        self.assertTrue(r3["success"], r3)
        self.assertEqual(r3["content"], "MAC-DOWNLOAD-LINK")
        self.assertEqual(r3["rule_id"], mac_rule_id)

        r4 = asyncio.run(live._auto_delivery("1019062144809", "Replay8.7.0汉化", order_id="ORD-MAC-870", include_meta=True))
        self.assertFalse(r4["success"])
        self.assertEqual(r4["match_mode"], "blocked_no_rule")

        # 同一商品 + 同一规格绑定两条启用规则 -> 精确冲突阻断防错发
        self.db.create_delivery_rule(
            keyword="",
            card_id=self.card_mac,
            user_id=self.user_a,
            item_id="1107562711691",
            spec_rules=[
                {"item_id": "1107562711691", "spec_name": "款式", "spec_value": "win 版", "spec_name_2": "远程", "spec_value_2": "需要远程"},
            ],
        )
        r_conflict = asyncio.run(live._auto_delivery("1107562711691", "Replay9.0.1汉化", order_id="ORD-WIN-901", include_meta=True))
        self.assertFalse(r_conflict["success"])
        self.assertEqual(r_conflict["match_mode"], "blocked_multiple_item_spec_rules")

    def test_legacy_card_spec_migration_is_idempotent_and_respects_explicit_clear(self):
        """旧带规格卡券重启启动自动平滑回填至发货规则；用户显式清空为 [] 后重启不会回滚复活。"""
        legacy_card_id = self.db.create_card(
            name="历史旧卡券",
            card_type="text",
            text_content="LEGACY-CONTENT",
            is_multi_spec=True,
            spec_name="时长",
            spec_value="月卡",
            spec_name_2="版本",
            spec_value_2="专业版",
            user_id=self.user_a,
        )
        # 模拟升级前的历史规则（spec_rules_json IS NULL）
        rule_id = self.db.create_delivery_rule(
            keyword="历史商品",
            card_id=legacy_card_id,
            user_id=self.user_a,
            item_id="1107562711691",
            spec_rules=None,
        )

        # 触发一次重启迁移（重新实例化 DBManager 指向同一库）
        reopened = self.db_module.DBManager(self.db_path)
        self.addCleanup(reopened.close)
        migrated_rule = reopened.get_delivery_rule_by_id(rule_id, user_id=self.user_a)
        self.assertEqual(len(migrated_rule["spec_rules"]), 1)
        self.assertEqual(migrated_rule["spec_rules"][0]["item_id"], "1107562711691")
        self.assertEqual(migrated_rule["spec_rules"][0]["spec_name"], "时长")
        self.assertEqual(migrated_rule["spec_rules"][0]["spec_value_2"], "专业版")
        self.assertFalse(migrated_rule["legacy_card_spec_fallback"])

        # 用户清除旧卡券上的规格标记后，已迁移到规则的规格仍完整保留
        reopened.update_card(legacy_card_id, is_multi_spec=False, user_id=self.user_a)
        cleaned_card = reopened.get_card_by_id(legacy_card_id, user_id=self.user_a)
        self.assertFalse(cleaned_card["is_multi_spec"])
        self.assertIsNone(cleaned_card["spec_name"])
        still_migrated = reopened.get_delivery_rule_by_id(rule_id, user_id=self.user_a)
        self.assertEqual(len(still_migrated["spec_rules"]), 1)

        # 如果另一条规则关联仍带旧规格的卡券，但用户显式清空规则规格为 []，重启不得复活旧卡券规格
        legacy_card_2 = reopened.create_card(
            name="历史旧卡券2",
            card_type="text",
            text_content="LEGACY-2",
            is_multi_spec=True,
            spec_name="款式",
            spec_value="A款",
            user_id=self.user_a,
        )
        rule_2 = reopened.create_delivery_rule(
            keyword="商品2",
            card_id=legacy_card_2,
            user_id=self.user_a,
            spec_rules=[],
        )
        reopened_again = self.db_module.DBManager(self.db_path)
        self.addCleanup(reopened_again.close)
        fetched_2 = reopened_again.get_delivery_rule_by_id(rule_2, user_id=self.user_a)
        self.assertEqual(fetched_2["spec_rules"], [])
        self.assertFalse(fetched_2["has_spec_rules"])

    def test_api_item_specs_batch_refresh_and_delivery_rules_partial_update(self):
        """API 端点验证：批量读缓存+历史订单合并、刷新接口鉴权、创建与局部更新保留 spec_rules。"""
        self.db.update_item_sku_specs(
            "acc_a",
            "1107562711691",
            [
                {"sku_id": "1", "spec_name": "款式", "spec_value": "win 版", "spec_name_2": "远程", "spec_value_2": "自行安装", "price": "9.90", "quantity": 99},
            ],
        )
        # 历史订单再补一条不在缓存里的规格
        self.db.insert_or_update_order(
            order_id="ORD-HIST-1", item_id="1019062144809", buyer_id="b_hist",
            spec_name="版本选择", spec_value="win 版", spec_name_2="远程", spec_value_2="自行安装",
            quantity="1", amount="9.90", order_status="completed", cookie_id="acc_a",
        )

        import time as _time
        session_token = secrets.token_urlsafe(32)
        self.enterContext(mock.patch.object(self.server, "SESSION_TOKENS", {
            session_token: {
                "user_id": self.user_a,
                "username": "seller_a",
                "is_admin": False,
                "timestamp": _time.time(),
            },
        }))
        headers = {"Authorization": f"Bearer {session_token}"}
        client = TestClient(self.server.app)
        self.addCleanup(client.close)

        # 0. 未登录拒绝访问
        self.assertEqual(client.get("/delivery-rules/item-specs?item_ids=1107562711691").status_code, 401)

        # 1. 批量拉取规格（9.0.1 命中 cache，8.7.0 命中 orders 兜底）
        r_specs = client.get("/delivery-rules/item-specs?item_ids=1107562711691,1019062144809", headers=headers)
        self.assertEqual(r_specs.status_code, 200, r_specs.text)
        items_map = r_specs.json()["items"]
        self.assertEqual(items_map["1107562711691"]["source"], "cache")
        self.assertEqual(len(items_map["1107562711691"]["specs"]), 1)
        self.assertEqual(items_map["1019062144809"]["source"], "orders")
        self.assertEqual(items_map["1019062144809"]["specs"][0]["spec_name"], "版本选择")

        # 2. 创建带 spec_rules 的规则 + 局部更新不传 spec_rules 保留原规格
        r_create = client.post("/delivery-rules", headers=headers, json={
            "keyword": "",
            "item_id": ["1107562711691"],
            "card_id": self.card_win,
            "spec_rules": [
                {"item_id": "1107562711691", "spec_name": "款式", "spec_value": "win 版", "spec_name_2": "远程", "spec_value_2": "自行安装"},
            ],
        })
        self.assertEqual(r_create.status_code, 200, r_create.text)
        rule_id = r_create.json()["id"]

        r_partial = client.put(f"/delivery-rules/{rule_id}", headers=headers, json={"description": "仅改备注"})
        self.assertEqual(r_partial.status_code, 200, r_partial.text)
        r_get = client.get(f"/delivery-rules/{rule_id}", headers=headers)
        self.assertEqual(r_get.status_code, 200)
        self.assertEqual(len(r_get.json()["spec_rules"]), 1)

        # 3. 显式传 spec_rules: [] 清空规格
        r_clear = client.put(f"/delivery-rules/{rule_id}", headers=headers, json={"spec_rules": []})
        self.assertEqual(r_clear.status_code, 200)
        self.assertEqual(client.get(f"/delivery-rules/{rule_id}", headers=headers).json()["spec_rules"], [])

        # 4. 刷新规格端点调用运行中实例并返回最新缓存
        class _FakeLive:
            async def fetch_item_sku_specs(self, iid):
                self_db.update_item_sku_specs(
                    "acc_a",
                    iid,
                    [
                        {"sku_id": "2", "spec_name": "款式", "spec_value": "mac 版", "spec_name_2": "远程", "spec_value_2": "自行安装", "price": "9.90", "quantity": 88},
                    ],
                )
                return {"success": True, "specs": [{"spec_name": "款式", "spec_value": "mac 版"}], "message": "已刷新 1 个规格组合"}

        self_db = self.db
        with mock.patch.object(self.xaa.XianyuLive, "get_instance", return_value=_FakeLive()), \
             mock.patch.object(self.server, "_ensure_cookie_access", return_value="acc_a"):
            r_refresh = client.post("/delivery-rules/item-specs/1107562711691/refresh", headers=headers)
        self.assertEqual(r_refresh.status_code, 200, r_refresh.text)
        self.assertEqual(r_refresh.json()["item"]["specs"][0]["spec_value"], "mac 版")

    def test_sync_auto_toggles_multi_spec_from_platform_state(self):
        """商品同步时根据平台当前 isSKU / 详情 SKU 状态自动开启或关闭多规格开关。"""
        from utils.delivery_spec import detect_list_item_multi_spec

        # 1. detect_list_item_multi_spec 解析各种列表响应形态
        self.assertIs(detect_list_item_multi_spec({"detailParams": {"itemId": "1", "isSKU": "1"}}), True)
        self.assertIs(detect_list_item_multi_spec({"detailParams": {"itemId": "1", "isSKU": "0"}}), False)
        self.assertIs(detect_list_item_multi_spec({"detailParams": {"itemId": "1", "title": "普通商品"}}), False)
        self.assertIsNone(detect_list_item_multi_spec({"id": "1", "title": "mock"}))

        # 2. 首次列表同步入库：多规格商品自动开启，普通商品保持关闭
        live = self.xaa.XianyuLive.__new__(self.xaa.XianyuLive)
        live.cookie_id = "acc_a"
        with mock.patch.object(self.xaa, "db_manager", self.db):
            saved = asyncio.run(live.save_items_list_to_db([
                {
                    "id": "SYNC_MULTI_1",
                    "title": "多规格测试商品",
                    "price_text": "¥9.90",
                    "category_id": "50023914",
                    "detail_params": {"itemId": "SYNC_MULTI_1", "isSKU": "1"},
                },
                {
                    "id": "SYNC_PLAIN_1",
                    "title": "普通测试商品",
                    "price_text": "¥5.00",
                    "category_id": "50023914",
                    "detail_params": {"itemId": "SYNC_PLAIN_1", "title": "普通测试商品"},
                },
            ], sync_item_details=False, fetch_item_details=False))
        self.assertEqual(saved, 2)
        self.assertTrue(self.db.get_item_multi_spec_status("acc_a", "SYNC_MULTI_1"))
        self.assertFalse(self.db.get_item_multi_spec_status("acc_a", "SYNC_PLAIN_1"))

        # 先给 SYNC_MULTI_1 缓存一条 SKU，再模拟卖家在平台删除规格后重新同步
        self.db.update_item_sku_specs(
            "acc_a",
            "SYNC_MULTI_1",
            [{"sku_id": "99", "spec_name": "版本", "spec_value": "win", "price": "9.90"}],
            sync_multi_spec=True,
        )
        self.assertEqual(len(self.db.get_item_sku_specs("SYNC_MULTI_1", user_id=self.user_a)["specs"]), 1)

        # 3. 再次同步：SYNC_MULTI_1 去掉 isSKU 自动关回普通且清理陈旧 SKU；SYNC_PLAIN_1 加上 isSKU 自动打开
        with mock.patch.object(self.xaa, "db_manager", self.db):
            saved2 = asyncio.run(live.save_items_list_to_db([
                {
                    "id": "SYNC_MULTI_1",
                    "title": "多规格测试商品（已改普通）",
                    "price_text": "¥9.90",
                    "category_id": "50023914",
                    "detail_params": {"itemId": "SYNC_MULTI_1", "title": "多规格测试商品（已改普通）"},
                },
                {
                    "id": "SYNC_PLAIN_1",
                    "title": "普通测试商品（已加规格）",
                    "price_text": "¥5.00",
                    "category_id": "50023914",
                    "detail_params": {"itemId": "SYNC_PLAIN_1", "isSKU": "1"},
                },
            ], sync_item_details=False, fetch_item_details=False))
        self.assertEqual(saved2, 2)
        self.assertFalse(self.db.get_item_multi_spec_status("acc_a", "SYNC_MULTI_1"))
        self.assertEqual(self.db.get_item_sku_specs("SYNC_MULTI_1", user_id=self.user_a)["specs"], [])
        self.assertTrue(self.db.get_item_multi_spec_status("acc_a", "SYNC_PLAIN_1"))

        # 4. 详情抓取 sync_multi_spec=True：空列表同步关闭，非空列表同步打开
        self.db.update_item_sku_specs("acc_a", "SYNC_PLAIN_1", [], sync_multi_spec=True)
        self.assertFalse(self.db.get_item_multi_spec_status("acc_a", "SYNC_PLAIN_1"))
        self.db.update_item_sku_specs(
            "acc_a",
            "SYNC_PLAIN_1",
            [{"sku_id": "101", "spec_name": "版本", "spec_value": "mac", "price": "15.80"}],
            sync_multi_spec=True,
        )
        self.assertTrue(self.db.get_item_multi_spec_status("acc_a", "SYNC_PLAIN_1"))


if __name__ == "__main__":
    unittest.main()
