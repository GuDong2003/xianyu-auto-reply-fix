"""商品发布日志完整性、空异常可读性与发布后轻量同步回归测试（Issue #153）。"""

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
from fastapi import HTTPException
from loguru import logger

from utils.item_publisher import ItemPublisher, format_publish_error


class ItemPublisherTimeoutAndErrorFormatTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_session_uses_split_socket_timeouts(self):
        publisher = ItemPublisher("unb=1001; _m_h5_tk=tok_123")
        try:
            await publisher.create_session()
            self.assertIsNotNone(publisher.session)
            timeout = publisher.session.timeout
            self.assertEqual(timeout.total, 60)
            self.assertEqual(timeout.connect, 15)
            self.assertEqual(timeout.sock_connect, 15)
            self.assertEqual(timeout.sock_read, 45)
        finally:
            await publisher.close_session()

    def test_format_publish_error_handles_empty_timeout_and_cancelled_exceptions(self):
        timeout_msg = format_publish_error(asyncio.TimeoutError(), step="获取推荐类目")
        self.assertIn("获取推荐类目", timeout_msg)
        self.assertIn("TimeoutError", timeout_msg)

        cancelled_msg = format_publish_error(asyncio.CancelledError(), step="提交商品发布")
        self.assertIn("提交商品发布", cancelled_msg)
        self.assertIn("CancelledError", cancelled_msg)

        explicit_msg = format_publish_error(RuntimeError("接口风控拦截"), step="提交商品发布")
        self.assertEqual(explicit_msg, "[提交商品发布] 接口风控拦截")

    async def test_publish_item_records_current_step_when_stage_times_out(self):
        publisher = ItemPublisher("unb=1001; _m_h5_tk=tok_123")
        with mock.patch.object(
            publisher,
            "get_public_channel",
            new=mock.AsyncMock(side_effect=asyncio.TimeoutError()),
        ):
            with self.assertRaises(asyncio.TimeoutError):
                await publisher.publish_item(
                    title="测试商品",
                    description="测试描述",
                    images=[{"url": "https://img.alicdn.com/imgextra/i1/test.jpg", "width": 800, "height": 800}],
                    current_price=9.9,
                    original_price=None,
                    delivery_choice="包邮",
                    post_price=None,
                    can_self_pickup=False,
                )
        self.assertEqual(publisher.current_step, "获取推荐类目")


class ProductPublishReliabilityServerTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.resources = ExitStack()
        cls.addClassCleanup(cls.resources.close)
        cls.temp_dir = cls.resources.enter_context(tempfile.TemporaryDirectory())
        cls.repo_root = Path(__file__).resolve().parents[1]
        cls.resources.enter_context(mock.patch.object(sys, "path", [str(cls.repo_root), *sys.path]))
        cls.resources.enter_context(chdir(cls.temp_dir))
        cls.resources.enter_context(mock.patch.dict(os.environ, {
            "DB_PATH": str(Path(cls.temp_dir) / "publish-reliability-base.db"),
            "SECRET_ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "SQL_LOG_ENABLED": "false",
        }))
        cls.resources.enter_context(mock.patch.object(logger, "_log"))
        cls.resources.enter_context(mock.patch("file_log_collector.setup_file_logging"))
        cls.resources.enter_context(mock.patch("utils.node_runtime.configure_playwright_node"))

        db_was_loaded = "db_manager" in sys.modules
        cls.db_module = importlib.import_module("db_manager")
        if not db_was_loaded:
            cls.resources.callback(cls.db_module.db_manager.close)
        cls.server = importlib.import_module("reply_server")

    def setUp(self):
        self.db_path = str(Path(self.temp_dir) / f"case-{secrets.token_hex(6)}.db")
        self.db = self.db_module.DBManager(self.db_path)
        self.addCleanup(self.db.close)
        self.enterContext(mock.patch.object(self.db_module, "db_manager", self.db))
        self.enterContext(mock.patch.object(self.server, "db_manager", self.db))

        admin = self.db.get_user_by_username("admin")
        self.user_id = admin["id"]
        self.current_user = {
            "user_id": self.user_id,
            "username": admin["username"],
            "is_admin": True,
        }
        self.db.save_cookie("acc_ok", "unb=1001; _m_h5_tk=tok_123", self.user_id)
        self.db.save_cookie("acc_empty", "", self.user_id)

        self.fake_manager = mock.MagicMock()
        self.fake_manager.cookies = {"acc_ok": "unb=1001; _m_h5_tk=tok_123"}
        self.enterContext(mock.patch.object(self.server.cookie_manager, "manager", self.fake_manager))

    async def test_sync_items_after_publish_disables_browser_detail_scraping_and_probes_pages(self):
        calls = []

        class FakeXianyuLive:
            def __init__(self_live, cookies_str, cookie_id, register_instance=False):
                self_live.cookies_str = cookies_str
                self_live.cookie_id = cookie_id

            async def get_item_list_info(
                self_live,
                page_number=1,
                page_size=20,
                retry_count=0,
                sync_item_details=False,
                fetch_item_details=True,
            ):
                calls.append({
                    "page_number": page_number,
                    "page_size": page_size,
                    "sync_item_details": sync_item_details,
                    "fetch_item_details": fetch_item_details,
                })
                if len(calls) == 3 and page_number == 2:
                    self.db.batch_save_item_basic_info([{
                        "cookie_id": "acc_ok",
                        "item_id": "item_999",
                        "item_title": "新上架商品",
                        "item_price": "¥9.9",
                    }])
                return {
                    "success": True,
                    "current_count": 20 if page_number == 1 else 5,
                    "saved_count": 20 if page_number == 1 else 5,
                    "has_next": page_number == 1,
                }

            async def get_all_items(self_live, *args, **kwargs):
                raise AssertionError("发布后轻量同步不应调用全量对账或浏览器抓详情")

            async def close_session(self_live):
                return None

        xianyu_mod = importlib.import_module("XianyuAutoAsync")
        with (
            mock.patch.object(xianyu_mod, "XianyuLive", FakeXianyuLive),
            mock.patch.object(self.server, "POST_PUBLISH_SYNC_RETRY_DELAY_SECONDS", 0),
        ):
            result = await self.server._sync_items_after_publish(
                "acc_ok",
                "unb=1001; _m_h5_tk=tok_123",
                published_item_id="item_999",
            )

        self.assertTrue(result["success"])
        self.assertTrue(result["item_synced"])
        self.assertTrue(result["full_sync"]["used"])
        self.assertEqual(len(calls), 3)
        for call in calls:
            self.assertFalse(call["sync_item_details"])
            self.assertFalse(call["fetch_item_details"])

    async def test_sync_timeout_or_cancellation_preserves_successful_publish_log(self):
        class FakePublisher:
            def __init__(self, cookies_str, cookie_id="", proxy_config=None):
                self.cookies_str = cookies_str
                self.current_step = None

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                return False

            async def publish_item(self, **kwargs):
                return {"ret": ["SUCCESS::调用成功"], "data": {"itemId": "888001"}}

            @staticmethod
            def extract_published_item_id(res):
                return "888001"

            @staticmethod
            def is_success_response(res):
                return True

        async def slow_sync(*args, **kwargs):
            await asyncio.sleep(0.2)
            return {"success": True}

        publisher_mod = importlib.import_module("utils.item_publisher")
        with (
            mock.patch.object(publisher_mod, "ItemPublisher", FakePublisher),
            mock.patch.object(self.server, "_sync_items_after_publish", side_effect=slow_sync),
            mock.patch.object(self.server, "POST_PUBLISH_SYNC_TIMEOUT_SECONDS", 0.02),
        ):
            response = await self.server._publish_product_to_account(
                current_user=self.current_user,
                account_id="acc_ok",
                title="防重复发布商品",
                description="同步超时仍保留发布成功记录",
                images=[{"url": "https://img.alicdn.com/imgextra/i1/a.jpg"}],
                current_price=19.9,
                original_price=None,
                delivery_choice="包邮",
                post_price=None,
                can_self_pickup=False,
            )

        self.assertTrue(response["success"])
        self.assertEqual(response["published_item_id"], "888001")
        saved_log = self.db.get_publish_log(response["log_id"], self.user_id)
        self.assertEqual(saved_log["status"], "success")
        self.assertEqual(saved_log["item_id"], "888001")
        self.assertEqual(saved_log["sync_status"], "failed")
        self.assertIn("TimeoutError", saved_log["sync_message"])

        # 验证同步阶段若被 CancelledError 打断，已成功的 publish_log 同样保持 success
        sync_entered = asyncio.Event()

        async def blocking_sync(*args, **kwargs):
            sync_entered.set()
            await asyncio.sleep(10)

        cancel_log_id = self.db.add_publish_log(
            self.user_id,
            "acc_ok",
            "取消同步商品",
            status="pending",
        )
        with (
            mock.patch.object(publisher_mod, "ItemPublisher", FakePublisher),
            mock.patch.object(self.server, "_sync_items_after_publish", side_effect=blocking_sync),
        ):
            task = asyncio.create_task(
                self.server._publish_product_to_account(
                    current_user=self.current_user,
                    account_id="acc_ok",
                    title="取消同步商品",
                    description="同步阶段取消",
                    images=[{"url": "https://img.alicdn.com/imgextra/i1/a.jpg"}],
                    current_price=19.9,
                    original_price=None,
                    delivery_choice="包邮",
                    post_price=None,
                    can_self_pickup=False,
                    log_id=cancel_log_id,
                )
            )
            await sync_entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        cancelled_after_publish_log = self.db.get_publish_log(cancel_log_id, self.user_id)
        self.assertEqual(cancelled_after_publish_log["status"], "success")
        self.assertEqual(cancelled_after_publish_log["item_id"], "888001")
        self.assertEqual(cancelled_after_publish_log["sync_status"], "failed")

    async def test_empty_timeout_exception_records_readable_step_and_type(self):
        class TimeoutPublisher:
            def __init__(self, cookies_str, cookie_id="", proxy_config=None):
                self.cookies_str = cookies_str
                self.current_step = None

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                return False

            async def publish_item(self, **kwargs):
                self.current_step = "获取账号默认地址"
                raise asyncio.TimeoutError()

        log_id = self.db.add_publish_log(self.user_id, "acc_ok", "超时商品", status="pending")
        publisher_mod = importlib.import_module("utils.item_publisher")
        with mock.patch.object(publisher_mod, "ItemPublisher", TimeoutPublisher):
            with self.assertRaises(HTTPException) as ctx:
                await self.server._publish_product_to_account(
                    current_user=self.current_user,
                    account_id="acc_ok",
                    title="超时商品",
                    description="测试空异常信息",
                    images=[{"url": "https://img.alicdn.com/imgextra/i1/a.jpg"}],
                    current_price=9.9,
                    original_price=None,
                    delivery_choice="包邮",
                    post_price=None,
                    can_self_pickup=False,
                    log_id=log_id,
                )

        self.assertEqual(ctx.exception.status_code, 500)
        self.assertIn("获取账号默认地址", ctx.exception.detail)
        self.assertIn("TimeoutError", ctx.exception.detail)
        saved_log = self.db.get_publish_log(log_id, self.user_id)
        self.assertEqual(saved_log["status"], "failed")
        self.assertIn("获取账号默认地址", saved_log["error_message"])
        self.assertIn("TimeoutError", saved_log["error_message"])

    async def test_batch_publish_marks_precheck_http_error_and_cancellation_as_finished(self):
        batch_id = "batch_precheck_test"
        material = {
            "id": 1,
            "title": "批量商品",
            "description": "批量商品描述",
            "price": 12.5,
            "delivery_method": "包邮",
            "images": [{"url": "https://img.alicdn.com/imgextra/i1/a.jpg"}],
        }
        empty_cookie_log_id = self.db.add_publish_log(
            self.user_id, "acc_empty", "批量商品", batch_id=batch_id, status="pending"
        )
        ok_log_id = self.db.add_publish_log(
            self.user_id, "acc_ok", "批量商品", batch_id=batch_id, status="pending"
        )

        class OkPublisher:
            def __init__(self, cookies_str, cookie_id="", proxy_config=None):
                self.cookies_str = cookies_str
                self.current_step = None

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                return False

            async def publish_item(self, **kwargs):
                return {"ret": ["SUCCESS::调用成功"], "data": {"itemId": "999002"}}

            @staticmethod
            def extract_published_item_id(res):
                return "999002"

            @staticmethod
            def is_success_response(res):
                return True

        publisher_mod = importlib.import_module("utils.item_publisher")
        with (
            mock.patch.object(publisher_mod, "ItemPublisher", OkPublisher),
            mock.patch.object(
                self.server,
                "_sync_items_after_publish",
                new=mock.AsyncMock(return_value={"success": True, "message": "已同步"}),
            ),
        ):
            await self.server._run_product_batch_publish(
                batch_id,
                [
                    {"log_id": empty_cookie_log_id, "account_id": "acc_empty", "material": material},
                    {"log_id": ok_log_id, "account_id": "acc_ok", "material": material},
                ],
                self.current_user,
            )

        batch_status = self.db.get_publish_batch_status(batch_id, self.user_id)
        self.assertTrue(batch_status["finished"])
        self.assertEqual(batch_status["failed"], 1)
        self.assertEqual(batch_status["success"], 1)
        self.assertEqual(batch_status["pending"], 0)
        self.assertEqual(batch_status["publishing"], 0)
        failed_log = self.db.get_publish_log(empty_cookie_log_id, self.user_id)
        self.assertEqual(failed_log["status"], "failed")
        self.assertIn("Cookie 为空", failed_log["error_message"])

        # 验证批量任务中途被取消时，当前与后续未启动的 pending 任务全部收口为 failed
        cancel_batch_id = "batch_cancel_test"
        first_log_id = self.db.add_publish_log(
            self.user_id, "acc_ok", "批量商品1", batch_id=cancel_batch_id, status="pending"
        )
        second_log_id = self.db.add_publish_log(
            self.user_id, "acc_ok", "批量商品2", batch_id=cancel_batch_id, status="pending"
        )
        publish_started = asyncio.Event()

        class HangingPublisher(OkPublisher):
            async def publish_item(self, **kwargs):
                self.current_step = "提交商品发布"
                publish_started.set()
                await asyncio.sleep(10)

        with mock.patch.object(publisher_mod, "ItemPublisher", HangingPublisher):
            batch_task = asyncio.create_task(
                self.server._run_product_batch_publish(
                    cancel_batch_id,
                    [
                        {"log_id": first_log_id, "account_id": "acc_ok", "material": material},
                        {"log_id": second_log_id, "account_id": "acc_ok", "material": material},
                    ],
                    self.current_user,
                )
            )
            await publish_started.wait()
            batch_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await batch_task

        cancel_batch_status = self.db.get_publish_batch_status(cancel_batch_id, self.user_id)
        self.assertTrue(cancel_batch_status["finished"])
        self.assertEqual(cancel_batch_status["failed"], 2)
        self.assertEqual(cancel_batch_status["pending"], 0)
        self.assertEqual(cancel_batch_status["publishing"], 0)


if __name__ == "__main__":
    unittest.main()
