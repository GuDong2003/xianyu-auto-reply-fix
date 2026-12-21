from collections import OrderedDict
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from XianyuAutoAsync import XianyuLive


class TestShopBroadcastNotificationDedup(unittest.TestCase):
    """针对「闲鱼店铺广播串号分流与通知去重」的实例/类级拆分、LRU/TTL 裁剪与清理阈值。"""

    def _make_stub(self, user_id, myid, cookie_id="cookie"):
        live = object.__new__(XianyuLive)
        live.user_id = user_id
        live.myid = myid
        live.cookie_id = cookie_id
        return live

    def test_notification_lock_is_threading_lock(self):
        """类级消息去重锁用 threading.Lock，避免 asyncio.Lock 跨事件循环绑定。"""
        self.assertIs(type(XianyuLive._notification_lock), type(threading.Lock()))

    def test_token_notification_dedup_is_instance_level(self):
        """Token/风控告警去重状态是实例级，账号间彼此隔离，且不与类级消息去重共用。"""
        a = self._make_stub(user_id=1, myid="a")
        b = self._make_stub(user_id=1, myid="b")
        a.last_notification_time = {}
        a.pending_notification_keys = set()
        b.last_notification_time = {}
        b.pending_notification_keys = set()

        a.last_notification_time["token:cookie_expired"] = 123
        self.assertNotIn("token:cookie_expired", b.last_notification_time)

        self.assertIsNot(a.last_notification_time, XianyuLive._notification_last_time)
        self.assertIsNot(a.pending_notification_keys, XianyuLive._notification_pending)

    def test_clean_sid_strips_goofish_suffix(self):
        """_clean_sid 去掉 @goofish 后缀，返回纯数字。"""
        self.assertEqual(XianyuLive._clean_sid("70725353972@goofish"), "70725353972")
        self.assertEqual(XianyuLive._clean_sid("2887541320@goofish"), "2887541320")
        self.assertEqual(XianyuLive._clean_sid(None), "")
        self.assertEqual(XianyuLive._clean_sid(""), "")

    def test_update_session_seller_map_parses_sync_package(self):
        """同步包(message['1'] 是列表)解析出 sid -> 卖家 映射。"""
        live = self._make_stub(user_id=1, myid="4065758394")
        sync_msg = {
            "1": [
                {"1": "70725353972@goofish", "2": 1, "3": 0, "4": "2887541320@goofish"},
            ]
        }
        with patch.object(XianyuLive, "_session_seller_map", OrderedDict()):
            live._update_session_seller_map(sync_msg)
            self.assertEqual(live._get_session_seller("70725353972@goofish"), "2887541320")

    def test_update_session_seller_map_ignores_chat_message(self):
        """聊天消息(message['1'] 是字典)不更新映射，避免误写。"""
        live = self._make_stub(user_id=1, myid="4065758394")
        chat_msg = {"1": {"1": {"1": "4065758394@goofish"}, "2": "70725353972@goofish"}}
        with patch.object(XianyuLive, "_session_seller_map", OrderedDict()):
            live._update_session_seller_map(chat_msg)
            self.assertEqual(len(XianyuLive._session_seller_map), 0)

    def test_get_session_seller_returns_owner_and_none_for_unknown(self):
        """按 sid 查卖家；未知 sid 返回 None。"""
        live = self._make_stub(user_id=1, myid="2887541320")
        now = time.time()
        with patch.object(XianyuLive, "_session_seller_map", OrderedDict({"70725353972": ("2887541320", now)})):
            self.assertEqual(live._get_session_seller("70725353972@goofish"), "2887541320")
            self.assertIsNone(live._get_session_seller("99999999"))

    def test_session_seller_map_enforces_lru_cap_and_ttl(self):
        """_session_seller_map 应按 LRU 上限淘汰最旧项，并在超过 TTL 时自动过期。"""
        live = self._make_stub(user_id=1, myid="seller_1")
        with patch.object(XianyuLive, "_session_seller_map", OrderedDict()), \
             patch.object(XianyuLive, "_session_seller_max_entries", 2), \
             patch.object(XianyuLive, "_session_seller_ttl", 60):
            live._update_session_seller_map({
                "1": [
                    {"1": "101@goofish", "4": "seller_a@goofish"},
                    {"1": "102@goofish", "4": "seller_b@goofish"},
                ]
            })
            # 命中 101 后，102 成为最旧项
            self.assertEqual(live._get_session_seller("101"), "seller_a")
            live._update_session_seller_map({"1": [{"1": "103@goofish", "4": "seller_c@goofish"}]})
            self.assertEqual(list(XianyuLive._session_seller_map.keys()), ["101", "103"])
            self.assertIsNone(live._get_session_seller("102"))

            # 人为将 101 标记为超过 TTL，查询应返回 None 并自动移除
            XianyuLive._session_seller_map["101"] = ("seller_a", time.time() - 120)
            self.assertIsNone(live._get_session_seller("101"))
            self.assertNotIn("101", XianyuLive._session_seller_map)

    def test_cleanup_instance_caches_respects_token_cooldown_and_prunes_shared_caches(self):
        """缓存清理不应提前清掉未满 18000s 冷却的 token 告警，且应一并清理过期类级共享缓存。"""
        live = self._make_stub(user_id=1, myid="seller_1", cookie_id="acc_1")
        now = time.time()
        live.token_refresh_notification_cooldown = 18000  # 5 小时
        live.last_notification_time = {
            "token:active_4_5h": now - 16200,   # 4.5h < 5h 冷却，必须保留
            "token:expired_7h": now - 25200,    # 7h > 6h 阈值，应清理
        }
        live.last_delivery_time = {}
        live.confirmed_orders = {}

        shared_msg = {"expired_msg": now - 7200, "fresh_msg": now - 60}
        shared_sellers = OrderedDict({
            "expired_sid": ("seller_a", now - 90000),
            "fresh_sid": ("seller_b", now - 60),
        })
        with patch.object(XianyuLive, "_notification_last_time", shared_msg), \
             patch.object(XianyuLive, "_session_seller_map", shared_sellers):
            live._cleanup_instance_caches()

            self.assertIn("token:active_4_5h", live.last_notification_time)
            self.assertNotIn("token:expired_7h", live.last_notification_time)
            self.assertNotIn("expired_msg", shared_msg)
            self.assertIn("fresh_msg", shared_msg)
            self.assertNotIn("expired_sid", shared_sellers)
            self.assertIn("fresh_sid", shared_sellers)


if __name__ == "__main__":
    unittest.main()
