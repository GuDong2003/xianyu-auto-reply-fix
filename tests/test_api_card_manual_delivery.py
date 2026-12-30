"""Issue #149 回归测试：API 卡券独立会话隔离、跨事件循环手动发货与防重复领取。"""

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


class LoopbackApiCardServer:
    """运行在独立线程中的本地回环测试服务，用于记录真实 HTTP 请求头、参数与调用次数。"""

    def __init__(self):
        self.requests = []
        self._loop = None
        self._thread = None
        self._runner = None
        self._ready = threading.Event()
        self._stop_event = None
        self.base_url = None
        self.slow_delay = 0.0
        self.card_counter = 0

    def reset(self):
        self.requests.clear()
        self.slow_delay = 0.0
        self.card_counter = 0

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
            raise RuntimeError("本地回环测试服务启动超时")

    async def _serve(self):
        app = web.Application()
        app.router.add_get('/healthz', self._handle_healthz)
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

    async def _handle_healthz(self, request):
        return web.json_response({'ok': True})

    async def _handle_card(self, request):
        mode = request.match_info.get('mode', 'ok')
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

        if self.slow_delay > 0:
            await asyncio.sleep(self.slow_delay)

        if mode == '401':
            return web.json_response({'error': 'unauthorized'}, status=401)
        if mode == '409':
            return web.json_response({'error': 'already claimed'}, status=409)
        if mode == '503':
            return web.json_response({'error': 'service unavailable'}, status=503)
        if mode == 'slow':
            await asyncio.sleep(0.8)
            return web.json_response({'content': 'too-late'})
        if mode == 'data-int':
            return web.json_response({'data': 987654})
        if mode == 'plain':
            return web.Response(text='PLAIN-CARD-001')

        self.card_counter += 1
        return web.json_response({'content': f'fixture-card-{self.card_counter}'})

    def stop(self):
        if self._loop and self._stop_event and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._stop_event.set)
        if self._thread:
            self._thread.join(timeout=5)


class BackgroundEventLoop:
    """模拟 Start.py 中运行 CookieManager 与 XianyuLive 的主事件循环线程。"""

    def __init__(self):
        self.loop = None
        self._thread = None
        self._ready = threading.Event()
        self._stop_event = None

    def start(self):
        def _run():
            loop = asyncio.new_event_loop()
            self.loop = loop
            asyncio.set_event_loop(loop)
            self._stop_event = asyncio.Event()
            self._ready.set()
            try:
                loop.run_until_complete(self._stop_event.wait())
            finally:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.close()

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=10):
            raise RuntimeError("后台事件循环启动超时")

    def run_coro(self, coro, timeout=15):
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return fut.result(timeout=timeout)

    def stop(self):
        if self.loop and self._stop_event and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self._stop_event.set)
        if self._thread:
            self._thread.join(timeout=5)


class RecordingWebSocket:
    """记录每次 ws.send 所属事件循环与解码后的文本消息。"""

    def __init__(self, expected_loop):
        self.expected_loop = expected_loop
        self.closed = False
        self.sent_frames = []
        self.sent_texts = []
        self.send_loops = []

    async def send(self, raw_payload: str):
        current_loop = asyncio.get_running_loop()
        self.send_loops.append(current_loop)
        if current_loop is not self.expected_loop:
            raise RuntimeError("WebSocket 被跨事件循环调用")
        self.sent_frames.append(raw_payload)
        parsed = json.loads(raw_payload)
        data_b64 = parsed['body'][0]['content']['custom']['data']
        decoded = json.loads(base64.b64decode(data_b64).decode('utf-8'))
        self.sent_texts.append(decoded['text']['text'])


class ApiCardManualDeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.resources = ExitStack()
        cls.addClassCleanup(cls.resources.close)
        cls.temp_dir = cls.resources.enter_context(tempfile.TemporaryDirectory())
        repo_root = str(Path(__file__).resolve().parents[1])
        cls.resources.enter_context(mock.patch.object(sys, 'path', [repo_root, *sys.path]))
        cls.resources.enter_context(chdir(cls.temp_dir))
        cls.resources.enter_context(mock.patch.dict(os.environ, {
            'DB_PATH': str(Path(cls.temp_dir) / 'api-card-tests.db'),
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode(),
            'SQL_LOG_ENABLED': 'false',
            'ALLOW_INTERNAL_OUTBOUND_HOSTS': '127.0.0.1',
        }))
        cls.resources.enter_context(mock.patch.object(logger, '_log'))
        cls.resources.enter_context(mock.patch('file_log_collector.setup_file_logging'))
        cls.resources.enter_context(mock.patch('utils.node_runtime.configure_playwright_node'))

        db_was_loaded = 'db_manager' in sys.modules
        cls.db_module = importlib.import_module('db_manager')
        if not db_was_loaded:
            cls.resources.callback(cls.db_module.db_manager.close)
        cls.db = cls.db_module.DBManager(str(Path(cls.temp_dir) / 'api-card-fixtures.db'))
        cls.resources.callback(cls.db.close)
        cls.resources.enter_context(mock.patch.object(cls.db_module, 'db_manager', cls.db))

        cls.xianyu_module = importlib.import_module('XianyuAutoAsync')
        cls.resources.enter_context(mock.patch.object(cls.xianyu_module, 'db_manager', cls.db))
        cls.server = importlib.import_module('reply_server')
        cls.resources.enter_context(mock.patch.object(cls.server, 'db_manager', cls.db))
        cls.client = TestClient(cls.server.app)
        cls.resources.callback(cls.client.close)

        if not cls.db.create_user('api_card_owner', 'owner@example.invalid', secrets.token_urlsafe(24)):
            raise RuntimeError('创建测试用户失败')
        cls.owner_id = cls.db.get_user_by_username('api_card_owner')['id']
        cls.cookie_id = 'acc_api_card_test'
        cls.cookie_str = 'unb=2200112233; _m_h5_tk=secret_xianyu_token_abc_1700000000; cookie2=xianyu_secret_cookie2'
        if not cls.db.save_cookie(cls.cookie_id, cls.cookie_str, cls.owner_id):
            raise RuntimeError('创建测试账号失败')
        cls.db.update_auto_confirm(cls.cookie_id, True)

        cls.api_server = LoopbackApiCardServer()
        cls.api_server.start()
        cls.resources.callback(cls.api_server.stop)

        cls.manager_loop_runner = BackgroundEventLoop()
        cls.manager_loop_runner.start()
        cls.resources.callback(cls.manager_loop_runner.stop)

    def setUp(self):
        self.api_server.reset()
        self.token = secrets.token_urlsafe(32)
        self.enterContext(mock.patch.object(self.server, 'SESSION_TOKENS', {
            self.token: {
                'user_id': self.owner_id,
                'username': 'api_card_owner',
                'is_admin': False,
                'timestamp': time.time(),
            }
        }))
        self.enterContext(mock.patch.object(
            self.server.blacklist_service, 'is_buyer_blacklisted', return_value=None
        ))

    def auth_headers(self):
        return {'Authorization': f'Bearer {self.token}'}

    def _create_live_with_session_on_manager_loop(self):
        instance = self.xianyu_module.XianyuLive(
            self.cookie_str,
            self.cookie_id,
            user_id=self.owner_id,
            register_instance=False,
        )
        instance.fetch_order_detail_info = mock.AsyncMock(return_value=None)
        self.manager_loop_runner.run_coro(instance.create_session())
        self.addCleanup(lambda: self.manager_loop_runner.run_coro(instance.close_session()))
        return instance

    def _make_api_rule(self, path='/card', method='POST', timeout=15, headers=None, params=None, extra_config=None):
        api_config = {
            'url': f'{self.api_server.base_url}{path}',
            'method': method,
            'timeout': timeout,
            'headers': headers if headers is not None else {'Authorization': 'Bearer card-api-token'},
            'params': params if params is not None else {
                'order_id': '{order_id}',
                'item_id': '{item_id}',
                'buyer_id': '{buyer_id}',
            },
        }
        if extra_config:
            api_config.update(extra_config)
        return {
            'id': 101,
            'card_id': 201,
            'card_name': '测试API卡券',
            'card_type': 'api',
            'api_config': api_config,
        }

    def test_api_card_cross_loop_and_same_loop_isolate_session_and_cookies(self):
        """主循环已创建 self.session 时，跨循环与同循环调用 API 卡券均正常且不泄露闲鱼 Cookie。"""
        instance = self._create_live_with_session_on_manager_loop()
        self.assertIsNotNone(instance.session)
        self.assertIn('secret_xianyu_token_abc', instance.session.headers.get('cookie', ''))

        post_rule = self._make_api_rule(path='/card', method='POST', timeout=15)

        # 1) 跨事件循环（在新事件循环中直接调用 _get_api_card_content）
        cross_loop = asyncio.new_event_loop()
        try:
            cross_content = cross_loop.run_until_complete(
                instance._get_api_card_content(
                    post_rule,
                    order_id='900000000001',
                    item_id='item_1001',
                    buyer_id='buyer_2001',
                )
            )
        finally:
            cross_loop.close()

        self.assertEqual(cross_content, 'fixture-card-1')
        self.assertEqual(len(self.api_server.requests), 1)
        req = self.api_server.requests[0]
        self.assertEqual(req['method'], 'POST')
        self.assertEqual(req['body_json'], {
            'order_id': '900000000001',
            'item_id': 'item_1001',
            'buyer_id': 'buyer_2001',
        })
        self.assertEqual(req['headers'].get('Authorization'), 'Bearer card-api-token')
        self.assertNotIn('Cookie', req['headers'])
        self.assertNotIn('Origin', req['headers'])
        self.assertNotIn('Referer', req['headers'])

        # 2) 同事件循环（GET 与 POST 同样隔离闲鱼 Cookie，且 GET 替换动态参数）
        get_rule = self._make_api_rule(
            path='/card',
            method='GET',
            timeout=15,
            headers='',
            params={'order_id': '{order_id}', 'count': 1},
        )
        same_loop_get = self.manager_loop_runner.run_coro(
            instance._get_api_card_content(
                get_rule,
                order_id='900000000002',
                item_id='item_1002',
                buyer_id='buyer_2002',
            )
        )
        self.assertEqual(same_loop_get, 'fixture-card-2')
        self.assertEqual(len(self.api_server.requests), 2)
        get_req = self.api_server.requests[1]
        self.assertEqual(get_req['method'], 'GET')
        self.assertEqual(get_req['query'], {'order_id': '900000000002', 'count': '1'})
        self.assertNotIn('Cookie', get_req['headers'])
        self.assertNotIn('Origin', get_req['headers'])

    def test_api_card_status_codes_and_timeout_do_not_duplicate_requests(self):
        """200/401/409/503 与超时场景默认各自只发 1 次请求，不自动重复领取。"""
        instance = self._create_live_with_session_on_manager_loop()

        for mode, method in (('401', 'POST'), ('409', 'POST'), ('503', 'POST'), ('503', 'GET')):
            with self.subTest(mode=mode, method=method):
                self.api_server.reset()
                rule = self._make_api_rule(path=f'/card/{mode}', method=method, timeout=5)
                result = self.manager_loop_runner.run_coro(
                    instance._get_api_card_content(rule, order_id='900000000010', item_id='item_1', buyer_id='buyer_1')
                )
                self.assertIsNone(result)
                self.assertEqual(len(self.api_server.requests), 1)
                self.assertNotIn('Cookie', self.api_server.requests[0]['headers'])

        # 超时场景：同样仅发 1 次请求
        self.api_server.reset()
        slow_rule = self._make_api_rule(path='/card/slow', method='POST', timeout=0.2)
        timeout_result = self.manager_loop_runner.run_coro(
            instance._get_api_card_content(slow_rule, order_id='900000000011', item_id='item_1', buyer_id='buyer_1')
        )
        self.assertIsNone(timeout_result)
        self.assertEqual(len(self.api_server.requests), 1)

        # 非字符串 data 字段与纯文本响应解析
        self.api_server.reset()
        int_rule = self._make_api_rule(path='/card/data-int', method='POST', timeout=5)
        self.assertEqual(
            self.manager_loop_runner.run_coro(instance._get_api_card_content(int_rule, order_id='900000000012')),
            '987654',
        )
        plain_rule = self._make_api_rule(path='/card/plain', method='GET', timeout=5, params='')
        self.assertEqual(
            self.manager_loop_runner.run_coro(instance._get_api_card_content(plain_rule, order_id='900000000013')),
            'PLAIN-CARD-001',
        )

    def test_api_card_explicit_max_retries_allows_opt_in_retry(self):
        """显式在 api_config 中设置 max_retries 时按配置重试，默认则不重试。"""
        instance = self._create_live_with_session_on_manager_loop()
        retry_rule = self._make_api_rule(
            path='/card/503',
            method='GET',
            timeout=5,
            extra_config={'max_retries': 1},
        )
        with mock.patch.object(asyncio, 'sleep', new=mock.AsyncMock()):
            result = self.manager_loop_runner.run_coro(
                instance._get_api_card_content(retry_rule, order_id='900000000014')
            )
        self.assertIsNone(result)
        self.assertEqual(len(self.api_server.requests), 2)

    def _seed_order_and_api_rule(self, order_id: str, item_id: str, keyword: str, path='/card'):
        self.db.save_item_info(
            self.cookie_id,
            item_id,
            {
                'title': f'{keyword} 无规格测试商品',
                'description': '测试商品描述',
                'price': '9.90',
                'detail': '测试商品详情',
            },
        )
        card_id = self.db.create_card(
            name=f'API卡券_{order_id}',
            card_type='api',
            api_config={
                'url': f'{self.api_server.base_url}{path}',
                'method': 'POST',
                'timeout': 15,
                'headers': {'Authorization': 'Bearer deliver-secret'},
                'params': {
                    'order_id': '{order_id}',
                    'item_id': '{item_id}',
                    'buyer_id': '{buyer_id}',
                },
            },
            enabled=True,
            delay_seconds=0,
            user_id=self.owner_id,
        )
        rule_id = self.db.create_delivery_rule(
            keyword=keyword,
            card_id=card_id,
            delivery_count=1,
            enabled=True,
            user_id=self.owner_id,
        )
        self.db.insert_or_update_order(
            order_id=order_id,
            item_id=item_id,
            buyer_id='buyer_88001',
            buyer_nick='测试买家',
            quantity='1',
            amount='9.90',
            order_status='pending_ship',
            cookie_id=self.cookie_id,
            sid='chat_556677@goofish',
        )
        return card_id, rule_id

    def test_manual_deliver_order_cross_loop_end_to_end_and_idempotent_repeat(self):
        """后台手动发货跨循环调度回主循环：1 次 API 调用、主循环发 WS、确认发货并更新订单状态，重复点击不重领。"""
        order_id = '310000000001'
        item_id = 'item_manual_01'
        self._seed_order_and_api_rule(order_id, item_id, keyword='手动发货专属词_01')

        instance = self._create_live_with_session_on_manager_loop()
        recording_ws = RecordingWebSocket(self.manager_loop_runner.loop)
        instance.ws = recording_ws

        confirm_loops = []
        fetch_loops = []

        async def fake_fetch_order_detail(oid, *args, **kwargs):
            fetch_loops.append(asyncio.get_running_loop())
            return {'order_id': oid, 'spec_parse_mode': 'no_spec', 'quantity': '1'}

        async def fake_auto_confirm(oid, iid=None, retry_count=0):
            confirm_loops.append(asyncio.get_running_loop())
            return {'success': True, 'order_id': oid}

        instance.fetch_order_detail_info = fake_fetch_order_detail
        instance.auto_confirm = fake_auto_confirm

        fake_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: instance if cid == self.cookie_id else None,
        )
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            resp1 = self.client.post(f'/api/orders/{order_id}/deliver', headers=self.auth_headers())
            self.assertEqual(resp1.status_code, 200)
            body1 = resp1.json()
            self.assertTrue(body1['success'], body1)
            self.assertTrue(body1['delivered'], body1)

            # 同一订单再次点击手动发货，不应再次调用 API 卡券或重复发消息
            resp2 = self.client.post(f'/api/orders/{order_id}/deliver', headers=self.auth_headers())
            self.assertEqual(resp2.status_code, 200)
            body2 = resp2.json()
            self.assertTrue(body2['success'], body2)

        # 验证 API 调用次数与 Cookie 隔离
        self.assertEqual(len(self.api_server.requests), 1)
        api_req = self.api_server.requests[0]
        self.assertEqual(api_req['body_json'], {
            'order_id': order_id,
            'item_id': item_id,
            'buyer_id': 'buyer_88001',
        })
        self.assertEqual(api_req['headers'].get('Authorization'), 'Bearer deliver-secret')
        self.assertNotIn('Cookie', api_req['headers'])

        # 验证 WS 发送、详情拉取、确认发货全部在 CookieManager 主循环执行
        self.assertEqual(recording_ws.sent_texts, ['fixture-card-1'])
        self.assertEqual(recording_ws.send_loops, [self.manager_loop_runner.loop])
        self.assertEqual(fetch_loops, [self.manager_loop_runner.loop])
        self.assertEqual(confirm_loops, [self.manager_loop_runner.loop])

        # 验证订单状态已更新为已发货
        updated_order = self.db.get_order_by_id(order_id)
        self.assertEqual(updated_order.get('order_status'), 'shipped')

    def test_manual_deliver_order_concurrent_double_click_claims_card_once(self):
        """并发双击手动发货受订单锁保护，外部 API 卡券仅被领取 1 次。"""
        order_id = '310000000002'
        item_id = 'item_manual_02'
        self._seed_order_and_api_rule(order_id, item_id, keyword='并发防重专属词_02')
        self.api_server.slow_delay = 0.25

        instance = self._create_live_with_session_on_manager_loop()
        recording_ws = RecordingWebSocket(self.manager_loop_runner.loop)
        instance.ws = recording_ws

        async def fake_fetch_order_detail(oid, *args, **kwargs):
            return {'order_id': oid, 'spec_parse_mode': 'no_spec', 'quantity': '1'}

        async def fake_auto_confirm(oid, iid=None, retry_count=0):
            return {'success': True, 'order_id': oid}

        instance.fetch_order_detail_info = fake_fetch_order_detail
        instance.auto_confirm = fake_auto_confirm

        fake_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: instance if cid == self.cookie_id else None,
        )

        results = []
        errors = []

        def _invoke():
            local_client = TestClient(self.server.app)
            try:
                r = local_client.post(f'/api/orders/{order_id}/deliver', headers=self.auth_headers())
                results.append((r.status_code, r.json()))
            except Exception as exc:
                errors.append(exc)
            finally:
                local_client.close()

        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            t1 = threading.Thread(target=_invoke)
            t2 = threading.Thread(target=_invoke)
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        for status_code, payload in results:
            self.assertEqual(status_code, 200)
            self.assertTrue(payload['success'], payload)
        self.assertEqual(len(self.api_server.requests), 1)
        self.assertEqual(recording_ws.sent_texts, ['fixture-card-1'])

    def test_payment_event_auto_delivery_on_manager_loop(self):
        """付款事件自动发货在主循环内正常完成 1 次 API 卡券调用、消息发送与订单状态推进。"""
        order_id = '310000000003'
        item_id = 'item_auto_03'
        self._seed_order_and_api_rule(order_id, item_id, keyword='自动发货专属词_03')

        instance = self._create_live_with_session_on_manager_loop()
        recording_ws = RecordingWebSocket(self.manager_loop_runner.loop)
        instance.ws = recording_ws

        async def fake_fetch_order_detail(oid, *args, **kwargs):
            return {'order_id': oid, 'spec_parse_mode': 'no_spec', 'quantity': '1'}

        async def fake_auto_confirm(oid, iid=None, retry_count=0):
            return {'success': True, 'order_id': oid}

        instance.fetch_order_detail_info = fake_fetch_order_detail
        instance.auto_confirm = fake_auto_confirm

        delivered = self.manager_loop_runner.run_coro(
            instance._handle_simple_message_auto_delivery(
                recording_ws,
                order_id,
                item_id,
                'buyer_88001',
                'chat_556677',
                '2026-12-14 11:30:00',
                'msg_auto_03',
            )
        )
        self.assertTrue(delivered)
        self.assertEqual(len(self.api_server.requests), 1)
        self.assertNotIn('Cookie', self.api_server.requests[0]['headers'])
        self.assertEqual(recording_ws.sent_texts, ['fixture-card-1'])
        self.assertEqual(recording_ws.send_loops, [self.manager_loop_runner.loop])
        self.assertEqual(self.db.get_order_by_id(order_id).get('order_status'), 'shipped')

    def test_sibling_order_routes_dispatch_onto_manager_loop(self):
        """confirm-retry、refresh、recover 均调度到 CookieManager 主循环执行。"""
        order_id = '310000000004'
        item_id = 'item_sibling_04'
        self._seed_order_and_api_rule(order_id, item_id, keyword='同源路由专属词_04')

        recorded = {'confirm_retry': [], 'refresh': [], 'recover_fetch': [], 'recover_deliver': []}

        class StubLive:
            async def retry_pending_platform_confirms(self, **kwargs):
                recorded['confirm_retry'].append(asyncio.get_running_loop())
                return {'success': True, 'confirmed': 1, 'message': '补确认成功'}

            async def fetch_order_detail_info(self, **kwargs):
                source = kwargs.get('buyer_id_source')
                if source == 'manual_order_recover':
                    recorded['recover_fetch'].append(asyncio.get_running_loop())
                else:
                    recorded['refresh'].append(asyncio.get_running_loop())
                return {'order_id': kwargs.get('order_id'), 'order_status': 'pending_ship'}

            async def _auto_deliver_recovered_pending_order(self, *args, **kwargs):
                recorded['recover_deliver'].append(asyncio.get_running_loop())
                return True

        stub_live = StubLive()
        fake_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: stub_live if cid == self.cookie_id else None,
        )

        with (
            mock.patch.object(self.server.cookie_manager, 'manager', fake_manager),
            mock.patch.object(
                self.db,
                'get_pending_platform_confirm_states',
                return_value=[{'order_id': order_id, 'unit_index': 1}],
            ),
        ):
            r_confirm = self.client.post(f'/api/orders/{order_id}/confirm-retry', headers=self.auth_headers())
            self.assertEqual(r_confirm.status_code, 200)
            self.assertTrue(r_confirm.json()['success'])

            r_refresh = self.client.post(f'/api/orders/{order_id}/refresh', headers=self.auth_headers())
            self.assertEqual(r_refresh.status_code, 200)
            self.assertTrue(r_refresh.json()['success'])

            r_recover = self.client.post(
                '/api/orders/recover',
                json={'cookie_id': self.cookie_id, 'order_id': order_id, 'auto_deliver': True},
                headers=self.auth_headers(),
            )
            self.assertEqual(r_recover.status_code, 200)
            self.assertTrue(r_recover.json()['success'])
            self.assertTrue(r_recover.json()['delivered'])

        for key in ('confirm_retry', 'refresh', 'recover_fetch', 'recover_deliver'):
            self.assertEqual(recorded[key], [self.manager_loop_runner.loop], f'{key} 未在主循环执行')

    def test_yifan_api_uses_isolated_session_without_xianyu_session(self):
        """亦凡 API 卡券使用独立 ClientSession 与 DummyCookieJar，不复用闲鱼 self.session。"""
        instance = self._create_live_with_session_on_manager_loop()
        instance.session.post = mock.MagicMock(side_effect=AssertionError("不应复用闲鱼 self.session"))

        captured = {}

        class FakeResponse:
            status = 200

            async def text(self):
                return json.dumps({'code': 1, 'data': {'orderno': 'YF123456', 'usorderno': 'US789'}})

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        class FakeClientSession:
            def __init__(self, *args, **kwargs):
                captured['kwargs'] = kwargs

            def post(self, url, **kwargs):
                captured['url'] = url
                captured['post_kwargs'] = kwargs
                return FakeResponse()

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        rule = {
            'id': 301,
            'card_name': '亦凡测试卡券',
            'api_config': {
                'user_id': 'u100',
                'user_key': 'k200',
                'goods_id': 'g300',
                'api_url': 'https://yifan.example.invalid/dockapiv3/order/create',
                'require_account': False,
            },
        }
        with mock.patch.object(aiohttp, 'ClientSession', FakeClientSession):
            result = self.manager_loop_runner.run_coro(
                instance._get_yifan_api_card_content(rule, order_id='310000000099', item_id='i1', buyer_id='b1')
            )

        self.assertIsNotNone(result)
        self.assertIn('YF123456', result)
        self.assertEqual(captured.get('url'), 'https://yifan.example.invalid/dockapiv3/order/create')
        self.assertIsInstance(captured['kwargs'].get('cookie_jar'), aiohttp.DummyCookieJar)
        self.assertNotIn('headers', captured['kwargs'])
        instance.session.post.assert_not_called()

    def test_manual_deliver_api_503_fails_once_and_no_ws_fallback_on_manager_loop(self):
        """手动发货遇到 API 503 时仅发 1 次请求且不标记发货；无现成 WS 时兜底发送也在主循环执行。"""
        # 1) 503 场景
        order_fail = '310000000005'
        self._seed_order_and_api_rule(order_fail, 'item_fail_05', keyword='失败不重领专属词_05', path='/card/503')
        instance = self._create_live_with_session_on_manager_loop()
        recording_ws = RecordingWebSocket(self.manager_loop_runner.loop)
        instance.ws = recording_ws

        async def fake_fetch_order_detail(oid, *args, **kwargs):
            return {'order_id': oid, 'spec_parse_mode': 'no_spec', 'quantity': '1'}

        instance.fetch_order_detail_info = fake_fetch_order_detail

        fake_manager = SimpleNamespace(
            loop=self.manager_loop_runner.loop,
            get_xianyu_instance=lambda cid: instance if cid == self.cookie_id else None,
        )
        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            resp = self.client.post(f'/api/orders/{order_fail}/deliver', headers=self.auth_headers())
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertFalse(body['delivered'], body)

        self.assertEqual(len(self.api_server.requests), 1)
        self.assertEqual(recording_ws.sent_texts, [])
        self.assertEqual(self.db.get_order_by_id(order_fail).get('order_status'), 'pending_ship')

        # 2) 无现成 WS 时走 send_delivery_steps_once，同样调度在主循环执行
        self.api_server.reset()
        order_once = '310000000006'
        self._seed_order_and_api_rule(order_once, 'item_once_06', keyword='临时连接专属词_06', path='/card')
        instance.ws = None
        once_loops = []
        once_steps = []

        async def fake_send_once(toid, iid, steps):
            once_loops.append(asyncio.get_running_loop())
            once_steps.append(steps)

        async def fake_auto_confirm(oid, iid=None, retry_count=0):
            return {'success': True, 'order_id': oid}

        instance.send_delivery_steps_once = fake_send_once
        instance.auto_confirm = fake_auto_confirm

        with mock.patch.object(self.server.cookie_manager, 'manager', fake_manager):
            resp_once = self.client.post(f'/api/orders/{order_once}/deliver', headers=self.auth_headers())
            self.assertEqual(resp_once.status_code, 200)
            self.assertTrue(resp_once.json()['delivered'])

        self.assertEqual(len(self.api_server.requests), 1)
        self.assertEqual(once_loops, [self.manager_loop_runner.loop])
        self.assertEqual(once_steps[0][0]['content'], 'fixture-card-1')

    def test_api_card_logs_never_leak_auth_headers_or_query_secrets(self):
        """API 卡券日志不打印鉴权请求头和 URL 查询密钥。"""
        instance = self._create_live_with_session_on_manager_loop()
        logged_messages = []
        rule = self._make_api_rule(
            path='/card?api_key=TOP_SECRET_QUERY_KEY',
            method='POST',
            timeout=5,
            headers={'Authorization': 'Bearer TOP_SECRET_BEARER_TOKEN'},
            params={'order_id': '{order_id}', 'secret_field': 'SENSITIVE_PARAM_VALUE'},
        )
        with mock.patch.object(self.xianyu_module.logger, 'info', side_effect=lambda m, *a, **k: logged_messages.append(str(m))), \
             mock.patch.object(self.xianyu_module.logger, 'warning', side_effect=lambda m, *a, **k: logged_messages.append(str(m))), \
             mock.patch.object(self.xianyu_module.logger, 'error', side_effect=lambda m, *a, **k: logged_messages.append(str(m))):
            content = self.manager_loop_runner.run_coro(
                instance._get_api_card_content(rule, order_id='310000000007', item_id='i7', buyer_id='b7')
            )

        self.assertEqual(content, 'fixture-card-1')
        joined = '\n'.join(logged_messages)
        self.assertNotIn('TOP_SECRET_BEARER_TOKEN', joined)
        self.assertNotIn('TOP_SECRET_QUERY_KEY', joined)
        self.assertNotIn('SENSITIVE_PARAM_VALUE', joined)


if __name__ == '__main__':
    unittest.main()
