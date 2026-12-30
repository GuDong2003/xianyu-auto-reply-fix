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


if __name__ == "__main__":
    unittest.main()
