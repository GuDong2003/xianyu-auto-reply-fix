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


if __name__ == "__main__":
    unittest.main()
