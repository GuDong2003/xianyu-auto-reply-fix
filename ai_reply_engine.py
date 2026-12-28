"""
AI回复引擎模块 - 统一意图识别与回复生成

【重构版本】
- 将意图判断和回复生成合并为一次AI调用
- AI根据完整上下文自行判断意图并生成回复
- 避免关键词误判导致的不当回复
- 支持多种API类型：OpenAI / OpenAI Responses / Gemini / Anthropic / Azure OpenAI / Ollama / DashScope
"""

import json
import re
import time
import requests
import threading
from typing import Any, List, Dict, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from loguru import logger
from db_manager import db_manager
from utils.ai_item_context import format_ai_item_context
from utils.ai_pause import AIPauseStore


DEFAULT_MAX_TOKENS = 4096
DEFAULT_REQUEST_TIMEOUT = 60
DEFAULT_MODEL_LIST_TIMEOUT = 15

_SENSITIVE_QUERY_KEYS = {'key', 'api_key', 'api-key', 'apikey', 'token', 'access_token'}
_SENSITIVE_QUERY_RE = re.compile(
    r'([?&](?:key|api_key|api-key|apikey|token|access_token)=)[^&\s"\'<>]+',
    re.IGNORECASE,
)
_BEARER_TOKEN_RE = re.compile(r'(Bearer\s+)[^\s"\'<>]+', re.IGNORECASE)
_HTML_TAG_RE = re.compile(r'<[^>]+>')
_VERSION_PATH_RE = re.compile(r'/v\d+$', re.IGNORECASE)
_GEMINI_VERSION_PATH_RE = re.compile(r'/v\d+(?:alpha|beta\d*)?$', re.IGNORECASE)
_KNOWN_CHAT_ENDPOINT_SUFFIX_RE = re.compile(
    r'/(?:chat/completions|responses|messages|completions)$',
    re.IGNORECASE,
)
_GEMINI_MODEL_ACTION_SUFFIX_RE = re.compile(r'/models/[^/]+$', re.IGNORECASE)
_NO_TEMPERATURE_MODEL_RE = re.compile(
    r'^(?:o[134](?:[-.\s_]|$)|gpt-5(?:[-.\s_]|$))',
    re.IGNORECASE,
)
_UNSUPPORTED_TEMPERATURE_RE = re.compile(
    r"temperature.*(?:not supported|unsupported|only the default|does not support)|"
    r"(?:unsupported|unknown)\s+parameter[^\n]*temperature",
    re.IGNORECASE,
)
_UNSUPPORTED_MAX_TOKENS_RE = re.compile(
    r"max_tokens.*(?:not supported|unsupported|use\s+'?max_completion_tokens'?)|"
    r"(?:unsupported|unknown)\s+parameter[^\n]*max_tokens",
    re.IGNORECASE,
)


class AIReplyGenerationError(Exception):
    """AI 回复生成失败异常，携带已脱敏、可展示给用户的错误摘要。"""

    def __init__(
        self,
        user_message: str,
        *,
        status_code: Optional[int] = None,
        finish_reason: Optional[str] = None,
    ):
        super().__init__(user_message)
        self.user_message = user_message
        self.status_code = status_code
        self.finish_reason = finish_reason


class AIReplyEngine:
    """AI回复引擎 - 统一意图识别与回复生成"""
    
    def __init__(self):
        self._init_default_prompts()
        # 用于控制同一chat_id消息的串行处理
        self._chat_locks = {}
        self._chat_locks_lock = threading.Lock()
    
    def _init_default_prompts(self):
        """初始化默认提示词（用于构建统一提示词）"""
        self.default_prompts = {
            'price': '''【议价场景】
策略：根据议价次数递减优惠
- 第1次：可小幅优惠，表达诚意
- 第2次：中等优惠，强调已是优惠价
- 第3次及以后：最大优惠或坚持底线
语气友好但坚定，突出商品价值和优势。''',
            
            'tech': '''【技术/产品问题】
基于商品信息回答，不要自行发挥。
如果问题超出商品信息范围，回复："等等，这个我需要看一看"''',
            
            'default': '''【一般咨询】
基于商品信息回答物流、售后等问题。
如果问题超出商品信息范围，回复："等等，这个我需要看一看"
如果客户明确询问退款，回复："虚拟产品，一旦发出是不可以退款的"'''
        }
    
    def _resolve_api_type(self, settings: dict) -> str:
        """根据设置解析实际的API类型（支持显式设置和自动检测）"""
        api_type = (settings.get('api_type') or '').strip()
        if api_type:
            return api_type

        # 向后兼容：自动检测
        if self._is_dashscope_app_api(settings):
            return 'dashscope'
        if self._is_gemini_api(settings):
            return 'gemini'
        return 'openai'

    def _is_dashscope_app_api(self, settings: dict) -> bool:
        """判断是否为DashScope应用API（/apps/模式）"""
        base_url = (settings.get('base_url') or '').strip().rstrip('/')
        return 'dashscope.aliyuncs.com' in base_url and '/apps/' in base_url

    def _is_gemini_api(self, settings: dict) -> bool:
        """判断是否为Gemini API"""
        model_name = settings.get('model_name', '').lower()
        return 'gemini' in model_name
    
    def _build_unified_system_prompt(self, custom_prompts: dict, settings: dict) -> str:
        """
        构建统一的系统提示词
        将意图判断和回复生成整合到一个提示词中
        """
        # 获取各场景的指导（优先使用用户自定义）
        price_guide = custom_prompts.get('price', self.default_prompts['price'])
        tech_guide = custom_prompts.get('tech', self.default_prompts['tech'])
        default_guide = custom_prompts.get('default', self.default_prompts['default'])
        
        # 获取议价设置
        max_bargain_rounds = settings.get('max_bargain_rounds', 3)
        max_discount_percent = settings.get('max_discount_percent', 10)
        max_discount_amount = settings.get('max_discount_amount', 100)
        
        unified_prompt = f"""你是一位专业的电商客服AI助手。请根据用户消息和上下文，直接生成合适的回复。

## 核心原则
1. **准确理解意图**：只根据用户实际说的内容判断，不要过度解读
2. **不要主动提及敏感话题**：用户没提到的（如退款、砍价）不要主动提
3. **基于商品信息回答**：只回答商品信息中有的内容
4. **避免重复**：结合对话历史，不要重复之前说过的话
5. **语言简洁友好**：回复要自然、简短；简单问题一两句即可，涉及规格报价、条件说明或规则边界时把关键点说清楚

## 场景处理指南

### 当用户明确要求降价/优惠/砍价时
{price_guide}
- 议价限制：最多{max_bargain_rounds}轮，最大优惠{max_discount_percent}%或{max_discount_amount}元

### 当用户询问产品技术/功能/使用问题时
{tech_guide}

### 其他一般咨询（物流、售后、商品介绍等）
{default_guide}

## 特别注意
- 用户只是问价格≠用户在砍价，正常回答价格即可
- 用户咨询售后≠用户要退款，正常解答即可
- 如果用户的问题超过你的回答范围，比如发图片，可以说"等等，这个问题我需要看看"，不要自己回答

请直接输出回复内容，不要输出分析过程。"""
        
        return unified_prompt

    def _sanitize_url(self, url: str) -> str:
        """脱敏 URL 中的敏感查询参数（如 Gemini 的 ?key=...）。"""
        raw = str(url or '').strip()
        if not raw:
            return ''
        try:
            parsed = urlsplit(raw)
            if not parsed.query:
                return raw
            safe_params = [
                (k, '***' if k.lower() in _SENSITIVE_QUERY_KEYS else v)
                for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            ]
            return urlunsplit((
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                urlencode(safe_params),
                parsed.fragment,
            ))
        except Exception:
            return _SENSITIVE_QUERY_RE.sub(r'\1***', raw)

    def _sanitize_error_text(self, text: Any, settings: Optional[dict] = None, max_len: int = 240) -> str:
        """清洗并脱敏错误文本，避免向前端或日志泄露密钥与超长响应体。"""
        cleaned = str(text or '')
        api_key = ''
        if isinstance(settings, dict):
            api_key = str(settings.get('api_key') or '').strip()
        if api_key:
            cleaned = cleaned.replace(api_key, '***')
        cleaned = _SENSITIVE_QUERY_RE.sub(r'\1***', cleaned)
        cleaned = _BEARER_TOKEN_RE.sub(r'\1***', cleaned)
        cleaned = _HTML_TAG_RE.sub(' ', cleaned)
        cleaned = re.sub(r'\s+', ' ', cleaned).strip()
        if max_len > 0 and len(cleaned) > max_len:
            cleaned = cleaned[:max_len].rstrip() + '...'
        return cleaned

    def _normalize_api_url(
        self,
        base_url: str,
        endpoint_suffix: str,
        *,
        default_version_prefix: str = '/v1',
    ) -> str:
        """
        归一化 OpenAI / Responses / Anthropic 端点地址：
        - 校验 http/https 协议与主机
        - 若路径已包含完整端点后缀（如 /chat/completions、/responses、/messages），不再重复拼接
        - 若路径已以版本段结尾（如 /v1、/v3、/v4），直接拼接端点后缀，不再额外强拼 /v1
        - 其余情况补充 default_version_prefix + endpoint_suffix
        """
        raw = str(base_url or '').strip()
        if not raw:
            raise AIReplyGenerationError("API地址不能为空，请先填写有效的 API 地址")

        parsed = urlsplit(raw)
        if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc:
            raise AIReplyGenerationError("API地址无效，请填写以 http:// 或 https:// 开头的完整地址")

        path = parsed.path.rstrip('/')
        suffix = endpoint_suffix if endpoint_suffix.startswith('/') else f'/{endpoint_suffix}'
        lower_path = path.lower()
        lower_suffix = suffix.lower()

        if lower_path.endswith(lower_suffix):
            new_path = path
        elif _VERSION_PATH_RE.search(path):
            new_path = f"{path}{suffix}"
        else:
            new_path = f"{path}{default_version_prefix}{suffix}"

        return urlunsplit((parsed.scheme, parsed.netloc, new_path, parsed.query, ''))

    def _build_azure_openai_url(self, base_url: str) -> str:
        """归一化 Azure OpenAI 请求地址并补齐默认 api-version。"""
        raw = str(base_url or '').strip()
        if not raw:
            raise AIReplyGenerationError("Azure OpenAI 的 API地址不能为空")

        parsed = urlsplit(raw)
        if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc:
            raise AIReplyGenerationError("Azure OpenAI 的 API地址无效，请填写完整的 http:// 或 https:// 地址")

        path = parsed.path.rstrip('/')
        if '/chat/completions' not in path.lower():
            path = f"{path}/chat/completions"

        params = parse_qsl(parsed.query, keep_blank_values=True)
        has_api_version = any(k.lower() == 'api-version' for k, _ in params)
        if not has_api_version:
            params.append(('api-version', '2024-02-01'))

        return urlunsplit((parsed.scheme, parsed.netloc, path, urlencode(params), ''))

    def _resolve_models_api_type(self, settings: dict) -> str:
        """解析拉取模型列表时使用的 API 类型（避免受历史 model_name 误导）。"""
        api_type = str(settings.get('api_type') or '').strip().lower()
        if api_type == 'dashscope':
            return 'dashscope_app' if self._is_dashscope_app_api(settings) else 'openai'
        if api_type:
            return api_type

        if self._is_dashscope_app_api(settings):
            return 'dashscope_app'

        raw_url = str(settings.get('base_url') or '').strip()
        host = (urlsplit(raw_url).hostname or '').lower()
        if 'generativelanguage.googleapis.com' in host:
            return 'gemini'
        if host == 'api.anthropic.com' or host.endswith('.anthropic.com'):
            return 'anthropic'
        if host.endswith('.openai.azure.com'):
            return 'azure_openai'
        return 'openai'

    def _build_models_url(
        self,
        base_url: str,
        *,
        default_version_prefix: str = '/v1',
        allow_beta_version: bool = False,
    ) -> str:
        """归一化上游 /models 列表端点地址。"""
        raw = str(base_url or '').strip()
        if not raw:
            raise AIReplyGenerationError("API地址不能为空，请先填写有效的 API 地址")

        parsed = urlsplit(raw)
        if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc:
            raise AIReplyGenerationError("API地址无效，请填写以 http:// 或 https:// 开头的完整地址")

        path = parsed.path.rstrip('/')
        path = _KNOWN_CHAT_ENDPOINT_SUFFIX_RE.sub('', path).rstrip('/')
        if allow_beta_version:
            path = _GEMINI_MODEL_ACTION_SUFFIX_RE.sub('', path).rstrip('/')

        lower_path = path.lower()
        if lower_path.endswith('/models'):
            new_path = path
        elif (allow_beta_version and _GEMINI_VERSION_PATH_RE.search(path)) or _VERSION_PATH_RE.search(path):
            new_path = f"{path}/models"
        else:
            new_path = f"{path}{default_version_prefix}/models"

        return urlunsplit((parsed.scheme, parsed.netloc, new_path, parsed.query, ''))

    def _build_ollama_tags_url(self, base_url: str) -> str:
        """构建 Ollama 原生 /api/tags 地址（作为 /v1/models 的回退）。"""
        raw = str(base_url or '').strip()
        if not raw:
            raise AIReplyGenerationError("API地址不能为空，请先填写有效的 API 地址")

        parsed = urlsplit(raw)
        if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc:
            raise AIReplyGenerationError("API地址无效，请填写以 http:// 或 https:// 开头的完整地址")

        path = parsed.path.rstrip('/')
        path = _KNOWN_CHAT_ENDPOINT_SUFFIX_RE.sub('', path).rstrip('/')
        path = re.sub(r'/models$', '', path, flags=re.IGNORECASE).rstrip('/')
        path = re.sub(r'/api/tags$', '', path, flags=re.IGNORECASE).rstrip('/')
        path = re.sub(r'/(?:v\d+|api)$', '', path, flags=re.IGNORECASE).rstrip('/')
        new_path = f"{path}/api/tags"
        return urlunsplit((parsed.scheme, parsed.netloc, new_path, parsed.query, ''))

    def _get_json(
        self,
        provider_name: str,
        url: str,
        headers: dict,
        settings: dict,
        timeout: int = DEFAULT_MODEL_LIST_TIMEOUT,
    ) -> Any:
        """统一执行 JSON GET 请求并转换常见网络/HTTP 异常为脱敏后的可读摘要。"""
        safe_url = self._sanitize_url(url)
        logger.info(f"{provider_name}拉取模型列表: {safe_url}")

        try:
            response = requests.get(url, headers=headers, timeout=timeout)
        except requests.exceptions.Timeout as e:
            logger.error(f"{provider_name}拉取模型超时 ({timeout}s): {safe_url}")
            raise AIReplyGenerationError(
                f"拉取{provider_name}模型列表超时（超过 {timeout} 秒），请检查网络连接"
            ) from e
        except requests.exceptions.ConnectionError as e:
            logger.error(f"{provider_name}连接失败 ({safe_url}): {self._sanitize_error_text(e, settings)}")
            raise AIReplyGenerationError(
                f"无法连接到{provider_name}，请检查 API 地址与网络连接"
            ) from e
        except requests.exceptions.RequestException as e:
            safe_err = self._sanitize_error_text(e, settings)
            logger.error(f"{provider_name}拉取模型异常 ({safe_url}): {safe_err}")
            raise AIReplyGenerationError(f"拉取{provider_name}模型列表异常: {safe_err}") from e

        if response.status_code != 200:
            raw_detail = self._extract_http_error_detail(response)
            safe_detail = self._sanitize_error_text(raw_detail, settings)
            logger.error(
                f"{provider_name}拉取模型失败: HTTP {response.status_code} ({safe_url}) - {safe_detail}"
            )
            code = response.status_code
            suffix = f"：{safe_detail}" if safe_detail else ""
            if code in (401, 403):
                user_msg = f"鉴权失败（HTTP {code}），请检查 API 密钥权限或账户余额{suffix}"
            elif code == 404:
                user_msg = f"模型列表接口不存在（HTTP 404），该服务可能不支持自动拉取，请检查 API 地址或手动输入模型名称{suffix}"
            elif code == 429:
                user_msg = f"请求触发限流或额度不足（HTTP 429）{suffix}"
            elif 500 <= code < 600:
                user_msg = f"AI 服务端异常（HTTP {code}），请稍后重试{suffix}"
            else:
                user_msg = f"{provider_name}拉取模型失败（HTTP {code}）{suffix}"
            raise AIReplyGenerationError(user_msg, status_code=code)

        try:
            result = response.json()
        except ValueError as e:
            safe_body = self._sanitize_error_text(getattr(response, 'text', ''), settings, max_len=120)
            logger.error(f"{provider_name}返回非 JSON 模型列表 ({safe_url}): {safe_body}")
            raise AIReplyGenerationError(
                f"{provider_name}返回了非 JSON 响应，请检查 API 地址是否正确"
            ) from e

        if not isinstance(result, (dict, list)):
            raise AIReplyGenerationError(f"{provider_name}模型列表响应格式异常，请检查接口配置")

        return result

    @staticmethod
    def _extract_model_ids(
        payload: Any,
        *,
        strip_models_prefix: bool = False,
        prefer_generate_content: bool = False,
    ) -> List[str]:
        """从不同供应商的模型列表响应中提取、去重并排序模型 ID。"""
        raw_items: List[Any] = []
        if isinstance(payload, list):
            raw_items = payload
        elif isinstance(payload, dict):
            if isinstance(payload.get('data'), list):
                raw_items = payload['data']
            elif isinstance(payload.get('models'), list):
                raw_items = payload['models']

        def _collect(filter_generate_content: bool) -> List[str]:
            seen = set()
            collected: List[str] = []
            for item in raw_items:
                model_id = ''
                if isinstance(item, str):
                    model_id = item.strip()
                elif isinstance(item, dict):
                    if filter_generate_content:
                        methods = item.get('supportedGenerationMethods')
                        if isinstance(methods, list) and methods and 'generateContent' not in methods:
                            continue
                    candidate = item.get('id') or item.get('name') or item.get('model') or ''
                    model_id = str(candidate).strip()
                if not model_id:
                    continue
                if strip_models_prefix and model_id.startswith('models/'):
                    model_id = model_id[len('models/'):].strip()
                if model_id and model_id not in seen:
                    seen.add(model_id)
                    collected.append(model_id)
            collected.sort(key=lambda s: s.lower())
            return collected

        if prefer_generate_content:
            filtered = _collect(True)
            if filtered:
                return filtered
        return _collect(False)

    def list_models(
        self,
        settings: dict,
        timeout: int = DEFAULT_MODEL_LIST_TIMEOUT,
    ) -> Dict[str, Any]:
        """根据给定的 API 配置拉取上游可用模型列表（只读）。"""
        safe_settings = dict(settings or {})
        base_url = str(safe_settings.get('base_url') or '').strip()
        api_key = str(safe_settings.get('api_key') or '').strip()
        resolved_type = self._resolve_models_api_type(safe_settings)

        if resolved_type == 'dashscope_app':
            return {
                'supported': False,
                'api_type': 'dashscope',
                'models': [],
                'message': 'DashScope 应用模式（/apps/）不支持自动拉取模型列表，请直接手动输入模型名称',
            }

        if resolved_type == 'azure_openai':
            return {
                'supported': False,
                'api_type': 'azure_openai',
                'models': [],
                'message': 'Azure OpenAI 使用自定义部署名，不支持通过通用接口拉取模型列表，请直接手动输入',
            }

        if resolved_type == 'gemini':
            base_models_url = self._build_models_url(
                base_url,
                default_version_prefix='/v1beta',
                allow_beta_version=True,
            )
            parsed = urlsplit(base_models_url)
            params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k.lower() != 'key']
            existing_key = next(
                (v.strip() for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k.lower() == 'key' and v.strip()),
                '',
            )
            effective_key = api_key or existing_key
            if not effective_key:
                raise AIReplyGenerationError("请先填写 API 密钥")
            params.append(('key', effective_key))
            url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(params), ''))
            result = self._get_json("Gemini API", url, {}, safe_settings, timeout=timeout)
            models = self._extract_model_ids(
                result,
                strip_models_prefix=True,
                prefer_generate_content=True,
            )
            return {
                'supported': True,
                'api_type': 'gemini',
                'models': models,
                'message': f"已拉取 {len(models)} 个模型" if models else "接口调用成功，但未返回可用模型",
            }

        if resolved_type == 'anthropic':
            if not api_key:
                raise AIReplyGenerationError("请先填写 API 密钥")
            url = self._build_models_url(base_url, default_version_prefix='/v1')
            headers = {
                'x-api-key': api_key,
                'anthropic-version': '2023-06-01',
            }
            result = self._get_json("Anthropic API", url, headers, safe_settings, timeout=timeout)
            models = self._extract_model_ids(result)
            return {
                'supported': True,
                'api_type': 'anthropic',
                'models': models,
                'message': f"已拉取 {len(models)} 个模型" if models else "接口调用成功，但未返回可用模型",
            }

        if resolved_type == 'ollama':
            headers = {'Authorization': f'Bearer {api_key}'} if api_key else {}
            primary_error: Optional[AIReplyGenerationError] = None
            models: List[str] = []
            try:
                url = self._build_models_url(base_url, default_version_prefix='/v1')
                result = self._get_json("Ollama API", url, headers, safe_settings, timeout=timeout)
                models = self._extract_model_ids(result)
            except AIReplyGenerationError as exc:
                primary_error = exc

            if not models:
                should_try_tags = (
                    primary_error is None
                    or (primary_error.status_code is not None and primary_error.status_code not in (401, 403))
                )
                if not should_try_tags:
                    raise primary_error
                try:
                    tags_url = self._build_ollama_tags_url(base_url)
                    tags_result = self._get_json("Ollama API", tags_url, headers, safe_settings, timeout=timeout)
                    models = self._extract_model_ids(tags_result)
                except AIReplyGenerationError:
                    if primary_error is not None:
                        raise primary_error
                    raise

            return {
                'supported': True,
                'api_type': 'ollama',
                'models': models,
                'message': f"已拉取 {len(models)} 个模型" if models else "接口调用成功，但未返回可用模型",
            }

        # OpenAI / OpenAI Responses / DashScope 兼容模式 / 自定义中转站
        if not api_key:
            raise AIReplyGenerationError("请先填写 API 密钥")
        url = self._build_models_url(base_url, default_version_prefix='/v1')
        headers = {'Authorization': f'Bearer {api_key}'}
        provider_label = "OpenAI Responses API" if resolved_type == 'openai_responses' else "OpenAI 兼容 API"
        result = self._get_json(provider_label, url, headers, safe_settings, timeout=timeout)
        models = self._extract_model_ids(result)
        return {
            'supported': True,
            'api_type': resolved_type,
            'models': models,
            'message': f"已拉取 {len(models)} 个模型" if models else "接口调用成功，但未返回可用模型",
        }

    def _extract_http_error_detail(self, response: requests.Response) -> str:
        """从上游非 200 响应中提取简明错误摘要。"""
        try:
            payload = response.json()
            if isinstance(payload, dict):
                err = payload.get('error')
                if isinstance(err, dict):
                    msg = err.get('message') or err.get('msg') or err.get('code')
                    if msg:
                        return str(msg)
                elif isinstance(err, str) and err.strip():
                    return err.strip()
                for key in ('message', 'detail', 'msg'):
                    val = payload.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
        except Exception:
            pass
        return getattr(response, 'text', '') or ''

    def _post_json(
        self,
        provider_name: str,
        url: str,
        headers: dict,
        payload: dict,
        settings: dict,
        timeout: int = DEFAULT_REQUEST_TIMEOUT,
    ) -> dict:
        """统一执行 JSON POST 请求并转换常见网络/HTTP 异常为可读摘要。"""
        safe_url = self._sanitize_url(url)
        logger.info(f"{provider_name}请求: {safe_url}")

        try:
            response = requests.post(url, headers=headers, json=payload, timeout=timeout)
        except requests.exceptions.Timeout as e:
            logger.error(f"{provider_name}请求超时 ({timeout}s): {safe_url}")
            raise AIReplyGenerationError(
                f"请求{provider_name}超时（超过 {timeout} 秒），请检查网络或切换响应更快的模型"
            ) from e
        except requests.exceptions.ConnectionError as e:
            logger.error(f"{provider_name}连接失败 ({safe_url}): {self._sanitize_error_text(e, settings)}")
            raise AIReplyGenerationError(
                f"无法连接到{provider_name}，请检查 API 地址与网络连接"
            ) from e
        except requests.exceptions.RequestException as e:
            safe_err = self._sanitize_error_text(e, settings)
            logger.error(f"{provider_name}请求异常 ({safe_url}): {safe_err}")
            raise AIReplyGenerationError(f"请求{provider_name}异常: {safe_err}") from e

        if response.status_code != 200:
            raw_detail = self._extract_http_error_detail(response)
            safe_detail = self._sanitize_error_text(raw_detail, settings)
            logger.error(
                f"{provider_name}请求失败: HTTP {response.status_code} ({safe_url}) - {safe_detail}"
            )
            code = response.status_code
            suffix = f"：{safe_detail}" if safe_detail else ""
            if code in (401, 403):
                user_msg = f"鉴权失败（HTTP {code}），请检查 API 密钥权限或账户余额{suffix}"
            elif code == 404:
                user_msg = f"接口或模型不存在（HTTP 404），请检查 API 地址、API 类型或模型名称{suffix}"
            elif code == 429:
                user_msg = f"请求触发限流或额度不足（HTTP 429）{suffix}"
            elif 500 <= code < 600:
                user_msg = f"AI 服务端异常（HTTP {code}），请稍后重试{suffix}"
            else:
                user_msg = f"{provider_name}请求失败（HTTP {code}）{suffix}"
            raise AIReplyGenerationError(user_msg, status_code=code)

        try:
            result = response.json()
        except ValueError as e:
            safe_body = self._sanitize_error_text(getattr(response, 'text', ''), settings, max_len=120)
            logger.error(f"{provider_name}返回非 JSON 响应 ({safe_url}): {safe_body}")
            raise AIReplyGenerationError(
                f"{provider_name}返回了非 JSON 响应，请检查 API 地址是否正确"
            ) from e

        if not isinstance(result, dict):
            raise AIReplyGenerationError(f"{provider_name}响应格式异常，请检查接口配置")

        return result

    @staticmethod
    def _supports_temperature(model_name: str) -> bool:
        """判断模型名是否默认支持自定义 temperature（兼容 provider/model 写法）。"""
        normalized = str(model_name or '').strip().lower()
        if not normalized:
            return True
        leaf = normalized.rsplit('/', 1)[-1]
        return not bool(_NO_TEMPERATURE_MODEL_RE.match(leaf))

    def _post_json_with_param_fallback(
        self,
        provider_name: str,
        url: str,
        headers: dict,
        payload: dict,
        settings: dict,
        *,
        timeout: int = DEFAULT_REQUEST_TIMEOUT,
        allow_max_completion_tokens_fallback: bool = False,
    ) -> dict:
        """执行 JSON POST；若上游返回 HTTP 400 提示不支持 temperature/max_tokens，自动降级参数重试。"""
        current_payload = dict(payload)
        for _ in range(3):
            try:
                return self._post_json(
                    provider_name,
                    url,
                    headers,
                    current_payload,
                    settings,
                    timeout=timeout,
                )
            except AIReplyGenerationError as exc:
                if exc.status_code != 400:
                    raise
                detail = exc.user_message or ''
                retried = False
                if 'temperature' in current_payload and _UNSUPPORTED_TEMPERATURE_RE.search(detail):
                    current_payload = {k: v for k, v in current_payload.items() if k != 'temperature'}
                    logger.warning(f"{provider_name}模型不支持 temperature 参数，已自动移除并重试")
                    retried = True
                elif (
                    allow_max_completion_tokens_fallback
                    and 'max_tokens' in current_payload
                    and 'max_completion_tokens' not in current_payload
                    and _UNSUPPORTED_MAX_TOKENS_RE.search(detail)
                ):
                    max_val = current_payload['max_tokens']
                    current_payload = {k: v for k, v in current_payload.items() if k != 'max_tokens'}
                    current_payload['max_completion_tokens'] = max_val
                    logger.warning(
                        f"{provider_name}模型不支持 max_tokens 参数，已自动改用 max_completion_tokens 并重试"
                    )
                    retried = True
                if not retried:
                    raise
        raise AIReplyGenerationError(f"{provider_name}请求失败（参数降级重试已耗尽）", status_code=400)

    def _extract_text_from_content(self, content: Any) -> str:
        """从字符串或内容块列表中安全提取可见回复文本（自动跳过思考块与空值）。"""
        if content is None:
            return ''
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts: List[str] = []
            for item in content:
                if isinstance(item, str):
                    stripped = item.strip()
                    if stripped:
                        parts.append(stripped)
                elif isinstance(item, dict):
                    item_type = str(item.get('type') or '').lower()
                    if item.get('thought') is True or item_type in ('thinking', 'reasoning', 'redacted_thinking'):
                        continue
                    text_val = item.get('text')
                    if isinstance(text_val, dict):
                        text_val = text_val.get('value')
                    if isinstance(text_val, str) and text_val.strip():
                        parts.append(text_val.strip())
                    elif item_type in ('', 'text', 'output_text'):
                        nested_content = item.get('content')
                        if isinstance(nested_content, str) and nested_content.strip():
                            parts.append(nested_content.strip())
            return '\n'.join(parts).strip()
        return ''

    def _raise_empty_content_error(
        self,
        provider_name: str,
        *,
        finish_reason: Optional[str] = None,
        refusal: Optional[str] = None,
        has_reasoning: bool = False,
        settings: Optional[dict] = None,
    ) -> None:
        """记录空响应诊断信息并抛出面向用户的清晰异常。"""
        reason_str = str(finish_reason).strip() if finish_reason is not None else ''
        logger.error(
            f"{provider_name}返回空回复正文: finish_reason={reason_str or 'unknown'}, has_reasoning={has_reasoning}"
        )
        if refusal:
            safe_refusal = self._sanitize_error_text(refusal, settings, max_len=120)
            raise AIReplyGenerationError(
                f"模型拒绝生成回复（{safe_refusal}）",
                finish_reason=reason_str or None,
            )
        if reason_str.lower() in ('length', 'max_tokens', 'max_output_tokens'):
            raise AIReplyGenerationError(
                f"AI返回空内容（finish_reason={reason_str}），可能是推理模型思考过程耗尽了输出上限",
                finish_reason=reason_str,
            )
        if has_reasoning:
            raise AIReplyGenerationError(
                f"AI仅返回了思考过程而未输出正文（finish_reason={reason_str or 'unknown'}），请检查模型配置或重试",
                finish_reason=reason_str or None,
            )
        raise AIReplyGenerationError(
            f"AI返回空内容（finish_reason={reason_str or 'unknown'}），请检查模型配置或接口响应",
            finish_reason=reason_str or None,
        )

    def _extract_openai_chat_content(self, result: dict, provider_name: str, settings: dict) -> str:
        """安全提取 OpenAI / Azure OpenAI Chat Completions 响应正文。"""
        choices = result.get('choices')
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            logger.error(f"{provider_name}响应缺少有效 choices: {self._sanitize_error_text(result, settings)}")
            raise AIReplyGenerationError(f"{provider_name}响应格式异常：缺少有效 choices 数据")

        choice = choices[0]
        finish_reason = choice.get('finish_reason')
        message = choice.get('message')
        if not isinstance(message, dict):
            self._raise_empty_content_error(
                provider_name,
                finish_reason=finish_reason,
                settings=settings,
            )

        text = self._extract_text_from_content(message.get('content'))
        if text:
            return text

        has_reasoning = bool(
            message.get('reasoning')
            or message.get('reasoning_content')
            or message.get('reasoning_details')
        )
        self._raise_empty_content_error(
            provider_name,
            finish_reason=finish_reason,
            refusal=message.get('refusal'),
            has_reasoning=has_reasoning,
            settings=settings,
        )
        return ''

    def _call_dashscope_api(
        self,
        settings: dict,
        messages: list,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = 0.7,
    ) -> str:
        """调用DashScope API"""
        base_url = str(settings.get('base_url') or '').strip()
        if '/apps/' in base_url:
            app_id = base_url.split('/apps/')[-1].split('/')[0].strip()
        else:
            app_id = ''
        if not app_id:
            raise AIReplyGenerationError("DashScope 应用模式 URL 中未找到有效的 app_id")

        api_key = str(settings.get('api_key') or '').strip()
        if not api_key:
            raise AIReplyGenerationError("DashScope API 密钥不能为空")

        url = f"https://dashscope.aliyuncs.com/api/v1/apps/{app_id}/completion"

        system_content = ""
        user_content = ""
        for msg in messages:
            if msg['role'] == 'system':
                system_content = msg['content']
            elif msg['role'] == 'user':
                user_content = msg['content'] # 假设 user prompt 已在 generate_reply 中构建好

        if system_content and user_content:
            prompt = f"{system_content}\n\n用户问题：{user_content}\n\n请直接回答用户的问题："
        elif user_content:
            prompt = user_content
        else:
            prompt = "\n".join([f"{msg['role']}: {msg['content']}" for msg in messages])

        data = {
            "input": {"prompt": prompt},
            "parameters": {"max_tokens": max_tokens, "temperature": temperature},
            "debug": {}
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }

        logger.info(f"发送的prompt: {prompt[:100]}...") # 避免 prompt 过长
        logger.debug(f"请求数据: {json.dumps(data, ensure_ascii=False)}")

        result = self._post_json(
            "DashScope API",
            url,
            headers,
            data,
            settings,
            timeout=DEFAULT_REQUEST_TIMEOUT,
        )
        logger.debug(f"DashScope API响应: {json.dumps(result, ensure_ascii=False)}")

        output = result.get('output')
        if isinstance(output, dict):
            text = self._extract_text_from_content(output.get('text'))
            if text:
                return text
            self._raise_empty_content_error(
                "DashScope API",
                finish_reason=output.get('finish_reason'),
                settings=settings,
            )
        raise AIReplyGenerationError("DashScope API响应格式错误：缺少 output 数据")

    def _call_gemini_api(
        self,
        settings: dict,
        messages: list,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = 0.7,
    ) -> str:
        """
        调用Google Gemini REST API (v1beta)
        """
        api_key = str(settings.get('api_key') or '').strip()
        model_name = str(settings.get('model_name') or '').strip()
        if not api_key:
            raise AIReplyGenerationError("Gemini API 密钥不能为空")
        if not model_name:
            raise AIReplyGenerationError("Gemini 模型名称不能为空")

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"

        headers = {"Content-Type": "application/json"}

        # --- 转换消息格式 (修复 P1-3: 增强健壮性) ---
        system_instruction = ""
        user_content_parts = []

        # 遍历消息，找到 system 和所有的 user parts
        for msg in messages:
            if msg['role'] == 'system':
                system_instruction = msg['content']
            elif msg['role'] == 'user':
                # 我们只关心 user content
                user_content_parts.append(msg['content'])

        # 将所有 user parts 合并为最后的 user_content
        # 在我们的使用场景中 (generate_reply)，只会有一个 user part，但这样更安全
        user_content = "\n".join(user_content_parts)

        if not user_content:
            logger.warning(f"Gemini API 调用: 未在消息中找到 'user' 角色内容。Messages: {messages}")
            raise AIReplyGenerationError("未在消息中找到用户内容")
        # --- 消息格式转换结束 ---

        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": user_content}]
                }
            ],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens
            }
        }

        if system_instruction:
            payload["systemInstruction"] = {
                "parts": [{"text": system_instruction}]
            }

        logger.debug(f"Gemini Payload: {json.dumps(payload, ensure_ascii=False)}")

        result = self._post_json(
            "Gemini API",
            url,
            headers,
            payload,
            settings,
            timeout=DEFAULT_REQUEST_TIMEOUT,
        )
        logger.debug(f"Gemini API 响应: {json.dumps(result, ensure_ascii=False)}")

        candidates = result.get('candidates')
        if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
            block_reason = None
            prompt_feedback = result.get('promptFeedback')
            if isinstance(prompt_feedback, dict):
                block_reason = prompt_feedback.get('blockReason')
            self._raise_empty_content_error(
                "Gemini API",
                finish_reason=block_reason,
                settings=settings,
            )

        candidate = candidates[0]
        finish_reason = candidate.get('finishReason')
        content_obj = candidate.get('content')
        parts = content_obj.get('parts') if isinstance(content_obj, dict) else None
        has_reasoning = isinstance(parts, list) and any(
            isinstance(part, dict) and part.get('thought') is True for part in parts
        )
        reply_text = self._extract_text_from_content(parts)
        if reply_text:
            return reply_text

        self._raise_empty_content_error(
            "Gemini API",
            finish_reason=finish_reason,
            has_reasoning=has_reasoning,
            settings=settings,
        )
        return ''

    def _call_openai_chat_api(
        self,
        settings: dict,
        messages: list,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = 0.7,
    ) -> str:
        """调用OpenAI Chat Completions API（兼容OpenAI / Ollama / 其他兼容服务）"""
        model_name = str(settings.get('model_name') or '').strip()
        if not model_name:
            raise AIReplyGenerationError("模型名称不能为空，请先选择或填写模型名称")

        url = self._normalize_api_url(settings.get('base_url', ''), '/chat/completions')

        headers = {"Content-Type": "application/json"}
        api_key = str(settings.get('api_key') or '').strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        data = {
            "model": model_name,
            "messages": messages,
            "max_tokens": max_tokens,
        }
        if temperature is not None and self._supports_temperature(model_name):
            data["temperature"] = temperature

        result = self._post_json_with_param_fallback(
            "OpenAI Chat API",
            url,
            headers,
            data,
            settings,
            timeout=DEFAULT_REQUEST_TIMEOUT,
            allow_max_completion_tokens_fallback=True,
        )
        return self._extract_openai_chat_content(result, "OpenAI Chat API", settings)

    def _call_openai_responses_api(
        self,
        settings: dict,
        messages: list,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = 0.7,
    ) -> str:
        """调用OpenAI Responses API"""
        model_name = str(settings.get('model_name') or '').strip()
        api_key = str(settings.get('api_key') or '').strip()
        if not model_name:
            raise AIReplyGenerationError("模型名称不能为空，请先选择或填写模型名称")
        if not api_key:
            raise AIReplyGenerationError("OpenAI Responses API 密钥不能为空")

        url = self._normalize_api_url(settings.get('base_url', ''), '/responses')

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }
        data = {
            "model": model_name,
            "input": messages,
            "max_output_tokens": max_tokens,
        }
        if temperature is not None and self._supports_temperature(model_name):
            data["temperature"] = temperature

        result = self._post_json_with_param_fallback(
            "OpenAI Responses API",
            url,
            headers,
            data,
            settings,
            timeout=DEFAULT_REQUEST_TIMEOUT,
        )

        # Responses API 优先读取 output_text 字段（安全判空）
        output_text = self._extract_text_from_content(result.get('output_text'))
        if output_text:
            return output_text

        # 兼容解析 output 数组
        has_reasoning = False
        collected: List[str] = []
        output_items = result.get('output')
        if isinstance(output_items, list):
            for item in output_items:
                if not isinstance(item, dict):
                    continue
                item_type = str(item.get('type') or '').lower()
                if item_type == 'reasoning':
                    has_reasoning = True
                elif item_type == 'message':
                    chunk = self._extract_text_from_content(item.get('content'))
                    if chunk:
                        collected.append(chunk)
        if collected:
            return '\n'.join(collected).strip()

        incomplete_details = result.get('incomplete_details')
        finish_reason = (
            incomplete_details.get('reason')
            if isinstance(incomplete_details, dict) and incomplete_details.get('reason')
            else result.get('status')
        )
        self._raise_empty_content_error(
            "OpenAI Responses API",
            finish_reason=finish_reason,
            has_reasoning=has_reasoning,
            settings=settings,
        )
        return ''

    def _call_anthropic_api(
        self,
        settings: dict,
        messages: list,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = 0.7,
    ) -> str:
        """调用Anthropic Claude Messages API"""
        model_name = str(settings.get('model_name') or '').strip()
        api_key = str(settings.get('api_key') or '').strip()
        if not model_name:
            raise AIReplyGenerationError("Anthropic 模型名称不能为空")
        if not api_key:
            raise AIReplyGenerationError("Anthropic API 密钥不能为空")

        url = self._normalize_api_url(settings.get('base_url', ''), '/messages')

        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json"
        }

        # Anthropic 格式：system 单独提取，messages 只包含 user/assistant
        system_content = ""
        api_messages = []
        for msg in messages:
            if msg['role'] == 'system':
                system_content = msg['content']
            else:
                api_messages.append({"role": msg['role'], "content": msg['content']})

        data = {
            "model": model_name,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": api_messages
        }
        if system_content:
            data["system"] = system_content

        result = self._post_json(
            "Anthropic API",
            url,
            headers,
            data,
            settings,
            timeout=DEFAULT_REQUEST_TIMEOUT,
        )

        blocks = result.get('content')
        has_reasoning = isinstance(blocks, list) and any(
            isinstance(block, dict) and str(block.get('type') or '').lower() in ('thinking', 'redacted_thinking')
            for block in blocks
        )
        text = self._extract_text_from_content(blocks)
        if text:
            return text

        self._raise_empty_content_error(
            "Anthropic API",
            finish_reason=result.get('stop_reason'),
            has_reasoning=has_reasoning,
            settings=settings,
        )
        return ''

    def _call_azure_openai_api(
        self,
        settings: dict,
        messages: list,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = 0.7,
    ) -> str:
        """调用Azure OpenAI API"""
        api_key = str(settings.get('api_key') or '').strip()
        if not api_key:
            raise AIReplyGenerationError("Azure OpenAI API 密钥不能为空")

        # Azure URL 格式: https://{resource}.openai.azure.com/openai/deployments/{deployment}/chat/completions?api-version=xxx
        url = self._build_azure_openai_url(settings.get('base_url', ''))

        headers = {
            "api-key": api_key,
            "Content-Type": "application/json"
        }
        data = {
            "messages": messages,
            "max_tokens": max_tokens,
        }
        if temperature is not None and self._supports_temperature(str(settings.get('model_name') or '')):
            data["temperature"] = temperature

        result = self._post_json_with_param_fallback(
            "Azure OpenAI API",
            url,
            headers,
            data,
            settings,
            timeout=DEFAULT_REQUEST_TIMEOUT,
            allow_max_completion_tokens_fallback=True,
        )
        return self._extract_openai_chat_content(result, "Azure OpenAI API", settings)

    def is_ai_enabled(self, cookie_id: str) -> bool:
        """检查指定账号是否启用AI回复"""
        settings = db_manager.get_ai_reply_settings(cookie_id)
        return settings['ai_enabled']
    
    def _get_chat_lock(self, chat_id: str) -> threading.Lock:
        """获取指定chat_id的锁，如果不存在则创建"""
        with self._chat_locks_lock:
            if chat_id not in self._chat_locks:
                self._chat_locks[chat_id] = threading.Lock()
            return self._chat_locks[chat_id]
    
    def _merge_settings(self, cookie_id: str, settings_override: Optional[dict]) -> dict:
        """读取账号已保存 AI 配置，并在内存中合并临时覆盖项（不落库）。"""
        base = dict(db_manager.get_ai_reply_settings(cookie_id))
        if not isinstance(settings_override, dict):
            return base

        allowed_keys = {
            'ai_enabled',
            'model_name',
            'api_key',
            'base_url',
            'api_type',
            'max_discount_percent',
            'max_discount_amount',
            'max_bargain_rounds',
            'custom_prompts',
        }
        int_keys = {'max_discount_percent', 'max_discount_amount', 'max_bargain_rounds'}

        for key in allowed_keys:
            if key not in settings_override or settings_override[key] is None:
                continue
            val = settings_override[key]
            if key == 'ai_enabled':
                base[key] = bool(val)
            elif key in int_keys:
                try:
                    base[key] = int(val)
                except (TypeError, ValueError):
                    pass
            elif key == 'custom_prompts' and isinstance(val, dict):
                base[key] = json.dumps(val, ensure_ascii=False)
            else:
                base[key] = str(val)
        return base

    def _parse_custom_prompts(self, raw_prompts: Any) -> dict:
        """安全解析自定义提示词配置。"""
        if not raw_prompts:
            return {}
        if isinstance(raw_prompts, dict):
            return raw_prompts
        if isinstance(raw_prompts, str):
            try:
                parsed = json.loads(raw_prompts)
            except json.JSONDecodeError as e:
                raise AIReplyGenerationError("自定义提示词 JSON 格式无效，请检查提示词配置") from e
            if isinstance(parsed, dict):
                return parsed
            raise AIReplyGenerationError("自定义提示词格式无效，应为键值对象")
        return {}

    def _build_messages(
        self,
        message: str,
        item_info: dict,
        context: List[Dict],
        conversation_rounds: int,
        settings: dict,
    ) -> List[Dict[str, str]]:
        """构建统一的系统与用户提示消息列表。"""
        custom_prompts = self._parse_custom_prompts(settings.get('custom_prompts'))
        max_bargain_rounds = settings.get('max_bargain_rounds', 3)
        max_discount_percent = settings.get('max_discount_percent', 10)
        max_discount_amount = settings.get('max_discount_amount', 100)

        system_prompt = self._build_unified_system_prompt(custom_prompts, settings)
        item_desc = format_ai_item_context(item_info)

        context_str = ""
        if context:
            context_str = "\n".join([
                f"{'客户' if msg['role'] == 'user' else '客服'}: {msg['content']}"
                for msg in context[-10:]
            ])

        user_prompt = f"""## 商品信息
{item_desc}

## 对话历史
{context_str if context_str else '(新对话，暂无历史)'}

## 对话状态
- 当前对话轮数：第{conversation_rounds + 1}轮
- 议价限制：最多{max_bargain_rounds}轮议价后需坚持底价
- 最大可优惠：{max_discount_percent}%或{max_discount_amount}元

## 当前用户消息
{message}

请根据以上信息，直接回复用户："""

        return [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt}
        ]

    def _dispatch_api_call(
        self,
        settings: dict,
        messages: list,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = 0.7,
    ) -> str:
        """按 api_type 分发至对应的模型提供商接口。"""
        api_type = self._resolve_api_type(settings)
        logger.info(f"使用 {api_type} API生成回复")

        if api_type == 'dashscope':
            # DashScope有两种模式：
            # 1) /apps/{app_id} 应用模式 -> 走百炼应用API
            # 2) compatible-mode/v1 兼容模式 -> 走OpenAI Chat Completions
            if self._is_dashscope_app_api(settings):
                return self._call_dashscope_api(settings, messages, max_tokens=max_tokens, temperature=temperature)
            logger.info("DashScope检测为兼容模式（非/apps/），改走OpenAI兼容Chat API")
            return self._call_openai_chat_api(settings, messages, max_tokens=max_tokens, temperature=temperature)
        if api_type == 'gemini':
            return self._call_gemini_api(settings, messages, max_tokens=max_tokens, temperature=temperature)
        if api_type == 'openai_responses':
            return self._call_openai_responses_api(settings, messages, max_tokens=max_tokens, temperature=temperature)
        if api_type == 'anthropic':
            return self._call_anthropic_api(settings, messages, max_tokens=max_tokens, temperature=temperature)
        if api_type == 'azure_openai':
            return self._call_azure_openai_api(settings, messages, max_tokens=max_tokens, temperature=temperature)
        # openai / ollama / 空值 均走 chat/completions
        return self._call_openai_chat_api(settings, messages, max_tokens=max_tokens, temperature=temperature)

    def generate_reply(
        self,
        message: str,
        item_info: dict,
        chat_id: str,
        cookie_id: str,
        user_id: str,
        item_id: str,
        skip_wait: bool = False,
        settings_override: Optional[dict] = None,
        raise_on_error: bool = False,
        persist_conversation: bool = True,
    ) -> Optional[str]:
        """
        生成AI回复 - 统一意图识别与回复生成
        AI会自动判断用户意图并生成合适的回复，避免关键词误判
        """
        settings: Optional[dict] = None
        if settings_override is not None:
            settings = self._merge_settings(cookie_id, settings_override)
            if not settings.get('ai_enabled'):
                if raise_on_error:
                    raise AIReplyGenerationError("该账号未启用AI回复")
                return None
        else:
            if not self.is_ai_enabled(cookie_id):
                if raise_on_error:
                    raise AIReplyGenerationError("该账号未启用AI回复")
                return None

        if persist_conversation and AIPauseStore(db_manager).remaining(cookie_id, user_id, item_id):
            return None

        try:
            if not persist_conversation:
                effective_settings = settings if settings is not None else db_manager.get_ai_reply_settings(cookie_id)
                settings = effective_settings
                messages = self._build_messages(
                    message=message,
                    item_info=item_info,
                    context=[],
                    conversation_rounds=0,
                    settings=effective_settings,
                )
                reply = self._dispatch_api_call(
                    effective_settings,
                    messages,
                    max_tokens=DEFAULT_MAX_TOKENS,
                    temperature=0.7,
                )
                if not reply or not str(reply).strip():
                    raise AIReplyGenerationError("AI返回空内容，请检查模型配置")
                reply = str(reply).strip()
                logger.info(f"AI测试回复生成成功 (账号: {cookie_id}): {reply}")
                return reply

            # 先保存用户消息到数据库（意图暂时设为None，后续可根据需要更新）
            message_created_at = self.save_conversation(
                chat_id, cookie_id, user_id, item_id, "user", message, intent=None
            )

            # 消息去抖处理
            if not skip_wait:
                logger.info(f"【{cookie_id}】消息已保存，等待10秒收集后续消息: {message[:20]}...")
                time.sleep(10)
            else:
                logger.info(f"【{cookie_id}】消息已保存（外部防抖已启用）: {message[:20]}...")

            # 获取该chat_id的锁，确保同一对话的消息串行处理
            chat_lock = self._get_chat_lock((str(cookie_id), str(chat_id)))

            with chat_lock:
                if AIPauseStore(db_manager).remaining(cookie_id, user_id, item_id):
                    return None
                # 检查是否有更新的消息
                query_seconds = 6 if skip_wait else 25
                recent_messages = self._get_recent_user_messages(chat_id, cookie_id, seconds=query_seconds)

                if recent_messages and len(recent_messages) > 0:
                    latest_message = recent_messages[-1]
                    if message_created_at != latest_message['created_at']:
                        logger.info(f"【{cookie_id}】检测到更新消息，跳过当前消息")
                        return None

                # 1. 获取AI设置
                effective_settings = (
                    self._merge_settings(cookie_id, settings_override)
                    if settings_override is not None
                    else db_manager.get_ai_reply_settings(cookie_id)
                )
                settings = effective_settings

                # 2. 获取对话历史与对话轮数
                context = self.get_conversation_context(chat_id, cookie_id)
                conversation_rounds = self.get_conversation_rounds(chat_id, cookie_id)

                # 3. 构建消息列表并调用对应的AI接口
                messages = self._build_messages(
                    message=message,
                    item_info=item_info,
                    context=context,
                    conversation_rounds=conversation_rounds,
                    settings=effective_settings,
                )
                reply = self._dispatch_api_call(
                    effective_settings,
                    messages,
                    max_tokens=DEFAULT_MAX_TOKENS,
                    temperature=0.7,
                )

                if not reply or not str(reply).strip():
                    raise AIReplyGenerationError("AI返回空内容，请检查模型配置")
                reply = str(reply).strip()

                if AIPauseStore(db_manager).remaining(cookie_id, user_id, item_id):
                    return None

                # 4. 保存AI回复到对话记录
                self.save_conversation(chat_id, cookie_id, user_id, item_id, "assistant", reply, intent=None)

                logger.info(f"AI回复生成成功 (账号: {cookie_id}): {reply}")
                return reply

        except AIReplyGenerationError as e:
            logger.error(f"AI回复生成失败 {cookie_id}: {e.user_message}")
            if raise_on_error:
                raise
            return None
        except Exception as e:
            safe_err = self._sanitize_error_text(e, settings)
            logger.error(f"AI回复生成失败 {cookie_id}: {safe_err}")
            if hasattr(e, 'response') and hasattr(e.response, 'url'):
                logger.error(f"请求URL: {self._sanitize_url(e.response.url)}")
            if hasattr(e, 'request') and hasattr(e.request, 'url'):
                logger.error(f"请求URL: {self._sanitize_url(e.request.url)}")
            if raise_on_error:
                raise AIReplyGenerationError(f"AI回复生成失败: {safe_err}") from e
            return None

    async def generate_reply_async(self, message: str, item_info: dict, chat_id: str,
                                   cookie_id: str, user_id: str, item_id: str,
                                   skip_wait: bool = False) -> Optional[str]:
        """
        异步包装器：在独立线程池中执行同步的 `generate_reply`，并返回结果。
        这样可以在异步代码中直接 await，而不阻塞事件循环。
        """
        try:
            import asyncio as _asyncio
            return await _asyncio.to_thread(self.generate_reply, message, item_info, chat_id, cookie_id, user_id, item_id, skip_wait)
        except Exception as e:
            logger.error(f"异步生成回复失败: {e}")
            return None
    
    def get_conversation_context(self, chat_id: str, cookie_id: str, limit: int = 20) -> List[Dict]:
        """获取对话上下文"""
        try:
            with db_manager.lock:
                cursor = db_manager.conn.cursor()
                cursor.execute('''
                SELECT role, content FROM ai_conversations 
                WHERE chat_id = ? AND cookie_id = ? 
                ORDER BY created_at DESC LIMIT ?
                ''', (chat_id, cookie_id, limit))
                
                results = cursor.fetchall()
                context = [{"role": row[0], "content": row[1]} for row in reversed(results)]
                return context
        except Exception as e:
            logger.error(f"获取对话上下文失败: {e}")
            return []
    
    def save_conversation(self, chat_id: str, cookie_id: str, user_id: str, 
                         item_id: str, role: str, content: str, intent: str = None) -> Optional[str]:
        """保存对话记录，返回创建时间"""
        try:
            with db_manager.lock:
                cursor = db_manager.conn.cursor()
                cursor.execute('''
                INSERT INTO ai_conversations 
                (cookie_id, chat_id, user_id, item_id, role, content, intent)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ''', (cookie_id, chat_id, user_id, item_id, role, content, intent))
                db_manager.conn.commit()
                
                # 获取刚插入记录的created_at
                cursor.execute('''
                SELECT created_at FROM ai_conversations 
                WHERE rowid = last_insert_rowid()
                ''')
                result = cursor.fetchone()
                return result[0] if result else None
        except Exception as e:
            logger.error(f"保存对话记录失败: {e}")
            return None
    def get_conversation_rounds(self, chat_id: str, cookie_id: str) -> int:
        """获取对话轮数（用户消息数量）"""
        try:
            with db_manager.lock:
                cursor = db_manager.conn.cursor()
                cursor.execute('''
                SELECT COUNT(*) FROM ai_conversations 
                WHERE chat_id = ? AND cookie_id = ? AND role = 'user'
                ''', (chat_id, cookie_id))
                
                result = cursor.fetchone()
                return result[0] if result else 0
        except Exception as e:
            logger.error(f"获取对话轮数失败: {e}")
            return 0
    
    def _get_recent_user_messages(self, chat_id: str, cookie_id: str, seconds: int = 2) -> List[Dict]:
        """获取最近seconds秒内的所有用户消息（包含内容和时间戳）"""
        try:
            with db_manager.lock:
                cursor = db_manager.conn.cursor()
                # 先查询所有该chat的user消息，用于调试
                cursor.execute('''
                SELECT content, created_at, 
                       julianday('now') - julianday(created_at) as time_diff_days,
                       (julianday('now') - julianday(created_at)) * 86400.0 as time_diff_seconds
                FROM ai_conversations 
                WHERE chat_id = ? AND cookie_id = ? AND role = 'user' 
                ORDER BY created_at DESC LIMIT 10
                ''', (chat_id, cookie_id))
                
                all_messages = cursor.fetchall()
                logger.info(f"【调试】chat_id={chat_id} 最近10条user消息: {[(msg[0][:10], msg[1], f'{msg[3]:.2f}秒前') for msg in all_messages]}")
                
                # 正式查询
                cursor.execute('''
                SELECT content, created_at FROM ai_conversations 
                WHERE chat_id = ? AND cookie_id = ? AND role = 'user' 
                AND julianday('now') - julianday(created_at) < (? / 86400.0)
                ORDER BY created_at ASC
                ''', (chat_id, cookie_id, seconds))
                
                results = cursor.fetchall()
                return [{"content": row[0], "created_at": row[1]} for row in results]
        except Exception as e:
            logger.error(f"获取最近用户消息列表失败: {e}")
            return []
    


# 全局AI回复引擎实例
ai_reply_engine = AIReplyEngine()
