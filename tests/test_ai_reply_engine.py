"""AI 回复引擎与测试接口回归测试（覆盖 #146 推理模型空正文、URL 归一化与未保存表单试跑）。"""

from contextlib import ExitStack, chdir
import importlib
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from loguru import logger
import requests


def _mock_response(status_code: int = 200, json_data=None, text: str = ''):
    resp = mock.Mock(spec=requests.Response)
    resp.status_code = status_code
    if json_data is not None:
        resp.json.return_value = json_data
        resp.text = text or json.dumps(json_data, ensure_ascii=False)
    else:
        resp.json.side_effect = ValueError('invalid json')
        resp.text = text
    return resp


class AIReplyEngineUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.resources = ExitStack()
        cls.addClassCleanup(cls.resources.close)
        cls.temp_dir = cls.resources.enter_context(tempfile.TemporaryDirectory())
        repo_root = str(Path(__file__).resolve().parents[1])
        cls.resources.enter_context(mock.patch.object(sys, 'path', [repo_root, *sys.path]))
        cls.resources.enter_context(chdir(cls.temp_dir))
        cls.resources.enter_context(mock.patch.dict(os.environ, {
            'DB_PATH': str(Path(cls.temp_dir) / 'ai-engine.db'),
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode(),
            'SQL_LOG_ENABLED': 'false',
        }))
        cls.resources.enter_context(mock.patch.object(logger, '_log'))
        db_was_loaded = 'db_manager' in sys.modules
        cls.db_module = importlib.import_module('db_manager')
        if not db_was_loaded:
            cls.resources.callback(cls.db_module.db_manager.close)
        cls.db = cls.db_module.DBManager(str(Path(cls.temp_dir) / 'ai-engine-fixtures.db'))
        cls.resources.callback(cls.db.close)
        cls.engine_module = importlib.import_module('ai_reply_engine')
        cls.resources.enter_context(mock.patch.object(cls.engine_module, 'db_manager', cls.db))

    def setUp(self):
        self.engine = self.engine_module.AIReplyEngine()
        self.ErrorCls = self.engine_module.AIReplyGenerationError

    def test_normalize_api_url_deduplicates_endpoints_and_preserves_version_paths(self):
        cases = [
            ('https://openrouter.ai/api/v1', '/chat/completions', 'https://openrouter.ai/api/v1/chat/completions'),
            ('https://openrouter.ai/api/v1/chat/completions', '/chat/completions', 'https://openrouter.ai/api/v1/chat/completions'),
            ('https://openrouter.ai/api/v1/chat/completions/', '/chat/completions', 'https://openrouter.ai/api/v1/chat/completions'),
            ('https://open.bigmodel.cn/api/paas/v4', '/chat/completions', 'https://open.bigmodel.cn/api/paas/v4/chat/completions'),
            ('https://ark.cn-beijing.volces.com/api/v3/', '/chat/completions', 'https://ark.cn-beijing.volces.com/api/v3/chat/completions'),
            ('http://localhost:11434', '/chat/completions', 'http://localhost:11434/v1/chat/completions'),
            ('https://proxy.example.invalid/v1/chat/completions?foo=1', '/chat/completions', 'https://proxy.example.invalid/v1/chat/completions?foo=1'),
            ('https://api.openai.com/v1/responses', '/responses', 'https://api.openai.com/v1/responses'),
            ('https://api.openai.com', '/responses', 'https://api.openai.com/v1/responses'),
            ('https://api.anthropic.com/v1/messages', '/messages', 'https://api.anthropic.com/v1/messages'),
            ('https://api.anthropic.com', '/messages', 'https://api.anthropic.com/v1/messages'),
        ]
        for base_url, suffix, expected in cases:
            with self.subTest(base_url=base_url, suffix=suffix):
                self.assertEqual(self.engine._normalize_api_url(base_url, suffix), expected)

        for invalid in ('', '   ', 'ftp://example.invalid/v1', 'not-a-url'):
            with self.subTest(invalid=invalid):
                with self.assertRaises(self.ErrorCls):
                    self.engine._normalize_api_url(invalid, '/chat/completions')

    def test_azure_url_builder_handles_path_and_api_version(self):
        self.assertEqual(
            self.engine._build_azure_openai_url('https://demo.openai.azure.com/openai/deployments/gpt4'),
            'https://demo.openai.azure.com/openai/deployments/gpt4/chat/completions?api-version=2024-02-01',
        )
        self.assertEqual(
            self.engine._build_azure_openai_url(
                'https://demo.openai.azure.com/openai/deployments/gpt4/chat/completions?api-version=2025-01-01'
            ),
            'https://demo.openai.azure.com/openai/deployments/gpt4/chat/completions?api-version=2025-01-01',
        )

    def test_openai_chat_reasoning_null_content_and_list_content(self):
        settings = {
            'base_url': 'https://openrouter.ai/api/v1/chat/completions',
            'api_key': 'sk-secret-value-123',
            'model_name': 'stealth/tinsel-alpha',
            'api_type': 'openai',
        }
        messages = [{'role': 'user', 'content': '你好'}]

        # 1) 推理耗尽导致 content=None 时，不抛 AttributeError，而是抛出包含 finish_reason 的可读异常
        null_resp = _mock_response(200, {
            'choices': [{
                'finish_reason': 'length',
                'message': {
                    'role': 'assistant',
                    'content': None,
                    'reasoning': 'let me think...',
                },
            }],
        })
        with mock.patch('ai_reply_engine.requests.post', return_value=null_resp) as post_mock:
            with self.assertRaises(self.ErrorCls) as ctx:
                self.engine._call_openai_chat_api(settings, messages)
            self.assertIn('finish_reason=length', ctx.exception.user_message)
            self.assertEqual(ctx.exception.finish_reason, 'length')
            called_url = post_mock.call_args.args[0]
            self.assertEqual(called_url, 'https://openrouter.ai/api/v1/chat/completions')
            self.assertEqual(post_mock.call_args.kwargs['json']['max_tokens'], self.engine_module.DEFAULT_MAX_TOKENS)
            self.assertEqual(post_mock.call_args.kwargs['timeout'], self.engine_module.DEFAULT_REQUEST_TIMEOUT)

        # 2) content 为结构化列表时，跳过 thinking 块并提取可见文本
        list_resp = _mock_response(200, {
            'choices': [{
                'finish_reason': 'stop',
                'message': {
                    'role': 'assistant',
                    'content': [
                        {'type': 'thinking', 'text': 'internal reasoning'},
                        {'type': 'text', 'text': '亲，这个可以小刀5元哦'},
                    ],
                },
            }],
        })
        with mock.patch('ai_reply_engine.requests.post', return_value=list_resp):
            self.assertEqual(self.engine._call_openai_chat_api(settings, messages), '亲，这个可以小刀5元哦')

        # 3) refusal 字段清晰透传
        refusal_resp = _mock_response(200, {
            'choices': [{
                'finish_reason': 'stop',
                'message': {
                    'role': 'assistant',
                    'content': None,
                    'refusal': 'safety policy triggered',
                },
            }],
        })
        with mock.patch('ai_reply_engine.requests.post', return_value=refusal_resp):
            with self.assertRaises(self.ErrorCls) as ctx:
                self.engine._call_openai_chat_api(settings, messages)
            self.assertIn('safety policy triggered', ctx.exception.user_message)

    def test_azure_responses_anthropic_gemini_dashscope_null_and_thinking_guards(self):
        messages = [{'role': 'system', 'content': '你是客服'}, {'role': 'user', 'content': '包邮吗'}]

        # Azure OpenAI content=None 不崩溃
        azure_settings = {
            'base_url': 'https://demo.openai.azure.com/openai/deployments/o3',
            'api_key': 'azure-secret-key',
            'model_name': 'o3',
            'api_type': 'azure_openai',
        }
        with mock.patch('ai_reply_engine.requests.post', return_value=_mock_response(200, {
            'choices': [{'finish_reason': 'length', 'message': {'content': None}}],
        })):
            with self.assertRaises(self.ErrorCls) as ctx:
                self.engine._call_azure_openai_api(azure_settings, messages)
            self.assertIn('finish_reason=length', ctx.exception.user_message)

        # OpenAI Responses output_text=None 时回退 output 数组并跳过 reasoning 块
        resp_settings = {
            'base_url': 'https://api.openai.com/v1/responses',
            'api_key': 'sk-resp-secret',
            'model_name': 'o4-mini',
            'api_type': 'openai_responses',
        }
        with mock.patch('ai_reply_engine.requests.post', return_value=_mock_response(200, {
            'output_text': None,
            'output': [
                {'type': 'reasoning', 'summary': []},
                {'type': 'message', 'content': [{'type': 'output_text', 'text': '  默认包邮的亲  '}]},
            ],
        })):
            self.assertEqual(self.engine._call_openai_responses_api(resp_settings, messages), '默认包邮的亲')

        with mock.patch('ai_reply_engine.requests.post', return_value=_mock_response(200, {
            'output_text': None,
            'status': 'incomplete',
            'incomplete_details': {'reason': 'max_output_tokens'},
            'output': [{'type': 'reasoning'}],
        })):
            with self.assertRaises(self.ErrorCls) as ctx:
                self.engine._call_openai_responses_api(resp_settings, messages)
            self.assertIn('max_output_tokens', ctx.exception.user_message)

        # Anthropic 跳过 thinking 块
        anth_settings = {
            'base_url': 'https://api.anthropic.com/v1/messages',
            'api_key': 'sk-ant-secret',
            'model_name': 'claude-sonnet-4-5',
            'api_type': 'anthropic',
        }
        with mock.patch('ai_reply_engine.requests.post', return_value=_mock_response(200, {
            'stop_reason': 'end_turn',
            'content': [
                {'type': 'thinking', 'thinking': 'hidden chain'},
                {'type': 'text', 'text': '包邮发货的'},
            ],
        })):
            self.assertEqual(self.engine._call_anthropic_api(anth_settings, messages), '包邮发货的')

        # Gemini 跳过 thought=True 块，且异常中脱敏 ?key=
        gem_settings = {
            'base_url': '',
            'api_key': 'AIzaSyTestSecretKey999',
            'model_name': 'gemini-2.5-flash',
            'api_type': 'gemini',
        }
        with mock.patch('ai_reply_engine.requests.post', return_value=_mock_response(200, {
            'candidates': [{
                'finishReason': 'STOP',
                'content': {
                    'parts': [
                        {'thought': True, 'text': 'secret thought'},
                        {'text': '江浙沪包邮'},
                    ],
                },
            }],
        })):
            self.assertEqual(self.engine._call_gemini_api(gem_settings, messages), '江浙沪包邮')

        with mock.patch(
            'ai_reply_engine.requests.post',
            side_effect=requests.exceptions.RequestException(
                'HTTPS error for https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key=AIzaSyTestSecretKey999'
            ),
        ):
            with self.assertRaises(self.ErrorCls) as ctx:
                self.engine._call_gemini_api(gem_settings, messages)
            self.assertNotIn('AIzaSyTestSecretKey999', ctx.exception.user_message)

        # DashScope 应用模式 output.text=None 不崩溃
        ds_settings = {
            'base_url': 'https://dashscope.aliyuncs.com/api/v1/apps/app-demo-123/completion',
            'api_key': 'sk-ds-secret',
            'model_name': 'qwen-plus',
            'api_type': 'dashscope',
        }
        with mock.patch('ai_reply_engine.requests.post', return_value=_mock_response(200, {
            'output': {'text': None, 'finish_reason': 'length'},
        })):
            with self.assertRaises(self.ErrorCls) as ctx:
                self.engine._call_dashscope_api(ds_settings, messages)
            self.assertIn('finish_reason=length', ctx.exception.user_message)

    def test_openai_responses_skips_temperature_for_gpt5_and_reasoning_models(self):
        messages = [{'role': 'user', 'content': '包邮吗'}]
        ok_resp = _mock_response(200, {'output_text': '包邮的亲'})

        for model_name in ('gpt-5.6-luna', 'openai/gpt-5-mini', 'o1', 'o3-mini', 'o4-mini'):
            with self.subTest(model_name=model_name):
                settings = {
                    'base_url': 'https://api.example.invalid/v1',
                    'api_key': 'sk-test',
                    'model_name': model_name,
                    'api_type': 'openai_responses',
                }
                with mock.patch('ai_reply_engine.requests.post', return_value=ok_resp) as post_mock:
                    self.assertEqual(self.engine._call_openai_responses_api(settings, messages), '包邮的亲')
                self.assertNotIn('temperature', post_mock.call_args.kwargs['json'])

        gpt4_settings = {
            'base_url': 'https://api.example.invalid/v1',
            'api_key': 'sk-test',
            'model_name': 'gpt-4.1',
            'api_type': 'openai_responses',
        }
        with mock.patch('ai_reply_engine.requests.post', return_value=ok_resp) as post_mock:
            self.assertEqual(self.engine._call_openai_responses_api(gpt4_settings, messages), '包邮的亲')
        self.assertEqual(post_mock.call_args.kwargs['json']['temperature'], 0.7)

    def test_openai_responses_retries_without_temperature_on_http_400(self):
        messages = [{'role': 'user', 'content': '在吗'}]
        settings = {
            'base_url': 'https://api.example.invalid/v1',
            'api_key': 'sk-test',
            'model_name': 'custom-luna-pro',
            'api_type': 'openai_responses',
        }
        err_400 = _mock_response(400, {
            'error': {'message': "Unsupported parameter: 'temperature' is not supported with this model."},
        })
        ok_resp = _mock_response(200, {'output_text': '在的亲'})

        with mock.patch('ai_reply_engine.requests.post', side_effect=[err_400, ok_resp]) as post_mock:
            self.assertEqual(self.engine._call_openai_responses_api(settings, messages), '在的亲')

        self.assertEqual(post_mock.call_count, 2)
        self.assertIn('temperature', post_mock.call_args_list[0].kwargs['json'])
        self.assertNotIn('temperature', post_mock.call_args_list[1].kwargs['json'])

    def test_openai_chat_and_azure_retry_without_temperature_and_max_tokens_on_http_400(self):
        messages = [{'role': 'user', 'content': '可以便宜点吗'}]
        chat_settings = {
            'base_url': 'https://api.example.invalid/v1',
            'api_key': 'sk-test',
            'model_name': 'custom-reasoning-alias',
            'api_type': 'openai',
        }
        err_temp = _mock_response(400, {
            'error': {'message': "Unsupported parameter: 'temperature' is not supported with this model."},
        })
        err_max = _mock_response(400, {
            'error': {'message': "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead."},
        })
        ok_chat = _mock_response(200, {
            'choices': [{'finish_reason': 'stop', 'message': {'content': '亲，最低价了哦'}}],
        })

        with mock.patch('ai_reply_engine.requests.post', side_effect=[err_temp, err_max, ok_chat]) as post_mock:
            self.assertEqual(self.engine._call_openai_chat_api(chat_settings, messages), '亲，最低价了哦')

        self.assertEqual(post_mock.call_count, 3)
        self.assertIn('temperature', post_mock.call_args_list[0].kwargs['json'])
        self.assertNotIn('temperature', post_mock.call_args_list[1].kwargs['json'])
        self.assertIn('max_tokens', post_mock.call_args_list[1].kwargs['json'])
        self.assertNotIn('max_tokens', post_mock.call_args_list[2].kwargs['json'])
        self.assertEqual(
            post_mock.call_args_list[2].kwargs['json']['max_completion_tokens'],
            self.engine_module.DEFAULT_MAX_TOKENS,
        )

        azure_settings = {
            'base_url': 'https://demo.openai.azure.com/openai/deployments/custom-alias',
            'api_key': 'azure-secret',
            'model_name': 'custom-alias',
            'api_type': 'azure_openai',
        }
        with mock.patch('ai_reply_engine.requests.post', side_effect=[err_temp, ok_chat]) as post_mock:
            self.assertEqual(self.engine._call_azure_openai_api(azure_settings, messages), '亲，最低价了哦')
        self.assertEqual(post_mock.call_count, 2)
        self.assertNotIn('temperature', post_mock.call_args_list[1].kwargs['json'])

    def test_http_errors_and_timeouts_return_clear_sanitized_messages(self):
        settings = {
            'base_url': 'https://openrouter.ai/api/v1',
            'api_key': 'sk-super-secret-token',
            'model_name': 'demo-model',
            'api_type': 'openai',
        }
        messages = [{'role': 'user', 'content': '你好'}]

        with mock.patch('ai_reply_engine.requests.post', return_value=_mock_response(401, {
            'error': {'message': 'Invalid key sk-super-secret-token'},
        })):
            with self.assertRaises(self.ErrorCls) as ctx:
                self.engine._call_openai_chat_api(settings, messages)
            self.assertIn('HTTP 401', ctx.exception.user_message)
            self.assertNotIn('sk-super-secret-token', ctx.exception.user_message)

        with mock.patch('ai_reply_engine.requests.post', return_value=_mock_response(404, {
            'error': {'message': 'Not Found'},
        })):
            with self.assertRaises(self.ErrorCls) as ctx:
                self.engine._call_openai_chat_api(settings, messages)
            self.assertIn('HTTP 404', ctx.exception.user_message)

        with mock.patch('ai_reply_engine.requests.post', side_effect=requests.exceptions.Timeout('timed out')):
            with self.assertRaises(self.ErrorCls) as ctx:
                self.engine._call_openai_chat_api(settings, messages)
            self.assertIn('超时', ctx.exception.user_message)

        with mock.patch('ai_reply_engine.requests.post', return_value=_mock_response(200, text='<html>bad gateway</html>')):
            with self.assertRaises(self.ErrorCls) as ctx:
                self.engine._call_openai_chat_api(settings, messages)
            self.assertIn('非 JSON', ctx.exception.user_message)

    def test_generate_reply_production_error_does_not_crash_or_save_empty_assistant_row(self):
        self.db.save_ai_reply_settings('acc-prod', {
            'ai_enabled': True,
            'model_name': 'stealth/tinsel-alpha',
            'api_key': 'sk-prod-key',
            'base_url': 'https://openrouter.ai/api/v1',
            'api_type': 'openai',
            'max_discount_percent': 10,
            'max_discount_amount': 100,
            'max_bargain_rounds': 3,
            'custom_prompts': '',
        })
        with mock.patch('ai_reply_engine.requests.post', return_value=_mock_response(200, {
            'choices': [{'finish_reason': 'length', 'message': {'content': None}}],
        })):
            reply = self.engine.generate_reply(
                message='在吗',
                item_info={'title': '耳机', 'price': 99, 'desc': '全新'},
                chat_id='chat-prod-1',
                cookie_id='acc-prod',
                user_id='buyer-1',
                item_id='item-1',
                skip_wait=True,
            )
        self.assertIsNone(reply)
        rows = self.db.conn.execute(
            "SELECT role, content FROM ai_conversations WHERE cookie_id = 'acc-prod' AND chat_id = 'chat-prod-1'"
        ).fetchall()
        self.assertEqual([r[0] for r in rows], ['user'])

    def test_build_messages_denoises_context_and_uses_human_seller_prompt(self):
        settings = {
            'max_discount_percent': 10,
            'max_discount_amount': 20,
            'max_bargain_rounds': 3,
            'custom_prompts': '',
            'use_item_chat_history_as_prompt': False,
        }
        messages = self.engine._build_messages(
            message='能少点吗[微笑]',
            item_info={'title': '耳机', 'price': 99, 'desc': '成色99新\n感兴趣的话点“我想要”和我私聊吧'},
            settings=settings,
            item_id='item-1',
            context=[
                {'role': 'user', 'content': '[我已拍下，待付款]'},
                {'role': 'user', 'content': '[图片]'},
                {'role': 'user', 'content': '包邮吗，联系13800138000'},
                {'role': 'assistant', 'content': '### 回复\n- **江浙沪包邮**'},
            ],
            conversation_rounds=2,
            cookie_id='acc-style',
            chat_id='chat-style',
        )
        system_prompt = messages[0]['content']
        user_prompt = messages[1]['content']
        self.assertIn('真实个人卖家', system_prompt)
        self.assertIn('15～60字', system_prompt)
        self.assertIn('涉及规格报价、条件说明或规则边界时把关键点说清楚', system_prompt)
        self.assertIn('严禁使用Markdown', system_prompt)
        self.assertNotIn('专业', system_prompt)
        self.assertNotIn('我想要', user_prompt)
        self.assertNotIn('我已拍下', user_prompt)
        self.assertNotIn('[图片]', user_prompt)
        self.assertNotIn('13800138000', user_prompt)
        self.assertIn('[手机号]', user_prompt)
        self.assertNotIn('**', user_prompt)
        self.assertNotIn('###', user_prompt)
        self.assertIn('买家: 包邮吗，联系[手机号]', user_prompt)
        self.assertIn('我: 回复 江浙沪包邮', user_prompt)
        self.assertNotIn('[微笑]', user_prompt)

    def test_clean_ai_reply_text_strips_markdown_and_role_prefix_preserving_plain_text(self):
        self.assertEqual(
            self.engine._clean_ai_reply_text('客服：### **最低85包邮**\n\n- 今天拍明天发\n1. 顺丰加10元'),
            '最低85包邮\n今天拍明天发\n顺丰加10元',
        )
        self.assertEqual(
            self.engine._clean_ai_reply_text('您好，这款可以优惠5元哦~'),
            '您好，这款可以优惠5元哦~',
        )
        self.assertEqual(
            self.engine._clean_ai_reply_text('在的，全新未拆'),
            '在的，全新未拆',
        )

    def test_build_messages_applies_per_item_system_prompt_append_and_replace(self):
        custom_prompts = {
            'item_system_prompts': {
                'item-append': {'prompt': '本商品只发顺丰到付，不讲价。', 'mode': 'append'},
                'item-replace': {'prompt': '你只回复一句：该相机支持当面验货。', 'mode': 'replace'},
            },
        }
        settings = {
            'max_discount_percent': 10,
            'max_discount_amount': 20,
            'max_bargain_rounds': 3,
            'custom_prompts': json.dumps(custom_prompts, ensure_ascii=False),
            'use_item_chat_history_as_prompt': False,
        }
        append_msgs = self.engine._build_messages(
            message='怎么发货',
            item_info={'title': '镜头', 'price': 1000, 'desc': '成色好'},
            settings=settings,
            item_id='item-append',
            context=[],
            conversation_rounds=1,
            cookie_id='acc-sys',
            chat_id='chat-sys-1',
        )
        self.assertIn('真实个人卖家', append_msgs[0]['content'])
        self.assertIn('当前指定商品专属系统指令（优先遵循）', append_msgs[0]['content'])
        self.assertIn('本商品只发顺丰到付，不讲价。', append_msgs[0]['content'])

        replace_msgs = self.engine._build_messages(
            message='可以验货吗',
            item_info={'title': '相机', 'price': 2000, 'desc': '成色好'},
            settings=settings,
            item_id='item-replace',
            context=[],
            conversation_rounds=1,
            cookie_id='acc-sys',
            chat_id='chat-sys-2',
        )
        self.assertEqual(replace_msgs[0]['content'], '你只回复一句：该相机支持当面验货。')
        self.assertNotIn('1-2句话', replace_msgs[1]['content'])
        self.assertIn('严格按照系统提示词', replace_msgs[1]['content'])

        other_msgs = self.engine._build_messages(
            message='你好',
            item_info={'title': '三脚架', 'price': 200, 'desc': '全新'},
            settings=settings,
            item_id='item-other',
            context=[],
            conversation_rounds=1,
            cookie_id='acc-sys',
            chat_id='chat-sys-3',
        )
        self.assertNotIn('当前指定商品专属系统指令', other_msgs[0]['content'])
        self.assertNotIn('本商品只发顺丰到付', other_msgs[0]['content'])

    def test_list_models_openai_responses_and_url_normalization(self):
        cases = [
            ('https://api.gudong226.com/v1', 'openai_responses', 'https://api.gudong226.com/v1/models'),
            ('https://api.gudong226.com/v1/responses', 'openai_responses', 'https://api.gudong226.com/v1/models'),
            ('https://api.openai.com', 'openai', 'https://api.openai.com/v1/models'),
            ('https://api.openai.com/v1/chat/completions', '', 'https://api.openai.com/v1/models'),
            ('https://open.bigmodel.cn/api/paas/v4', '', 'https://open.bigmodel.cn/api/paas/v4/models'),
            ('https://dashscope.aliyuncs.com/compatible-mode/v1', 'dashscope', 'https://dashscope.aliyuncs.com/compatible-mode/v1/models'),
        ]
        ok_resp = _mock_response(200, {
            'data': [
                {'id': 'gpt-5.6-luna'},
                {'id': 'claude-sonnet-4'},
                {'id': 'gpt-5.6-luna'},
                {'id': ' DeepSeek-V3.2 '},
            ],
        })
        for base_url, api_type, expected_url in cases:
            with self.subTest(base_url=base_url, api_type=api_type):
                with mock.patch('ai_reply_engine.requests.get', return_value=ok_resp) as get_mock:
                    result = self.engine.list_models({
                        'base_url': base_url,
                        'api_key': 'sk-relay-secret',
                        'api_type': api_type,
                        'model_name': 'gemini-2.5-flash',
                    })
                self.assertTrue(result['supported'])
                self.assertEqual(result['models'], ['claude-sonnet-4', 'DeepSeek-V3.2', 'gpt-5.6-luna'])
                self.assertEqual(get_mock.call_args.args[0], expected_url)
                self.assertEqual(get_mock.call_args.kwargs['headers']['Authorization'], 'Bearer sk-relay-secret')
                self.assertEqual(get_mock.call_args.kwargs['timeout'], self.engine_module.DEFAULT_MODEL_LIST_TIMEOUT)

    def test_list_models_anthropic_and_gemini_and_sanitization(self):
        anthropic_resp = _mock_response(200, {
            'data': [{'id': 'claude-sonnet-4-5'}, {'id': 'claude-3-7-sonnet'}],
        })
        with mock.patch('ai_reply_engine.requests.get', return_value=anthropic_resp) as get_mock:
            res = self.engine.list_models({
                'base_url': 'https://api.anthropic.com/v1/messages',
                'api_key': 'sk-ant-secret',
                'api_type': '',
            })
        self.assertTrue(res['supported'])
        self.assertEqual(res['api_type'], 'anthropic')
        self.assertEqual(res['models'], ['claude-3-7-sonnet', 'claude-sonnet-4-5'])
        self.assertEqual(get_mock.call_args.args[0], 'https://api.anthropic.com/v1/models')
        self.assertEqual(get_mock.call_args.kwargs['headers']['x-api-key'], 'sk-ant-secret')

        gemini_resp = _mock_response(200, {
            'models': [
                {'name': 'models/gemini-2.5-pro', 'supportedGenerationMethods': ['generateContent']},
                {'name': 'models/text-embedding-004', 'supportedGenerationMethods': ['embedContent']},
                {'name': 'models/gemini-2.5-flash', 'supportedGenerationMethods': ['generateContent']},
            ],
        })
        with mock.patch('ai_reply_engine.requests.get', return_value=gemini_resp) as get_mock:
            res_gem = self.engine.list_models({
                'base_url': 'https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent',
                'api_key': 'gem-secret-999',
                'api_type': '',
            })
        self.assertTrue(res_gem['supported'])
        self.assertEqual(res_gem['api_type'], 'gemini')
        self.assertEqual(res_gem['models'], ['gemini-2.5-flash', 'gemini-2.5-pro'])
        self.assertEqual(
            get_mock.call_args.args[0],
            'https://generativelanguage.googleapis.com/v1beta/models?key=gem-secret-999',
        )

        # Gemini 报错时必须脱敏 key
        err_resp = _mock_response(403, {'error': {'message': 'Denied for ?key=gem-secret-999'}})
        with mock.patch('ai_reply_engine.requests.get', return_value=err_resp):
            with self.assertRaises(self.engine_module.AIReplyGenerationError) as ctx:
                self.engine.list_models({
                    'base_url': 'https://generativelanguage.googleapis.com',
                    'api_key': 'gem-secret-999',
                    'api_type': 'gemini',
                })
        self.assertIn('HTTP 403', ctx.exception.user_message)
        self.assertNotIn('gem-secret-999', ctx.exception.user_message)

    def test_list_models_ollama_fallback_and_unsupported_providers(self):
        # Ollama /v1/models 返回 404 时自动回退到 /api/tags（无需 api_key）
        not_found = _mock_response(404, {'error': 'not found'})
        tags_ok = _mock_response(200, {'models': [{'name': 'qwen2.5:14b'}, {'name': 'llama3.2:latest'}]})
        with mock.patch('ai_reply_engine.requests.get', side_effect=[not_found, tags_ok]) as get_mock:
            res = self.engine.list_models({
                'base_url': 'http://127.0.0.1:11434/v1',
                'api_key': '',
                'api_type': 'ollama',
            })
        self.assertTrue(res['supported'])
        self.assertEqual(res['models'], ['llama3.2:latest', 'qwen2.5:14b'])
        self.assertEqual(get_mock.call_count, 2)
        self.assertEqual(get_mock.call_args_list[0].args[0], 'http://127.0.0.1:11434/v1/models')
        self.assertEqual(get_mock.call_args_list[1].args[0], 'http://127.0.0.1:11434/api/tags')

        # Ollama 连接失败时快速失败，不再重复等待 /api/tags
        with mock.patch(
            'ai_reply_engine.requests.get',
            side_effect=self.engine_module.requests.exceptions.ConnectionError('refused'),
        ) as get_mock:
            with self.assertRaises(self.engine_module.AIReplyGenerationError):
                self.engine.list_models({
                    'base_url': 'http://127.0.0.1:11434',
                    'api_key': '',
                    'api_type': 'ollama',
                })
        self.assertEqual(get_mock.call_count, 1)

        # Azure OpenAI 与 DashScope /apps/ 模式返回 supported=False 友好提示
        azure_res = self.engine.list_models({
            'base_url': 'https://demo.openai.azure.com/openai/deployments/gpt4',
            'api_key': 'az-key',
            'api_type': 'azure_openai',
        })
        self.assertFalse(azure_res['supported'])
        self.assertEqual(azure_res['models'], [])

        dashscope_app_res = self.engine.list_models({
            'base_url': 'https://dashscope.aliyuncs.com/api/v1/apps/app-123/completion',
            'api_key': 'ds-key',
            'api_type': '',
        })
        self.assertFalse(dashscope_app_res['supported'])
        self.assertEqual(dashscope_app_res['models'], [])


class AIReplyTestEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.resources = ExitStack()
        cls.addClassCleanup(cls.resources.close)
        cls.temp_dir = cls.resources.enter_context(tempfile.TemporaryDirectory())
        repo_root = str(Path(__file__).resolve().parents[1])
        cls.resources.enter_context(mock.patch.object(sys, 'path', [repo_root, *sys.path]))
        cls.resources.enter_context(chdir(cls.temp_dir))
        cls.resources.enter_context(mock.patch.dict(os.environ, {
            'DB_PATH': str(Path(cls.temp_dir) / 'ai-test-api.db'),
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode(),
            'SQL_LOG_ENABLED': 'false',
        }))
        cls.resources.enter_context(mock.patch.object(logger, '_log'))
        cls.resources.enter_context(mock.patch('file_log_collector.setup_file_logging'))
        cls.resources.enter_context(mock.patch('utils.node_runtime.configure_playwright_node'))
        db_was_loaded = 'db_manager' in sys.modules
        cls.db_module = importlib.import_module('db_manager')
        if not db_was_loaded:
            cls.resources.callback(cls.db_module.db_manager.close)
        cls.db = cls.db_module.DBManager(str(Path(cls.temp_dir) / 'ai-test-api-fixtures.db'))
        cls.resources.callback(cls.db.close)
        cls.resources.enter_context(mock.patch.object(cls.db_module, 'db_manager', cls.db))
        cls.engine_module = importlib.import_module('ai_reply_engine')
        cls.resources.enter_context(mock.patch.object(cls.engine_module, 'db_manager', cls.db))
        cls.server = importlib.import_module('reply_server')
        cls.resources.enter_context(mock.patch.object(cls.server, 'db_manager', cls.db))
        cls.client = TestClient(cls.server.app)
        cls.resources.callback(cls.client.close)

        if not cls.db.create_user('ai_owner', 'ai_owner@example.invalid', secrets.token_urlsafe(24)):
            raise RuntimeError('创建测试用户失败')
        cls.owner_id = cls.db.get_user_by_username('ai_owner')['id']
        if not cls.db.save_cookie('acc-test', 'synthetic-cookie', cls.owner_id):
            raise RuntimeError('创建测试账号失败')

    def setUp(self):
        self.token = secrets.token_urlsafe(32)
        self.enterContext(mock.patch.object(self.server, 'SESSION_TOKENS', {
            self.token: {
                'user_id': self.owner_id,
                'username': 'ai_owner',
                'is_admin': False,
                'timestamp': time.time(),
            },
        }))
        self.enterContext(mock.patch.object(
            self.server.cookie_manager,
            'manager',
            SimpleNamespace(cookies={'acc-test': 'synthetic-cookie'}),
        ))
        self.db.conn.execute("DELETE FROM ai_conversations WHERE cookie_id = 'acc-test'")
        self.db.conn.commit()
        self.db.save_ai_reply_settings('acc-test', {
            'ai_enabled': False,
            'model_name': 'old-model',
            'api_key': 'sk-old-saved-key',
            'base_url': 'https://old.example.invalid/v1',
            'api_type': 'openai',
            'max_discount_percent': 10,
            'max_discount_amount': 100,
            'max_bargain_rounds': 3,
            'custom_prompts': '',
        })

    def headers(self):
        return {'Authorization': f'Bearer {self.token}'}

    def test_unsaved_form_settings_are_used_without_persisting_or_writing_conversations(self):
        ok_resp = _mock_response(200, {
            'choices': [{
                'finish_reason': 'stop',
                'message': {'role': 'assistant', 'content': '您好，这款可以优惠5元哦~'},
            }],
        })
        with mock.patch('ai_reply_engine.requests.post', return_value=ok_resp) as post_mock:
            response = self.client.post(
                '/ai-reply-test/acc-test',
                headers=self.headers(),
                json={
                    'message': '能便宜点吗',
                    'item_price': 88,
                    'settings': {
                        'ai_enabled': True,
                        'model_name': 'stealth/tinsel-alpha',
                        'api_key': 'sk-new-unsaved-key',
                        'base_url': 'https://openrouter.ai/api/v1/chat/completions',
                        'api_type': 'openai',
                        'max_discount_percent': 15,
                        'max_discount_amount': 20,
                        'max_bargain_rounds': 2,
                        'custom_prompts': json.dumps({'price': '最多优惠5元'}, ensure_ascii=False),
                    },
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['reply'], '您好，这款可以优惠5元哦~')

        # 确认实际请求命中未保存的新配置与归一化地址、4096 预算和 60s 超时
        self.assertEqual(post_mock.call_args.args[0], 'https://openrouter.ai/api/v1/chat/completions')
        self.assertEqual(post_mock.call_args.kwargs['headers']['Authorization'], 'Bearer sk-new-unsaved-key')
        self.assertEqual(post_mock.call_args.kwargs['json']['model'], 'stealth/tinsel-alpha')
        self.assertEqual(post_mock.call_args.kwargs['json']['max_tokens'], self.engine_module.DEFAULT_MAX_TOKENS)
        self.assertEqual(post_mock.call_args.kwargs['timeout'], self.engine_module.DEFAULT_REQUEST_TIMEOUT)

        # 确认未修改数据库配置，且未污染 ai_conversations
        saved = self.db.get_ai_reply_settings('acc-test')
        self.assertFalse(saved['ai_enabled'])
        self.assertEqual(saved['base_url'], 'https://old.example.invalid/v1')
        self.assertEqual(saved['model_name'], 'old-model')
        conv_count = self.db.conn.execute(
            "SELECT COUNT(*) FROM ai_conversations WHERE cookie_id = 'acc-test'"
        ).fetchone()[0]
        self.assertEqual(conv_count, 0)

    def test_endpoint_without_settings_falls_back_to_saved_db_config(self):
        # 未传 settings 且数据库中 ai_enabled=False -> 400
        resp_disabled = self.client.post('/ai-reply-test/acc-test', headers=self.headers(), json={'message': '你好'})
        self.assertEqual(resp_disabled.status_code, 400)
        self.assertIn('未启用AI回复', resp_disabled.json()['detail'])

        # 数据库启用后，不传 settings 时沿用已保存配置
        self.db.save_ai_reply_settings('acc-test', {
            'ai_enabled': True,
            'model_name': 'saved-model',
            'api_key': 'sk-saved',
            'base_url': 'https://saved.example.invalid/v1',
            'api_type': 'openai',
            'max_discount_percent': 10,
            'max_discount_amount': 100,
            'max_bargain_rounds': 3,
            'custom_prompts': '',
        })
        ok_resp = _mock_response(200, {
            'choices': [{'finish_reason': 'stop', 'message': {'content': '在的亲'}}],
        })
        with mock.patch('ai_reply_engine.requests.post', return_value=ok_resp) as post_mock:
            resp_ok = self.client.post('/ai-reply-test/acc-test', headers=self.headers(), json={'message': '在吗'})
        self.assertEqual(resp_ok.status_code, 200)
        self.assertEqual(resp_ok.json()['reply'], '在的亲')
        self.assertEqual(post_mock.call_args.args[0], 'https://saved.example.invalid/v1/chat/completions')

    def test_endpoint_surfaces_specific_sanitized_failure_reasons(self):
        # 1) 推理模型耗尽 token 返回空正文
        null_resp = _mock_response(200, {
            'choices': [{'finish_reason': 'length', 'message': {'content': None, 'reasoning': 'thinking...'}}],
        })
        with mock.patch('ai_reply_engine.requests.post', return_value=null_resp):
            resp = self.client.post('/ai-reply-test/acc-test', headers=self.headers(), json={
                'message': '你好',
                'settings': {
                    'ai_enabled': True,
                    'model_name': 'stealth/tinsel-alpha',
                    'api_key': 'sk-test-secret-xyz',
                    'base_url': 'https://openrouter.ai/api/v1',
                    'api_type': 'openai',
                },
            })
        self.assertEqual(resp.status_code, 400)
        detail = resp.json()['detail']
        self.assertIn('finish_reason=length', detail)
        self.assertNotEqual(detail, 'AI回复生成失败')

        # 2) 上游 401 且错误文本中回显密钥时，透传状态提示并脱敏密钥
        auth_resp = _mock_response(401, {'error': {'message': 'Bad token sk-test-secret-xyz'}})
        with mock.patch('ai_reply_engine.requests.post', return_value=auth_resp):
            resp_401 = self.client.post('/ai-reply-test/acc-test', headers=self.headers(), json={
                'message': '你好',
                'settings': {
                    'ai_enabled': True,
                    'model_name': 'demo',
                    'api_key': 'sk-test-secret-xyz',
                    'base_url': 'https://openrouter.ai/api/v1',
                    'api_type': 'openai',
                },
            })
        self.assertEqual(resp_401.status_code, 400)
        self.assertIn('HTTP 401', resp_401.json()['detail'])
        self.assertNotIn('sk-test-secret-xyz', resp_401.json()['detail'])

        # 3) settings 非字典时明确返回 400
        resp_bad = self.client.post('/ai-reply-test/acc-test', headers=self.headers(), json={
            'message': '你好',
            'settings': 'invalid',
        })
        self.assertEqual(resp_bad.status_code, 400)

    def test_endpoint_surfaces_item_system_prompt_for_selected_item(self):
        self.db.conn.execute(
            "DELETE FROM item_info WHERE cookie_id = 'acc-test' AND item_id = 'item-sys-1'"
        )
        self.db.conn.execute(
            "INSERT INTO item_info (cookie_id, item_id, item_title, item_description, item_price, item_detail) "
            "VALUES ('acc-test', 'item-sys-1', '测试镜头', '成色好', '880', '成色好')",
        )
        self.db.conn.commit()
        ok_resp = _mock_response(200, {
            'choices': [{'finish_reason': 'stop', 'message': {'content': '只发顺丰到付哈'}}],
        })
        with mock.patch('ai_reply_engine.requests.post', return_value=ok_resp) as post_mock:
            resp = self.client.post(
                '/ai-reply-test/acc-test',
                headers=self.headers(),
                json={
                    'message': '怎么发货',
                    'item_id': 'item-sys-1',
                    'draft_settings': {
                        'ai_enabled': True,
                        'model_name': 'demo-model',
                        'api_key': 'sk-test-sys',
                        'base_url': 'https://openrouter.ai/api/v1',
                        'api_type': 'openai',
                        'custom_prompts': {
                            'item_system_prompts': {
                                'item-sys-1': {'prompt': '本商品只发顺丰到付', 'mode': 'append'},
                            },
                        },
                    },
                },
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body['item_system_prompt'], {
            'enabled': True,
            'item_id': 'item-sys-1',
            'prompt': '本商品只发顺丰到付',
            'mode': 'append',
        })
        self.assertIn('指定商品系统提示词（追加到默认系统提示词）', body['item_context'])
        self.assertIn('本商品只发顺丰到付', post_mock.call_args.kwargs['json']['messages'][0]['content'])

    def test_models_endpoint_success_auth_and_sanitized_errors(self):
        # 1) 未登录拒绝访问
        resp_unauth = self.client.post('/ai-reply-models', json={
            'base_url': 'https://api.gudong226.com/v1',
            'api_key': 'sk-test-models-secret',
            'api_type': 'openai_responses',
        })
        self.assertEqual(resp_unauth.status_code, 401)

        # 2) 正常代理拉取模型列表
        ok_resp = _mock_response(200, {
            'data': [{'id': 'gpt-5.6-luna'}, {'id': 'gpt-4.1'}],
        })
        with mock.patch('ai_reply_engine.requests.get', return_value=ok_resp) as get_mock:
            resp_ok = self.client.post('/ai-reply-models', headers=self.headers(), json={
                'base_url': 'https://api.gudong226.com/v1',
                'api_key': 'sk-test-models-secret',
                'api_type': 'openai_responses',
            })
        self.assertEqual(resp_ok.status_code, 200)
        body = resp_ok.json()
        self.assertTrue(body['supported'])
        self.assertEqual(body['models'], ['gpt-4.1', 'gpt-5.6-luna'])
        self.assertEqual(get_mock.call_args.args[0], 'https://api.gudong226.com/v1/models')

        # 3) 不支持拉取的供应商返回 200 + supported=False
        resp_azure = self.client.post('/ai-reply-models', headers=self.headers(), json={
            'base_url': 'https://demo.openai.azure.com/openai/deployments/gpt4',
            'api_key': 'sk-az',
            'api_type': 'azure_openai',
        })
        self.assertEqual(resp_azure.status_code, 200)
        self.assertFalse(resp_azure.json()['supported'])

        # 4) 上游鉴权失败透传 400 并脱敏密钥
        err_resp = _mock_response(401, {'error': {'message': 'Invalid key sk-test-models-secret'}})
        with mock.patch('ai_reply_engine.requests.get', return_value=err_resp):
            resp_err = self.client.post('/ai-reply-models', headers=self.headers(), json={
                'base_url': 'https://api.gudong226.com/v1',
                'api_key': 'sk-test-models-secret',
                'api_type': 'openai',
            })
        self.assertEqual(resp_err.status_code, 400)
        self.assertIn('HTTP 401', resp_err.json()['detail'])
        self.assertNotIn('sk-test-models-secret', resp_err.json()['detail'])

        # 5) 无效 URL 返回 400
        resp_invalid = self.client.post('/ai-reply-models', headers=self.headers(), json={
            'base_url': 'not-a-url',
            'api_key': 'sk-test',
            'api_type': 'openai',
        })
        self.assertEqual(resp_invalid.status_code, 400)


if __name__ == '__main__':
    unittest.main()
