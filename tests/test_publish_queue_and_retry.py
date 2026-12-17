"""PR #158 回归测试：每账号发布队列、登录态失效自动刷新重试、启动残留清理、HTML 分类、统计扩展与安全边界。"""

import asyncio
from contextlib import ExitStack, chdir
import importlib
import os
from pathlib import Path
import secrets
import socket
import sys
import tempfile
import time
import unittest
from unittest import mock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from loguru import logger


class PublishQueueAndRetryTests(unittest.IsolatedAsyncioTestCase):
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
            "DB_PATH": str(Path(cls.temp_dir) / "init-pr158.db"),
            "SECRET_ENCRYPTION_KEY": Fernet.generate_key().decode("ascii"),
            "SQL_LOG_ENABLED": "false",
            "AIOHTTP_IP_FAMILY": "ipv4",
        }, clear=False))
        cls.stack.enter_context(mock.patch.object(logger, "_log"))
        cls.stack.enter_context(mock.patch("file_log_collector.setup_file_logging"))
        cls.stack.enter_context(mock.patch("utils.node_runtime.configure_playwright_node"))

        cls.db_module = importlib.import_module("db_manager")
        cls.server = importlib.import_module("reply_server")
        cls.pub_module = importlib.import_module("utils.item_publisher")
        cls.net_module = importlib.import_module("utils.network_utils")

    def setUp(self):
        self.db_path = str(Path(self.temp_dir) / f"pr158-{secrets.token_hex(6)}.db")
        self.db = self.db_module.DBManager(self.db_path)
        self.addCleanup(self.db.close)
        self.enterContext(mock.patch.object(self.db_module, "db_manager", self.db))
        self.enterContext(mock.patch.object(self.server, "db_manager", self.db))
        self.server._account_publish_workers.clear()

        self.admin = self.db.get_user_by_username("admin")
        self.db.create_user("seller_u1", "u1@example.invalid", "Pass123456!")
        self.user = self.db.get_user_by_username("seller_u1")

        self.admin_user = {"user_id": self.admin["id"], "username": "admin", "is_admin": True}
        self.normal_user = {"user_id": self.user["id"], "username": "seller_u1", "is_admin": False}

        self.db.save_cookie("acc_1", "unb=101; _m_h5_tk=tok_1", self.admin["id"])
        self.db.save_cookie("acc_2", "unb=102; _m_h5_tk=tok_2", self.admin["id"])

        self.fake_manager = mock.MagicMock()
        self.fake_manager.cookies = {
            "acc_1": "unb=101; _m_h5_tk=tok_1",
            "acc_2": "unb=102; _m_h5_tk=tok_2",
        }
        self.enterContext(mock.patch.object(self.server.cookie_manager, "manager", self.fake_manager))

    def tearDown(self):
        for worker in list(self.server._account_publish_workers.values()):
            if worker._task and not worker._task.done():
                worker._task.cancel()
        self.server._account_publish_workers.clear()

    def test_cleanup_orphaned_publish_logs_and_batch_pending_retry_status(self):
        """启动清理残留状态，并验证 pending_retry 未完成前 batch.finished=False。"""
        l_pending = self.db.add_publish_log(self.admin["id"], "acc_1", "商品P", batch_id="b1", status="pending")
        l_pub = self.db.add_publish_log(self.admin["id"], "acc_1", "商品M", batch_id="b1", status="publishing")
        l_retry = self.db.add_publish_log(self.admin["id"], "acc_1", "商品R", batch_id="b1", status="pending_retry")
        l_ok = self.db.add_publish_log(self.admin["id"], "acc_1", "商品S", batch_id="b1", status="success")

        st_before = self.db.get_publish_batch_status("b1", self.admin["id"])
        self.assertFalse(st_before["finished"])
        self.assertEqual(st_before["pending_retry"], 1)

        cleaned = self.db.cleanup_orphaned_publish_logs()
        self.assertEqual(cleaned, 3)

        self.assertEqual(self.db.get_publish_log(l_ok, self.admin["id"])["status"], "success")
        self.assertEqual(self.db.get_publish_log(l_pending, self.admin["id"])["status"], "failed")
        self.assertIn("未执行", self.db.get_publish_log(l_pending, self.admin["id"])["error_message"])
        self.assertIn("可能已发布", self.db.get_publish_log(l_pub, self.admin["id"])["error_message"])
        self.assertEqual(self.db.get_publish_log(l_retry, self.admin["id"])["status"], "failed")

        st_after = self.db.get_publish_batch_status("b1", self.admin["id"])
        self.assertTrue(st_after["finished"])
        self.assertEqual(st_after["failed"], 3)
        self.assertEqual(st_after["success"], 1)

    async def test_single_publish_login_expired_does_not_stick_in_pending_retry(self):
        """单次发布不走队列，遇到登录态失效必须直接落 failed，不得永久停在 pending_retry。"""
        class ExpiredPublisher:
            def __init__(self, cookies_str, cookie_id="", proxy_config=None):
                self.current_step = "提交商品发布"

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                return False

            async def publish_item(self, **kwargs):
                raise self.pub_exc("FAIL_SYS_TOKEN_EXOIRED::令牌过期")

        ExpiredPublisher.pub_exc = self.pub_module.PublishLoginExpired

        log_id = self.db.add_publish_log(self.admin["id"], "acc_1", "单发商品", status="pending")
        with mock.patch.object(self.pub_module, "ItemPublisher", ExpiredPublisher):
            with self.assertRaises(self.server.PublishFailureHTTPException):
                await self.server._publish_product_to_account(
                    current_user=self.admin_user,
                    account_id="acc_1",
                    title="单发商品",
                    description="单发描述",
                    images=[{"url": "https://img.alicdn.com/imgextra/i1/a.jpg"}],
                    current_price=19.9,
                    original_price=None,
                    delivery_choice="包邮",
                    post_price=None,
                    can_self_pickup=False,
                    log_id=log_id,
                )

        saved = self.db.get_publish_log(log_id, self.admin["id"])
        self.assertEqual(saved["status"], "failed")
        self.assertIn("登录态失效", saved["error_message"])

    async def test_batch_queue_serial_per_account_parallel_across_accounts_and_relogin_retry(self):
        """同账号串行、跨账号并行；登录态失效触发刷新后重试成功；重试耗尽后正确落 failed。"""
        attempts = {"acc_1": 0, "acc_2": 0}
        active_by_account = {"acc_1": 0, "acc_2": 0}
        max_concurrent_by_account = {"acc_1": 0, "acc_2": 0}
        parallel_seen = asyncio.Event()
        both_started = set()

        class QueuedPublisher:
            def __init__(self, cookies_str, cookie_id="", proxy_config=None):
                self.cookies_str = cookies_str
                self.cookie_id = cookie_id
                self.current_step = "提交商品发布"

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                return False

            async def publish_item(self, **kwargs):
                acc = self.cookie_id
                active_by_account[acc] += 1
                max_concurrent_by_account[acc] = max(max_concurrent_by_account[acc], active_by_account[acc])
                try:
                    both_started.add(acc)
                    if len(both_started) == 2:
                        parallel_seen.set()
                    await asyncio.sleep(0.03)
                    attempts[acc] += 1
                    # acc_1 第 1 次触发登录失效，刷新后第 2 次成功
                    if acc == "acc_1" and attempts[acc] == 1:
                        raise self.login_exc("令牌过期")
                    return {"ret": ["SUCCESS::调用成功"], "data": {"itemId": f"item_{acc}_{attempts[acc]}"}}
                finally:
                    active_by_account[acc] -= 1

            @staticmethod
            def extract_published_item_id(res):
                return res["data"]["itemId"]

            @staticmethod
            def is_success_response(res):
                return True

        QueuedPublisher.login_exc = self.pub_module.PublishLoginExpired

        material = {
            "id": 10,
            "title": "队列测试商品",
            "description": "队列测试描述",
            "price": 29.9,
            "delivery_method": "包邮",
            "images": [{"url": "https://img.alicdn.com/imgextra/i1/a.jpg"}],
        }
        batch_id = "batch_queue_retry_ok"
        l1 = self.db.add_publish_log(self.admin["id"], "acc_1", "商品1", batch_id=batch_id, status="pending")
        l2 = self.db.add_publish_log(self.admin["id"], "acc_1", "商品2", batch_id=batch_id, status="pending")
        l3 = self.db.add_publish_log(self.admin["id"], "acc_2", "商品3", batch_id=batch_id, status="pending")

        refresh_mock = mock.AsyncMock(return_value=True)
        with (
            mock.patch.object(self.pub_module, "ItemPublisher", QueuedPublisher),
            mock.patch.object(self.server, "_sync_items_after_publish", new=mock.AsyncMock(return_value={"success": True})),
            mock.patch.object(self.server, "_trigger_account_cookie_refresh", new=refresh_mock),
            mock.patch.object(self.server, "_get_account_publish_interval", return_value=0.01),
            mock.patch.object(self.server, "_get_account_publish_relogin_backoff", return_value=0.01),
            mock.patch.object(self.server, "_get_account_publish_max_relogin_retry", return_value=2),
        ):
            await self.server._run_product_batch_publish(
                batch_id,
                [
                    {"log_id": l1, "account_id": "acc_1", "material": material},
                    {"log_id": l2, "account_id": "acc_1", "material": material},
                    {"log_id": l3, "account_id": "acc_2", "material": material},
                ],
                self.admin_user,
            )

        self.assertEqual(max_concurrent_by_account["acc_1"], 1)
        self.assertTrue(parallel_seen.is_set(), "不同账号队列应并行执行")
        refresh_mock.assert_awaited_once_with("acc_1")
        st = self.db.get_publish_batch_status(batch_id, self.admin["id"])
        self.assertTrue(st["finished"])
        self.assertEqual(st["success"], 3)
        self.assertEqual(st["failed"], 0)

        # 验证重试次数耗尽后落 failed 而非卡在 pending_retry
        class AlwaysRiskPublisher(QueuedPublisher):
            async def publish_item(self, **kwargs):
                raise self.risk_exc("滑块风控")

        AlwaysRiskPublisher.risk_exc = self.pub_module.PublishRiskControl
        batch_fail = "batch_queue_retry_exhausted"
        lf = self.db.add_publish_log(self.admin["id"], "acc_2", "风控商品", batch_id=batch_fail, status="pending")
        with (
            mock.patch.object(self.pub_module, "ItemPublisher", AlwaysRiskPublisher),
            mock.patch.object(self.server, "_trigger_account_cookie_refresh", new=mock.AsyncMock(return_value=True)),
            mock.patch.object(self.server, "_get_account_publish_interval", return_value=0.0),
            mock.patch.object(self.server, "_get_account_publish_relogin_backoff", return_value=0.0),
            mock.patch.object(self.server, "_get_account_publish_max_relogin_retry", return_value=1),
        ):
            await self.server._run_product_batch_publish(
                batch_fail,
                [{"log_id": lf, "account_id": "acc_2", "material": material}],
                self.admin_user,
            )
        st_fail = self.db.get_publish_batch_status(batch_fail, self.admin["id"])
        self.assertTrue(st_fail["finished"])
        self.assertEqual(st_fail["failed"], 1)
        self.assertEqual(self.db.get_publish_log(lf, self.admin["id"])["status"], "failed")

    def test_html_and_token_classification_and_network_probe_and_static_integrity(self):
        """验证 HTML 分类不误把带“登录”导航的滑块页当登录失效、网络探测缓存、统计字段和静态 HTML 完整性。"""
        cls = self.pub_module.ItemPublisher
        # 滑块验证页即便导航栏带有“登录”字样，也应识别为 risk_control
        cat, msg = cls._classify_html_response(
            "<html><head><title>安全验证</title></head><body><a href='/'>登录</a> 请完成滑动验证</body></html>",
            final_url="https://h5api.m.goofish.com/punish?x5secdata=123",
        )
        self.assertEqual(cat, "risk_control")
        self.assertIn("风控", msg)

        cat2, _ = cls._classify_html_response(
            "<html><head><title>闲鱼登录</title></head><body>请登录</body></html>",
            final_url="https://login.taobao.com/havana-login",
        )
        self.assertEqual(cat2, "login_expired")

        self.assertTrue(cls.is_token_expired_response({"ret": ["FAIL_SYS_TOKEN_EXOIRED::令牌过期"]}))
        self.assertFalse(cls.is_token_expired_response({"ret": ["SUCCESS::调用成功"]}))

        # 验证 system-settings 发布参数校验与管理员权限隔离
        admin_sess = "sess-admin-158"
        user_sess = "sess-user-158"
        with mock.patch.object(self.server, "SESSION_TOKENS", {
            admin_sess: {**self.admin_user, "timestamp": time.time()},
            user_sess: {**self.normal_user, "timestamp": time.time()},
        }):
            client = TestClient(self.server.app)
            self.addCleanup(client.close)
            # 普通用户不可改系统参数
            self.assertEqual(
                client.put(
                    "/system-settings/account_publish_interval",
                    headers={"Authorization": f"Bearer {user_sess}"},
                    json={"value": "10"},
                ).status_code,
                403,
            )
            # 管理员合法更新与越界拒绝
            self.assertEqual(
                client.put(
                    "/system-settings/account_publish_interval",
                    headers={"Authorization": f"Bearer {admin_sess}"},
                    json={"value": "12"},
                ).status_code,
                200,
            )
            self.assertEqual(
                client.put(
                    "/system-settings/account_publish_max_relogin_retry",
                    headers={"Authorization": f"Bearer {admin_sess}"},
                    json={"value": "99"},
                ).status_code,
                400,
            )

        # 验证 index.html 无重复 publish-manage-section、保留 publishLogList、参数卡默认隐藏
        html = (self.repo_root / "static" / "index.html").read_text(encoding="utf-8")
        self.assertEqual(html.count('id="publish-manage-section"'), 1)
        self.assertEqual(html.count('id="pmAccountChart"'), 1)
        self.assertEqual(html.count('id="publishLogList"'), 1)
        self.assertIn('id="publishTunableSettingsCard" style="display: none;"', html)
        self.assertIn('value="pending_retry"', html)

    async def test_detect_aiohttp_family_override_and_probe_fallback(self):
        self.net_module.reset_aiohttp_family_cache()
        with mock.patch.dict(os.environ, {"AIOHTTP_IP_FAMILY": "ipv4"}):
            self.assertEqual(await self.net_module.detect_aiohttp_family(), socket.AF_INET)

        self.net_module.reset_aiohttp_family_cache()
        with mock.patch.dict(os.environ, {"AIOHTTP_IP_FAMILY": ""}), \
             mock.patch.object(self.net_module, "_probe_ipv6_host", new=mock.AsyncMock(return_value=False)):
            self.assertEqual(await self.net_module.detect_aiohttp_family(), socket.AF_INET)

        self.net_module.reset_aiohttp_family_cache()
        with mock.patch.dict(os.environ, {"AIOHTTP_IP_FAMILY": ""}), \
             mock.patch.object(self.net_module, "_probe_ipv6_host", new=mock.AsyncMock(return_value=True)):
            self.assertEqual(await self.net_module.detect_aiohttp_family(), socket.AF_UNSPEC)


if __name__ == "__main__":
    unittest.main()
