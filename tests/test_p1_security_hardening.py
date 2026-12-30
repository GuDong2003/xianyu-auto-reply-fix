"""P1 高危安全加固与依赖 CVE 清理回归测试。"""

from contextlib import ExitStack, chdir
import importlib
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
import unittest
from unittest import mock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from loguru import logger

REPO_ROOT = Path(__file__).resolve().parents[1]


class DependencyBaselineAndDeadDepTests(unittest.TestCase):
    def setUp(self):
        self.repo_root = Path(__file__).resolve().parents[1]

    def test_requirements_raises_cve_floors_and_removes_dead_unmaintained_packages(self):
        req_text = (self.repo_root / "requirements.txt").read_text(encoding="utf-8")
        active = {
            line.split("#", 1)[0].strip()
            for line in req_text.splitlines()
            if line.split("#", 1)[0].strip()
        }
        # 已移除停更死依赖
        for removed in ("PyJWT", "passlib", "PyExecJS"):
            self.assertFalse(
                any(item.lower().startswith(removed.lower()) for item in active),
                f"requirements.txt 不应保留未使用/停更依赖: {removed}",
            )

        # CVE 安全下界到位
        expected_constraints = (
            "fastapi>=0.170.0",
            "starlette>=1.6.0",
            "h11>=0.16.0",
            "requests>=2.32.4",
            "urllib3>=2.7.0,<3",
            "PyYAML>=6.0.5",
            "python-multipart>=0.0.31",
            "lxml>=6.1.1",
            "cryptography>=49.0.0",
        )
        for constraint in expected_constraints:
            self.assertIn(constraint, active, f"requirements.txt 缺少安全下界约束: {constraint}")

    def test_xianyu_utils_is_pure_python_without_execjs(self):
        src = (self.repo_root / "utils" / "xianyu_utils.py").read_text(encoding="utf-8")
        self.assertNotIn("import execjs", src)
        from utils.xianyu_utils import generate_sign, trans_cookies

        self.assertEqual(trans_cookies("a=1; b=2"), {"a": "1", "b": "2"})
        self.assertEqual(len(generate_sign("1700000000000", "tok", "{}")), 32)


class AuthCaptchaAndSessionHardeningTests(unittest.TestCase):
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
            "DB_PATH": str(Path(cls.temp_dir) / "p1-auth-base.db"),
            "SECRET_ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "ADMIN_PASSWORD": "P1TestAdmin!2026",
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

        self.server.captcha_storage.clear()
        self.server.captcha_generate_rate_tracker.clear()
        self.server.verified_captcha_sessions.clear()
        self.server.email_send_cooldown_tracker.clear()
        self.server.email_send_ip_tracker.clear()
        self.server.login_ip_tracker.clear()
        self.server.login_user_tracker.clear()
        self.server.ip_blacklist.clear()

        self.db.set_system_setting("registration_enabled", "true")
        self.db.set_system_setting("login_captcha_enabled", "false")

    def test_send_verification_code_requires_verified_captcha_and_enforces_cooldown(self):
        # 1) 未验证图形码直接发邮件 -> 必须拒绝
        r_bypass = self.client.post(
            "/send-verification-code",
            json={"email": "newuser@example.com", "session_id": "forged-sid", "type": "register"},
        )
        self.assertEqual(r_bypass.status_code, 200)
        self.assertFalse(r_bypass.json()["success"])
        self.assertIn("图形验证码", r_bypass.json()["message"])

        # 2) 先生成并验证图形码 -> 允许发送一次，随后同一 session_id 不可重放且受 60s 冷却限制
        sid = f"sess-{secrets.token_hex(6)}"
        self.assertTrue(self.db.save_captcha(sid, "ABCD"))
        # 输错一次即作废，防止在线爆破
        r_wrong = self.client.post("/verify-captcha", json={"session_id": sid, "captcha_code": "XXXX"})
        self.assertFalse(r_wrong.json()["success"])
        r_after_wrong = self.client.post("/verify-captcha", json={"session_id": sid, "captcha_code": "ABCD"})
        self.assertFalse(r_after_wrong.json()["success"])

        # 重新保存并正确验证
        self.assertTrue(self.db.save_captcha(sid, "WXYZ"))
        r_ok = self.client.post("/verify-captcha", json={"session_id": sid, "captcha_code": "wxyz"})
        self.assertTrue(r_ok.json()["success"])

        with mock.patch.object(self.db, "send_verification_email", return_value=True):
            r_sent = self.client.post(
                "/send-verification-code",
                json={"email": "newuser@example.com", "session_id": sid, "type": "register"},
            )
            self.assertTrue(r_sent.json()["success"])

            # 重放同一 session_id 必须拒绝
            r_replay = self.client.post(
                "/send-verification-code",
                json={"email": "other@example.com", "session_id": sid, "type": "register"},
            )
            self.assertFalse(r_replay.json()["success"])

            # 新图形码对同一邮箱在 60s 冷却期内也必须拦截
            sid2 = f"sess-{secrets.token_hex(6)}"
            self.assertTrue(self.db.save_captcha(sid2, "QWER"))
            self.assertTrue(self.client.post("/verify-captcha", json={"session_id": sid2, "captcha_code": "QWER"}).json()["success"])
            r_cool = self.client.post(
                "/send-verification-code",
                json={"email": "newuser@example.com", "session_id": sid2, "type": "register"},
            )
            self.assertFalse(r_cool.json()["success"])
            self.assertIn("秒后", r_cool.json()["message"])

    def test_untrusted_x_forwarded_for_cannot_bypass_rate_limit(self):
        with (
            mock.patch.dict(os.environ, {"TRUSTED_PROXIES": "127.0.0.1,::1"}, clear=False),
            mock.patch.object(self.server, "CAPTCHA_GENERATE_MAX_REQUESTS_PER_IP", 2),
            mock.patch.object(self.server, "CAPTCHA_GENERATE_WINDOW_SECONDS", 60),
        ):
            # TestClient 的直连 peer 是 'testclient'，不在默认 TRUSTED_PROXIES 中，轮换伪造 XFF 仍命中同一桶
            for idx in range(2):
                r = self.client.get("/captcha/generate", headers={"X-Forwarded-For": f"198.51.100.{idx + 1}"})
                self.assertEqual(r.status_code, 200)
            r3 = self.client.get("/captcha/generate", headers={"X-Forwarded-For": "198.51.100.99"})
            self.assertEqual(r3.status_code, 429)

    def test_email_code_lockout_disabled_user_block_and_session_revocation(self):
        # 1) 邮箱验证码连续错 5 次后自动作废，即使第 6 次输对也失败
        self.assertTrue(self.db.save_verification_code("brute@example.com", "654321", "register"))
        for _ in range(5):
            self.assertFalse(self.db.verify_email_code("brute@example.com", "000000", "register"))
        self.assertFalse(self.db.verify_email_code("brute@example.com", "654321", "register"))

        # 2) 被禁用的用户无法通过邮箱验证码登录
        self.assertTrue(self.db.create_user("disabled_u", "disabled_u@example.com", "Pass123456"))
        disabled_user = self.db.get_user_by_username("disabled_u")
        with self.db.lock:
            self.db.conn.execute("UPDATE users SET is_active = 0 WHERE id = ?", (disabled_user["id"],))
            self.db.conn.commit()
        self.assertTrue(self.db.save_verification_code("disabled_u@example.com", "112233", "login"))
        r_disabled = self.client.post(
            "/login",
            json={"email": "disabled_u@example.com", "verification_code": "112233"},
        )
        self.assertEqual(r_disabled.status_code, 200)
        self.assertFalse(r_disabled.json()["success"])
        self.assertIn("禁用", r_disabled.json()["message"])

        # 3) 管理员改密 / 降权 / 删除用户立即吊销会话
        self.assertTrue(self.db.create_user("sub_admin", "sub_admin@example.com", "SubAdmin123!"))
        sub_admin = self.db.get_user_by_username("sub_admin")
        self.assertTrue(self.db.update_user_admin_status(sub_admin["id"], True))
        main_admin = self.db.get_user_by_username("admin")

        sessions = {}
        self.enterContext(mock.patch.object(self.server, "SESSION_TOKENS", sessions))
        sub_tok = secrets.token_urlsafe(32)
        main_tok = secrets.token_urlsafe(32)
        sessions[sub_tok] = {
            "user_id": sub_admin["id"],
            "username": "sub_admin",
            "is_admin": True,
            "db_backed": True,
            "timestamp": time.time(),
        }
        sessions[main_tok] = {
            "user_id": main_admin["id"],
            "username": "admin",
            "is_admin": True,
            "db_backed": True,
            "timestamp": time.time(),
        }

        # sub_admin 修改自己的密码（不再硬编码 'admin' 且拒绝过短密码）
        r_short = self.client.post(
            "/change-admin-password",
            headers={"Authorization": f"Bearer {sub_tok}"},
            json={"current_password": "SubAdmin123!", "new_password": "123"},
        )
        self.assertFalse(r_short.json()["success"])

        r_chg = self.client.post(
            "/change-admin-password",
            headers={"Authorization": f"Bearer {sub_tok}"},
            json={"current_password": "SubAdmin123!", "new_password": "NewSubAdmin456!"},
        )
        self.assertTrue(r_chg.json()["success"])
        self.assertTrue(self.db.verify_user_password("sub_admin", "NewSubAdmin456!"))
        # 改密后旧会话立即失效
        self.assertEqual(
            self.client.get("/admin/users", headers={"Authorization": f"Bearer {sub_tok}"}).status_code,
            401,
        )

        # 重新签发会话给 sub_admin，随后被主管理员降权 -> 立即失效
        sub_tok2 = secrets.token_urlsafe(32)
        sessions[sub_tok2] = {
            "user_id": sub_admin["id"],
            "username": "sub_admin",
            "is_admin": True,
            "db_backed": True,
            "timestamp": time.time(),
        }
        r_demote = self.client.put(
            f"/admin/users/{sub_admin['id']}/admin-status?is_admin=false",
            headers={"Authorization": f"Bearer {main_tok}"},
        )
        self.assertEqual(r_demote.status_code, 200)
        self.assertEqual(
            self.client.get("/admin/users", headers={"Authorization": f"Bearer {sub_tok2}"}).status_code,
            401,
        )


class OutboundSSRFAndPlaceholderHardeningTests(unittest.TestCase):
    """验证第 2.3 步：统一出站 SSRF 防护、单轮占位符防二次展开与远程滑块接口加固。"""

    def test_outbound_guard_blocks_internal_loopback_metadata_and_obfuscated_ips(self):
        from utils.outbound_guard import (
            OutboundURLBlockedError,
            SLIDER_ALLOWED_DOMAINS,
            validate_outbound_host,
            validate_outbound_url,
        )

        blocked_urls = [
            "http://127.0.0.1:8090/health",
            "http://localhost:8090/health",
            "http://[::1]:8090/health",
            "http://[::ffff:127.0.0.1]:8090/health",
            "http://0.0.0.0:8090/",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/internal",
            "http://172.16.0.1/internal",
            "http://192.168.1.1/admin",
            "http://100.64.0.1/cgnat",
            "http://198.18.5.240/direct-fake-ip",
            "http://2130706433/",
            "http://0x7f000001/",
            "http://127.1/",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://redis:6379/",
            "http://service.local/api",
            "file:///etc/passwd",
            "gopher://127.0.0.1:6379/_INFO",
            "https://api.example.com/path\r\nX-Injected: 1",
        ]
        with mock.patch.dict(os.environ, {"ALLOW_INTERNAL_OUTBOUND_HOSTS": ""}, clear=False):
            for bad_url in blocked_urls:
                with self.subTest(url=bad_url):
                    with self.assertRaises(OutboundURLBlockedError):
                        validate_outbound_url(bad_url)

            # DNS 解析返回内网/回环 IP 时也必须拦截
            with mock.patch(
                "utils.outbound_guard.socket.getaddrinfo",
                return_value=[(2, 1, 6, "", ("169.254.169.254", 80))],
            ):
                with self.assertRaises(OutboundURLBlockedError):
                    validate_outbound_url("https://rebind.example.com/hook")

            # 公网解析结果与代理 TUN Fake-IP（198.18.0.0/15）允许通过
            with mock.patch(
                "utils.outbound_guard.socket.getaddrinfo",
                return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
            ):
                self.assertEqual(
                    validate_outbound_url("https://api.example.com/v1/chat"),
                    "https://api.example.com/v1/chat",
                )
            with mock.patch(
                "utils.outbound_guard.socket.getaddrinfo",
                return_value=[(2, 1, 6, "", ("198.18.5.240", 443))],
            ):
                self.assertEqual(
                    validate_outbound_url("https://openrouter.ai/api/v1/chat/completions"),
                    "https://openrouter.ai/api/v1/chat/completions",
                )

            # 域名白名单严格生效（不受内网白名单绕过）
            with self.assertRaises(OutboundURLBlockedError):
                validate_outbound_url(
                    "https://evil.example.com/punish",
                    allowed_domains=SLIDER_ALLOWED_DOMAINS,
                )

            # SMTP 主机校验同样拦截回环/元数据地址
            with self.assertRaises(OutboundURLBlockedError):
                validate_outbound_host("127.0.0.1", 25)

        # 显式 ALLOW_INTERNAL_OUTBOUND_HOSTS 按主机/端口/CIDR 精确放行
        with mock.patch.dict(
            os.environ,
            {"ALLOW_INTERNAL_OUTBOUND_HOSTS": "127.0.0.1:11434,10.20.0.0/16"},
            clear=False,
        ):
            self.assertEqual(
                validate_outbound_url("http://127.0.0.1:11434/v1/models"),
                "http://127.0.0.1:11434/v1/models",
            )
            with self.assertRaises(OutboundURLBlockedError):
                validate_outbound_url("http://127.0.0.1:8090/admin")
            self.assertEqual(
                validate_outbound_url("http://10.20.1.5:8080/hook"),
                "http://10.20.1.5:8080/hook",
            )
            with self.assertRaises(OutboundURLBlockedError):
                validate_outbound_url("http://10.21.1.5:8080/hook")

    def test_single_pass_placeholder_blocks_second_order_delivery_token_leak(self):
        from utils.external_delivery import render_controlled_placeholders
        from utils.notification_dispatcher import format_notification_template

        mapping = {
            "buyer_id": "{delivery_token}",
            "spec_value": "prefix-{delivery_token}-suffix",
            "order_id": "ORD-1001",
            "delivery_token": "SECRET_ONE_TIME_TOKEN_999",
        }
        rendered, replaced = render_controlled_placeholders(
            {
                "buyer": "{buyer_id}",
                "spec": "{spec_value}",
                "order": "{order_id}",
            },
            mapping,
        )
        self.assertEqual(rendered["buyer"], "{delivery_token}")
        self.assertEqual(rendered["spec"], "prefix-{delivery_token}-suffix")
        self.assertEqual(rendered["order"], "ORD-1001")
        self.assertNotIn("SECRET_ONE_TIME_TOKEN_999", str(rendered))
        self.assertNotIn("delivery_token", replaced)

        # 显式模板中出现 {delivery_token} 时仍可正常替换
        header_rendered, header_keys = render_controlled_placeholders(
            {"Authorization": "Bearer {delivery_token}"},
            mapping,
        )
        self.assertEqual(header_rendered["Authorization"], "Bearer SECRET_ONE_TIME_TOKEN_999")
        self.assertEqual(header_keys, ["delivery_token"])

        # 通知模板同样单轮替换，买家消息中的 {account_id} 不得二次展开
        notif = format_notification_template(
            "消息: {message} | 账号: {account_id}",
            message="测试 {account_id} 注入",
            account_id="real_acc_777",
        )
        self.assertEqual(notif, "消息: 测试 {account_id} 注入 | 账号: real_acc_777")

    def test_ai_engine_and_notification_dispatcher_and_api_card_block_ssrf(self):
        import asyncio
        import ai_reply_engine
        from utils.notification_dispatcher import send_channel_notification

        engine = ai_reply_engine.AIReplyEngine()

        with mock.patch.dict(os.environ, {"ALLOW_INTERNAL_OUTBOUND_HOSTS": ""}, clear=False):
            # AI 引擎阻断云元数据与宿主机其他端口
            with mock.patch("ai_reply_engine.requests.post") as post_mock:
                with self.assertRaises(ai_reply_engine.AIReplyGenerationError):
                    engine._post_json(
                        "OpenAI API",
                        "http://169.254.169.254/latest/meta-data/",
                        {},
                        {},
                        {"api_type": "openai"},
                    )
                with self.assertRaises(ai_reply_engine.AIReplyGenerationError):
                    engine._post_json(
                        "Ollama API",
                        "http://127.0.0.1:8090/health",
                        {},
                        {},
                        {"api_type": "ollama"},
                    )
                post_mock.assert_not_called()

            # Gemini model_name 与 DashScope app_id 路径注入拦截
            with mock.patch("ai_reply_engine.requests.post") as post_mock:
                with self.assertRaises(ai_reply_engine.AIReplyGenerationError):
                    engine._call_gemini_api(
                        {"api_key": "k", "model_name": "../../admin?x=1"},
                        [{"role": "user", "content": "hi"}],
                    )
                with self.assertRaises(ai_reply_engine.AIReplyGenerationError):
                    engine._call_dashscope_api(
                        {"api_key": "k", "base_url": "https://dashscope.aliyuncs.com/api/v1/apps/bad?x=1/completion"},
                        [{"role": "user", "content": "hi"}],
                    )
                post_mock.assert_not_called()

            # 通知分发器对内网 Webhook / Bark / Feishu / SMTP / 非法 Telegram token 均拦截
            async def _check_notifications():
                with mock.patch("utils.notification_dispatcher.aiohttp.ClientSession") as sess_mock:
                    self.assertFalse(
                        await send_channel_notification(
                            "webhook",
                            {"webhook_url": "http://169.254.169.254/latest/meta-data/"},
                            "hello",
                        )
                    )
                    self.assertFalse(
                        await send_channel_notification(
                            "feishu",
                            {"webhook_url": "http://127.0.0.1:8090/hook"},
                            "hello",
                        )
                    )
                    self.assertFalse(
                        await send_channel_notification(
                            "bark",
                            {"server_url": "http://10.0.0.1:8080", "device_key": "dev"},
                            "hello",
                        )
                    )
                    self.assertFalse(
                        await send_channel_notification(
                            "telegram",
                            {"bot_token": "../../evil@127.0.0.1", "chat_id": "1"},
                            "hello",
                        )
                    )
                    sess_mock.assert_not_called()

                self.assertFalse(
                    await send_channel_notification(
                        "email",
                        {
                            "smtp_server": "127.0.0.1",
                            "smtp_port": 25,
                            "email_user": "a@example.com",
                            "email_password": "secret",
                            "recipient_email": "b@example.com",
                        },
                        "hello",
                    )
                )

            asyncio.run(_check_notifications())

            # API 卡券外发同样拦截 SSRF 并返回 API_URL_BLOCKED
            import XianyuAutoAsync

            live = object.__new__(XianyuAutoAsync.XianyuLive)
            live.cookie_id = "acc_ssrf"
            with mock.patch("aiohttp.ClientSession") as card_sess_mock:
                res = asyncio.run(
                    live._fetch_api_card_result(
                        {
                            "id": 99,
                            "card_name": "ssrf-card",
                            "api_config": {
                                "url": "http://169.254.169.254/latest/meta-data/",
                                "method": "GET",
                            },
                        }
                    )
                )
                self.assertEqual(res.get("outcome"), "failed")
                self.assertEqual(res.get("error_code"), "API_URL_BLOCKED")
                card_sess_mock.assert_not_called()

    def test_remote_slider_solve_hardening(self):
        import asyncio
        from types import SimpleNamespace
        import api_captcha_remote

        req_bad_host = api_captcha_remote.SliderSolveRequest(
            secret_key="slider-secret",
            url="http://169.254.169.254/latest/meta-data/",
            account_id="acc1",
        )
        req_evil_domain = api_captcha_remote.SliderSolveRequest(
            secret_key="slider-secret",
            url="https://evil.example.com/punish",
            account_id="acc1",
        )
        req_bad_acc = api_captcha_remote.SliderSolveRequest(
            secret_key="slider-secret",
            url="https://www.goofish.com/punish",
            account_id="../../etc/passwd",
        )
        req_valid = api_captcha_remote.SliderSolveRequest(
            secret_key="slider-secret",
            url="https://www.goofish.com/punish",
            account_id="acc_ok_1",
            show_browser=True,
        )

        with mock.patch.dict(
            os.environ,
            {
                "XY_SLIDER_REMOTE_SECRET": "slider-secret",
                "XY_SLIDER_REMOTE_ALLOW_HEADFUL": "",
                "ALLOW_INTERNAL_OUTBOUND_HOSTS": "",
            },
            clear=False,
        ), mock.patch(
            "utils.outbound_guard.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("47.246.23.1", 443))],
        ):
            r1 = asyncio.run(api_captcha_remote.slider_solve(req_bad_host))
            self.assertFalse(r1["success"])
            r2 = asyncio.run(api_captcha_remote.slider_solve(req_evil_domain))
            self.assertFalse(r2["success"])
            r3 = asyncio.run(api_captcha_remote.slider_solve(req_bad_acc))
            self.assertFalse(r3["success"])
            self.assertIn("account_id", r3["message"])

            # show_browser=True 在未显式允许时仍强制 headless=True，且异常不回传内部细节
            captured_headless = []

            class _FakeSlider:
                def __init__(self, user_id, enable_learning=True, headless=True):
                    captured_headless.append(headless)

            async def _fake_run(*args, **kwargs):
                return SimpleNamespace(success=True, message="ok", engine="playwright", cookies={"a": "1"}, x5_cookies={})

            async def _boom_run(*args, **kwargs):
                raise RuntimeError("INTERNAL_SECRET_TRACEBACK_999")

            with mock.patch("utils.xianyu_slider_stealth.XianyuSliderStealth", _FakeSlider), mock.patch(
                "utils.slider_orchestrator.run_slider_async_with_fallback", _fake_run
            ):
                r4 = asyncio.run(api_captcha_remote.slider_solve(req_valid))
                self.assertTrue(r4["success"])
                self.assertEqual(captured_headless, [True])

            with mock.patch("utils.xianyu_slider_stealth.XianyuSliderStealth", _FakeSlider), mock.patch(
                "utils.slider_orchestrator.run_slider_async_with_fallback", _boom_run
            ):
                r5 = asyncio.run(api_captcha_remote.slider_solve(req_valid))
                self.assertFalse(r5["success"])
                self.assertNotIn("INTERNAL_SECRET_TRACEBACK_999", r5["message"])


class AccountIdAndWindowsCommandHardeningTests(unittest.TestCase):
    """验证第 2.4 步：账号 ID 校验、glob 通配符转义与 Windows 命令注入/全局 taskkill 移除。"""

    def test_account_id_validation_and_filename_sanitization(self):
        from utils.security_helpers import is_safe_account_id, sanitize_account_id_for_filename

        for valid_id in ("acc_1", "221234567890", "shop-01.main", "主号_01"):
            with self.subTest(valid_id=valid_id):
                self.assertTrue(is_safe_account_id(valid_id, allow_cjk=True))
                self.assertEqual(sanitize_account_id_for_filename(valid_id), valid_id)

        self.assertFalse(is_safe_account_id("主号_01", allow_cjk=False))

        for bad_id in (
            "",
            ".",
            "..",
            "../victim",
            "a/../b",
            "a\\b",
            "acc*",
            "acc?",
            "acc[0]",
            "acc 1",
            "<script>",
            "a" * 65,
        ):
            with self.subTest(bad_id=bad_id):
                self.assertFalse(is_safe_account_id(bad_id, allow_cjk=True))
                sanitized = sanitize_account_id_for_filename(bad_id)
                self.assertNotIn("..", sanitized)
                self.assertNotIn("/", sanitized)
                self.assertNotIn("\\", sanitized)
                self.assertNotIn("*", sanitized)
                self.assertNotIn("?", sanitized)

    def test_cookies_and_face_verify_screenshot_endpoints_reject_traversal_and_wildcards(self):
        with ExitStack() as stack:
            cache_tmp = REPO_ROOT / ".agent-cache" / "test"
            cache_tmp.mkdir(parents=True, exist_ok=True)
            temp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=str(cache_tmp))))
            stack.enter_context(mock.patch.object(sys, "path", [str(REPO_ROOT), *sys.path]))
            stack.enter_context(chdir(temp_dir))
            stack.enter_context(
                mock.patch.dict(
                    os.environ,
                    {
                        "DB_PATH": str(temp_dir / "p1-step24.db"),
                        "SECRET_ENCRYPTION_KEY": Fernet.generate_key().decode(),
                        "SQL_LOG_ENABLED": "false",
                    },
                    clear=False,
                )
            )
            stack.enter_context(mock.patch("file_log_collector.setup_file_logging"))
            stack.enter_context(mock.patch("utils.node_runtime.configure_playwright_node"))

            db_module = importlib.import_module("db_manager")
            server = importlib.import_module("reply_server")
            cm_module = importlib.import_module("cookie_manager")

            db = db_module.DBManager(str(temp_dir / "p1-step24.db"))
            stack.callback(db.close)
            stack.enter_context(mock.patch.object(db_module, "db_manager", db))
            stack.enter_context(mock.patch.object(server, "db_manager", db))
            fake_mgr = mock.MagicMock()
            stack.enter_context(mock.patch.object(cm_module, "manager", fake_mgr))
            stack.enter_context(mock.patch.object(server, "static_dir", str(temp_dir / "static")))

            db.create_user("alice24", "alice24@example.invalid", "AlicePass123!")
            alice = db.get_user_by_username("alice24")
            tok = secrets.token_urlsafe(24)
            server.SESSION_TOKENS[tok] = {
                "username": alice["username"],
                "user_id": alice["id"],
                "is_admin": False,
                "db_backed": True,
                "timestamp": time.time(),
            }
            stack.callback(server.SESSION_TOKENS.pop, tok, None)

            client = TestClient(server.app)
            stack.callback(client.close)
            headers = {"Authorization": f"Bearer {tok}"}

            # 非法账号 ID 建号被拒
            for bad_cid in ("../escape", "acc*", "acc?1", "a/b", "acc[0]"):
                r = client.post("/cookies", json={"id": bad_cid, "value": "unb=1"}, headers=headers)
                self.assertEqual(r.status_code, 400, f"bad_cid={bad_cid} should be rejected")

            # 合法账号建号放行
            r_ok = client.post("/cookies", json={"id": "acc_valid_24", "value": "unb=100"}, headers=headers)
            self.assertEqual(r_ok.status_code, 200)

            # 截图目录内放置本人与他人的截图，验证通配符参数被 400 拦截、不误删他人截图
            img_dir = temp_dir / "static" / "uploads" / "images"
            img_dir.mkdir(parents=True, exist_ok=True)
            victim_shot = img_dir / "face_verify_victim_acc_20261230_100000.jpg"
            own_shot_jpg = img_dir / "face_verify_acc_valid_24_20261230_100001.jpg"
            own_shot_png = img_dir / "face_verify_acc_valid_24_20261230_100002.png"
            victim_shot.write_bytes(b"victim")
            own_shot_jpg.write_bytes(b"own1")
            own_shot_png.write_bytes(b"own2")

            self.assertEqual(
                client.get("/face-verification/screenshot/acc*", headers=headers).status_code,
                400,
            )
            self.assertEqual(
                client.delete("/face-verification/screenshot/*", headers=headers).status_code,
                400,
            )
            self.assertTrue(victim_shot.exists())

            # 删除本人合法账号截图时仅删本人 .jpg 与 .png，不影响他人截图
            r_del = client.delete("/face-verification/screenshot/acc_valid_24", headers=headers)
            self.assertEqual(r_del.status_code, 200)
            self.assertEqual(r_del.json().get("deleted_count"), 2)
            self.assertFalse(own_shot_jpg.exists())
            self.assertFalse(own_shot_png.exists())
            self.assertTrue(victim_shot.exists())

    def test_slider_stealth_removes_powershell_wmic_and_global_taskkill(self):
        source = (REPO_ROOT / "utils" / "xianyu_slider_stealth.py").read_text(encoding="utf-8")
        self.assertNotIn('"powershell"', source)
        self.assertNotIn("'powershell'", source)
        self.assertNotIn('"wmic"', source)
        self.assertNotIn("'wmic'", source)
        self.assertNotIn("['taskkill', '/F', '/IM', 'chrome.exe']", source)

        from utils.xianyu_slider_stealth import XianyuSliderStealth

        slider = object.__new__(XianyuSliderStealth)
        slider.pure_user_id = "../../evil*acc"
        safe_uid = slider._fs_user_id()
        self.assertNotIn("..", safe_uid)
        self.assertNotIn("/", safe_uid)
        self.assertNotIn("*", safe_uid)

        # 模拟 Windows 平台调用 _read_local_browser_version，验证仅走原生 PE API，不触发 powershell/cmd
        with tempfile.TemporaryDirectory(dir=str(REPO_ROOT / ".agent-cache" / "test")) as tmp:
            fake_exe = Path(tmp) / "chrome'; calc.exe & whoami.exe"
            fake_exe.write_bytes(b"MZ")
            with mock.patch("utils.xianyu_slider_stealth.os.name", "nt"), mock.patch.object(
                XianyuSliderStealth, "_read_windows_pe_version", return_value="131.0.6778.86"
            ) as pe_mock, mock.patch("utils.xianyu_slider_stealth.subprocess.check_output") as sub_mock:
                ver = slider._read_local_browser_version(str(fake_exe))
                self.assertEqual(ver, "131.0.6778.86")
                pe_mock.assert_called_once_with(str(fake_exe))
                sub_mock.assert_not_called()


class SmtpTlsAndUserDeleteCascadeTests(unittest.TestCase):
    """验证第 2.5 步：SMTP 证书严格校验、线程卸载及删用户全量级联清理。"""

    def test_smtp_uses_strict_ssl_context_timeout_and_to_thread(self):
        import asyncio
        import ssl
        from db_manager import DBManager
        from utils.notification_dispatcher import _send_email_notification

        cache_tmp = REPO_ROOT / ".agent-cache" / "test"
        cache_tmp.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=str(cache_tmp)) as tmp:
            with mock.patch.dict(
                os.environ,
                {
                    "SECRET_ENCRYPTION_KEY": Fernet.generate_key().decode(),
                    "SQL_LOG_ENABLED": "false",
                },
                clear=False,
            ):
                db = DBManager(str(Path(tmp) / "smtp-test.db"))
            try:
                fake_server = mock.MagicMock()
                with mock.patch(
                    "utils.outbound_guard.socket.getaddrinfo",
                    return_value=[(2, 1, 6, "", ("93.184.216.34", 587))],
                ), mock.patch("smtplib.SMTP", return_value=fake_server) as smtp_cls, mock.patch(
                    "asyncio.to_thread", wraps=asyncio.to_thread
                ) as to_thread_spy:
                    ok = asyncio.run(
                        db._send_email_via_smtp(
                            "to@example.com",
                            "subj",
                            "body",
                            "smtp.example.com",
                            587,
                            "user@example.com",
                            "pass123",
                            "user@example.com",
                            True,
                            False,
                        )
                    )
                    self.assertTrue(ok)
                    to_thread_spy.assert_called_once()
                    self.assertEqual(smtp_cls.call_args.kwargs.get("timeout"), 30)
                    starttls_ctx = fake_server.starttls.call_args.kwargs.get("context")
                    self.assertIsInstance(starttls_ctx, ssl.SSLContext)
                    self.assertTrue(starttls_ctx.check_hostname)
                    self.assertEqual(starttls_ctx.verify_mode, ssl.CERT_REQUIRED)

                fake_ssl_server = mock.MagicMock()
                with mock.patch(
                    "utils.outbound_guard.socket.getaddrinfo",
                    return_value=[(2, 1, 6, "", ("93.184.216.34", 465))],
                ), mock.patch("smtplib.SMTP_SSL", return_value=fake_ssl_server) as ssl_cls:
                    ok2 = asyncio.run(
                        _send_email_notification(
                            {
                                "smtp_server": "smtp.example.com",
                                "smtp_port": 465,
                                "email_user": "user@example.com",
                                "email_password": "pass",
                                "recipient_email": "to@example.com",
                            },
                            "hello",
                            title="test",
                        )
                    )
                    self.assertTrue(ok2)
                    self.assertEqual(ssl_cls.call_args.kwargs.get("timeout"), 30)
                    ssl_ctx = ssl_cls.call_args.kwargs.get("context")
                    self.assertIsInstance(ssl_ctx, ssl.SSLContext)
                    self.assertTrue(ssl_ctx.check_hostname)
            finally:
                db.close()

    def test_delete_user_and_data_cleans_all_dependent_tables_without_touching_other_users(self):
        from db_manager import DBManager

        cache_tmp = REPO_ROOT / ".agent-cache" / "test"
        cache_tmp.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=str(cache_tmp)) as tmp:
            with mock.patch.dict(
                os.environ,
                {
                    "SECRET_ENCRYPTION_KEY": Fernet.generate_key().decode(),
                    "SQL_LOG_ENABLED": "false",
                },
                clear=False,
            ):
                db = DBManager(str(Path(tmp) / "cascade-test.db"))
            try:
                self.assertTrue(db.create_user("alice_del", "alice_del@example.invalid", "AlicePass123!"))
                self.assertTrue(db.create_user("bob_keep", "bob_keep@example.invalid", "BobPass123!"))
                alice = db.get_user_by_username("alice_del")
                bob = db.get_user_by_username("bob_keep")
                alice_id, bob_id = alice["id"], bob["id"]

                db.save_cookie("alice_c1", "unb=1001", alice_id)
                db.save_cookie("bob_c1", "unb=2001", bob_id)

                cur = db.conn.cursor()
                # 为 Alice 与 Bob 分别写入多种 cookie/card/user 关联数据
                for uid, cid, email in (
                    (alice_id, "alice_c1", "alice_del@example.invalid"),
                    (bob_id, "bob_c1", "bob_keep@example.invalid"),
                ):
                    cur.execute("INSERT INTO keywords (cookie_id, keyword, reply) VALUES (?, 'hi', 'hello')", (cid,))
                    cur.execute("INSERT INTO default_replies (cookie_id, enabled, reply_content) VALUES (?, 1, 'ok')", (cid,))
                    cur.execute("INSERT INTO ai_reply_settings (cookie_id, ai_enabled, api_key) VALUES (?, 1, 'sk-test')", (cid,))
                    cur.execute(
                        "INSERT INTO ai_conversations (cookie_id, chat_id, user_id, item_id, role, content) VALUES (?, 'chat1', 'buyer1', 'item1', 'user', 'hi')",
                        (cid,),
                    )
                    cur.execute("INSERT INTO orders (order_id, cookie_id, item_id) VALUES (?, ?, 'item1')", (f"ord_{cid}", cid))
                    cur.execute("INSERT INTO item_info (cookie_id, item_id, item_title) VALUES (?, 'item1', 'title')", (cid,))
                    cur.execute("INSERT INTO cookie_status (cookie_id, enabled) VALUES (?, 1)", (cid,))
                    cur.execute(
                        "INSERT INTO chat_messages (cookie_id, chat_id, sender_id, content) VALUES (?, 'chat1', 'buyer1', 'msg')",
                        (cid,),
                    )
                    cur.execute(
                        "INSERT INTO risk_control_logs (cookie_id, event_type, error_message) VALUES (?, 'slider', 'err')",
                        (cid,),
                    )
                    cur.execute(
                        "INSERT INTO comment_templates (cookie_id, name, content) VALUES (?, 'tpl', 'good')",
                        (cid,),
                    )
                    cur.execute(
                        "INSERT INTO ai_config_presets (user_id, preset_name, model_name, api_key) VALUES (?, 'p1', 'gpt-4o', 'sk-p')",
                        (uid,),
                    )
                    cur.execute(
                        "INSERT INTO xy_personal_blacklist (user_id, cookie_id, buyer_id) VALUES (?, ?, 'bad_buyer')",
                        (uid, cid),
                    )
                    cur.execute(
                        "INSERT INTO xy_platform_blacklist (user_id, buyer_id) VALUES (?, 'plat_bad')",
                        (uid,),
                    )
                    cur.execute(
                        "INSERT INTO xy_message_filter_rules (user_id, cookie_id, name, patterns) VALUES (?, ?, 'r1', 'spam')",
                        (uid, cid),
                    )
                    cur.execute(
                        "INSERT INTO cards (user_id, name, type, text_content) VALUES (?, 'card1', 'text', 'abc')",
                        (uid,),
                    )
                    card_id = cur.lastrowid
                    cur.execute(
                        "INSERT INTO delivery_rules (user_id, keyword, card_id) VALUES (?, 'k1', ?)",
                        (uid, card_id),
                    )
                    cur.execute(
                        "INSERT INTO notification_channels (user_id, name, type, config) VALUES (?, 'ch1', 'webhook', '{}')",
                        (uid,),
                    )
                    cur.execute(
                        "INSERT INTO email_verifications (email, code, expires_at) VALUES (?, '123456', '2099-01-01 00:00:00')",
                        (email,),
                    )
                db.conn.commit()

                self.assertTrue(db.delete_user_and_data(alice_id))

                # 验证 Alice 及其全部子表记录均已清空
                self.assertIsNone(db.get_user_by_id(alice_id))
                for tbl in (
                    "keywords",
                    "default_replies",
                    "ai_reply_settings",
                    "ai_conversations",
                    "orders",
                    "item_info",
                    "cookie_status",
                    "chat_messages",
                    "risk_control_logs",
                    "comment_templates",
                    "xy_personal_blacklist",
                    "xy_message_filter_rules",
                ):
                    cur.execute(f"SELECT COUNT(*) FROM {tbl} WHERE cookie_id = ?", ("alice_c1",))
                    self.assertEqual(cur.fetchone()[0], 0, f"{tbl} 仍残留已删除用户的 cookie 记录")

                for tbl in (
                    "ai_config_presets",
                    "xy_platform_blacklist",
                    "cards",
                    "delivery_rules",
                    "notification_channels",
                    "cookies",
                ):
                    cur.execute(f"SELECT COUNT(*) FROM {tbl} WHERE user_id = ?", (alice_id,))
                    self.assertEqual(cur.fetchone()[0], 0, f"{tbl} 仍残留已删除用户的 user_id 记录")

                cur.execute("SELECT COUNT(*) FROM email_verifications WHERE email = ?", ("alice_del@example.invalid",))
                self.assertEqual(cur.fetchone()[0], 0)

                # 验证 Bob 的全部数据完好无损
                self.assertIsNotNone(db.get_user_by_id(bob_id))
                for tbl in ("keywords", "default_replies", "ai_reply_settings", "ai_conversations", "orders", "item_info"):
                    cur.execute(f"SELECT COUNT(*) FROM {tbl} WHERE cookie_id = ?", ("bob_c1",))
                    self.assertEqual(cur.fetchone()[0], 1, f"{tbl} 中未删除用户 Bob 的数据被误删")
                for tbl in ("cards", "delivery_rules", "notification_channels", "cookies", "ai_config_presets"):
                    cur.execute(f"SELECT COUNT(*) FROM {tbl} WHERE user_id = ?", (bob_id,))
                    self.assertEqual(cur.fetchone()[0], 1, f"{tbl} 中未删除用户 Bob 的数据被误删")
            finally:
                db.close()


class SecretAtRestEncryptionTests(unittest.TestCase):
    """验证第 2.6 步：密钥文件原子 0o600 创建及 5 类应用敏感凭据落库加密与静默迁移。"""

    def test_secret_key_file_created_with_0600_and_all_secret_fields_encrypted_at_rest(self):
        import json
        import stat
        from db_manager import DBManager

        cache_tmp = REPO_ROOT / ".agent-cache" / "test"
        cache_tmp.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=str(cache_tmp)) as tmp:
            db_path = Path(tmp) / "secrets.db"
            key_path = Path(tmp) / ".secret_encryption.key"

            # 未设 SECRET_ENCRYPTION_KEY 时自动原子创建 0o600 密钥文件
            with mock.patch.dict(
                os.environ,
                {"SECRET_ENCRYPTION_KEY": "", "SQL_LOG_ENABLED": "false"},
                clear=False,
            ):
                db = DBManager(str(db_path))
                try:
                    self.assertTrue(key_path.exists())
                    if os.name != "nt":
                        self.assertEqual(stat.S_IMODE(os.stat(key_path).st_mode), 0o600)

                    db.create_user("enc_user", "enc@example.invalid", "EncPass123!")
                    uid = db.get_user_by_username("enc_user")["id"]
                    db.save_cookie("enc_c1", "unb=9001", uid)

                    # 1. ai_reply_settings.api_key
                    db.save_ai_reply_settings("enc_c1", {"ai_enabled": True, "api_key": "sk-ai-secret-001"})
                    # 2. ai_config_presets.api_key
                    db.save_ai_config_preset(uid, "preset1", "gpt-4o", api_key="sk-preset-secret-002")
                    # 3. system_settings 敏感凭据
                    db.set_system_setting("smtp_password", "smtp-auth-secret-003")
                    db.set_system_setting("qq_reply_secret_key", "qq-secret-004")
                    # 4. notification_channels.config
                    ch_id = db.create_notification_channel(
                        "mail_and_hook",
                        "webhook",
                        json.dumps({
                            "webhook_url": "https://hooks.example.invalid/notify",
                            "secret": "feishu-sign-secret-005",
                            "bot_token": "999999:tg-token-006",
                            "device_key": "bark-device-007",
                            "email_password": "email-pwd-008",
                            "headers": {"Authorization": "Bearer webhook-bearer-009", "X-Custom": "plain-ok"},
                        }),
                        user_id=uid,
                    )
                    db.set_message_notification("enc_c1", ch_id, True)
                    # 5. cards.api_config（保留纯占位符，敏感值加密）
                    card_id = db.create_card(
                        "api_secret_card",
                        "api",
                        api_config={
                            "url": "https://cards.example.invalid/issue",
                            "method": "POST",
                            "user_key": "yifan-merchant-key-010",
                            "headers": {
                                "Authorization": "Bearer static-card-token-011",
                                "X-One-Time": "Bearer {delivery_token}",
                                "X-Tag": "normal-tag",
                            },
                        },
                        user_id=uid,
                    )
                    db.create_delivery_rule("secret_kw", card_id, user_id=uid)

                    # 直接检查 SQLite 原始密文：任何明文凭据都不得以明文落盘
                    cur = db.conn.cursor()
                    cur.execute("SELECT api_key FROM ai_reply_settings WHERE cookie_id = ?", ("enc_c1",))
                    raw_ai_key = cur.fetchone()[0]
                    self.assertTrue(raw_ai_key.startswith("enc$"))
                    self.assertNotIn("sk-ai-secret-001", raw_ai_key)

                    cur.execute("SELECT api_key FROM ai_config_presets WHERE user_id = ?", (uid,))
                    raw_preset_key = cur.fetchone()[0]
                    self.assertTrue(raw_preset_key.startswith("enc$"))
                    self.assertNotIn("sk-preset-secret-002", raw_preset_key)

                    cur.execute("SELECT value FROM system_settings WHERE key = 'smtp_password'")
                    raw_smtp_pwd = cur.fetchone()[0]
                    self.assertTrue(raw_smtp_pwd.startswith("enc$"))
                    self.assertNotIn("smtp-auth-secret-003", raw_smtp_pwd)

                    cur.execute("SELECT value FROM system_settings WHERE key = 'qq_reply_secret_key'")
                    raw_qq_key = cur.fetchone()[0]
                    self.assertTrue(raw_qq_key.startswith("enc$"))
                    self.assertNotIn("qq-secret-004", raw_qq_key)

                    cur.execute("SELECT config FROM notification_channels WHERE id = ?", (ch_id,))
                    raw_nc = cur.fetchone()[0]
                    for leak in (
                        "feishu-sign-secret-005",
                        "999999:tg-token-006",
                        "bark-device-007",
                        "email-pwd-008",
                        "webhook-bearer-009",
                    ):
                        self.assertNotIn(leak, raw_nc)
                    self.assertIn("enc$", raw_nc)
                    self.assertIn("plain-ok", raw_nc)

                    cur.execute("SELECT api_config FROM cards WHERE id = ?", (card_id,))
                    raw_card = cur.fetchone()[0]
                    self.assertNotIn("yifan-merchant-key-010", raw_card)
                    self.assertNotIn("static-card-token-011", raw_card)
                    self.assertIn("enc$", raw_card)
                    self.assertIn("Bearer {delivery_token}", raw_card)

                    # 业务读取接口全部透明还原明文
                    self.assertEqual(db.get_ai_reply_settings("enc_c1")["api_key"], "sk-ai-secret-001")
                    self.assertEqual(db.get_all_ai_reply_settings()["enc_c1"]["api_key"], "sk-ai-secret-001")
                    self.assertEqual(db.get_ai_config_presets(uid)[0]["api_key"], "sk-preset-secret-002")
                    self.assertEqual(db.get_system_setting("smtp_password"), "smtp-auth-secret-003")
                    self.assertEqual(db.get_system_setting("qq_reply_secret_key"), "qq-secret-004")
                    self.assertEqual(db.get_all_system_settings()["smtp_password"], "smtp-auth-secret-003")

                    nc_cfg = json.loads(db.get_notification_channel(ch_id, user_id=uid)["config"])
                    self.assertEqual(nc_cfg["secret"], "feishu-sign-secret-005")
                    self.assertEqual(nc_cfg["bot_token"], "999999:tg-token-006")
                    self.assertEqual(nc_cfg["device_key"], "bark-device-007")
                    self.assertEqual(nc_cfg["email_password"], "email-pwd-008")
                    self.assertEqual(nc_cfg["headers"]["Authorization"], "Bearer webhook-bearer-009")

                    acc_notifs = db.get_account_notifications("enc_c1")
                    self.assertEqual(json.loads(acc_notifs[0]["channel_config"])["secret"], "feishu-sign-secret-005")

                    card = db.get_card_by_id(card_id, user_id=uid)
                    self.assertEqual(card["api_config"]["user_key"], "yifan-merchant-key-010")
                    self.assertEqual(card["api_config"]["headers"]["Authorization"], "Bearer static-card-token-011")

                    rules = db.get_delivery_rules_by_keyword("secret_kw", user_id=uid)
                    self.assertEqual(rules[0]["api_config"]["user_key"], "yifan-merchant-key-010")

                    # 模拟历史遗留明文行直接落盘，重启 DBManager 后应自动静默迁移为密文
                    cur.execute("UPDATE ai_reply_settings SET api_key = 'legacy-plain-ai-key' WHERE cookie_id = ?", ("enc_c1",))
                    cur.execute("UPDATE system_settings SET value = 'legacy-plain-smtp' WHERE key = 'smtp_password'")
                    cur.execute(
                        "UPDATE cards SET api_config = ? WHERE id = ?",
                        (json.dumps({"user_key": "legacy-yifan-key", "headers": {"X-Api-Key": "legacy-hdr"}}), card_id),
                    )
                    db.conn.commit()
                finally:
                    db.close()

                db2 = DBManager(str(db_path))
                try:
                    cur2 = db2.conn.cursor()
                    cur2.execute("SELECT api_key FROM ai_reply_settings WHERE cookie_id = ?", ("enc_c1",))
                    self.assertTrue(cur2.fetchone()[0].startswith("enc$"))
                    cur2.execute("SELECT value FROM system_settings WHERE key = 'smtp_password'")
                    self.assertTrue(cur2.fetchone()[0].startswith("enc$"))
                    cur2.execute("SELECT api_config FROM cards WHERE id = ?", (card_id,))
                    migrated_card_raw = cur2.fetchone()[0]
                    self.assertNotIn("legacy-yifan-key", migrated_card_raw)
                    self.assertNotIn("legacy-hdr", migrated_card_raw)

                    self.assertEqual(db2.get_ai_reply_settings("enc_c1")["api_key"], "legacy-plain-ai-key")
                    self.assertEqual(db2.get_system_setting("smtp_password"), "legacy-plain-smtp")
                    migrated_card = db2.get_card_by_id(card_id, user_id=uid)
                    self.assertEqual(migrated_card["api_config"]["user_key"], "legacy-yifan-key")
                    self.assertEqual(migrated_card["api_config"]["headers"]["X-Api-Key"], "legacy-hdr")
                finally:
                    db2.close()


class FrontendCdnXssAndSecurityHeadersTests(unittest.TestCase):
    """验证第 2.7 步：Chart.js 本地化、移除遗留明文外链、前端高危 XSS 汇点收口与安全响应头。"""

    def test_chart_js_vendored_and_legacy_http_endpoints_removed(self):
        chart_path = REPO_ROOT / "static" / "lib" / "chart.js" / "chart.umd.min.js"
        self.assertTrue(chart_path.is_file())
        self.assertGreater(chart_path.stat().st_size, 50_000)

        index_html = (REPO_ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('/static/lib/chart.js/chart.umd.min.js', index_html)
        self.assertNotIn("cdn.jsdelivr.net/npm/chart.js", index_html)
        self.assertNotIn("116.196.116.76", index_html)
        self.assertNotIn("showBenefitsModal", index_html)

        app_js = (REPO_ROOT / "static" / "js" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("116.196.116.76", app_js)
        self.assertNotIn("function showBenefitsModal", app_js)
        self.assertNotIn("function getBenefitsInfo", app_js)
        # 确认原先把不可信数据拼进内联 onclick 的高危模式已移除
        self.assertNotIn("onclick=\"editCookieInline(", app_js)
        self.assertNotIn("onclick=\"editMessageFilterRule(", app_js)
        self.assertNotIn("onclick=\"editRemark(", app_js)
        self.assertNotIn("onclick=\"resolveExternalDeliveryReview(", app_js)
        self.assertNotIn("onclick=\"showImageModal('${imageUrl}')\"", app_js)

        login_html = (REPO_ROOT / "static" / "login.html").read_text(encoding="utf-8")
        self.assertIn("/^\\/(?!\\/)/", login_html)

    def test_frontend_xss_sinks_escape_payloads_in_node_runtime(self):
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node 不可用")

        # 先校验两个 JS 文件语法完全合法
        for js_file in (
            REPO_ROOT / "static" / "js" / "app.js",
            REPO_ROOT / "static" / "lib" / "chart.js" / "chart.umd.min.js",
        ):
            chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True)
            self.assertEqual(chk.returncode, 0, f"JS 语法错误 ({js_file}): {chk.stderr}")

        # 抽取关键函数在 Node vm 中验证恶意载荷不会注入未转义标签或内联 JS
        app_js_path = str(REPO_ROOT / "static" / "js" / "app.js")
        node_script = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({app_js_path!r}, 'utf8');

function extractFn(name) {{
  const marker = '\\nfunction ' + name + '(';
  let start = src.indexOf(marker);
  if (start !== -1) {{
    start += 1;
  }} else if (src.startsWith('function ' + name + '(')) {{
    start = 0;
  }} else {{
    throw new Error('missing ' + name);
  }}
  const end = src.indexOf('\\n}}\\n', start);
  if (end === -1) throw new Error('unterminated ' + name);
  return src.slice(start, end + 2);
}}

let renderedFilterHtml = '';
const sandbox = {{
  window: {{ location: {{ origin: 'https://panel.example.test' }} }},
  document: {{
    getElementById: (id) => {{
      if (id === 'messageFilterTableBody') return {{ set innerHTML(v) {{ renderedFilterHtml = v; }} }};
      if (id === 'messageFilterTotalText') return {{ textContent: '' }};
      return null;
    }}
  }},
  messageFilterState: {{ total: 1 }},
  formatDateTime: (v) => String(v || ''),
  getMessageFilterScopeBadge: () => '<span>scope</span>',
  getMessageFilterSourceLabel: () => '客户',
  getMessageFilterActionsHtml: () => '<span>act</span>',
  getMessageFilterMatchTypeLabel: () => '包含',
  URL,
}};

vm.runInNewContext(
  extractFn('escapeHtml') + '\\n' +
  extractFn('sanitizeExternalUrl') + '\\n' +
  extractFn('generateOutgoingFieldHtml') + '\\n' +
  extractFn('renderMessageFilters'),
  sandbox
);

const fieldHtml = sandbox.generateOutgoingFieldHtml(
  {{ id: 'smtp_user', type: 'text', placeholder: '"><svg onload=alert(1)>' }},
  '"><img src=x onerror=alert(1)>'
);
if (fieldHtml.includes('<img') || fieldHtml.includes('<svg')) {{
  throw new Error('generateOutgoingFieldHtml failed to escape: ' + fieldHtml);
}}

sandbox.renderMessageFilters([{{
  id: 42,
  name: "bad');alert(1)//<img src=x onerror=alert(1)>",
  patterns: ["p1'\\"<script>alert(1)</script>"],
  cookie_id: 'acc_1',
  is_enabled: true,
}}]);
if (renderedFilterHtml.includes('<img') || renderedFilterHtml.includes('<script') || renderedFilterHtml.includes('editMessageFilterRule(')) {{
  throw new Error('renderMessageFilters unsafe HTML: ' + renderedFilterHtml);
}}
if (!renderedFilterHtml.includes('data-edit-filter-rule-id="42"')) {{
  throw new Error('missing data-edit-filter-rule-id');
}}
if (sandbox.sanitizeExternalUrl('javascript:alert(1)') !== '') {{
  throw new Error('javascript: URL not blocked');
}}
console.log('NODE_DOM_SECURITY_OK');
"""
        proc = subprocess.run([node_bin, "-e", node_script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"Node DOM 校验失败: {proc.stderr}\n{proc.stdout}")
        self.assertIn("NODE_DOM_SECURITY_OK", proc.stdout)

    def test_security_response_headers_present_on_api_and_pages(self):
        with ExitStack() as stack:
            cache_tmp = REPO_ROOT / ".agent-cache" / "test"
            cache_tmp.mkdir(parents=True, exist_ok=True)
            temp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=str(cache_tmp))))
            stack.enter_context(mock.patch.object(sys, "path", [str(REPO_ROOT), *sys.path]))
            stack.enter_context(chdir(temp_dir))
            stack.enter_context(
                mock.patch.dict(
                    os.environ,
                    {
                        "DB_PATH": str(temp_dir / "p1-step27.db"),
                        "SECRET_ENCRYPTION_KEY": Fernet.generate_key().decode(),
                        "SQL_LOG_ENABLED": "false",
                    },
                    clear=False,
                )
            )
            stack.enter_context(mock.patch("file_log_collector.setup_file_logging"))
            stack.enter_context(mock.patch("utils.node_runtime.configure_playwright_node"))

            db_module = importlib.import_module("db_manager")
            server = importlib.import_module("reply_server")
            db = db_module.DBManager(str(temp_dir / "p1-step27.db"))
            stack.callback(db.close)
            stack.enter_context(mock.patch.object(db_module, "db_manager", db))
            stack.enter_context(mock.patch.object(server, "db_manager", db))

            stack.enter_context(mock.patch.object(server, "static_dir", str(REPO_ROOT / "static")))
            client = TestClient(server.app)
            stack.callback(client.close)

            for path in ("/login.html", "/register.html", "/admin", "/health"):
                resp = client.get(path)
                if path != "/health":
                    self.assertEqual(resp.status_code, 200, f"{path} returned {resp.status_code}")
                else:
                    self.assertIn(resp.status_code, (200, 503))
                self.assertEqual(resp.headers.get("x-content-type-options"), "nosniff")
                self.assertEqual(resp.headers.get("x-frame-options"), "DENY")
                self.assertEqual(resp.headers.get("referrer-policy"), "same-origin")


if __name__ == "__main__":
    unittest.main()
