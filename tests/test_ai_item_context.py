import json
import unittest

from utils.ai_item_context import (
    build_ai_item_info,
    extract_item_fields_from_pc_detail,
    extract_sku_rows,
    format_ai_item_context,
    format_item_auto_reply_context,
    readable_description,
    resolve_item_bargain_policy,
)


class AIItemContextTests(unittest.TestCase):
    def test_plain_and_structured_descriptions(self):
        for value in ('Readable description', json.dumps({'content': 'Readable description'}), {'description': 'Readable description'}):
            self.assertEqual(readable_description(value), 'Readable description')
        self.assertEqual(readable_description({'title': 'Title', 'internal': 'synthetic-private-marker'}), '暂无商品描述')
        self.assertEqual(readable_description('{malformed JSON'), '暂无商品描述')

    def test_explicit_description_preferred_and_bounded(self):
        self.assertEqual(readable_description({'content': 'Old description'}, 'Edited description'), 'Edited description')
        self.assertEqual(len(readable_description('a' * 5000)), 2000)

    def test_sku_config_keeps_each_price_and_zero_inventory(self):
        config = {'sku_config': {'enabled': True, 'properties': [{'name': '版本'}], 'items': [
            {'values': ['标准'], 'price': '12.30', 'quantity': 0},
            {'values': ['专业'], 'price': '45.60', 'quantity': 2},
        ]}}
        rows = extract_sku_rows(config)
        self.assertEqual(rows[0], {'spec': '版本: 标准', 'price': '12.30', 'quantity': 0})
        self.assertEqual(rows[1]['price'], '45.60')
        info = build_ai_item_info({'item_detail': json.dumps(config), 'item_price': '12.30-45.60'})
        prompt = format_ai_item_context(info)
        self.assertIn('12.30-45.60', prompt)
        self.assertIn('版本: 专业：45.60元', prompt)
        self.assertIn('库存0', prompt)
        self.assertIn('未明确规格时先询问', prompt)

    def test_platform_sku_price_is_in_cents(self):
        rows = extract_sku_rows({'itemSkuList': [{
            'propertyList': [{'propertyText': '颜色', 'valueText': '蓝色'}],
            'priceInCent': '1234', 'quantity': '3',
        }]})
        self.assertEqual(rows, [{'spec': '颜色: 蓝色', 'price': '12.34', 'quantity': 3}])

    def test_invalid_prices_and_unknown_stock_never_fall_back_to_zero(self):
        for price in (None, 'NaN', 'Infinity', '-1', True):
            rows = extract_sku_rows({'sku_config': {'properties': [{'name': '版本'}], 'items': [
                {'values': ['专业'], 'price': price, 'quantity': None},
            ]}})
            self.assertIsNone(rows[0]['price'])
            self.assertIsNone(rows[0]['quantity'])

    def test_malformed_spec_combinations_not_forwarded(self):
        value = {'sku_config': {'properties': [{'name': '颜色'}, {'name': '套餐'}], 'items': [
            {'values': ['蓝色'], 'price': 1},
            {'values': ['', '专业'], 'price': 2},
        ]}}
        self.assertEqual(extract_sku_rows(value), [])

    def test_item_specific_prompt_and_unresolved_multi_sku_rules(self):
        info = build_ai_item_info({
            'item_title': 'Synthetic item', 'item_detail': 'Description',
            'ai_prompt': '标准版12元，专业版需确认价格', 'is_multi_spec': True,
        })
        prompt = format_ai_item_context(info)
        self.assertIn('商品专属说明: 标准版12元', prompt)
        self.assertIn('价格或库存时说明尚需确认', prompt)
        self.assertEqual(info['price'], '未知')

    def test_zero_reference_price_is_preserved(self):
        self.assertEqual(build_ai_item_info({'item_price': 0})['price'], 0)

    def test_readable_description_supports_detail_and_nested_item_do(self):
        self.assertEqual(readable_description({'detail': 'Detail text'}), 'Detail text')
        self.assertEqual(
            readable_description({'data': {'itemDO': {'desc': 'Nested itemDO description'}}}),
            'Nested itemDO description',
        )

    def test_extract_item_fields_from_pc_detail_extracts_title_desc_and_skus(self):
        payload = {
            'data': {
                'itemDO': {
                    'title': '测试商品标题',
                    'desc': '成色99新，顺丰包邮',
                    'soldPrice': '199.00',
                    'categoryId': 50023914,
                    'itemSkuList': [{
                        'propertyList': [{'propertyText': '版本', 'valueText': '标准版'}],
                        'priceInCent': '19900',
                        'quantity': '2',
                    }],
                }
            }
        }
        fields = extract_item_fields_from_pc_detail(payload)
        self.assertIsNotNone(fields)
        self.assertEqual(fields['item_title'], '测试商品标题')
        self.assertEqual(fields['item_description'], '成色99新，顺丰包邮')
        self.assertEqual(fields['item_price'], '199.00')
        self.assertEqual(fields['item_category'], '50023914')
        self.assertTrue(fields['is_multi_spec'])
        built = build_ai_item_info(fields)
        self.assertEqual(built['desc'], '成色99新，顺丰包邮')
        self.assertEqual(built['sku_rows'], [{'spec': '版本: 标准版', 'price': '199.00', 'quantity': 2}])

        self.assertIsNone(extract_item_fields_from_pc_detail({'data': {'itemDO': {}}}))
        self.assertIsNone(extract_item_fields_from_pc_detail(None))

    def test_resolve_item_bargain_policy_modes_and_custom_ranges(self):
        base_settings = {
            'max_discount_percent': 10,
            'max_discount_amount': 50,
            'max_bargain_rounds': 3,
            'bargain_config': json.dumps({
                'mode': 'selected_only',
                'items': {
                    'item-a': {
                        'allow_bargain': True,
                        'min_price': 180,
                        'max_discount_percent': 15,
                        'max_discount_amount': 30,
                        'max_bargain_rounds': 2,
                    },
                    'item-b': {'allow_bargain': False},
                },
            }),
        }
        pol_a = resolve_item_bargain_policy(base_settings, 'item-a', item_price='200')
        self.assertTrue(pol_a['allow_bargain'])
        self.assertEqual(pol_a['min_price'], 180.0)
        self.assertEqual(pol_a['max_discount_percent'], 15)
        self.assertEqual(pol_a['max_discount_amount'], 30.0)
        self.assertEqual(pol_a['max_bargain_rounds'], 2)
        self.assertIn('180 ~ 200', pol_a['summary'])

        pol_b = resolve_item_bargain_policy(base_settings, 'item-b', item_price='200')
        self.assertFalse(pol_b['allow_bargain'])
        self.assertIn('不支持议价', pol_b['summary'])

        pol_c = resolve_item_bargain_policy(base_settings, 'item-c', item_price='200')
        self.assertFalse(pol_c['allow_bargain'])

        all_except_settings = {
            **base_settings,
            'bargain_config': json.dumps({
                'mode': 'all_except_disabled',
                'items': {'item-b': {'allow_bargain': False}},
            }),
        }
        self.assertTrue(resolve_item_bargain_policy(all_except_settings, 'item-c')['allow_bargain'])
        self.assertFalse(resolve_item_bargain_policy(all_except_settings, 'item-b')['allow_bargain'])

        none_settings = {**base_settings, 'bargain_config': json.dumps({'mode': 'none', 'items': {'item-a': {'allow_bargain': True}}})}
        self.assertFalse(resolve_item_bargain_policy(none_settings, 'item-a')['allow_bargain'])

    def test_format_item_auto_reply_context_and_prompt_injection(self):
        ctx = format_item_auto_reply_context(
            '拍下后自动发卡密，请查收',
            [
                {'keyword': '怎么发货', 'reply': '24小时自动发货', 'type': 'text'},
                {'keyword': '实拍图', 'reply': 'https://example.invalid/a.png', 'type': 'image'},
            ],
        )
        self.assertIn('指定商品自动回复内容', ctx)
        self.assertIn('拍下后自动发卡密', ctx)
        self.assertIn('怎么发货', ctx)
        self.assertNotIn('实拍图', ctx)
        info = build_ai_item_info({'item_title': '测试卡密', 'item_detail': '秒发'}, auto_reply_context=ctx)
        prompt = format_ai_item_context(info)
        self.assertIn('商品自动回复参考内容', prompt)
        self.assertIn('24小时自动发货', prompt)


if __name__ == '__main__':
    unittest.main()
