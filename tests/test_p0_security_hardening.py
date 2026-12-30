"""P0 安全加固回归测试（容器/VNC/Cookie隔离/路径围栏/IDOR/XSS/敏感日志）。"""

import asyncio
from contextlib import ExitStack, chdir
import importlib
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import aiohttp
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from loguru import logger


class ContainerSecurityConfigTests(unittest.TestCase):
    def setUp(self):
        self.repo_root = Path(__file__).resolve().parents[1]

    def test_entrypoint_hardens_permissions_and_requires_vnc_password(self):
        entrypoint = (self.repo_root / "entrypoint.sh").read_text(encoding="utf-8")
        self.assertNotIn("chmod 777", entrypoint)
        self.assertIn("chmod 750", entrypoint)
        self.assertIn("VNC_PASSWORD", entrypoint)
        self.assertIn("-rfbauth", entrypoint)
        # 无密码模式不得再作为默认参数直接拼接在 x11vnc 命令里
        self.assertNotIn("-rfbport 5900 -nopw", entrypoint)

        syntax = subprocess.run(
            ["bash", "-n", str(self.repo_root / "entrypoint.sh")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

    def test_compose_files_disable_default_vnc_and_dev_bind_mount(self):
        for filename in ("docker-compose.yml", "docker-compose-cn.yml"):
            content = (self.repo_root / filename).read_text(encoding="utf-8")
            active_lines = [
                line.strip()
                for line in content.splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
            self.assertNotIn("- ENABLE_VNC=true", active_lines, f"{filename} 不应默认开启 VNC")
            self.assertNotIn('- "5900:5900"', active_lines, f"{filename} 不应默认公网暴露 5900")
            self.assertNotIn('- "6080:6080"', active_lines, f"{filename} 不应默认公网暴露 6080")
            self.assertNotIn("- .:/app:rw", active_lines, f"{filename} 不应默认挂载整个宿主机源码目录")
            self.assertNotIn("default-secret-key", content, f"{filename} 不应残留无用默认密钥")


class OutboundCookieIsolationTests(unittest.TestCase):
    def test_outbound_ip_probe_and_api_reply_do_not_leak_xianyu_cookies(self):
        import XianyuAutoAsync

        created_sessions = []
        recorded_requests = []

        class _FakeResponse:
            def __init__(self, payload, status=200):
                self.status = status
                self._payload = payload

            async def json(self, content_type=None):
                return self._payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        class _FakeClientSession:
            def __init__(self, **kwargs):
                self.init_kwargs = kwargs
                created_sessions.append(self)

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def get(self, url, **kwargs):
                recorded_requests.append(("GET", url, kwargs))
                return _FakeResponse({"ip": "203.0.113.10"}, status=200)

            def post(self, url, **kwargs):
                recorded_requests.append(("POST", url, kwargs))
                return _FakeResponse(
                    {"code": 200, "data": {"send_msg": "你好 {send_user_name} {raw_brace}"}},
                    status=200,
                )

        live = XianyuAutoAsync.XianyuLive.__new__(XianyuAutoAsync.XianyuLive)
        live.cookie_id = "acc_isolation_1"
        live.cookies_str = "cookie2=secret_cookie2; _m_h5_tk=secret_tk_123"
        live.proxy_config = {"proxy_type": "http", "proxy_host": "127.0.0.1", "proxy_port": 7890}
        live._http_proxy_url = "http://127.0.0.1:7890"
        live._safe_str = lambda err: str(err)
        live.session = mock.MagicMock()
        live.session.get.side_effect = AssertionError("禁止复用携带闲鱼 Cookie 的主 Session")
        live.session.post.side_effect = AssertionError("禁止复用携带闲鱼 Cookie 的主 Session")

        with mock.patch.object(XianyuAutoAsync.aiohttp, "ClientSession", _FakeClientSession):
            ip_value = asyncio.run(live._probe_token_request_outbound_ip())
            self.assertEqual(ip_value, "203.0.113.10")

            with mock.patch.dict(
                XianyuAutoAsync.AUTO_REPLY,
                {"api": {"url": "https://third-party.example.invalid/reply", "timeout": 5}},
                clear=False,
            ):
                reply = asyncio.run(
                    live.get_api_reply(
                        "2026-12-30",
                        "https://www.goofish.com/u/1",
                        "u1",
                        "Alice",
                        "item1",
                        "hi",
                        "chat1",
                    )
                )
            self.assertEqual(reply, "你好 Alice {raw_brace}")

        self.assertEqual(len(created_sessions), 2)
        for sess in created_sessions:
            self.assertIsInstance(sess.init_kwargs.get("cookie_jar"), aiohttp.DummyCookieJar)
            self.assertNotIn("headers", sess.init_kwargs)

        self.assertEqual(recorded_requests[0][0], "GET")
        self.assertEqual(recorded_requests[0][2].get("proxy"), "http://127.0.0.1:7890")
        self.assertEqual(recorded_requests[1][0], "POST")
        # 外部回复 URL 不得收到内部令牌和闲鱼 Cookie
        self.assertIsNone(recorded_requests[1][2].get("headers"))


class ImagePathConfinementTests(unittest.TestCase):
    def setUp(self):
        self.repo_root = Path(__file__).resolve().parents[1]
        cache_tmp = self.repo_root / ".agent-cache" / "test"
        cache_tmp.mkdir(parents=True, exist_ok=True)
        self.temp_dir_obj = tempfile.TemporaryDirectory(dir=str(cache_tmp))
        self.addCleanup(self.temp_dir_obj.cleanup)
        self.work_dir = Path(self.temp_dir_obj.name)
        self.upload_dir = self.work_dir / "static" / "uploads" / "images"
        self.upload_dir.mkdir(parents=True, exist_ok=True)

    def test_image_manager_blocks_traversal_absolute_symlink_and_face_verify_for_users(self):
        from utils.image_utils import ImageManager
        from utils.image_uploader import ImageUploader

        outside = self.work_dir / "victim.db"
        outside.write_text("do-not-delete", encoding="utf-8")
        inside_ok = self.upload_dir / "normal.jpg"
        inside_ok.write_bytes(b"img")
        inside_verify = self.upload_dir / "face_verify_acc1_20261230_100000.jpg"
        inside_verify.write_bytes(b"verify")
        escape_link = self.upload_dir / "escape.jpg"
        os.symlink(outside, escape_link)

        with chdir(self.work_dir):
            mgr = ImageManager(upload_dir="static/uploads/images")
            # 拒绝目录外绝对路径、相对穿越与符号链接逃逸
            self.assertFalse(mgr.delete_image(str(outside)))
            self.assertFalse(mgr.delete_image("static/uploads/images/../../../victim.db"))
            self.assertFalse(mgr.delete_image("../../../victim.db"))
            self.assertFalse(mgr.delete_image("static/uploads/images/escape.jpg"))
            self.assertFalse(mgr.delete_image("/static/uploads/images/face_verify_acc1_20261230_100000.jpg", allow_verification_screenshots=False))
            self.assertTrue(outside.exists())
            self.assertTrue(inside_verify.exists())

            # 用户引用校验拒绝路径穿越与验证截图，允许正常上传路径与远程 HTTP(S)
            self.assertFalse(mgr.is_valid_user_image_reference(str(outside)))
            self.assertFalse(mgr.is_valid_user_image_reference("static/uploads/images/../../../victim.db"))
            self.assertFalse(mgr.is_valid_user_image_reference("/static/uploads/images/face_verify_acc1_20261230_100000.jpg"))
            self.assertTrue(mgr.is_valid_user_image_reference("/static/uploads/images/normal.jpg"))
            self.assertTrue(mgr.is_valid_user_image_reference("https://img.alicdn.com/demo.jpg"))

            # ImageUploader 启用目录围栏后同样拒绝穿越与验证截图
            uploader = ImageUploader("cookie2=test")
            self.assertIsNone(uploader._resolve_upload_path(str(outside), allowed_dir=mgr.upload_dir))
            self.assertIsNone(uploader._resolve_upload_path(str(inside_verify), allowed_dir=mgr.upload_dir))
            self.assertIsNone(uploader._resolve_upload_path(str(escape_link), allowed_dir=mgr.upload_dir))
            self.assertEqual(
                uploader._resolve_upload_path(str(inside_ok), allowed_dir=mgr.upload_dir),
                os.path.realpath(str(inside_ok)),
            )

            # 合法上传目录内图片可正常删除
            self.assertTrue(mgr.delete_image("/static/uploads/images/normal.jpg", allow_verification_screenshots=False))
            self.assertFalse(inside_ok.exists())
            # 内部调用允许清理过期验证截图
            self.assertTrue(mgr.delete_image(str(inside_verify), allow_verification_screenshots=True))
            self.assertFalse(inside_verify.exists())


class MultiTenantAccessControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.resources = ExitStack()
        cls.addClassCleanup(cls.resources.close)
        cls.repo_root = Path(__file__).resolve().parents[1]
        cache_tmp = cls.repo_root / ".agent-cache" / "test"
        cache_tmp.mkdir(parents=True, exist_ok=True)
        cls.temp_dir = cls.resources.enter_context(tempfile.TemporaryDirectory(dir=str(cache_tmp)))
        cls.resources.enter_context(mock.patch.object(sys, "path", [str(cls.repo_root), *sys.path]))
        cls.resources.enter_context(chdir(cls.temp_dir))
        cls.resources.enter_context(mock.patch.dict(os.environ, {
            "DB_PATH": str(Path(cls.temp_dir) / "p0-acl-base.db"),
            "SECRET_ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "ADMIN_PASSWORD": "P0TestAdmin!2026",
            "SQL_LOG_ENABLED": "false",
        }))
        cls.resources.enter_context(mock.patch.object(logger, "_log"))
        cls.resources.enter_context(mock.patch("file_log_collector.setup_file_logging"))
        cls.resources.enter_context(mock.patch("utils.node_runtime.configure_playwright_node"))

        cls.db_module = importlib.import_module("db_manager")
        cls.server = importlib.import_module("reply_server")

    def setUp(self):
        self.db_path = str(Path(self.temp_dir) / f"case-{secrets.token_hex(6)}.db")
        self.db = self.db_module.DBManager(self.db_path)
        self.addCleanup(self.db.close)
        self.enterContext(mock.patch.object(self.db_module, "db_manager", self.db))
        self.enterContext(mock.patch.object(self.server, "db_manager", self.db))

        self.client = TestClient(self.server.app)
        self.addCleanup(self.client.close)

        self.admin_user = self.db.get_user_by_username("admin")
        self.assertTrue(self.db.create_user("alice_p0", "alice_p0@example.invalid", "AlicePass!123"))
        self.assertTrue(self.db.create_user("bob_p0", "bob_p0@example.invalid", "BobPass!123"))
        self.alice = self.db.get_user_by_username("alice_p0")
        self.bob = self.db.get_user_by_username("bob_p0")

        self.admin_token = secrets.token_urlsafe(32)
        self.alice_token = secrets.token_urlsafe(32)
        self.bob_token = secrets.token_urlsafe(32)
        sessions = {
            self.admin_token: {"user_id": self.admin_user["id"], "username": "admin", "is_admin": True, "timestamp": time.time()},
            self.alice_token: {"user_id": self.alice["id"], "username": "alice_p0", "is_admin": False, "timestamp": time.time()},
            self.bob_token: {"user_id": self.bob["id"], "username": "bob_p0", "is_admin": False, "timestamp": time.time()},
        }
        self.enterContext(mock.patch.object(self.server, "SESSION_TOKENS", sessions))

        self.db.save_cookie("alice_acc", "unb=1001; cookie2=alice_secret", user_id=self.alice["id"])
        self.db.save_cookie("bob_acc", "unb=2002; cookie2=bob_secret", user_id=self.bob["id"])
        self.db.save_item_basic_info("bob_acc", "item_bob_1", "Bob商品", "10.00")

    def _hdr(self, token: str) -> dict:
        return {"Authorization": f"Bearer {token}"}

    def test_cross_tenant_login_refresh_qr_session_and_idor_endpoints_blocked(self):
        from utils.qr_login import QRLoginSession, qr_login_manager

        # 1) POST /qr-login/refresh-cookies 跨用户越权拦截
        r = self.client.post(
            "/qr-login/refresh-cookies",
            headers=self._hdr(self.alice_token),
            json={"cookie_id": "bob_acc", "qr_cookies": "cookie2=hijack"},
        )
        self.assertEqual(r.status_code, 403)

        # 2) POST /password-login 默认 refresh_mode=False 跨用户覆盖拦截
        r = self.client.post(
            "/password-login",
            headers=self._hdr(self.alice_token),
            json={"account_id": "bob_acc", "account": "13800138000", "password": "pwd"},
        )
        self.assertEqual(r.status_code, 403)
        # DB 层 update_cookie_account_info 传 user_id 时也拒绝跨用户覆盖
        self.assertFalse(
            self.db.update_cookie_account_info("bob_acc", cookie_value="cookie2=evil", user_id=self.alice["id"])
        )
        self.assertEqual(self.db.get_cookie_details("bob_acc")["value"], "unb=2002; cookie2=bob_secret")

        # 3) GET /qr-login/check/{session_id} 归属校验 + 不泄露明文 cookies
        sid = f"qr-{secrets.token_hex(8)}"
        sess = QRLoginSession(sid, user_id=self.bob["id"])
        sess.status = "success"
        sess.unb = "2002"
        sess.cookies = {"cookie2": "bob_qr_secret"}
        qr_login_manager.sessions[sid] = sess
        self.addCleanup(lambda: qr_login_manager.sessions.pop(sid, None))

        # get_session_status 不得回传明文 cookies
        status_payload = qr_login_manager.get_session_status(sid)
        self.assertNotIn("cookies", status_payload)
        self.assertEqual(status_payload["status"], "success")

        # Alice 轮询 Bob 的扫码会话 -> 403
        r = self.client.get(f"/qr-login/check/{sid}", headers=self._hdr(self.alice_token))
        self.assertEqual(r.status_code, 403)

        # 4) QR 冷却接口跨用户拦截
        self.assertEqual(
            self.client.post("/qr-login/reset-cooldown/bob_acc", headers=self._hdr(self.alice_token)).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/qr-login/cooldown-status/bob_acc", headers=self._hdr(self.alice_token)).status_code,
            403,
        )

        # 5) 批量删除商品 & 多规格/多数量开关跨用户拦截
        r = self.client.request(
            "DELETE",
            "/items/batch",
            headers=self._hdr(self.alice_token),
            json={"items": [{"cookie_id": "bob_acc", "item_id": "item_bob_1"}]},
        )
        self.assertEqual(r.status_code, 403)
        self.assertEqual(
            self.client.put(
                "/items/bob_acc/item_bob_1/multi-spec",
                headers=self._hdr(self.alice_token),
                json={"is_multi_spec": True},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.put(
                "/items/bob_acc/item_bob_1/multi-quantity-delivery",
                headers=self._hdr(self.alice_token),
                json={"multi_quantity_delivery": True},
            ).status_code,
            403,
        )

        # 6) 好评模板跨账号篡改/删除拦截（Alice 传自己的 cid 但传 Bob 的 template_id）
        bob_tpl_id = self.db.add_comment_template("bob_acc", "Bob模板", "好评", is_active=True)
        self.assertIsNotNone(bob_tpl_id)
        fake_cm = mock.MagicMock()
        with mock.patch.object(self.server.cookie_manager, "manager", fake_cm):
            self.assertEqual(
                self.client.put(
                    f"/cookies/alice_acc/comment-templates/{bob_tpl_id}",
                    headers=self._hdr(self.alice_token),
                    json={"name": "篡改", "content": "恶意文案"},
                ).status_code,
                404,
            )
            self.assertEqual(
                self.client.delete(
                    f"/cookies/alice_acc/comment-templates/{bob_tpl_id}",
                    headers=self._hdr(self.alice_token),
                ).status_code,
                404,
            )
            # Bob 自己的模板完好无损
            bob_tpls = self.db.get_comment_templates("bob_acc")
            self.assertEqual(len(bob_tpls), 1)
            self.assertEqual(bob_tpls[0]["content"], "好评")

        # 7) 定时擦亮任务跨用户创建拦截
        self.assertEqual(
            self.client.post(
                "/scheduled-tasks",
                headers=self._hdr(self.alice_token),
                json={"account_id": "bob_acc", "run_hour": 9},
            ).status_code,
            403,
        )

        # 8) 全局通知模板修改/重置、系统重载缓存、调试接口收口至管理员
        self.assertEqual(
            self.client.put(
                "/notification-templates/message",
                headers=self._hdr(self.alice_token),
                json={"template": "hacked"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/notification-templates/message/reset",
                headers=self._hdr(self.alice_token),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post("/system/reload-cache", headers=self._hdr(self.alice_token)).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/debug/keywords-table-info", headers=self._hdr(self.alice_token)).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/debug/keywords-table-info", headers=self._hdr(self.admin_token)).status_code,
            200,
        )

        # 9) 图片关键词批量接口拒绝路径穿越与验证截图
        with mock.patch.object(self.server.cookie_manager, "manager", fake_cm):
            bad_kw = self.client.post(
                "/keywords/alice_acc/image-batch",
                headers=self._hdr(self.alice_token),
                json={"image_url": "../../data/xianyu_data.db", "keywords": ["k1"]},
            )
            self.assertEqual(bad_kw.status_code, 400)
            bad_verify = self.client.post(
                "/keywords/alice_acc/image-batch",
                headers=self._hdr(self.alice_token),
                json={"image_url": "/static/uploads/images/face_verify_bob_20261230.jpg", "keywords": ["k2"]},
            )
            self.assertEqual(bad_verify.status_code, 400)

    def test_register_rejects_html_or_script_metacharacters_and_user_card_escapes_output(self):
        self.db.set_system_setting("registration_enabled", "true")

        # 后端 /register 拒绝含 HTML/引号的用户名或邮箱以及过短密码
        bad_username_resp = self.client.post(
            "/register",
            json={
                "username": "<img src=x>",
                "email": "safe_user@example.com",
                "password": "ValidPassword123",
                "verification_code": "123456",
            },
        )
        self.assertEqual(bad_username_resp.status_code, 200)
        self.assertFalse(bad_username_resp.json()["success"])

        bad_email_resp = self.client.post(
            "/register",
            json={
                "username": "valid_user_01",
                "email": "a<b>@example.com",
                "password": "ValidPassword123",
                "verification_code": "123456",
            },
        )
        self.assertEqual(bad_email_resp.status_code, 200)
        self.assertFalse(bad_email_resp.json()["success"])

        short_pwd_resp = self.client.post(
            "/register",
            json={
                "username": "valid_user_02",
                "email": "valid2@example.com",
                "password": "123",
                "verification_code": "123456",
            },
        )
        self.assertEqual(short_pwd_resp.status_code, 200)
        self.assertFalse(short_pwd_resp.json()["success"])

        # 前端 createUserCard 不再使用内联 onclick 且对 username/email 转义
        app_js = (self.repo_root / "static" / "js" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("onclick=\"toggleUserAdmin('${user.id}', '${user.username}'", app_js)
        self.assertNotIn("onclick=\"deleteUser('${user.id}', '${user.username}')\"", app_js)
        self.assertIn("js-toggle-user-admin", app_js)
        self.assertIn("js-delete-user", app_js)

        # 前端 register.html showAlert 使用 textContent/TextNode 而非直接插值 innerHTML
        register_html = (self.repo_root / "static" / "register.html").read_text(encoding="utf-8")
        self.assertNotIn("alertContainer.innerHTML = alertHtml;", register_html)
        self.assertIn("document.createTextNode(String(message || ''))", register_html)

    def test_sensitive_card_sql_and_notification_logs_are_redacted(self):
        # 1) 开启 SQL_LOG 时，update_card 与 _log_sql 均不得泄露卡密正文与 API 密钥
        card_secret = "CARD-SECRET-99887766"
        api_key_secret = "Bearer SUPER_SECRET_API_TOKEN_XYZ"
        card_id = self.db.create_card(
            name="测试卡券",
            card_type="data",
            data_content="initial-line",
            user_id=self.alice["id"],
        )
        self.assertIsNotNone(card_id)

        captured_logs = []

        def _capture_info(msg, *args, **kwargs):
            captured_logs.append(str(msg))

        prev_sql_log = self.db.sql_log_enabled
        prev_sql_level = self.db.sql_log_level
        self.db.sql_log_enabled = True
        self.db.sql_log_level = "INFO"
        try:
            with mock.patch.object(self.db_module.logger, "info", side_effect=_capture_info):
                self.assertTrue(
                    self.db.update_card(
                        card_id=card_id,
                        data_content=card_secret,
                        api_config={"headers": {"Authorization": api_key_secret}},
                        user_id=self.alice["id"],
                    )
                )
        finally:
            self.db.sql_log_enabled = prev_sql_log
            self.db.sql_log_level = prev_sql_level

        joined_db_logs = "\n".join(captured_logs)
        self.assertNotIn(card_secret, joined_db_logs)
        self.assertNotIn(api_key_secret, joined_db_logs)

        # 2) 通知测试接口不得向 INFO 日志打印渠道 secret / bot_token / device_key
        feishu_secret = "FEISHU_HMAC_SECRET_9999"
        self.db.create_notification_channel(
            name="飞书测试通道",
            channel_type="feishu",
            config='{"webhook_url": "", "secret": "' + feishu_secret + '"}',
            user_id=self.alice["id"],
        )
        server_logs = []
        with mock.patch.object(self.server.logger, "info", side_effect=lambda m, *a, **k: server_logs.append(str(m))):
            resp = self.client.post(
                "/notification-templates/test",
                headers=self._hdr(self.alice_token),
                json={"template_type": "message", "template": "hello"},
            )
            self.assertEqual(resp.status_code, 400)
            self.assertIn("未配置webhook_url", resp.text)
        self.assertTrue(server_logs)
        self.assertNotIn(feishu_secret, "\n".join(server_logs))

        # 3) 源码回归：不得再存在 Cookie 前50字符或明文 _m_h5_tk 打印
        xianyu_src = (self.repo_root / "XianyuAutoAsync.py").read_text(encoding="utf-8")
        self.assertNotIn("cookie['value'][:50]", xianyu_src)
        self.assertNotIn("display_value = f\"{cookie_value[:8]}...{cookie_value[-8:]}\"", xianyu_src)
        for rel in ("secure_confirm_decrypted.py", "secure_freeshipping_decrypted.py"):
            content = (self.repo_root / rel).read_text(encoding="utf-8")
            self.assertNotIn('logger.info(f"使用cookies中的_m_h5_tk token: {token}")', content)


if __name__ == "__main__":
    unittest.main()
