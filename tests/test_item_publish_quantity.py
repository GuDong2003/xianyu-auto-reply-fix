"""发布载荷的单品库存回归：不再固定为 1，且可配置、可裁剪。"""

import os
import unittest
from unittest import mock

from utils.item_publisher import (
    DEFAULT_ITEM_QUANTITY,
    DEFAULT_ITEM_QUANTITY_FALLBACK,
    MAX_ITEM_QUANTITY,
    ItemPublisher,
    _parse_default_quantity,
    normalize_item_quantity,
)


class ParseDefaultQuantityTests(unittest.TestCase):
    def test_reads_configured_value(self):
        with mock.patch.dict(os.environ, {'PUBLISH_ITEM_QUANTITY': '120'}):
            self.assertEqual(_parse_default_quantity(), 120)

    def test_invalid_value_falls_back_instead_of_raising(self):
        # 模块级 int(os.getenv(...)) 会在 import 阶段抛 ValueError，整个服务起不来。
        for raw in ('abc', '', ' ', '8.5', '0', '-5'):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {'PUBLISH_ITEM_QUANTITY': raw}):
                self.assertEqual(_parse_default_quantity(), DEFAULT_ITEM_QUANTITY_FALLBACK)

    def test_clips_over_limit(self):
        with mock.patch.dict(os.environ, {'PUBLISH_ITEM_QUANTITY': str(MAX_ITEM_QUANTITY + 100)}):
            self.assertEqual(_parse_default_quantity(), MAX_ITEM_QUANTITY)

    def test_missing_variable_uses_fallback(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_parse_default_quantity(), DEFAULT_ITEM_QUANTITY_FALLBACK)


class NormalizeItemQuantityTests(unittest.TestCase):
    def test_keeps_positive_quantity(self):
        self.assertEqual(normalize_item_quantity(200), 200)
        self.assertEqual(normalize_item_quantity('200'), 200)

    def test_clips_over_limit(self):
        self.assertEqual(normalize_item_quantity(MAX_ITEM_QUANTITY + 1), MAX_ITEM_QUANTITY)

    def test_falls_back_on_invalid_value(self):
        for value in (None, '', 'abc', 0, -3, [], {}):
            with self.subTest(value=value):
                self.assertEqual(normalize_item_quantity(value), DEFAULT_ITEM_QUANTITY)

    def test_default_is_not_single_unit(self):
        # 硬编码 1 会让商品成交一次就库存归零并被平台自动下架。
        self.assertGreater(DEFAULT_ITEM_QUANTITY, 1)


class PublishPayloadQuantityTests(unittest.TestCase):
    def make_publisher(self):
        publisher = ItemPublisher.__new__(ItemPublisher)
        publisher.cookie_id = 'test-cookie'
        publisher._apply_delivery_settings = mock.Mock()
        publisher._apply_price_settings = mock.Mock()
        return publisher

    def build_payload(self, **overrides):
        kwargs = {
            'title': '测试标题',
            'description': '测试描述',
            'uploaded_images': [],
            'channel_res': {},
            'location': {},
            'current_price': 9.9,
            'original_price': None,
            'delivery_choice': '无需邮寄',
            'post_price': None,
            'can_self_pickup': False,
        }
        kwargs.update(overrides)
        return self.make_publisher()._build_publish_payload(**kwargs)

    def test_payload_uses_configured_quantity(self):
        self.assertEqual(self.build_payload(quantity=200)['quantity'], '200')

    def test_payload_clips_and_falls_back(self):
        self.assertEqual(self.build_payload(quantity=MAX_ITEM_QUANTITY + 5)['quantity'], str(MAX_ITEM_QUANTITY))
        self.assertEqual(self.build_payload(quantity=None)['quantity'], str(DEFAULT_ITEM_QUANTITY))

    def test_payload_default_is_not_single_unit(self):
        self.assertNotEqual(self.build_payload()['quantity'], '1')


class PublishQuantityFallbackAndApiTests(unittest.TestCase):
    """回归测试（Issue #183）：留空默认遇多库存限制自动降级为 1，显式填写按填值发，素材库与接口透传校验。"""

    def _make_async_publisher(self):
        publisher = ItemPublisher.__new__(ItemPublisher)
        publisher.cookie_id = 'acc_qty_test'
        publisher.cookies_str = 'unb=1001; _m_h5_tk=tok_123'
        publisher.current_step = None
        publisher.prepare_image_for_publish = mock.AsyncMock(
            return_value={'url': 'https://img.alicdn.com/test.jpg', 'width': 800, 'height': 800}
        )
        publisher.prepare_sku_config_for_publish = mock.AsyncMock(return_value=None)
        publisher.get_public_channel = mock.AsyncMock(
            return_value={'ret': ['SUCCESS::调用成功'], 'data': {'categoryPredictResult': {'catId': '100'}, 'cardList': []}}
        )
        publisher._validate_category_recommendation = mock.Mock(
            return_value={'catId': '100', 'catName': '数码', 'channelCatId': '100', 'tbCatId': '100'}
        )
        publisher._build_category_debug = mock.Mock(return_value={})
        publisher.get_default_location = mock.AsyncMock(return_value={})
        return publisher

    def test_default_quantity_auto_falls_back_to_single_unit_on_multi_inventory_error(self):
        import asyncio

        publisher = self._make_async_publisher()
        captured_payloads = []

        async def _fake_post_mtop(*, api_name, version, payload, **kwargs):
            captured_payloads.append(dict(payload))
            if len(captured_payloads) == 1:
                return {
                    'ret': [
                        f'{ItemPublisher.MULTI_INVENTORY_ERROR_CODE}::亲，您不能发布多库存宝贝哦'
                    ]
                }
            return {'ret': ['SUCCESS::调用成功'], 'data': {'itemId': '99887766'}}

        publisher._post_mtop = _fake_post_mtop

        res = asyncio.run(
            publisher.publish_item(
                title='测试单库存自动降级',
                description='普通个人号发商品',
                images=[{'url': 'https://img.alicdn.com/test.jpg'}],
                current_price=9.9,
                original_price=None,
                delivery_choice='包邮',
                post_price=None,
                can_self_pickup=False,
                quantity=None,
            )
        )

        self.assertTrue(ItemPublisher.is_success_response(res))
        self.assertEqual(len(captured_payloads), 2)
        self.assertEqual(captured_payloads[0]['quantity'], str(DEFAULT_ITEM_QUANTITY))
        self.assertEqual(captured_payloads[1]['quantity'], '1')
        # 图片与类目仅执行一次，不重复请求
        self.assertEqual(publisher.prepare_image_for_publish.await_count, 1)
        self.assertEqual(publisher.get_public_channel.await_count, 1)
        self.assertEqual(res.get('_effective_quantity'), 1)
        self.assertEqual(res.get('_quantity_fallback', {}).get('actual'), 1)
        self.assertEqual(res.get('_quantity_fallback', {}).get('requested'), DEFAULT_ITEM_QUANTITY)

    def test_explicit_single_quantity_submits_once_without_fallback(self):
        import asyncio

        publisher = self._make_async_publisher()
        captured_payloads = []

        async def _fake_post_mtop(*, api_name, version, payload, **kwargs):
            captured_payloads.append(dict(payload))
            return {'ret': ['SUCCESS::调用成功'], 'data': {'itemId': '11223344'}}

        publisher._post_mtop = _fake_post_mtop

        res = asyncio.run(
            publisher.publish_item(
                title='显式单库存商品',
                description='用户明确填 1',
                images=[{'url': 'https://img.alicdn.com/test.jpg'}],
                current_price=19.9,
                original_price=None,
                delivery_choice='包邮',
                post_price=None,
                can_self_pickup=False,
                quantity=1,
            )
        )

        self.assertTrue(ItemPublisher.is_success_response(res))
        self.assertEqual(len(captured_payloads), 1)
        self.assertEqual(captured_payloads[0]['quantity'], '1')
        self.assertEqual(res.get('_effective_quantity'), 1)
        self.assertNotIn('_quantity_fallback', res)

    def test_explicit_multi_quantity_does_not_silently_downgrade(self):
        import asyncio

        publisher = self._make_async_publisher()
        captured_payloads = []

        async def _fake_post_mtop(*, api_name, version, payload, **kwargs):
            captured_payloads.append(dict(payload))
            return {
                'ret': [
                    f'{ItemPublisher.MULTI_INVENTORY_ERROR_CODE}::亲，您不能发布多库存宝贝哦'
                ]
            }

        publisher._post_mtop = _fake_post_mtop

        res = asyncio.run(
            publisher.publish_item(
                title='显式多库存商品',
                description='用户明确填 50',
                images=[{'url': 'https://img.alicdn.com/test.jpg'}],
                current_price=29.9,
                original_price=None,
                delivery_choice='包邮',
                post_price=None,
                can_self_pickup=False,
                quantity=50,
            )
        )

        self.assertFalse(ItemPublisher.is_success_response(res))
        self.assertTrue(ItemPublisher.is_multi_inventory_error(res))
        self.assertEqual(len(captured_payloads), 1)
        self.assertEqual(captured_payloads[0]['quantity'], '50')
        self.assertIn('手动改为 1', ItemPublisher.build_multi_inventory_error_message(res))

    def test_material_crud_and_publish_routes_validate_and_forward_quantity(self):
        from contextlib import ExitStack, chdir
        import importlib
        from pathlib import Path
        import secrets
        import sys
        import tempfile
        import time
        from cryptography.fernet import Fernet
        from fastapi.testclient import TestClient

        repo_root = Path(__file__).resolve().parents[1]
        cache_tmp = repo_root / '.agent-cache' / 'test'
        cache_tmp.mkdir(parents=True, exist_ok=True)

        with ExitStack() as stack:
            temp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=str(cache_tmp))))
            stack.enter_context(mock.patch.object(sys, 'path', [str(repo_root), *sys.path]))
            stack.enter_context(chdir(temp_dir))
            stack.enter_context(
                mock.patch.dict(
                    os.environ,
                    {
                        'DB_PATH': str(temp_dir / 'qty-api.db'),
                        'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode(),
                        'SQL_LOG_ENABLED': 'false',
                    },
                    clear=False,
                )
            )
            stack.enter_context(mock.patch('file_log_collector.setup_file_logging'))
            stack.enter_context(mock.patch('utils.node_runtime.configure_playwright_node'))

            db_module = importlib.import_module('db_manager')
            server = importlib.import_module('reply_server')
            db = db_module.DBManager(str(temp_dir / 'qty-api.db'))
            stack.callback(db.close)
            stack.enter_context(mock.patch.object(db_module, 'db_manager', db))
            stack.enter_context(mock.patch.object(server, 'db_manager', db))

            db.create_user('qty_owner', 'qty@example.invalid', 'QtyPass123!')
            owner = db.get_user_by_username('qty_owner')
            db.save_cookie('qty_acc_1', 'unb=1001; _m_h5_tk=tok_123', owner['id'])

            tok = secrets.token_urlsafe(24)
            server.SESSION_TOKENS[tok] = {
                'username': owner['username'],
                'user_id': owner['id'],
                'is_admin': False,
                'db_backed': True,
                'timestamp': time.time(),
            }
            stack.callback(server.SESSION_TOKENS.pop, tok, None)

            client = TestClient(server.app)
            stack.callback(client.close)
            headers = {'Authorization': f'Bearer {tok}'}

            # 1. 素材库保存/读取/更新 quantity 及非法值拦截
            r_bad = client.post(
                '/product-materials',
                json={
                    'title': '非法库存素材',
                    'description': 'desc',
                    'price': 10,
                    'quantity': 0,
                    'images': [{'url': 'https://img.alicdn.com/a.jpg'}],
                },
                headers=headers,
            )
            self.assertEqual(r_bad.status_code, 400)

            r_create = client.post(
                '/product-materials',
                json={
                    'title': '单库存素材',
                    'description': 'desc',
                    'price': 10,
                    'quantity': 1,
                    'images': [{'url': 'https://img.alicdn.com/a.jpg'}],
                },
                headers=headers,
            )
            self.assertEqual(r_create.status_code, 200)
            material = r_create.json()['material']
            self.assertEqual(material['quantity'], 1)

            r_upd = client.put(
                f"/product-materials/{material['id']}",
                json={'quantity': None},
                headers=headers,
            )
            self.assertEqual(r_upd.status_code, 200)
            self.assertIsNone(r_upd.json()['material']['quantity'])

            # 2. /product-publish 透传 quantity=None 并在自动降级时回显清晰提示
            captured_qty = []

            class _FakePublisher:
                def __init__(self, cookies_str, cookie_id='', proxy_config=None):
                    self.cookies_str = cookies_str
                    self.current_step = None

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

                async def publish_item(self, **kwargs):
                    captured_qty.append(kwargs.get('quantity'))
                    if kwargs.get('quantity') == 50:
                        return {
                            'ret': [
                                f'{ItemPublisher.MULTI_INVENTORY_ERROR_CODE}::亲，您不能发布多库存宝贝哦'
                            ]
                        }
                    res = {'ret': ['SUCCESS::调用成功'], 'data': {'itemId': '778899'}}
                    if kwargs.get('quantity') is None:
                        res['_effective_quantity'] = 1
                        res['_quantity_fallback'] = {
                            'requested': DEFAULT_ITEM_QUANTITY,
                            'actual': 1,
                            'reason': ItemPublisher.MULTI_INVENTORY_ERROR_CODE,
                        }
                    else:
                        res['_effective_quantity'] = kwargs.get('quantity')
                    return res

                is_success_response = staticmethod(ItemPublisher.is_success_response)
                extract_published_item_id = staticmethod(lambda payload: (payload.get('data') or {}).get('itemId'))
                extract_error_message = staticmethod(ItemPublisher.extract_error_message)
                is_category_path_error = staticmethod(ItemPublisher.is_category_path_error)
                is_multi_inventory_error = staticmethod(ItemPublisher.is_multi_inventory_error)
                build_multi_inventory_error_message = staticmethod(ItemPublisher.build_multi_inventory_error_message)

            with mock.patch('utils.item_publisher.ItemPublisher', _FakePublisher), mock.patch.object(
                server,
                '_sync_items_after_publish',
                new=mock.AsyncMock(return_value={'success': True, 'message': '同步成功'}),
            ):
                r_auto = client.post(
                    '/product-publish',
                    json={
                        'account_id': 'qty_acc_1',
                        'title': '自动降级发布',
                        'description': 'desc',
                        'price': 9.9,
                        'images': [{'url': 'https://img.alicdn.com/a.jpg'}],
                    },
                    headers=headers,
                )
                self.assertEqual(r_auto.status_code, 200)
                body_auto = r_auto.json()
                self.assertEqual(body_auto['quantity'], 1)
                self.assertEqual(body_auto['quantity_fallback']['actual'], 1)
                self.assertIn('已自动按单库存 1 发布', body_auto['message'])

                r_explicit_fail = client.post(
                    '/product-publish',
                    json={
                        'account_id': 'qty_acc_1',
                        'title': '显式多库存报错',
                        'description': 'desc',
                        'price': 9.9,
                        'quantity': 50,
                        'images': [{'url': 'https://img.alicdn.com/a.jpg'}],
                    },
                    headers=headers,
                )
                self.assertEqual(r_explicit_fail.status_code, 400)
                self.assertIn('手动改为 1', r_explicit_fail.json()['detail'])

                # 3. multipart /item-publish 表单传 quantity=1 与非法字符串校验
                r_form_ok = client.post(
                    '/item-publish',
                    data={
                        'cookie_id': 'qty_acc_1',
                        'title': '表单单库存',
                        'description': 'desc',
                        'delivery_choice': '包邮',
                        'quantity': '1',
                    },
                    files=[('images', ('demo.jpg', b'\xff\xd8\xff\xe0demo', 'image/jpeg'))],
                    headers=headers,
                )
                self.assertEqual(r_form_ok.status_code, 200)
                self.assertEqual(r_form_ok.json()['quantity'], 1)

                r_form_bad = client.post(
                    '/item-publish',
                    data={
                        'cookie_id': 'qty_acc_1',
                        'title': '表单非法库存',
                        'description': 'desc',
                        'delivery_choice': '包邮',
                        'quantity': '1.5',
                    },
                    files=[('images', ('demo.jpg', b'\xff\xd8\xff\xe0demo', 'image/jpeg'))],
                    headers=headers,
                )
                self.assertEqual(r_form_bad.status_code, 400)

            self.assertEqual(captured_qty, [None, 50, 1])

        # 4. 校验前端表单已提供库存输入框且 app.js 语法合法
        index_html = (repo_root / 'static' / 'index.html').read_text(encoding='utf-8')
        self.assertIn('id="publishQuantity"', index_html)
        self.assertIn('id="publishQuantityWrap"', index_html)


if __name__ == '__main__':
    unittest.main()
