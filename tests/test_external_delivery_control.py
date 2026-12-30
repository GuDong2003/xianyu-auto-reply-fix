"""Issue #152 回归测试：触发模式隔离、独立外部 API Token、Header 占位符防泄露、本地幂等、严格解析与 pending/unknown 保护。"""

import asyncio
import base64
from contextlib import ExitStack, chdir
import importlib
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

import aiohttp
from aiohttp import web
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from loguru import logger


class DynamicLoopbackCardServer:
    """运行在独立线程的本地回环卡券服务，可按路径或动态队列返回不同响应并记录真实请求。"""

    def __init__(self):
        self.requests = []
        self.queued_responses = []
        self._loop = None
        self._thread = None
        self._runner = None
        self._ready = threading.Event()
        self._stop_event = None
        self.base_url = None
        self.card_counter = 0

    def reset(self):
        self.requests.clear()
        self.queued_responses.clear()
        self.card_counter = 0

    def enqueue(self, *, status=200, body=None, text=None, delay=0.0):
        self.queued_responses.append({
            'status': status,
            'body': body,
            'text': text,
            'delay': delay,
        })

    def start(self):
        def _run():
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)
            self._stop_event = asyncio.Event()
            try:
                loop.run_until_complete(self._serve())
            finally:
                loop.close()

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=10):
            raise RuntimeError("回环卡券服务启动超时")

    async def _serve(self):
        app = web.Application()
        app.router.add_route('*', '/card', self._handle_card)
        app.router.add_route('*', '/card/{mode}', self._handle_card)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, '127.0.0.1', 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.base_url = f'http://127.0.0.1:{port}'
        self._ready.set()
        await self._stop_event.wait()
        await self._runner.cleanup()

    async def _handle_card(self, request):
        mode = request.match_info.get('mode', 'default')
        body_text = await request.text()
        body_json = None
        if body_text:
            try:
                body_json = json.loads(body_text)
            except Exception:
                body_json = None

        self.requests.append({
            'method': request.method,
            'path': request.path,
            'mode': mode,
            'headers': dict(request.headers),
            'query': dict(request.query),
            'body_text': body_text,
            'body_json': body_json,
        })

        if self.queued_responses:
            spec = self.queued_responses.pop(0)
            if spec.get('delay'):
                await asyncio.sleep(spec['delay'])
            if spec.get('text') is not None:
                return web.Response(text=spec['text'], status=spec['status'])
            return web.json_response(spec['body'], status=spec['status'])

        if mode == 'pending':
            return web.json_response({'status': 'pending', 'message': '交付内容准备中'})
        if mode == 'bad200':
            return web.json_response({'code': 500, 'msg': '库存不足'})
        if mode == 'biz_error':
            return web.json_response({'status': 'error', 'message': '审核未通过'})
        if mode == 'legacy_json':
            return web.json_response({'foo': 'bar'})
        if mode == '503':
            return web.json_response({'error': 'service unavailable'}, status=503)
        if mode == 'slow':
            await asyncio.sleep(0.8)
            return web.json_response({'status': 'ok', 'content': 'too-late'})
        if mode == '409':
            return web.json_response({'error': 'already claimed'}, status=409)

        self.card_counter += 1
        return web.json_response({
            'status': 'ok',
            'content': f'EXT-CARD-{self.card_counter}',
        })

    def stop(self):
        if self._loop and self._stop_event:
            self._loop.call_soon_threadsafe(self._stop_event.set)
        if self._thread:
            self._thread.join(timeout=5)


class DedicatedLoopRunner:
    """模拟 Start.py 中运行 CookieManager 与 XianyuLive 的主事件循环线程。"""

    def __init__(self):
        self.loop = None
        self._thread = None
        self._ready = threading.Event()

    def start(self):
        def _run():
            loop = asyncio.new_event_loop()
            self.loop = loop
            asyncio.set_event_loop(loop)
            self._ready.set()
            loop.run_forever()
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=10):
            raise RuntimeError("主事件循环线程启动超时")

    def run_coro(self, coro, timeout=15):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=timeout)

    def stop(self):
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.loop.stop)
        if self._thread:
            self._thread.join(timeout=5)


class RecordingWebSocket:
    """记录真实发送消息文本与所在事件循环的轻量 WS 桩。"""

    def __init__(self, expected_loop=None, fail_on_send=False):
        self.closed = False
        self.expected_loop = expected_loop
        self.fail_on_send = fail_on_send
        self.sent_texts = []
        self.send_loops = []

    async def send(self, raw_payload):
        if self.fail_on_send:
            raise RuntimeError("simulated websocket disconnect")
        loop = asyncio.get_running_loop()
        if self.expected_loop is not None and loop is not self.expected_loop:
            raise AssertionError("WebSocket 发送未运行在账号所属主事件循环上")
        self.send_loops.append(loop)
        packet = json.loads(raw_payload)
        body = packet.get('body')
        if isinstance(body, list) and body:
            data_b64 = body[0]['content']['custom']['data']
            decoded = json.loads(base64.b64decode(data_b64).decode('utf-8'))
            text = (decoded.get('text') or {}).get('text')
            if text is not None:
                self.sent_texts.append(text)


class ExternalDeliveryControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._repo_root = Path(__file__).resolve().parent.parent
        cls._stack = ExitStack()
        cls.addClassCleanup(cls._stack.close)

        cache_test_dir = cls._repo_root / '.agent-cache' / 'test'
        cache_test_dir.mkdir(parents=True, exist_ok=True)
        cls._temp_dir = Path(cls._stack.enter_context(tempfile.TemporaryDirectory(dir=cache_test_dir)))
        cls._db_path = cls._temp_dir / 'external-delivery-fixtures.db'

        cls._stack.enter_context(mock.patch.object(sys, 'path', [str(cls._repo_root), *sys.path]))
        cls._stack.enter_context(chdir(cls._temp_dir))
        cls._stack.enter_context(mock.patch.dict(
            os.environ,
            {
                'DB_PATH': str(cls._temp_dir / 'external-delivery-init.db'),
                'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode('ascii'),
                'SQL_LOG_ENABLED': 'false',
                'ALLOW_INTERNAL_OUTBOUND_HOSTS': '127.0.0.1',
            },
            clear=False,
        ))
        cls._stack.enter_context(mock.patch('file_log_collector.setup_file_logging'))
        cls._stack.enter_context(mock.patch('utils.node_runtime.configure_playwright_node'))

        cls.db_module = importlib.import_module('db_manager')
        cls.xianyu_module = importlib.import_module('XianyuAutoAsync')
        cls.server = importlib.import_module('reply_server')

        cls.db = cls.db_module.DBManager(str(cls._db_path))
        cls._stack.callback(cls.db.close)
        cls._stack.enter_context(mock.patch.object(cls.db_module, 'db_manager', cls.db))
        cls._stack.enter_context(mock.patch.object(cls.xianyu_module, 'db_manager', cls.db))
        cls._stack.enter_context(mock.patch.object(cls.server, 'db_manager', cls.db))

        cls.api_server = DynamicLoopbackCardServer()
        cls.api_server.start()
        cls._stack.callback(cls.api_server.stop)

        cls.manager_loop_runner = DedicatedLoopRunner()
        cls.manager_loop_runner.start()
        cls._stack.callback(cls.manager_loop_runner.stop)

        cls.admin_user = cls.db.get_user_by_username('admin')
        cls.admin_user_id = cls.admin_user['id']
        cls.admin_token = 'test-admin-session-token-152'

        cls.db.create_user('other_user', 'other@example.com', 'OtherPass123!')
        cls.other_user = cls.db.get_user_by_username('other_user')
        cls.other_user_id = cls.other_user['id']
        cls.other_token = 'test-other-session-token-152'

        cls.cookie_id = 'acc_ext_152'
        cls.cookie_str = 'unb=100152; _m_h5_tk=secret_h5_152_1700000000; cookie2=test_cookie2_val'
        cls.db.save_cookie(cls.cookie_id, cls.cookie_str, user_id=cls.admin_user_id)
        cls.db.save_cookie_status(cls.cookie_id, True)
        cls.db.update_auto_confirm(cls.cookie_id, True)

        cls.client = TestClient(cls.server.app)
        cls._stack.callback(cls.client.close)

    def setUp(self):
        self.api_server.reset()
        self.enterContext(mock.patch.object(self.server, 'SESSION_TOKENS', {
            self.admin_token: {
                'user_id': self.admin_user_id,
                'username': 'admin',
                'is_admin': True,
                'timestamp': time.time(),
            },
            self.other_token: {
                'user_id': self.other_user_id,
                'username': 'other_user',
                'is_admin': False,
                'timestamp': time.time(),
            },
        }))
        self.enterContext(mock.patch.object(
            self.server.blacklist_service, 'is_buyer_blacklisted', return_value=None
        ))

    def admin_headers(self):
        return {'Authorization': f'Bearer {self.admin_token}'}

    def other_headers(self):
        return {'Authorization': f'Bearer {self.other_token}'}

    def _create_live_instance(self, *, fail_ws=False, confirm_success=True, order_quantity='1'):
        instance = self.xianyu_module.XianyuLive(
            self.cookie_str,
            self.cookie_id,
            user_id=self.admin_user_id,
            register_instance=False,
        )

        async def _init_session():
            instance.session = aiohttp.ClientSession()
            instance.ws = RecordingWebSocket(self.manager_loop_runner.loop, fail_on_send=fail_ws)

        self.manager_loop_runner.run_coro(_init_session())
        self.addCleanup(lambda: self.manager_loop_runner.run_coro(instance.session.close()))

        instance._confirm_calls = 0
        instance._failure_notifications = []

        async def fake_fetch_order_detail(oid, *args, **kwargs):
            return {'order_id': oid, 'spec_parse_mode': 'no_spec', 'quantity': str(order_quantity)}

        async def fake_auto_confirm(oid, iid=None, retry_count=0):
            instance._confirm_calls += 1
            if confirm_success:
                return {'success': True, 'order_id': oid}
            return {'success': False, 'error': '模拟闲鱼平台确认发货失败'}

        async def fake_failure_notify(*args, **kwargs):
            instance._failure_notifications.append((args, kwargs))

        instance.fetch_order_detail_info = fake_fetch_order_detail
        instance.auto_confirm = fake_auto_confirm
        instance.send_delivery_failure_notification = fake_failure_notify
        return instance

    def _seed_order(
        self,
        order_id: str,
        item_id: str,
        item_title: str,
        quantity: str = '1',
        order_status: str = 'pending_ship',
    ):
        self.db.save_item_info(
            self.cookie_id,
            item_id,
            item_data=json.dumps({'title': item_title, 'detail': item_title}, ensure_ascii=False),
        )
        self.db.conn.execute(
            'UPDATE item_info SET item_title = ?, item_detail = ? WHERE cookie_id = ? AND item_id = ?',
            (item_title, item_title, self.cookie_id, item_id),
        )
        self.db.conn.commit()
        self.db.insert_or_update_order(
            order_id=order_id,
            item_id=item_id,
            buyer_id='buyer_15201',
            buyer_nick='测试买家152',
            spec_name='',
            spec_value='',
            quantity=str(quantity),
            amount='29.90',
            order_status=order_status,
            cookie_id=self.cookie_id,
            sid='chat_15201@goofish',
        )

    def _seed_api_rule(
        self,
        *,
        keyword: str,
        trigger_mode: str = 'external_only',
        path: str = '/card',
        method: str = 'POST',
        headers=None,
        params=None,
        strict_response: bool = True,
        timeout: float = 5.0,
        pending_statuses=None,
        is_multi_spec: bool = False,
        spec_name: str = None,
        spec_value: str = None,
    ):
        api_config = {
            'url': f'{self.api_server.base_url}{path}',
            'method': method,
            'timeout': timeout,
            'headers': headers if headers is not None else {
                'Authorization': 'Bearer card-fixed-secret',
                'X-Delivery-Trigger': '{delivery_trigger}',
                'X-Delivery-Request-Id': '{delivery_request_id}',
                'Idempotency-Key': '{idempotency_key}',
                'X-Delivery-Token': '{delivery_token}',
            },
            'params': params if params is not None else {
                'order_id': '{order_id}',
                'item_id': '{item_id}',
                'buyer_id': '{buyer_id}',
            },
            'strict_response': strict_response,
        }
        if pending_statuses is not None:
            api_config['pending_statuses'] = pending_statuses
        card_id = self.db.create_card(
            name=f'API卡券-{keyword}',
            card_type='api',
            api_config=api_config,
            enabled=True,
            is_multi_spec=is_multi_spec,
            spec_name=spec_name,
            spec_value=spec_value,
            user_id=self.admin_user_id,
        )
        rule_id = self.db.create_delivery_rule(
            keyword=keyword,
            card_id=card_id,
            delivery_count=1,
            enabled=True,
            description=f'测试规则-{trigger_mode}',
            user_id=self.admin_user_id,
            trigger_mode=trigger_mode,
        )
        return card_id, rule_id

    def _create_ext_token(self, *, headers=None, name='发卡中台Token', scopes=None):
        resp = self.client.post(
            '/api/external-tokens',
            headers=headers or self.admin_headers(),
            json={'name': name, 'scopes': scopes},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        info = resp.json()['token_info']
        return info['id'], info['token']

    def test_external_only_blocks_auto_and_manual_without_fallback(self):
        """external_only 命中后绝不回退普通规则：付款静默跳过不告警、后台手动严格拦截、外部授权可正常发货。"""
        order_id = '520000000001'
        item_id = 'item_ext_01'
        # 配置单规格商品：精确规格命中 external_only 规则，同时存在一个同关键字的普通 auto 兜底规则，
        # 验证命中 external_only 后绝不会回退到普通 auto 规则误发！
        self._seed_order(order_id, item_id, '专属定制课程_外部审核版')
        self.db.update_item_multi_spec_status(self.cookie_id, item_id, True)
        self._seed_api_rule(
            keyword='专属定制课程_外部审核版',
            trigger_mode='auto',
            headers={'Authorization': 'Bearer fallback'},
            is_multi_spec=False,
        )
        self._seed_api_rule(
            keyword='专属定制课程_外部审核版',
            trigger_mode='external_only',
            is_multi_spec=True,
            spec_name='版本',
            spec_value='审核定制版',
        )

        instance = self._create_live_instance()

        async def fake_spec_order_detail(oid, *args, **kwargs):
            return {
                'order_id': oid,
                'spec_name': '版本',
                'spec_value': '审核定制版',
                'quantity': '1',
            }

        instance.fetch_order_detail_info = fake_spec_order_detail
        fake_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: instance if cid == self.cookie_id else None,
        )

        # 1) 付款事件自动发货（简化消息入口）应静默跳过，不回退普通 auto 规则、不调 API、不记失败、不发告警、不加冷却锁
        delivered = self.manager_loop_runner.run_coro(
            instance._handle_simple_message_auto_delivery(
                instance.ws,
                order_id,
                item_id,
                'buyer_15201',
                'chat_15201',
                '2026-12-16 18:30:00',
                'msg_ext_01',
            )
        )
        self.assertFalse(delivered)
        self.assertEqual(len(self.api_server.requests), 0)
        self.assertEqual(instance.ws.sent_texts, [])
        self.assertEqual(instance._failure_notifications, [])
        self.assertTrue(instance.can_auto_delivery(order_id))

        logs = self.db.get_recent_delivery_logs(self.admin_user_id, limit=10)
        order_logs = [log for log in logs if log.get('order_id') == order_id]
        self.assertTrue(order_logs)
        self.assertEqual(order_logs[0]['status'], 'skipped')
        self.assertEqual(order_logs[0]['match_mode'], 'deferred_external_only')

        # 2) 后台普通手动发货严格拦截，不调 API，不回退到普通 auto 规则
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            resp_manual = self.client.post(f'/api/orders/{order_id}/deliver', headers=self.admin_headers())
            self.assertEqual(resp_manual.status_code, 200)
            body_manual = resp_manual.json()
            self.assertFalse(body_manual['success'])
            self.assertFalse(body_manual['delivered'])
            self.assertTrue(body_manual.get('blocked'))
            self.assertEqual(body_manual.get('error_code'), 'BLOCKED_EXTERNAL_ONLY_MANUAL')
        self.assertEqual(len(self.api_server.requests), 0)

        # 3) 外部授权接口携带一次性 delivery_token 正常完成发货
        _, ext_token = self._create_ext_token(name='测试外部发货Token')
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            resp_ext = self.client.post(
                f'/api/external/orders/{order_id}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={
                    'idempotency_key': 'idem-520001-1',
                    'delivery_request_id': 'req-520001-1',
                    'delivery_token': 'otk-secret-token-520001',
                },
            )
            self.assertEqual(resp_ext.status_code, 200, resp_ext.text)
            body_ext = resp_ext.json()
            self.assertTrue(body_ext['success'])
            self.assertTrue(body_ext['delivered'])
            self.assertEqual(body_ext['status'], 'succeeded')

        self.assertEqual(len(self.api_server.requests), 1)
        req0 = self.api_server.requests[0]
        self.assertEqual(req0['headers'].get('X-Delivery-Trigger'), 'external')
        self.assertEqual(req0['headers'].get('X-Delivery-Token'), 'otk-secret-token-520001')
        self.assertEqual(req0['headers'].get('X-Delivery-Request-Id'), 'req-520001-1')
        self.assertEqual(req0['headers'].get('Idempotency-Key'), 'idem-520001-1')
        self.assertEqual(instance.ws.sent_texts, ['EXT-CARD-1'])
        self.assertEqual(self.db.get_order_by_id(order_id)['order_status'], 'shipped')

    def test_manual_only_skips_auto_blocks_external_and_allows_manual(self):
        """manual_only 规则：付款跳过、外部接口拒绝、后台手动正常发货并传递 delivery_trigger=manual。"""
        order_id = '520000000002'
        item_id = 'item_manual_only_02'
        self._seed_order(order_id, item_id, '人工复核商品_02')
        self._seed_api_rule(
            keyword='人工复核商品_02',
            trigger_mode='manual_only',
            headers={
                'Authorization': 'Bearer fixed-manual-secret',
                'X-Delivery-Trigger': '{delivery_trigger}',
            },
        )
        instance = self._create_live_instance()
        fake_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: instance if cid == self.cookie_id else None,
        )

        # 付款自动跳过
        delivered = self.manager_loop_runner.run_coro(
            instance._handle_simple_message_auto_delivery(
                instance.ws, order_id, item_id, 'buyer_15201', 'chat_15201', '2026-12-16 18:31:00', 'msg_m02'
            )
        )
        self.assertFalse(delivered)
        self.assertEqual(len(self.api_server.requests), 0)
        self.assertEqual(instance._failure_notifications, [])

        # 外部接口被拦截
        _, ext_token = self._create_ext_token(name='测试manual_only拦截')
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            resp_ext = self.client.post(
                f'/api/external/orders/{order_id}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-m02-ext'},
            )
            self.assertEqual(resp_ext.status_code, 200)
            body_ext = resp_ext.json()
            self.assertFalse(body_ext['success'])
            self.assertEqual(body_ext['status'], 'failed')
            self.assertEqual(body_ext['error_code'], 'TRIGGER_NOT_ALLOWED')
        self.assertEqual(len(self.api_server.requests), 0)

        # 后台手动发货成功，且服务端可信注入 delivery_trigger=manual
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            resp_manual = self.client.post(f'/api/orders/{order_id}/deliver', headers=self.admin_headers())
            self.assertEqual(resp_manual.status_code, 200)
            self.assertTrue(resp_manual.json()['delivered'])
        self.assertEqual(len(self.api_server.requests), 1)
        self.assertEqual(self.api_server.requests[0]['headers'].get('X-Delivery-Trigger'), 'manual')

    def test_external_api_token_isolation_persistence_scopes_and_revocation(self):
        """外部 Token 持久化、仅存哈希、最小权限隔离、跨用户隔离及吊销立即生效。"""
        order_id = '520000000003'
        self._seed_order(order_id, 'item_tok_03', '权限校验商品_03')

        token_id, full_token = self._create_ext_token(name='全权限外部Token')
        read_only_id, read_only_token = self._create_ext_token(name='只读外部Token', scopes=['orders:read'])
        _, other_ext_token = self._create_ext_token(headers=self.other_headers(), name='其他用户Token')

        # 1) 数据库中绝不存明文 Token
        rows = self.db.conn.execute('SELECT token_prefix, token_hash FROM external_api_tokens WHERE id = ?', (token_id,)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertNotEqual(rows[0][1], full_token)
        self.assertNotIn(full_token, str(rows[0]))

        # 列表接口不暴露明文和哈希
        list_resp = self.client.get('/api/external-tokens', headers=self.admin_headers())
        self.assertEqual(list_resp.status_code, 200)
        self.assertNotIn(full_token, list_resp.text)

        # 2) 双向鉴权隔离：外部 Token 不能访后台接口；后台 Session Token 不能访外部接口
        self.assertEqual(self.client.get('/delivery-rules', headers={'Authorization': f'Bearer {full_token}'}).status_code, 401)
        self.assertEqual(self.client.get('/cards', headers={'Authorization': f'Bearer {full_token}'}).status_code, 401)
        self.assertEqual(
            self.client.get(f'/api/external/orders/{order_id}/delivery-status', headers=self.admin_headers()).status_code,
            401,
        )

        # 3) 最小权限控制：只读 Token 可查状态但不可触发发货
        self.assertEqual(
            self.client.get(
                f'/api/external/orders/{order_id}/delivery-status',
                headers={'Authorization': f'Bearer {read_only_token}'},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                f'/api/external/orders/{order_id}/deliver',
                headers={'Authorization': f'Bearer {read_only_token}'},
                json={'idempotency_key': 'idem-readonly-denied'},
            ).status_code,
            403,
        )

        # 4) 跨用户隔离：other_user 的外部 Token 无权查询或操作 admin 的订单
        self.assertEqual(
            self.client.get(
                f'/api/external/orders/{order_id}/delivery-status',
                headers={'Authorization': f'Bearer {other_ext_token}'},
            ).status_code,
            403,
        )

        # 5) 持久化验证：重新打开 DBManager 实例后 Token 依然有效（模拟重启）
        reopened_db = self.db_module.DBManager(db_path=str(self._db_path))
        try:
            verified = reopened_db.verify_external_api_token(full_token)
            self.assertIsNotNone(verified)
            self.assertEqual(verified['user_id'], self.admin_user_id)
        finally:
            reopened_db.close()

        # 6) 吊销立即生效
        revoke_resp = self.client.post(f'/api/external-tokens/{token_id}/revoke', headers=self.admin_headers())
        self.assertEqual(revoke_resp.status_code, 200)
        self.assertEqual(
            self.client.get(
                f'/api/external/orders/{order_id}/delivery-status',
                headers={'Authorization': f'Bearer {full_token}'},
            ).status_code,
            401,
        )
        # 顺手清理只读 token 的删除接口验证
        self.assertEqual(
            self.client.delete(f'/api/external-tokens/{read_only_id}', headers=self.admin_headers()).status_code,
            200,
        )

    def test_delivery_token_security_url_ban_missing_fail_closed_and_zero_leak(self):
        """{delivery_token} 禁止用于 URL/Query、缺失时 fail-closed、且全程不进日志与数据库。"""
        secret_otk = 'OTK-SUPER-SECRET-99887766'
        log_lines = []
        sink_id = logger.add(lambda msg: log_lines.append(str(msg)), level='DEBUG')
        self.addCleanup(lambda: logger.remove(sink_id))

        _, ext_token = self._create_ext_token(name='安全边界Token')
        instance = self._create_live_instance()
        fake_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: instance if cid == self.cookie_id else None,
        )

        # A) GET Query 中包含 {delivery_token} -> 强制安全拦截
        order_url_ban = '520000000010'
        self._seed_order(order_url_ban, 'item_ban_10', '违规Query占位符商品_10')
        self._seed_api_rule(
            keyword='违规Query占位符商品_10',
            trigger_mode='external_only',
            method='GET',
            headers={'Authorization': 'Bearer fixed'},
            params={'order_id': '{order_id}', 'token': '{delivery_token}'},
        )
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            resp = self.client.post(
                f'/api/external/orders/{order_url_ban}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-ban-10', 'delivery_token': secret_otk},
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body['status'], 'failed')
            self.assertEqual(body['error_code'], 'SENSITIVE_PLACEHOLDER_IN_URL')
        self.assertEqual(len(self.api_server.requests), 0)

        # B) 模板引用 {delivery_token} 但请求未提供 -> fail-closed 拦截
        order_missing = '520000000011'
        self._seed_order(order_missing, 'item_miss_11', '缺失Token商品_11')
        self._seed_api_rule(keyword='缺失Token商品_11', trigger_mode='external_only')
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            resp = self.client.post(
                f'/api/external/orders/{order_missing}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-miss-11'},
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body['status'], 'failed')
            self.assertEqual(body['error_code'], 'MISSING_DELIVERY_TOKEN')
        self.assertEqual(len(self.api_server.requests), 0)

        # C) CRLF 注入拦截
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            resp_crlf = self.client.post(
                f'/api/external/orders/{order_missing}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-crlf-11', 'delivery_token': 'abc\r\nX-Injected: evil'},
            )
            self.assertEqual(resp_crlf.status_code, 400)
        self.assertEqual(len(self.api_server.requests), 0)

        # D) 正常成功携带 {delivery_token} -> 扫描全部日志、响应与数据库表，确认零明文泄露
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            resp_ok = self.client.post(
                f'/api/external/orders/{order_missing}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={
                    'idempotency_key': 'idem-ok-11',
                    'delivery_request_id': 'req-ok-11',
                    'delivery_token': secret_otk,
                },
            )
            self.assertEqual(resp_ok.status_code, 200)
            self.assertTrue(resp_ok.json()['delivered'])
            self.assertNotIn(secret_otk, resp_ok.text)

        self.assertNotIn(secret_otk, '\n'.join(log_lines))
        for tbl in ('external_delivery_requests', 'delivery_logs', 'delivery_finalization_states'):
            dump = str(self.db.conn.execute(f'SELECT * FROM {tbl}').fetchall())
            self.assertNotIn(secret_otk, dump, f'{tbl} 不得保存 delivery_token 明文')

    def test_strict_pending_then_ready_idempotency_and_bad_200_protection(self):
        """严格解析：pending 不发货不重试并可后续触发；HTTP 200 错误 JSON 被阻断；幂等重放与订单防重生效。"""
        _, ext_token = self._create_ext_token(name='延迟发货Token')
        instance = self._create_live_instance()
        fake_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: instance if cid == self.cookie_id else None,
        )

        order_id = '520000000020'
        self._seed_order(order_id, 'item_pend_20', '延迟履约商品_20')
        self._seed_api_rule(keyword='延迟履约商品_20', trigger_mode='external_only', strict_response=True)

        # 第 1 次：上游返回 pending
        self.api_server.enqueue(status=200, body={'status': 'pending', 'message': '定制内容生成中'})
        # 第 2 次：上游准备就绪返回内容
        self.api_server.enqueue(status=200, body={'status': 'ok', 'content': 'FINAL-CODE-2026'})

        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            # 1) 首次触发 -> pending
            r1 = self.client.post(
                f'/api/external/orders/{order_id}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={
                    'idempotency_key': 'idem-20-pending',
                    'delivery_request_id': 'req-20-pending',
                    'delivery_token': 'otk-20-1',
                },
            )
            self.assertEqual(r1.status_code, 200)
            b1 = r1.json()
            self.assertFalse(b1['success'])
            self.assertFalse(b1['delivered'])
            self.assertTrue(b1['pending'])
            self.assertEqual(b1['status'], 'pending')
            self.assertFalse(b1['requires_manual_review'])
            self.assertEqual(instance.ws.sent_texts, [])
            self.assertEqual(instance._confirm_calls, 0)
            self.assertEqual(self.db.get_order_by_id(order_id)['order_status'], 'pending_ship')
            self.assertEqual(len(self.api_server.requests), 1)

            # 2) 相同 idempotency_key 重放 -> 直接返回缓存的 pending，不再请求上游
            r1_replay = self.client.post(
                f'/api/external/orders/{order_id}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={
                    'idempotency_key': 'idem-20-pending',
                    'delivery_request_id': 'req-20-pending',
                    'delivery_token': 'otk-20-1',
                },
            )
            self.assertEqual(r1_replay.status_code, 200)
            self.assertTrue(r1_replay.json()['idempotent_replay'])
            self.assertEqual(r1_replay.json()['status'], 'pending')
            self.assertEqual(len(self.api_server.requests), 1)

            # 3) 内容就绪后换新 idempotency_key 触发 -> 成功交付
            r2 = self.client.post(
                f'/api/external/orders/{order_id}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={
                    'idempotency_key': 'idem-20-ready',
                    'delivery_request_id': 'req-20-ready',
                    'delivery_token': 'otk-20-2',
                },
            )
            self.assertEqual(r2.status_code, 200)
            b2 = r2.json()
            self.assertTrue(b2['success'])
            self.assertTrue(b2['delivered'])
            self.assertEqual(b2['status'], 'succeeded')
            self.assertEqual(instance.ws.sent_texts, ['FINAL-CODE-2026'])
            self.assertEqual(instance._confirm_calls, 1)
            self.assertEqual(self.db.get_order_by_id(order_id)['order_status'], 'shipped')
            self.assertEqual(len(self.api_server.requests), 2)

            # 4) 已完成订单更换全新 idempotency_key -> 被订单级防重挡住，不再调上游
            r3 = self.client.post(
                f'/api/external/orders/{order_id}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={
                    'idempotency_key': 'idem-20-extra',
                    'delivery_request_id': 'req-20-extra',
                    'delivery_token': 'otk-20-3',
                },
            )
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(r3.json()['error_code'], 'ALREADY_DELIVERED')
            self.assertEqual(len(self.api_server.requests), 2)
            self.assertEqual(instance.ws.sent_texts, ['FINAL-CODE-2026'])

        # 5) 严格模式下 HTTP 200 返回无内容错误 JSON -> 严禁发给买家
        order_bad = '520000000021'
        self._seed_order(order_bad, 'item_bad_21', '异常200响应商品_21')
        self._seed_api_rule(keyword='异常200响应商品_21', trigger_mode='external_only', path='/card/bad200', strict_response=True)
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            rb = self.client.post(
                f'/api/external/orders/{order_bad}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-bad-21', 'delivery_token': 'otk-bad-21'},
            )
            self.assertEqual(rb.status_code, 200)
            self.assertEqual(rb.json()['status'], 'failed')
            self.assertEqual(rb.json()['error_code'], 'INVALID_STRICT_RESPONSE')
            self.assertEqual(self.db.get_order_by_id(order_bad)['order_status'], 'pending_ship')
            self.assertEqual(instance.ws.sent_texts, ['FINAL-CODE-2026'])

    def test_unknown_timeout_locks_order_until_manual_review_and_status_endpoints(self):
        """超时/503 进入 unknown 待核查锁定，换 key 也禁止盲目重领；人工核查放行后可重新触发；查询接口准确返回状态。"""
        _, ext_token = self._create_ext_token(name='待核查测试Token')
        instance = self._create_live_instance()
        fake_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: instance if cid == self.cookie_id else None,
        )

        order_id = '520000000030'
        self._seed_order(order_id, 'item_unk_30', '待核查商品_30')
        self._seed_api_rule(
            keyword='待核查商品_30',
            trigger_mode='external_only',
            timeout=0.3,
            strict_response=True,
        )

        # 第 1 次触发超时 -> unknown
        self.api_server.enqueue(status=200, body={'status': 'ok', 'content': 'TOO-LATE'}, delay=0.7)
        # 放行后第 2 次触发成功
        self.api_server.enqueue(status=200, body={'status': 'ok', 'content': 'RECOVERED-CODE-30'})

        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            r1 = self.client.post(
                f'/api/external/orders/{order_id}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={
                    'idempotency_key': 'idem-30-timeout',
                    'delivery_request_id': 'req-30-timeout',
                    'delivery_token': 'otk-30-1',
                },
            )
            self.assertEqual(r1.status_code, 200)
            b1 = r1.json()
            self.assertEqual(b1['status'], 'unknown')
            self.assertTrue(b1['requires_manual_review'])
            self.assertEqual(len(self.api_server.requests), 1)

            # 换新 idempotency_key 尝试重领 -> 必须被 409 ORDER_NEEDS_REVIEW 拦住！
            r_blocked = self.client.post(
                f'/api/external/orders/{order_id}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={
                    'idempotency_key': 'idem-30-new-attempt',
                    'delivery_request_id': 'req-30-new-attempt',
                    'delivery_token': 'otk-30-2',
                },
            )
            self.assertEqual(r_blocked.status_code, 409)
            self.assertEqual(r_blocked.json()['error_code'], 'ORDER_NEEDS_REVIEW')
            self.assertEqual(len(self.api_server.requests), 1)

            # 查询接口（按订单号 + 按 delivery_request_id）均准确反映待核查态
            q_order = self.client.get(
                f'/api/external/orders/{order_id}/delivery-status',
                headers={'Authorization': f'Bearer {ext_token}'},
            )
            self.assertEqual(q_order.status_code, 200)
            self.assertTrue(q_order.json()['requires_manual_review'])
            self.assertEqual(q_order.json()['blocking_request_id'], 'req-30-timeout')

            q_req = self.client.get(
                '/api/external/delivery-requests/req-30-timeout',
                headers={'Authorization': f'Bearer {ext_token}'},
            )
            self.assertEqual(q_req.status_code, 200)
            self.assertEqual(q_req.json()['status'], 'unknown')
            self.assertTrue(q_req.json()['requires_manual_review'])

            # 管理员在后台查看待核查列表并核查放行
            admin_list = self.client.get(
                '/api/external-delivery-requests?only_needs_review=true',
                headers=self.admin_headers(),
            )
            self.assertEqual(admin_list.status_code, 200)
            matching = [r for r in admin_list.json()['requests'] if r['delivery_request_id'] == 'req-30-timeout']
            self.assertEqual(len(matching), 1)
            record_id = matching[0]['id']

            resolve_resp = self.client.post(
                f'/api/external-delivery-requests/{record_id}/resolve-review',
                headers=self.admin_headers(),
                json={'note': '已核对上游未发卡'},
            )
            self.assertEqual(resolve_resp.status_code, 200)
            self.assertFalse(resolve_resp.json()['request']['requires_manual_review'])

            # 放行后使用新的 idempotency_key 正常完成发货
            r2 = self.client.post(
                f'/api/external/orders/{order_id}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={
                    'idempotency_key': 'idem-30-after-review',
                    'delivery_request_id': 'req-30-after-review',
                    'delivery_token': 'otk-30-3',
                },
            )
            self.assertEqual(r2.status_code, 200)
            self.assertTrue(r2.json()['delivered'])
            self.assertEqual(r2.json()['status'], 'succeeded')
            self.assertEqual(instance.ws.sent_texts, ['RECOVERED-CODE-30'])
            self.assertEqual(len(self.api_server.requests), 2)

    def test_external_multi_quantity_blocked_before_api_call(self):
        """quantity > 1 订单在调用 API 卡券前直接拦截并提示人工处理，不消耗一次性 delivery_token。"""
        _, ext_token = self._create_ext_token(name='多件拦截Token')
        order_id = '520000000040'
        self._seed_order(order_id, 'item_mq_40', '多件定制商品_40', quantity='2')
        self._seed_api_rule(keyword='多件定制商品_40', trigger_mode='external_only')
        instance = self._create_live_instance(order_quantity='2')
        fake_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: instance if cid == self.cookie_id else None,
        )

        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            resp = self.client.post(
                f'/api/external/orders/{order_id}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-mq-40', 'delivery_token': 'otk-mq-40'},
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertFalse(body['success'])
            self.assertEqual(body['status'], 'failed')
            self.assertEqual(body['error_code'], 'MULTI_QUANTITY_NOT_SUPPORTED')
        self.assertEqual(len(self.api_server.requests), 0)
        self.assertEqual(instance.ws.sent_texts, [])

    def test_pending_finalize_recovers_without_reclaiming_card(self):
        """消息已发但平台确认失败进入 pending_finalize；再次外部触发只补确认，不重调卡券 API 也不重发消息。"""
        _, ext_token = self._create_ext_token(name='补确认测试Token')
        order_id = '520000000050'
        self._seed_order(order_id, 'item_pf_50', '补确认商品_50')
        self._seed_api_rule(keyword='补确认商品_50', trigger_mode='external_only')
        instance = self._create_live_instance(confirm_success=False)
        fake_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: instance if cid == self.cookie_id else None,
        )

        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            r1 = self.client.post(
                f'/api/external/orders/{order_id}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-pf-1', 'delivery_token': 'otk-pf-1'},
            )
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.json()['status'], 'pending_finalize')
            self.assertFalse(r1.json()['delivered'])
            self.assertEqual(len(self.api_server.requests), 1)
            self.assertEqual(instance.ws.sent_texts, ['EXT-CARD-1'])

            # 现在平台确认恢复成功
            async def ok_confirm(oid, iid=None, retry_count=0):
                instance._confirm_calls += 1
                return {'success': True, 'order_id': oid}

            instance.auto_confirm = ok_confirm

            r2 = self.client.post(
                f'/api/external/orders/{order_id}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-pf-2', 'delivery_token': 'otk-pf-2'},
            )
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.json()['status'], 'succeeded')
            self.assertTrue(r2.json()['delivered'])
            # 绝不重新拉卡、绝不重发消息
            self.assertEqual(len(self.api_server.requests), 1)
            self.assertEqual(instance.ws.sent_texts, ['EXT-CARD-1'])
            self.assertEqual(self.db.get_order_by_id(order_id)['order_status'], 'shipped')

    def test_ws_send_failure_after_api_claim_enters_unknown_review(self):
        """API 卡券已成功领卡但 WS 发消息失败时，进入 unknown 待核查锁定防止重复领卡。"""
        _, ext_token = self._create_ext_token(name='WS失败待核查Token')
        order_id = '520000000060'
        self._seed_order(order_id, 'item_ws_60', '消息断开保护商品_60')
        self._seed_api_rule(keyword='消息断开保护商品_60', trigger_mode='external_only')
        instance = self._create_live_instance(fail_ws=True)
        fake_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: instance if cid == self.cookie_id else None,
        )

        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            r1 = self.client.post(
                f'/api/external/orders/{order_id}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-ws-60-1', 'delivery_token': 'otk-ws-60-1'},
            )
            self.assertEqual(r1.status_code, 200)
            b1 = r1.json()
            self.assertEqual(b1['status'], 'unknown')
            self.assertTrue(b1['requires_manual_review'])
            self.assertEqual(b1['error_code'], 'WS_SEND_FAILED_AFTER_CLAIM')
            self.assertEqual(len(self.api_server.requests), 1)

            # 换 key 再次尝试必须被待核查锁定拦截
            r2 = self.client.post(
                f'/api/external/orders/{order_id}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-ws-60-2', 'delivery_token': 'otk-ws-60-2'},
            )
            self.assertEqual(r2.status_code, 409)
            self.assertEqual(r2.json()['error_code'], 'ORDER_NEEDS_REVIEW')
            self.assertEqual(len(self.api_server.requests), 1)

    def test_delivery_rule_crud_trigger_mode_and_legacy_non_strict_compat(self):
        """发货规则 CRUD 支持 trigger_mode 与非法值校验；默认关闭严格解析时旧卡券向后兼容。"""
        card_id = self.db.create_card(
            name='旧版兼容API卡券',
            card_type='api',
            api_config={
                'url': f'{self.api_server.base_url}/card/legacy_json',
                'method': 'GET',
                'timeout': 5,
                'headers': {},
                'params': {},
            },
            enabled=True,
            user_id=self.admin_user_id,
        )
        # 创建规则
        create_resp = self.client.post(
            '/delivery-rules',
            headers=self.admin_headers(),
            json={
                'keyword': '旧版兼容商品_70',
                'card_id': card_id,
                'enabled': True,
                'trigger_mode': 'external_only',
            },
        )
        self.assertEqual(create_resp.status_code, 200)
        rule_id = create_resp.json()['id']

        get_resp = self.client.get(f'/delivery-rules/{rule_id}', headers=self.admin_headers())
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(get_resp.json()['trigger_mode'], 'external_only')

        # 更新规则为 auto 并校验非法值返回 400
        bad_resp = self.client.put(
            f'/delivery-rules/{rule_id}',
            headers=self.admin_headers(),
            json={'keyword': '旧版兼容商品_70', 'card_id': card_id, 'trigger_mode': 'invalid_mode'},
        )
        self.assertEqual(bad_resp.status_code, 400)

        upd_resp = self.client.put(
            f'/delivery-rules/{rule_id}',
            headers=self.admin_headers(),
            json={'keyword': '旧版兼容商品_70', 'card_id': card_id, 'enabled': True, 'trigger_mode': 'auto'},
        )
        self.assertEqual(upd_resp.status_code, 200)

        # 默认 strict_response=False 时，{"foo": "bar"} 仍按旧逻辑兼容发出
        order_id = '520000000070'
        self._seed_order(order_id, 'item_legacy_70', '旧版兼容商品_70')
        instance = self._create_live_instance()
        delivered = self.manager_loop_runner.run_coro(
            instance._handle_simple_message_auto_delivery(
                instance.ws, order_id, 'item_legacy_70', 'buyer_15201', 'chat_15201', '2026-12-16 19:00:00', 'msg_l70'
            )
        )
        self.assertTrue(delivered)
        self.assertEqual(instance.ws.sent_texts, ['{"foo": "bar"}'])

    def test_external_deliver_order_status_precheck_matrix_and_finalize_path(self):
        """外部授权首次领卡严格限制 pending_ship 白名单；无本地发货凭据的非待发货状态全部零副作用拦截，待补确认走独立收尾路径。"""
        _, ext_token = self._create_ext_token(name='订单状态矩阵Token')
        self._seed_api_rule(keyword='状态校验商品_80', trigger_mode='external_only')
        instance = self._create_live_instance()
        fake_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: instance if cid == self.cookie_id else None,
        )

        # 1) 非待发货状态矩阵（含无本地发货记录但被外部渠道标为 shipped / completed 的订单）均不得调上游、不得发消息、不得确认发货
        non_deliverable_statuses = [
            'pending_payment',
            'processing',
            'cancelled',
            'refunding',
            'shipped',
            'completed',
            'unknown',
        ]
        for idx, bad_status in enumerate(non_deliverable_statuses, start=1):
            order_id = f'52000000008{idx}'
            self._seed_order(
                order_id,
                f'item_st_8{idx}',
                '状态校验商品_80',
                order_status=bad_status,
            )
            with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
                resp = self.client.post(
                    f'/api/external/orders/{order_id}/deliver',
                    headers={'Authorization': f'Bearer {ext_token}'},
                    json={
                        'idempotency_key': f'idem-st-{bad_status}',
                        'delivery_token': f'otk-st-{bad_status}',
                    },
                )
            self.assertEqual(resp.status_code, 200, f'{bad_status}: {resp.text}')
            body = resp.json()
            self.assertFalse(body['success'], bad_status)
            self.assertFalse(body['delivered'], bad_status)
            self.assertEqual(body['status'], 'failed', bad_status)
            self.assertEqual(body['error_code'], 'ORDER_STATUS_NOT_DELIVERABLE', bad_status)
            self.assertEqual(
                (len(self.api_server.requests), len(instance.ws.sent_texts), instance._confirm_calls),
                (0, 0, 0),
                f'状态 {bad_status} 必须零上游调用、零消息发送、零平台确认',
            )

        # 2) 对照组：pending_ship 正常完成 (1, 1, 1)
        ok_order = '520000000088'
        self._seed_order(ok_order, 'item_st_88', '状态校验商品_80', order_status='pending_ship')
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            resp_ok = self.client.post(
                f'/api/external/orders/{ok_order}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-st-ok-88', 'delivery_token': 'otk-st-ok-88'},
            )
        self.assertEqual(resp_ok.status_code, 200)
        self.assertEqual(resp_ok.json()['status'], 'succeeded')
        self.assertEqual(
            (len(self.api_server.requests), len(instance.ws.sent_texts), instance._confirm_calls),
            (1, 1, 1),
        )

        # 3) 待补确认独立路径 A：消息已发但后续订单变成 cancelled/refunding -> 拒绝补调平台确认，不重调 API 不重发消息
        pf_cancel_order = '520000000089'
        self._seed_order(pf_cancel_order, 'item_st_89', '状态校验商品_80', order_status='pending_ship')
        pf_instance = self._create_live_instance(confirm_success=False)
        pf_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: pf_instance if cid == self.cookie_id else None,
        )
        with mock.patch.object(self.server.cookie_manager, 'manager', pf_manager):
            r_pf1 = self.client.post(
                f'/api/external/orders/{pf_cancel_order}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-pfc-1', 'delivery_token': 'otk-pfc-1'},
            )
            self.assertEqual(r_pf1.json()['status'], 'pending_finalize')
            api_before = len(self.api_server.requests)
            ws_before = len(pf_instance.ws.sent_texts)
            confirm_before = pf_instance._confirm_calls

            # 订单在补确认前已退款关闭
            self.db.insert_or_update_order(order_id=pf_cancel_order, order_status='cancelled', cookie_id=self.cookie_id)
            r_pf2 = self.client.post(
                f'/api/external/orders/{pf_cancel_order}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-pfc-2', 'delivery_token': 'otk-pfc-2'},
            )
            self.assertEqual(r_pf2.status_code, 200)
            self.assertEqual(r_pf2.json()['status'], 'failed')
            self.assertEqual(r_pf2.json()['error_code'], 'ORDER_STATUS_NOT_DELIVERABLE')
            self.assertEqual(
                (len(self.api_server.requests), len(pf_instance.ws.sent_texts), pf_instance._confirm_calls),
                (api_before, ws_before, confirm_before),
            )

        # 4) 待补确认独立路径 B：消息已在本地发出，卖家随后在闲鱼端手工点了确认发货（order_status=shipped）-> 直接收敛为 succeeded 且零额外调用
        pf_shipped_order = '520000000090'
        self._seed_order(pf_shipped_order, 'item_st_90', '状态校验商品_80', order_status='pending_ship')
        with mock.patch.object(self.server.cookie_manager, 'manager', pf_manager):
            r_pfs1 = self.client.post(
                f'/api/external/orders/{pf_shipped_order}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-pfs-1', 'delivery_token': 'otk-pfs-1'},
            )
            self.assertEqual(r_pfs1.json()['status'], 'pending_finalize')
            api_before = len(self.api_server.requests)
            ws_before = len(pf_instance.ws.sent_texts)
            confirm_before = pf_instance._confirm_calls

            self.db.insert_or_update_order(order_id=pf_shipped_order, order_status='shipped', cookie_id=self.cookie_id)
            r_pfs2 = self.client.post(
                f'/api/external/orders/{pf_shipped_order}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-pfs-2', 'delivery_token': 'otk-pfs-2'},
            )
            self.assertEqual(r_pfs2.status_code, 200)
            self.assertEqual(r_pfs2.json()['status'], 'succeeded')
            self.assertTrue(r_pfs2.json()['delivered'])
            self.assertEqual(
                (len(self.api_server.requests), len(pf_instance.ws.sent_texts), pf_instance._confirm_calls),
                (api_before, ws_before, confirm_before),
            )

    def test_strict_response_explicit_unknown_and_unrecognized_status_with_content_blocked(self):
        """严格解析模式下 HTTP 200 返回 status=unknown/timeout 或未识别 status 时，即使附带非空 content 也严禁发给买家。"""
        _, ext_token = self._create_ext_token(name='严格状态白名单Token')
        self._seed_api_rule(keyword='严格状态商品_91', trigger_mode='external_only', strict_response=True)
        instance = self._create_live_instance()
        fake_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: instance if cid == self.cookie_id else None,
        )

        # 1) HTTP 200 + {"status": "unknown", "content": "WAIT-DONT-SEND"} -> unknown 待核查锁定，零消息发送
        order_unk = '520000000091'
        self._seed_order(order_unk, 'item_unk_91', '严格状态商品_91')
        self.api_server.enqueue(status=200, body={'status': 'unknown', 'content': 'WAIT-DONT-SEND'})
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            r_unk = self.client.post(
                f'/api/external/orders/{order_unk}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-unk-91', 'delivery_token': 'otk-unk-91'},
            )
        self.assertEqual(r_unk.status_code, 200)
        b_unk = r_unk.json()
        self.assertFalse(b_unk['success'])
        self.assertFalse(b_unk['delivered'])
        self.assertEqual(b_unk['status'], 'unknown')
        self.assertTrue(b_unk['requires_manual_review'])
        self.assertEqual(b_unk['error_code'], 'API_BUSINESS_UNKNOWN')
        self.assertEqual(instance.ws.sent_texts, [])
        self.assertEqual(instance._confirm_calls, 0)
        self.assertEqual(self.db.get_order_by_id(order_unk)['order_status'], 'pending_ship')

        # 2) HTTP 200 + 未识别非空 status + 非空 content -> fail-closed 阻断发送
        order_weird = '520000000092'
        self._seed_order(order_weird, 'item_weird_92', '严格状态商品_91')
        self.api_server.enqueue(status=200, body={'status': 'weird_v2_state', 'content': 'NEVER-SEND-THIS'})
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            r_weird = self.client.post(
                f'/api/external/orders/{order_weird}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-weird-92', 'delivery_token': 'otk-weird-92'},
            )
        self.assertEqual(r_weird.status_code, 200)
        b_weird = r_weird.json()
        self.assertFalse(b_weird['delivered'])
        self.assertEqual(b_weird['status'], 'failed')
        self.assertEqual(b_weird['error_code'], 'UNRECOGNIZED_STRICT_STATUS')
        self.assertEqual(instance.ws.sent_texts, [])
        self.assertEqual(instance._confirm_calls, 0)

        # 3) HTTP 200 未携带 status 字段但携带合法 content -> 仍兼容提取交付内容
        order_nostatus = '520000000093'
        self._seed_order(order_nostatus, 'item_ns_93', '严格状态商品_91')
        self.api_server.enqueue(status=200, body={'content': 'VALID-WITHOUT-STATUS-93'})
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            r_ns = self.client.post(
                f'/api/external/orders/{order_nostatus}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-ns-93', 'delivery_token': 'otk-ns-93'},
            )
        self.assertEqual(r_ns.status_code, 200)
        self.assertTrue(r_ns.json()['delivered'])
        self.assertEqual(r_ns.json()['status'], 'succeeded')
        self.assertEqual(instance.ws.sent_texts, ['VALID-WITHOUT-STATUS-93'])

    def test_cross_trigger_unresolved_review_lock_blocks_auto_manual_and_external(self):
        """当订单存在未放行的 unknown 待核查记录时，付款自动触发、后台手动发货与外部新请求均不得重复领卡。"""
        _, ext_token = self._create_ext_token(name='跨入口待核查锁Token')
        order_id = '520000000094'
        item_id = 'item_lock_94'
        self._seed_order(order_id, item_id, '全渠道待核查锁商品_94')
        self._seed_api_rule(
            keyword='全渠道待核查锁商品_94',
            trigger_mode='auto',
            headers={'Authorization': 'Bearer fixed-auto-94'},
            strict_response=True,
        )
        instance = self._create_live_instance()
        fake_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: instance if cid == self.cookie_id else None,
        )

        # 1) 外部触发首次返回 unknown 进入待核查锁定
        self.api_server.enqueue(status=200, body={'status': 'timeout', 'content': 'AMBIGUOUS-CARD'})
        self.api_server.enqueue(status=200, body={'status': 'ok', 'content': 'AFTER-UNLOCK-CARD-94'})
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            r1 = self.client.post(
                f'/api/external/orders/{order_id}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-lock-94-1', 'delivery_request_id': 'req-lock-94-1'},
            )
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.json()['status'], 'unknown')
            self.assertTrue(r1.json()['requires_manual_review'])
        self.assertEqual(len(self.api_server.requests), 1)
        self.assertEqual(instance.ws.sent_texts, [])

        # 2) 此时延迟到达的闲鱼付款自动发货消息触发 -> 必须在订单锁内被待核查锁阻断，零上游请求、零告警风暴
        auto_delivered = self.manager_loop_runner.run_coro(
            instance._handle_simple_message_auto_delivery(
                instance.ws, order_id, item_id, 'buyer_15201', 'chat_15201', '2026-12-16 20:00:00', 'msg_lock_94'
            )
        )
        self.assertFalse(auto_delivered)
        self.assertEqual(len(self.api_server.requests), 1)
        self.assertEqual(instance.ws.sent_texts, [])
        self.assertEqual(instance._failure_notifications, [])

        # 3) 管理员未点“核查放行”直接点后台“手动发货” -> 同样被待核查锁拦截，零上游请求
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            r_manual_blocked = self.client.post(
                f'/api/orders/{order_id}/deliver',
                headers=self.admin_headers(),
            )
            self.assertEqual(r_manual_blocked.status_code, 200)
            bm = r_manual_blocked.json()
            self.assertFalse(bm['delivered'])
            self.assertTrue(bm.get('blocked'))
            self.assertTrue(bm.get('requires_manual_review'))
            self.assertEqual(bm.get('error_code'), 'ORDER_NEEDS_REVIEW')
        self.assertEqual(len(self.api_server.requests), 1)

        # 4) 管理员在后台点击“核查放行”后，手动发货即可正常通过
        review_rows = self.client.get(
            '/api/external-delivery-requests?only_needs_review=true',
            headers=self.admin_headers(),
        ).json()['requests']
        record_id = [r['id'] for r in review_rows if r['order_id'] == order_id][0]
        self.assertEqual(
            self.client.post(
                f'/api/external-delivery-requests/{record_id}/resolve-review',
                headers=self.admin_headers(),
                json={'note': '已确认上游超时未出卡，放行人工补发'},
            ).status_code,
            200,
        )
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            r_manual_ok = self.client.post(
                f'/api/orders/{order_id}/deliver',
                headers=self.admin_headers(),
            )
            self.assertEqual(r_manual_ok.status_code, 200)
            self.assertTrue(r_manual_ok.json()['delivered'])
        self.assertEqual(len(self.api_server.requests), 2)
        self.assertEqual(instance.ws.sent_texts, ['AFTER-UNLOCK-CARD-94'])

    def test_auto_pending_log_preserves_pending_status_and_yifan_ws_fail_locks_review(self):
        """自动发货遇到 pending 时发货日志保留 pending 状态；yifan_api 领卡后 WS 发送失败同样进入 unknown 待核查锁定。"""
        # 1) 自动发货遇到 strict pending -> delivery_logs.status 必须保留 'pending' 而非降级为 'failed'
        order_pend = '520000000095'
        item_pend = 'item_ap_95'
        self._seed_order(order_pend, item_pend, '自动等待日志商品_95')
        self._seed_api_rule(
            keyword='自动等待日志商品_95',
            trigger_mode='auto',
            headers={'Authorization': 'Bearer auto-pend-95'},
            strict_response=True,
        )
        self.api_server.enqueue(status=200, body={'status': 'pending', 'message': '卡密排队生成中'})
        instance = self._create_live_instance()
        delivered = self.manager_loop_runner.run_coro(
            instance._handle_simple_message_auto_delivery(
                instance.ws, order_pend, item_pend, 'buyer_15201', 'chat_15201', '2026-12-16 20:10:00', 'msg_ap_95'
            )
        )
        self.assertFalse(delivered)
        pend_logs = [
            log for log in self.db.get_recent_delivery_logs(self.admin_user_id, limit=20)
            if log.get('order_id') == order_pend
        ]
        self.assertTrue(pend_logs)
        self.assertEqual(pend_logs[0]['status'], 'pending')

        # 2) yifan_api 卡券上游已返回内容但 WS 发送断开 -> 必须进入 unknown 待核查锁定
        _, ext_token = self._create_ext_token(name='亦凡断连保护Token')
        order_yf = '520000000096'
        item_yf = 'item_yf_96'
        self._seed_order(order_yf, item_yf, '亦凡断连保护商品_96')
        yf_card_id = self.db.create_card(
            name='亦凡测试卡券96',
            card_type='yifan_api',
            api_config={'api_url': 'https://example.invalid/yifan', 'token': 'dummy', 'commodity_id': '1'},
            enabled=True,
            user_id=self.admin_user_id,
        )
        self.db.create_delivery_rule(
            keyword='亦凡断连保护商品_96',
            card_id=yf_card_id,
            delivery_count=1,
            enabled=True,
            user_id=self.admin_user_id,
            trigger_mode='external_only',
        )
        yf_instance = self._create_live_instance(fail_ws=True)
        yf_claims = []

        async def fake_yifan_claim(rule, oid, iid, buyer_id, cid):
            yf_claims.append(oid)
            return 'YIFAN-CLAIMED-CODE-96'

        yf_instance._get_yifan_api_card_content = fake_yifan_claim
        yf_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: yf_instance if cid == self.cookie_id else None,
        )

        with mock.patch.object(self.server.cookie_manager, 'manager', yf_manager):
            r_yf1 = self.client.post(
                f'/api/external/orders/{order_yf}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-yf-96-1'},
            )
            self.assertEqual(r_yf1.status_code, 200)
            byf1 = r_yf1.json()
            self.assertEqual(byf1['status'], 'unknown')
            self.assertTrue(byf1['requires_manual_review'])
            self.assertEqual(byf1['error_code'], 'WS_SEND_FAILED_AFTER_CLAIM')
            self.assertEqual(len(yf_claims), 1)

            # 换 key 重试必须被 409 ORDER_NEEDS_REVIEW 拦住，不触发第二次亦凡下单
            r_yf2 = self.client.post(
                f'/api/external/orders/{order_yf}/deliver',
                headers={'Authorization': f'Bearer {ext_token}'},
                json={'idempotency_key': 'idem-yf-96-2'},
            )
            self.assertEqual(r_yf2.status_code, 409)
            self.assertEqual(r_yf2.json()['error_code'], 'ORDER_NEEDS_REVIEW')
            self.assertEqual(len(yf_claims), 1)

    def test_orphaned_processing_request_blocks_cross_triggers_and_recovers_to_unknown_on_restart(self):
        """异常中断残留的 processing 外部请求在重启前后均阻断跨入口重领，且 DB 启动时自动收敛为 unknown 待核查可一键放行。"""
        order_id = '520000000097'
        item_id = 'item_crash_97'
        self._seed_order(order_id, item_id, '崩溃重启恢复商品_97')
        self._seed_api_rule(
            keyword='崩溃重启恢复商品_97',
            trigger_mode='auto',
            headers={'Authorization': 'Bearer crash-97'},
            strict_response=True,
        )
        instance = self._create_live_instance()
        fake_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: instance if cid == self.cookie_id else None,
        )

        # 模拟进程在外部发货已占坑 processing（requires_manual_review=0）后意外崩溃留下的记录
        claim = self.db.create_external_delivery_request(
            user_id=self.admin_user_id,
            order_id=order_id,
            delivery_request_id='req-crash-97-1',
            idempotency_key='idem-crash-97-1',
            cookie_id=self.cookie_id,
            status='processing',
            message='模拟崩溃前处理中',
        )
        self.assertTrue(claim['created'])
        record_id = claim['record']['id']

        # 1) 即使尚未触发重启恢复，残留 processing 也会在 _auto_delivery 内拦住 auto 与 manual，防止绕过重领
        auto_ok = self.manager_loop_runner.run_coro(
            instance._handle_simple_message_auto_delivery(
                instance.ws, order_id, item_id, 'buyer_15201', 'chat_15201', '2026-12-17 16:40:00', 'msg_crash_97'
            )
        )
        self.assertFalse(auto_ok)
        self.assertEqual(len(self.api_server.requests), 0)

        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            rm = self.client.post(f'/api/orders/{order_id}/deliver', headers=self.admin_headers())
            self.assertEqual(rm.status_code, 200)
            self.assertFalse(rm.json()['delivered'])
            self.assertEqual(rm.json().get('error_code'), 'ORDER_NEEDS_REVIEW')
        self.assertEqual(len(self.api_server.requests), 0)

        # 2) 模拟服务重启：重新打开 DBManager 实例时 init_db 自动将残留 processing 转为 unknown + requires_manual_review=1
        restarted_db = self.db_module.DBManager(db_path=str(self._db_path))
        try:
            recovered_row = restarted_db.get_external_delivery_request_by_request_id(
                self.admin_user_id, 'req-crash-97-1'
            )
            self.assertIsNotNone(recovered_row)
            self.assertEqual(recovered_row['status'], 'unknown')
            self.assertTrue(recovered_row['requires_manual_review'])
            self.assertEqual(recovered_row['error_code'], 'INTERRUPTED_BY_RESTART')
        finally:
            restarted_db.close()

        # 3) 此时后台待核查列表可直接看到该记录并一键核查放行，放行后即可正常发货
        review_resp = self.client.get(
            '/api/external-delivery-requests?only_needs_review=true',
            headers=self.admin_headers(),
        )
        self.assertEqual(review_resp.status_code, 200)
        self.assertIn(record_id, [r['id'] for r in review_resp.json()['requests']])

        self.assertEqual(
            self.client.post(
                f'/api/external-delivery-requests/{record_id}/resolve-review',
                headers=self.admin_headers(),
                json={'note': '重启后核对上游未出卡，放行'},
            ).status_code,
            200,
        )
        self.api_server.enqueue(status=200, body={'status': 'ok', 'content': 'RECOVERED-AFTER-CRASH-97'})
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            rm_ok = self.client.post(f'/api/orders/{order_id}/deliver', headers=self.admin_headers())
            self.assertEqual(rm_ok.status_code, 200)
            self.assertTrue(rm_ok.json()['delivered'])
        self.assertEqual(len(self.api_server.requests), 1)
        self.assertEqual(instance.ws.sent_texts, ['RECOVERED-AFTER-CRASH-97'])


if __name__ == '__main__':
    unittest.main()
