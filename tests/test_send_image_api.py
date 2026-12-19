"""PR #169 回归测试：/send-image 外部 Token 最小权限、跨租户隔离、黑名单、图片格式/体积校验与临时文件回收。"""

import base64
from contextlib import ExitStack, chdir
import importlib
import io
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
from PIL import Image


def _make_valid_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', (2, 2), color=(255, 0, 0)).save(buf, format='PNG')
    return buf.getvalue()


PNG_1X1_BYTES = _make_valid_png_bytes()
PNG_1X1_B64 = base64.b64encode(PNG_1X1_BYTES).decode('ascii')
PNG_1X1_DATA_URI = f'data:image/png;base64,{PNG_1X1_B64}'


class SendImageApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = ExitStack()
        cls.addClassCleanup(cls.stack.close)
        cls.repo_root = Path(__file__).resolve().parents[1]
        cache_dir = cls.repo_root / '.agent-cache' / 'test'
        cache_dir.mkdir(parents=True, exist_ok=True)
        cls.temp_dir = cls.stack.enter_context(tempfile.TemporaryDirectory(dir=str(cache_dir)))

        cls.stack.enter_context(mock.patch.object(sys, 'path', [str(cls.repo_root), *sys.path]))
        cls.stack.enter_context(chdir(cls.temp_dir))
        cls.stack.enter_context(mock.patch.dict(os.environ, {
            'DB_PATH': str(Path(cls.temp_dir) / 'init-pr169.db'),
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode('ascii'),
            'SQL_LOG_ENABLED': 'false',
        }, clear=False))
        cls.stack.enter_context(mock.patch.object(logger, '_log'))
        cls.stack.enter_context(mock.patch('file_log_collector.setup_file_logging'))
        cls.stack.enter_context(mock.patch('utils.node_runtime.configure_playwright_node'))

        cls.db_module = importlib.import_module('db_manager')
        cls.server = importlib.import_module('reply_server')
        cls.live_module = importlib.import_module('XianyuAutoAsync')

    def setUp(self):
        self.db_path = str(Path(self.temp_dir) / f'pr169-{secrets.token_hex(6)}.db')
        self.db = self.db_module.DBManager(self.db_path)
        self.addCleanup(self.db.close)
        self.enterContext(mock.patch.object(self.db_module, 'db_manager', self.db))
        self.enterContext(mock.patch.object(self.server, 'db_manager', self.db))

        self.client = TestClient(self.server.app)
        self.addCleanup(self.client.close)

        self.db.create_user('luna_user', 'luna@example.invalid', 'LunaPass123!')
        self.db.create_user('other_seller', 'other@example.invalid', 'OtherPass123!')
        self.luna = self.db.get_user_by_username('luna_user')
        self.other = self.db.get_user_by_username('other_seller')

        self.luna_session = 'sess-luna-169'
        self.enterContext(mock.patch.object(self.server, 'SESSION_TOKENS', {
            self.luna_session: {
                'user_id': self.luna['id'],
                'username': 'luna_user',
                'is_admin': False,
                'timestamp': time.time(),
            },
        }))

        self.db.save_cookie('luna_acc_1', 'unb=2001; _m_h5_tk=luna_secret', user_id=self.luna['id'])
        self.db.save_cookie('other_acc_1', 'unb=3001; _m_h5_tk=other_secret', user_id=self.other['id'])
        self.db.set_system_setting('qq_reply_secret_key', 'strong-send-secret-key-169')

        self.send_tok = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.luna_session),
            json={'name': '发图脚本', 'scopes': ['messages:send']},
        ).json()['token_info']['token']
        self.ro_tok = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.luna_session),
            json={'name': '只读脚本', 'scopes': ['products:read']},
        ).json()['token_info']['token']

    def _bearer(self, token: str) -> dict:
        return {'Authorization': f'Bearer {token}'}

    def test_send_image_auth_scope_isolation_and_temp_cleanup(self):
        """外部 Token 凭 messages:send 免 api_key 发送图片并回收临时文件；缺 scope 与跨用户均 403；会话缺 api_key 被拦。"""
        captured_paths = []

        class FakeLive:
            def __init__(self):
                self.connection_state = self.state_connected
                self.ws = object()

            async def send_image_from_file(self, ws, chat_id, to_user_id, image_path):
                captured_paths.append(image_path)
                return os.path.exists(image_path) and Path(image_path).read_bytes() == PNG_1X1_BYTES

        FakeLive.state_connected = self.live_module.ConnectionState.CONNECTED
        fake_live = FakeLive()

        async def fake_run_on_loop(cid, factory, timeout=60):
            return await factory()

        # 1) 外部 Token + data URI（无 api_key）发送成功，且临时文件已删除
        with mock.patch.object(self.live_module.XianyuLive, 'get_instance', return_value=fake_live), \
             mock.patch.object(self.server, '_run_live_instance_on_manager_loop', side_effect=fake_run_on_loop):
            resp = self.client.post(
                '/send-image',
                headers=self._bearer(self.send_tok),
                json={
                    'cookie_id': 'luna_acc_1',
                    'chat_id': 'chat_1',
                    'to_user_id': 'buyer_1',
                    'image_data': PNG_1X1_DATA_URI,
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertTrue(resp.json()['success'], resp.text)
            self.assertEqual(len(captured_paths), 1)
            self.assertFalse(os.path.exists(captured_paths[0]), '临时图片文件未清理')

            # 后台会话 Token + 正确 api_key 也可发送成功
            resp_sess_ok = self.client.post(
                '/send-image',
                headers=self._bearer(self.luna_session),
                json={
                    'api_key': 'strong-send-secret-key-169',
                    'cookie_id': 'luna_acc_1',
                    'chat_id': 'chat_1',
                    'to_user_id': 'buyer_1',
                    'image_data': PNG_1X1_B64,
                },
            )
            self.assertEqual(resp_sess_ok.status_code, 200)
            self.assertTrue(resp_sess_ok.json()['success'])

        # 2) 缺 messages:send scope -> 403
        self.assertEqual(
            self.client.post(
                '/send-image',
                headers=self._bearer(self.ro_tok),
                json={
                    'cookie_id': 'luna_acc_1',
                    'chat_id': 'chat_1',
                    'to_user_id': 'buyer_1',
                    'image_data': PNG_1X1_B64,
                },
            ).status_code,
            403,
        )

        # 3) 跨用户 cookie_id -> 403
        self.assertEqual(
            self.client.post(
                '/send-image',
                headers=self._bearer(self.send_tok),
                json={
                    'cookie_id': 'other_acc_1',
                    'chat_id': 'chat_1',
                    'to_user_id': 'buyer_1',
                    'image_data': PNG_1X1_B64,
                },
            ).status_code,
            403,
        )

        # 4) 后台会话省略 api_key -> 仍被拦截
        resp_no_key = self.client.post(
            '/send-image',
            headers=self._bearer(self.luna_session),
            json={
                'cookie_id': 'luna_acc_1',
                'chat_id': 'chat_1',
                'to_user_id': 'buyer_1',
                'image_data': PNG_1X1_B64,
            },
        )
        self.assertEqual(resp_no_key.status_code, 200)
        self.assertFalse(resp_no_key.json()['success'])
        self.assertIn('API秘钥不能为空', resp_no_key.json()['message'])

    def test_send_image_validation_and_blacklist(self):
        """非法 data URI / 非法 base64 / 非图片字节 / 超大体积 / 黑名单均应前置拦截。"""
        # 1) 无逗号 data URI
        r1 = self.client.post(
            '/send-image',
            headers=self._bearer(self.send_tok),
            json={'cookie_id': 'luna_acc_1', 'chat_id': 'c1', 'to_user_id': 'b1', 'image_data': 'data:image/png;base64'},
        )
        self.assertFalse(r1.json()['success'])
        self.assertIn('格式错误', r1.json()['message'])

        # 2) 非法 base64
        r2 = self.client.post(
            '/send-image',
            headers=self._bearer(self.send_tok),
            json={'cookie_id': 'luna_acc_1', 'chat_id': 'c1', 'to_user_id': 'b1', 'image_data': '!!!not_base64!!!'},
        )
        self.assertFalse(r2.json()['success'])
        self.assertIn('解码失败', r2.json()['message'])

        # 3) 合法 base64 但不是有效图片
        fake_text_b64 = base64.b64encode(b'hello this is plain text, not an image').decode('ascii')
        r3 = self.client.post(
            '/send-image',
            headers=self._bearer(self.send_tok),
            json={'cookie_id': 'luna_acc_1', 'chat_id': 'c1', 'to_user_id': 'b1', 'image_data': fake_text_b64},
        )
        self.assertFalse(r3.json()['success'])
        self.assertIn('无效的图片文件', r3.json()['message'])

        # 4) 体积超限拦截（用 patch 缩小阈值测试，避免测试分配大内存）
        with mock.patch.object(self.server, 'MAX_SEND_IMAGE_BYTES', 16), \
             mock.patch.object(self.server, 'MAX_SEND_IMAGE_B64_CHARS', 24):
            r4 = self.client.post(
                '/send-image',
                headers=self._bearer(self.send_tok),
                json={'cookie_id': 'luna_acc_1', 'chat_id': 'c1', 'to_user_id': 'b1', 'image_data': PNG_1X1_B64},
            )
            self.assertFalse(r4.json()['success'])
            self.assertIn('超过限制', r4.json()['message'])

        # 5) 黑名单拦截
        with mock.patch.object(
            self.server,
            '_get_blacklist_block_by_cookie',
            return_value={'scope': 'personal', 'reason': '测试拉黑'},
        ):
            r5 = self.client.post(
                '/send-image',
                headers=self._bearer(self.send_tok),
                json={'cookie_id': 'luna_acc_1', 'chat_id': 'c1', 'to_user_id': 'b1', 'image_data': PNG_1X1_B64},
            )
            self.assertFalse(r5.json()['success'])


if __name__ == '__main__':
    unittest.main()
