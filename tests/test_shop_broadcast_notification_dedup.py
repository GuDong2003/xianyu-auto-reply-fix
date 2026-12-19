import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from XianyuAutoAsync import XianyuLive


class TestShopBroadcastNotificationDedup(unittest.TestCase):
    """针对「闲鱼店铺广播串号去重」的多租户隔离与实例/类级拆分。"""

    def _make_stub(self, user_id, myid, cookie_id="cookie"):
        live = object.__new__(XianyuLive)
        live.user_id = user_id
        live.myid = myid
        live.cookie_id = cookie_id
        return live

    def test_collect_other_account_myids_filters_by_user_id(self):
        """只收集同一 user_id 下的账号 myid，跨租户账号不参与串号过滤。"""
        self_inst = self._make_stub(user_id=1, myid="self_myid")
        same_user = self._make_stub(user_id=1, myid="same_user_myid")
        other_user = self._make_stub(user_id=2, myid="other_user_myid")
        no_myid = self._make_stub(user_id=1, myid=None)

        instances = {
            "self": self_inst,
            "same": same_user,
            "other": other_user,
            "noid": no_myid,
        }
        with patch.object(XianyuLive, "_instances", dict(instances)):
            myids = self_inst._collect_other_account_myids()

        self.assertIn("self_myid", myids)
        self.assertIn("same_user_myid", myids)
        self.assertNotIn("other_user_myid", myids)  # 跨租户被过滤
        self.assertNotIn(None, myids)

    def test_notification_lock_is_threading_lock(self):
        """类级消息去重锁用 threading.Lock，避免 asyncio.Lock 跨事件循环绑定。"""
        self.assertIs(type(XianyuLive._notification_lock), type(threading.Lock()))

    def test_token_notification_dedup_is_instance_level(self):
        """Token/风控告警去重状态是实例级，账号间彼此隔离，且不与类级消息去重共用。"""
        a = self._make_stub(user_id=1, myid="a")
        b = self._make_stub(user_id=1, myid="b")
        # __init__ 未执行，手动补实例级 token 去重状态
        a.last_notification_time = {}
        a.pending_notification_keys = set()
        b.last_notification_time = {}
        b.pending_notification_keys = set()

        # 账号 A 触发了 token 告警，账号 B 不应被静默
        a.last_notification_time["token:cookie_expired"] = 123
        self.assertNotIn("token:cookie_expired", b.last_notification_time)

        # 实例级状态与类级消息去重状态彼此独立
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
        with patch.object(XianyuLive, "_session_seller_map", {}):
            live._update_session_seller_map(sync_msg)
            self.assertEqual(XianyuLive._session_seller_map.get("70725353972"), "2887541320")

    def test_update_session_seller_map_ignores_chat_message(self):
        """聊天消息(message['1'] 是字典)不更新映射，避免误写。"""
        live = self._make_stub(user_id=1, myid="4065758394")
        chat_msg = {"1": {"1": {"1": "4065758394@goofish"}, "2": "70725353972@goofish"}}
        with patch.object(XianyuLive, "_session_seller_map", {}):
            live._update_session_seller_map(chat_msg)
            self.assertEqual(XianyuLive._session_seller_map, {})

    def test_get_session_seller_returns_owner_and_none_for_unknown(self):
        """按 sid 查卖家；未知 sid 返回 None。"""
        live = self._make_stub(user_id=1, myid="2887541320")
        with patch.object(XianyuLive, "_session_seller_map", {"70725353972": "2887541320"}):
            self.assertEqual(live._get_session_seller("70725353972@goofish"), "2887541320")
            self.assertIsNone(live._get_session_seller("99999999"))


if __name__ == "__main__":
    unittest.main()
