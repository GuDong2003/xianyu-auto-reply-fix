"""PR #175 回归测试：/api/chat/stream 的 messages:stream 最小权限、异步 SSE、并发上限与吊销断流。"""

import asyncio
from contextlib import ExitStack, chdir
import importlib
import json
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


class ChatStreamExternalTokenTests(unittest.TestCase):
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
            'DB_PATH': str(Path(cls.temp_dir) / 'init-pr175.db'),
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode('ascii'),
            'SQL_LOG_ENABLED': 'false',
        }, clear=False))
        cls.stack.enter_context(mock.patch.object(logger, '_log'))
        cls.stack.enter_context(mock.patch('file_log_collector.setup_file_logging'))
        cls.stack.enter_context(mock.patch('utils.node_runtime.configure_playwright_node'))

        cls.db_module = importlib.import_module('db_manager')
        cls.hub_module = importlib.import_module('chat_event_hub')
        cls.server = importlib.import_module('reply_server')

    def setUp(self):
        self.db_path = str(Path(self.temp_dir) / f'pr175-{secrets.token_hex(6)}.db')
        self.db = self.db_module.DBManager(self.db_path)
        self.addCleanup(self.db.close)
        self.enterContext(mock.patch.object(self.db_module, 'db_manager', self.db))
        self.enterContext(mock.patch.object(self.server, 'db_manager', self.db))

        self.hub = self.hub_module.ChatEventHub(max_subscribers_per_user=2)
        self.enterContext(mock.patch.object(self.hub_module, 'chat_event_hub', self.hub))
        self.enterContext(mock.patch.object(self.server, 'chat_event_hub', self.hub))

        self.client = TestClient(self.server.app)
        self.addCleanup(self.client.close)

        self.db.create_user('luna_stream', 'luna_stream@example.invalid', 'LunaPass123!')
        self.db.create_user('other_stream', 'other_stream@example.invalid', 'OtherPass123!')
        self.luna = self.db.get_user_by_username('luna_stream')
        self.other = self.db.get_user_by_username('other_stream')

        self.luna_session = 'sess-luna-175'
        self.enterContext(mock.patch.object(self.server, 'SESSION_TOKENS', {
            self.luna_session: {
                'user_id': self.luna['id'],
                'username': 'luna_stream',
                'is_admin': False,
                'timestamp': time.time(),
            },
        }))

        self.db.save_cookie('luna_acc_1', 'unb=2001; _m_h5_tk=luna_secret', user_id=self.luna['id'])
        self.db.save_cookie('other_acc_1', 'unb=3001; _m_h5_tk=other_secret', user_id=self.other['id'])

    @staticmethod
    def _bearer(token: str):
        return {'Authorization': f'Bearer {token}'}

    def _create_token(self, scopes):
        resp = self.client.post(
            '/api/external-tokens',
            headers=self._bearer(self.luna_session),
            json={'name': f"tok-{'-'.join(scopes)}", 'scopes': scopes},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()['token_info']

    @staticmethod
    def _parse_sse_chunk(chunk_text: str):
        events = []
        current_event = None
        for line in chunk_text.splitlines():
            if line.startswith('event: '):
                current_event = line.split('event: ', 1)[1].strip()
            elif line.startswith('data: '):
                payload = json.loads(line.split('data: ', 1)[1])
                events.append((current_event, payload))
        return events

    def test_auth_scope_isolation_and_unauthorized(self):
        """无凭证返回 401；仅有 messages:read 返回 403；无效外部 Token 返回 401。"""
        self.assertEqual(self.client.get('/api/chat/stream').status_code, 401)
        self.assertEqual(
            self.client.get('/api/chat/stream', headers=self._bearer('xyext_invalid_token')).status_code,
            401,
        )

        read_only = self._create_token(['messages:read'])
        resp = self.client.get('/api/chat/stream', headers=self._bearer(read_only['token']))
        self.assertEqual(resp.status_code, 403, resp.text)

    def test_messages_stream_delivers_own_events_isolates_tenants_and_closes_on_revoke(self):
        """messages:stream 实时接收 stream.ready 与本用户消息，屏蔽跨租户事件，吊销 Token 后立刻断流并清理订阅。"""
        tok_info = self._create_token(['messages:stream'])

        async def _run_sse():
            status_code = None
            received = []
            ready_event = asyncio.Event()
            msg_event = asyncio.Event()
            disconnect_gate = asyncio.Event()

            scope = {
                'type': 'http',
                'asgi': {'version': '3.0'},
                'http_version': '1.1',
                'method': 'GET',
                'scheme': 'http',
                'path': '/api/chat/stream',
                'raw_path': b'/api/chat/stream',
                'query_string': b'',
                'headers': [
                    (b'authorization', f"Bearer {tok_info['token']}".encode('ascii')),
                    (b'accept', b'text/event-stream'),
                ],
                'client': ('127.0.0.1', 50000),
                'server': ('127.0.0.1', 8090),
            }

            async def receive():
                await disconnect_gate.wait()
                return {'type': 'http.disconnect'}

            async def send(message):
                nonlocal status_code
                if message['type'] == 'http.response.start':
                    status_code = message['status']
                elif message['type'] == 'http.response.body':
                    body = message.get('body') or b''
                    if body:
                        for ev_name, payload in self._parse_sse_chunk(body.decode('utf-8')):
                            received.append((ev_name, payload))
                            if ev_name == 'stream.ready':
                                ready_event.set()
                            elif ev_name == 'chat.message':
                                msg_event.set()

            app_task = asyncio.create_task(self.server.app(scope, receive, send))
            try:
                await asyncio.wait_for(ready_event.wait(), timeout=2.0)

                # 跨租户消息不应推给 luna
                self.hub_module.publish_chat_message('other_acc_1', {
                    'chat_id': 'c_other', 'sender_id': 'b_other', 'content': 'other secret',
                })
                # 本用户消息应实时推送
                self.hub_module.publish_chat_message('luna_acc_1', {
                    'chat_id': 'c_luna', 'sender_id': 'b_luna', 'content': 'hello luna',
                })
                await asyncio.wait_for(msg_event.wait(), timeout=2.0)

                # 吊销 Token 应立即关闭活跃 SSE 流（无需等待 25s ping 超时）
                revoke_resp = self.client.post(
                    f"/api/external-tokens/{tok_info['id']}/revoke",
                    headers=self._bearer(self.luna_session),
                )
                self.assertEqual(revoke_resp.status_code, 200, revoke_resp.text)

                await asyncio.wait_for(app_task, timeout=2.0)
            finally:
                if not app_task.done():
                    disconnect_gate.set()
                    app_task.cancel()
                    try:
                        await app_task
                    except BaseException:
                        pass

            return status_code, received

        status_code, received = asyncio.run(_run_sse())
        self.assertEqual(status_code, 200)
        event_names = [name for name, _ in received]
        self.assertEqual(event_names[0], 'stream.ready')
        self.assertIn('chat.message', event_names)
        self.assertEqual(event_names[-1], 'stream.closed')

        chat_payloads = [payload for name, payload in received if name == 'chat.message']
        self.assertEqual(len(chat_payloads), 1)
        self.assertEqual(chat_payloads[0]['cookie_id'], 'luna_acc_1')
        self.assertEqual(chat_payloads[0]['data']['content'], 'hello luna')

        # 确认流退出后订阅已清理归零
        self.assertEqual(len(self.hub._async_subscribers.get(self.luna['id'], ())), 0)

    def test_subscriber_limit_returns_429(self):
        """超过单用户并发订阅上限时返回 429，不无限占满连接。"""
        tok_info = self._create_token(['messages:stream'])
        s1 = self.hub.subscribe(self.luna['id'])
        s2 = self.hub.subscribe(self.luna['id'])
        self.addCleanup(self.hub.unsubscribe, self.luna['id'], s1)
        self.addCleanup(self.hub.unsubscribe, self.luna['id'], s2)

        resp = self.client.get('/api/chat/stream', headers=self._bearer(tok_info['token']))
        self.assertEqual(resp.status_code, 429, resp.text)


if __name__ == '__main__':
    unittest.main()
