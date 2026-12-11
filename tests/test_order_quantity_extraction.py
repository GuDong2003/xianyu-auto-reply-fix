"""无规格订单数量提取与页面文本兜底防误匹配回归测试。

避免无规格订单在缺失 .sku--u_ddZval 时回退到整页 body 文本，
把订单页底部推荐商品标题中的型号（如 X200、X16）通过宽松正则误判为购买数量。
"""

import unittest
from unittest.mock import AsyncMock

from utils.order_detail_fetcher import OrderDetailFetcher


class _DummyElement:
    def __init__(self, text: str):
        self._text = text

    async def text_content(self):
        return self._text


class _DummyPage:
    def __init__(self, body_text: str, sku_texts=None):
        self._body_text = body_text
        self._sku_texts = list(sku_texts or [])

    async def inner_text(self, selector: str):
        return self._body_text

    async def query_selector_all(self, selector: str):
        if selector == '.sku--u_ddZval':
            return [_DummyElement(t) for t in self._sku_texts]
        return []

    async def evaluate(self, *args, **kwargs):
        return []

    async def content(self):
        return f"<html><body>{self._body_text}</body></html>"


class _DummyResponse:
    def __init__(self, url: str, payload: dict):
        self.status = 200
        self.url = url
        self.headers = {'content-type': 'application/json'}
        self._payload = payload

    async def json(self):
        return self._payload


class TestOrderQuantityExtraction(unittest.IsolatedAsyncioTestCase):
    def _make_fetcher(self, body_text: str = '', sku_texts=None) -> OrderDetailFetcher:
        fetcher = OrderDetailFetcher(cookie_string='unb=10001; cookie2=test', headless=True, cookie_id_for_log='test')
        fetcher.page = _DummyPage(body_text=body_text, sku_texts=sku_texts)
        fetcher._check_browser_status = AsyncMock(return_value=True)
        return fetcher

    async def test_recommended_x200_in_body_does_not_become_qty_200(self):
        body = (
            "订单详情\n"
            "等待买家付款\n"
            "示例无规格虚拟商品\n"
            "实付款 ¥0.26\n"
            "猜你喜欢\n"
            "vivo X200 Pro 原装手机壳 ¥55\n"
            "出闲置 数量200个 打包带走\n"
        )
        fetcher = self._make_fetcher(body_text=body, sku_texts=[])
        fetcher._reset_amount_capture('1000000000000000001')
        resp = _DummyResponse(
            url='https://h5api.m.goofish.com/h5/mtop.idle.web.trade.order.detail/1.0/?t=1',
            payload={
                'api': 'mtop.idle.web.trade.order.detail',
                'ret': ['SUCCESS::调用成功'],
                'data': {
                    'orderId': '1000000000000000001',
                    'components': [
                        {
                            'data': {
                                'itemInfo': {'title': '示例无规格虚拟商品'},
                                'priceInfo': {'amount': {'title': '实付款', 'value': '0.26'}},
                            }
                        }
                    ],
                },
            },
        )
        await fetcher._process_order_detail_response(resp, '1000000000000000001')

        result = await fetcher._get_sku_content()
        self.assertEqual(result.get('amount'), '0.26')
        self.assertEqual(result.get('quantity'), '1')

    async def test_recommended_x16_in_body_does_not_become_qty_16(self):
        body = (
            "订单详情\n"
            "示例无规格虚拟商品\n"
            "猜你喜欢\n"
            "全新未拆封 X16 保护膜\n"
            "二手小风扇 x16 配件\n"
        )
        fetcher = self._make_fetcher(body_text=body, sku_texts=[])
        fetcher._reset_amount_capture('1000000000000000002')
        resp = _DummyResponse(
            url='https://h5api.m.goofish.com/h5/mtop.idle.web.trade.order.detail/1.0/?t=1',
            payload={
                'api': 'mtop.idle.web.trade.order.detail',
                'ret': ['SUCCESS::调用成功'],
                'data': {
                    'orderId': '1000000000000000002',
                    'components': [
                        {
                            'data': {
                                'itemInfo': {'title': '示例无规格虚拟商品'},
                                'priceInfo': {'amount': {'title': '实付款', 'value': '0.26'}},
                            }
                        }
                    ],
                },
            },
        )
        await fetcher._process_order_detail_response(resp, '1000000000000000002')

        result = await fetcher._get_sku_content()
        self.assertEqual(result.get('amount'), '0.26')
        self.assertEqual(result.get('quantity'), '1')

    async def test_no_spec_structured_buy_amount_is_extracted_even_with_body_noise(self):
        body = "订单详情\n猜你喜欢\nvivo X200 手机壳 ¥55\n"
        fetcher = self._make_fetcher(body_text=body, sku_texts=[])
        fetcher._reset_amount_capture('1000000000000000003')
        resp = _DummyResponse(
            url='https://h5api.m.goofish.com/h5/mtop.idle.web.trade.order.detail/1.0/?t=1',
            payload={
                'api': 'mtop.idle.web.trade.order.detail',
                'ret': ['SUCCESS::调用成功'],
                'data': {
                    'orderId': '1000000000000000003',
                    'components': [
                        {
                            'data': {
                                'itemInfo': {'title': '无规格商品', 'buyAmount': 3},
                                'priceInfo': {'amount': {'title': '实付款', 'value': '1.38'}},
                            }
                        }
                    ],
                },
            },
        )
        await fetcher._process_order_detail_response(resp, '1000000000000000003')

        result = await fetcher._get_sku_content()
        self.assertEqual(result.get('amount'), '1.38')
        self.assertEqual(result.get('quantity'), '3')

    async def test_structured_quantity_ignores_noise_paths_and_invalid_values(self):
        fetcher = self._make_fetcher(body_text='订单详情\n', sku_texts=[])
        fetcher._reset_amount_capture('1000000000000000004')
        resp = _DummyResponse(
            url='https://h5api.m.goofish.com/h5/mtop.idle.web.trade.order.detail/1.0/?t=1',
            payload={
                'api': 'mtop.idle.web.trade.order.detail',
                'ret': ['SUCCESS::调用成功'],
                'data': {
                    'orderId': '1000000000000000004',
                    'recommendItems': [{'itemInfo': {'buyAmount': 50}}],
                    'coinInfo': {'count': 99, 'buyAmount': 88},
                    'components': [
                        {
                            'data': {
                                'itemInfo': {'title': '商品', 'buyAmount': True, 'count': '满200减10', 'num': 1796951932},
                                'priceInfo': {'amount': {'title': '实付款', 'value': '0.46'}},
                            }
                        }
                    ],
                },
            },
        )
        await fetcher._process_order_detail_response(resp, '1000000000000000004')

        result = await fetcher._get_sku_content()
        self.assertEqual(result.get('quantity'), '1')

    async def test_primary_sku_dom_and_multi_spec_structured_still_work(self):
        fetcher_dom = self._make_fetcher(body_text='订单详情\n', sku_texts=['套餐:天卡', 'x4'])
        fetcher_dom._reset_amount_capture('1000000000000000005')
        res_dom = await fetcher_dom._get_sku_content()
        self.assertEqual(res_dom.get('spec_name'), '套餐')
        self.assertEqual(res_dom.get('spec_value'), '天卡')
        self.assertEqual(res_dom.get('quantity'), '4')

        fetcher_api = self._make_fetcher(body_text='订单详情\nvivo X200\n', sku_texts=[])
        fetcher_api._reset_amount_capture('1000000000000000006')
        resp = _DummyResponse(
            url='https://h5api.m.goofish.com/h5/mtop.idle.web.trade.order.detail/1.0/?t=1',
            payload={
                'api': 'mtop.idle.web.trade.order.detail',
                'ret': ['SUCCESS::调用成功'],
                'data': {
                    'orderId': '1000000000000000006',
                    'components': [
                        {
                            'data': {
                                'itemInfo': {'skuInfo': '时长:月卡', 'buyAmount': 2},
                                'priceInfo': {'amount': {'title': '实付款', 'value': '10.00'}},
                            }
                        }
                    ],
                },
            },
        )
        await fetcher_api._process_order_detail_response(resp, '1000000000000000006')
        res_api = await fetcher_api._get_sku_content()
        self.assertEqual(res_api.get('spec_name'), '时长')
        self.assertEqual(res_api.get('spec_value'), '月卡')
        self.assertEqual(res_api.get('quantity'), '2')

    def test_strict_text_fallback_only_accepts_standalone_quantity_lines(self):
        fetcher = self._make_fetcher()
        self.assertEqual(fetcher._extract_sku_from_text("订单详情\n数量：5\n").get('quantity'), '5')
        self.assertEqual(fetcher._extract_sku_from_text("订单详情\n购买数量: x3\n").get('quantity'), '3')
        self.assertEqual(fetcher._extract_sku_from_text("订单详情\n数量 x2\n").get('quantity'), '2')
        self.assertIsNone(fetcher._extract_sku_from_text("猜你喜欢\nvivo X200 手机壳\n").get('quantity'))
        self.assertIsNone(fetcher._extract_sku_from_text("猜你喜欢\n出闲置 数量200个\n").get('quantity'))
        self.assertIsNone(fetcher._extract_sku_from_text("订单详情\n数量：0\n").get('quantity'))

    async def test_non_order_components_out_of_scope_and_ambiguous_counts_are_ignored(self):
        fetcher = self._make_fetcher(body_text='订单详情\n', sku_texts=[])
        fetcher._reset_amount_capture('1000000000000000007')
        resp = _DummyResponse(
            url='https://h5api.m.goofish.com/h5/mtop.idle.web.trade.order.detail/1.0/?t=1',
            payload={
                'api': 'mtop.idle.web.trade.order.detail',
                'ret': ['SUCCESS::调用成功'],
                'data': {
                    'orderId': '1000000000000000007',
                    'itemCount': 77,
                    'buyNum': 66,
                    'components': [
                        {
                            'render': 'recommendVO',
                            'data': {'itemInfo': {'buyAmount': 50}},
                        },
                        {
                            'render': 'sellerInfoVO',
                            'data': {'itemCount': 45, 'buyNum': 12},
                        },
                        {
                            'render': 'orderStatusVO',
                            'data': {'orderStatusInfo': {'title': '买家已付款，请尽快发货'}, 'buyNum': 9},
                        },
                        {
                            'render': 'orderInfoVO',
                            'data': {
                                'sellerInfo': {'buyAmount': 33},
                                'otherCard': {'itemCount': 22},
                                'itemInfo': {'title': '无规格单件商品', 'num': 99, 'count': 50},
                                'priceInfo': {'amount': {'title': '实付款', 'value': '0.26'}},
                            },
                        },
                    ],
                },
            },
        )
        await fetcher._process_order_detail_response(resp, '1000000000000000007')

        result = await fetcher._get_sku_content()
        self.assertEqual(result.get('quantity'), '1')

    async def test_wrong_order_failed_ret_and_stale_order_responses_are_rejected(self):
        fetcher = self._make_fetcher(body_text='订单详情\n', sku_texts=[])
        fetcher._reset_amount_capture('1000000000000000008')

        wrong_order_resp = _DummyResponse(
            url='https://h5api.m.goofish.com/h5/mtop.idle.web.trade.order.detail/1.0/?t=1',
            payload={
                'api': 'mtop.idle.web.trade.order.detail',
                'ret': ['SUCCESS::调用成功'],
                'data': {
                    'orderId': '9999999999999999999',
                    'components': [{'data': {'itemInfo': {'buyAmount': 8}}}],
                },
            },
        )
        failed_ret_resp = _DummyResponse(
            url='https://h5api.m.goofish.com/h5/mtop.idle.web.trade.order.detail/1.0/?t=2',
            payload={
                'api': 'mtop.idle.web.trade.order.detail',
                'ret': ['FAIL_SYS_SESSION_EXPIRED::会话过期'],
                'data': {
                    'orderId': '1000000000000000008',
                    'components': [{'data': {'itemInfo': {'buyAmount': 7}}}],
                },
            },
        )
        stale_task_resp = _DummyResponse(
            url='https://h5api.m.goofish.com/h5/mtop.idle.web.trade.order.detail/1.0/?t=3',
            payload={
                'api': 'mtop.idle.web.trade.order.detail',
                'ret': ['SUCCESS::调用成功'],
                'data': {
                    'orderId': '1000000000000000000',
                    'components': [{'data': {'itemInfo': {'buyAmount': 6}}}],
                },
            },
        )

        await fetcher._process_order_detail_response(wrong_order_resp, '1000000000000000008')
        await fetcher._process_order_detail_response(failed_ret_resp, '1000000000000000008')
        await fetcher._process_order_detail_response(stale_task_resp, '1000000000000000000')

        result = await fetcher._get_sku_content()
        self.assertEqual(result.get('quantity'), '1')

    async def test_quantity_priority_and_top_score_conflict_fail_closed(self):
        # buyAmount 优先级高于 itemCount（不按字段名字典序反选）
        fetcher_priority = self._make_fetcher(body_text='订单详情\n', sku_texts=[])
        fetcher_priority._reset_amount_capture('1000000000000000009')
        resp_priority = _DummyResponse(
            url='https://h5api.m.goofish.com/h5/mtop.idle.web.trade.order.detail/1.0/?t=1',
            payload={
                'api': 'mtop.idle.web.trade.order.detail',
                'ret': ['SUCCESS::调用成功'],
                'data': {
                    'orderId': '1000000000000000009',
                    'components': [
                        {
                            'render': 'sellerOrderInfoVO',
                            'data': {
                                'itemInfo': {'buyAmount': 2, 'itemCount': 5},
                            },
                        }
                    ],
                },
            },
        )
        await fetcher_priority._process_order_detail_response(resp_priority, '1000000000000000009')
        res_priority = await fetcher_priority._get_sku_content()
        self.assertEqual(res_priority.get('quantity'), '2')

        # 最高分同级候选数值冲突时保守退回 1
        fetcher_conflict = self._make_fetcher(body_text='订单详情\n', sku_texts=[])
        fetcher_conflict._reset_amount_capture('1000000000000000010')
        resp_conflict = _DummyResponse(
            url='https://h5api.m.goofish.com/h5/mtop.idle.web.trade.order.detail/1.0/?t=1',
            payload={
                'api': 'mtop.idle.web.trade.order.detail',
                'ret': ['SUCCESS::调用成功'],
                'data': {
                    'orderId': '1000000000000000010',
                    'components': [
                        {
                            'render': 'orderInfoVO',
                            'data': {
                                'itemInfo': {'buyAmount': 2, 'buyNum': 5},
                            },
                        }
                    ],
                },
            },
        )
        await fetcher_conflict._process_order_detail_response(resp_conflict, '1000000000000000010')
        res_conflict = await fetcher_conflict._get_sku_content()
        self.assertEqual(res_conflict.get('quantity'), '1')

    async def test_buy_count_and_labeled_quantity_and_multi_spec_strict_noise(self):
        fetcher_buy_count = self._make_fetcher(body_text='订单详情\n', sku_texts=[])
        fetcher_buy_count._reset_amount_capture('1000000000000000011')
        resp_buy_count = _DummyResponse(
            url='https://h5api.m.goofish.com/h5/mtop.idle.web.trade.order.detail/1.0/?t=1',
            payload={
                'api': 'mtop.idle.web.trade.order.detail',
                'ret': ['SUCCESS::调用成功'],
                'data': {
                    'orderId': '1000000000000000011',
                    'components': [
                        {
                            'render': 'orderInfoVO',
                            'data': {
                                'itemInfo': {'title': '无规格商品', 'buyCount': '4件'},
                            },
                        }
                    ],
                },
            },
        )
        await fetcher_buy_count._process_order_detail_response(resp_buy_count, '1000000000000000011')
        res_buy_count = await fetcher_buy_count._get_sku_content()
        self.assertEqual(res_buy_count.get('quantity'), '4')

        fetcher_labeled = self._make_fetcher(body_text='订单详情\n', sku_texts=[])
        fetcher_labeled._reset_amount_capture('1000000000000000012')
        resp_labeled = _DummyResponse(
            url='https://h5api.m.goofish.com/h5/mtop.idle.web.trade.order.detail/1.0/?t=1',
            payload={
                'api': 'mtop.idle.web.trade.order.detail',
                'ret': ['SUCCESS::调用成功'],
                'data': {
                    'orderId': '1000000000000000012',
                    'components': [
                        {
                            'render': 'orderInfoVO',
                            'data': {
                                'itemInfo': {'title': '商品信息', 'label': '购买数量：', 'value': 'x3'},
                            },
                        }
                    ],
                },
            },
        )
        await fetcher_labeled._process_order_detail_response(resp_labeled, '1000000000000000012')
        res_labeled = await fetcher_labeled._get_sku_content()
        self.assertEqual(res_labeled.get('quantity'), '3')

        # 多规格结构化路径也严格过滤非数量文案与泛化 num/count
        fetcher_multi = self._make_fetcher(body_text='订单详情\n', sku_texts=[])
        fetcher_multi._reset_amount_capture('1000000000000000013')
        resp_multi = _DummyResponse(
            url='https://h5api.m.goofish.com/h5/mtop.idle.web.trade.order.detail/1.0/?t=1',
            payload={
                'api': 'mtop.idle.web.trade.order.detail',
                'ret': ['SUCCESS::调用成功'],
                'data': {
                    'orderId': '1000000000000000013',
                    'components': [
                        {
                            'render': 'orderInfoVO',
                            'data': {
                                'itemInfo': {
                                    'skuInfo': '时长:月卡',
                                    'buyAmount': True,
                                    'count': '满200减10',
                                    'num': 99,
                                },
                            },
                        }
                    ],
                },
            },
        )
        await fetcher_multi._process_order_detail_response(resp_multi, '1000000000000000013')
        res_multi = await fetcher_multi._get_sku_content()
        self.assertEqual(res_multi.get('spec_name'), '时长')
        self.assertEqual(res_multi.get('spec_value'), '月卡')
        self.assertEqual(res_multi.get('quantity'), '1')


if __name__ == '__main__':
    unittest.main()
