import asyncio
import base64
import io
import json
import os
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit

import aiohttp
from PIL import Image
from loguru import logger

from utils.xianyu_utils import generate_sign, trans_cookies
from utils.product_sku import build_sku_payload_fields, normalize_sku_config
from utils.network_utils import detect_aiohttp_family


# 发布时的单品库存。
# 旧实现把 "quantity": "1" 硬编码在 _build_publish_payload 里，每个商品只能卖 1 件：
# 一成交库存归零，平台随即把商品自动下架，卖家必须手动重新上架才能继续卖。
# 卖虚拟资料的场景尤其明显（一份资料可以无限复制，库存 1 等于自己给自己限流）。
# 这里改为可配置：环境变量 PUBLISH_ITEM_QUANTITY，缺省给足 800。
DEFAULT_ITEM_QUANTITY_FALLBACK = 800
MAX_ITEM_QUANTITY = 9999

# 站内上传图片根目录：发布时如果拿到的是 static/uploads/images/... 这类相对路径，
# 必须先读取本地文件转存到闲鱼 CDN；直接把相对路径传给平台会被拼到
# img.alicdn.com/bao/uploaded/... 返回 404，导致商品上架无图。
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_ROOT = os.path.join(PROJECT_ROOT, "static")
UPLOAD_IMAGES_ROOT = os.path.join(STATIC_ROOT, "uploads", "images")
MAX_LOCAL_IMAGE_BYTES = 20 * 1024 * 1024
EXCLUDED_LOCAL_IMAGE_PREFIXES = ("face_verify_",)


def _parse_default_quantity() -> int:
    """解析环境变量里的库存默认值。

    模块级直接 `int(os.getenv(...))` 很危险：用户把环境变量写成 `abc` 或空串，
    就会在 import 阶段抛 ValueError，整个服务起不来 —— 比原来的 bug 更严重。
    所以这里任何解析失败都退回内置默认值。
    """
    raw = os.getenv("PUBLISH_ITEM_QUANTITY", "")
    try:
        quantity = int(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_ITEM_QUANTITY_FALLBACK
    if quantity < 1:
        return DEFAULT_ITEM_QUANTITY_FALLBACK
    return min(quantity, MAX_ITEM_QUANTITY)


DEFAULT_ITEM_QUANTITY = _parse_default_quantity()


def normalize_item_quantity(value: Any) -> int:
    """库存归一化：非法值回落默认，超范围裁剪。"""
    try:
        quantity = int(value)
    except (TypeError, ValueError):
        return DEFAULT_ITEM_QUANTITY
    if quantity < 1:
        return DEFAULT_ITEM_QUANTITY
    return min(quantity, MAX_ITEM_QUANTITY)


def format_publish_error(exc: BaseException, step: Optional[str] = None) -> str:
    """将发布链路异常格式化为非空可读文本，补齐空消息异常类型与当前步骤。"""
    raw_message = str(exc).strip()
    if not raw_message:
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            raw_message = f"请求超时 ({type(exc).__name__})"
        elif isinstance(exc, asyncio.CancelledError):
            raw_message = f"发布任务已取消 ({type(exc).__name__})"
        else:
            raw_message = repr(exc).strip() or type(exc).__name__

    clean_step = str(step or "").strip()
    if clean_step and clean_step not in raw_message:
        return f"[{clean_step}] {raw_message}"
    return raw_message


class PublishLoginExpired(RuntimeError):
    """账号登录态失效：发布接口被重定向到闲鱼登录页。"""


class PublishRiskControl(RuntimeError):
    """触发闲鱼风控/滑块验证。"""


class ItemPublisher:
    """闲鱼商品发布服务。"""

    APP_KEY = "34839810"
    BASE_REFERER = "https://www.goofish.com/"
    BASE_ORIGIN = "https://www.goofish.com"
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
    )
    ALLOWED_DELIVERY_CHOICES = {"包邮", "按距离计费", "一口价", "无需邮寄"}
    CATEGORY_PATH_ERROR_CODE = "FAIL_BIZ_CHANNEL_CAT_ID_PATH_QUERY_ERROR"
    MULTI_INVENTORY_ERROR_CODE = "FAIL_BIZ_ITEM_ERROR_MULTI_INVENTORY_ITEM_CAN_NOT_PUBLISH"
    # kgraph 推荐里承载类目的属性卡片，propertyName 形如「分类」「类目」「品类」。
    CATEGORY_CARD_KEYWORDS = ("类目", "分类", "品类")

    def __init__(self, cookies_str: str, cookie_id: str = "", proxy_config: Optional[Dict[str, Any]] = None):
        cleaned_cookies = str(cookies_str or "").strip()
        if not cleaned_cookies:
            raise ValueError("Cookie 为空，无法发布商品")

        self.cookie_id = str(cookie_id or "unknown").strip() or "unknown"
        self.cookies = trans_cookies(cleaned_cookies)
        self.cookies_str = self._serialize_cookies(self.cookies)
        self.proxy_config = self._normalize_proxy_config(proxy_config)
        self._http_proxy_url: Optional[str] = None
        self._http_proxy_auth: Optional[aiohttp.BasicAuth] = None
        self.session: Optional[aiohttp.ClientSession] = None
        self.current_step: Optional[str] = None

    async def __aenter__(self):
        await self.create_session()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close_session()

    async def create_session(self):
        if self.session:
            return

        connector: Optional[aiohttp.BaseConnector] = None
        proxy_url = self._get_proxy_url()
        proxy_type = self.proxy_config.get("proxy_type", "none")
        if proxy_url:
            proxy_host = self.proxy_config.get("proxy_host", "")
            proxy_port = self.proxy_config.get("proxy_port", 0)
            logger.info(f"【{self.cookie_id}】商品发布使用账号代理: {proxy_type}://{proxy_host}:{proxy_port}")

            if proxy_type == "socks5":
                try:
                    from aiohttp_socks import ProxyConnector, ProxyType
                except ImportError as exc:
                    raise RuntimeError("SOCKS5 代理需要安装 aiohttp-socks，请先执行 pip install aiohttp-socks") from exc

                connector = ProxyConnector(
                    proxy_type=ProxyType.SOCKS5,
                    host=proxy_host,
                    port=proxy_port,
                    username=self.proxy_config.get("proxy_user") or None,
                    password=self.proxy_config.get("proxy_pass") or None,
                    rdns=True,
                )
            elif proxy_type in {"http", "https"}:
                self._http_proxy_url = proxy_url
                proxy_user = self.proxy_config.get("proxy_user") or ""
                if proxy_user:
                    self._http_proxy_auth = aiohttp.BasicAuth(
                        proxy_user,
                        self.proxy_config.get("proxy_pass") or "",
                        encoding="utf-8",
                    )
        elif proxy_type != "none":
            raise RuntimeError(f"账号代理配置不完整，商品发布不会直连: type={proxy_type}")

        session_kwargs: Dict[str, Any] = {}
        if connector is not None:
            session_kwargs["connector"] = connector
        else:
            # 动态探测 IPv6 出网能力，无 IPv6 则强制 IPv4，避免 IPv6 连接超时
            session_kwargs["connector"] = aiohttp.TCPConnector(family=await detect_aiohttp_family())

        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(
                total=60,
                connect=15,
                sock_connect=15,
                sock_read=45,
            ),
            headers={
                "User-Agent": self.USER_AGENT,
                "Accept-Language": "en,zh-CN;q=0.9,zh;q=0.8,zh-TW;q=0.7,ja;q=0.6",
            },
            **session_kwargs,
        )

    async def close_session(self):
        if self.session:
            await self.session.close()
            self.session = None
        self._http_proxy_url = None
        self._http_proxy_auth = None

    @staticmethod
    def _normalize_proxy_config(proxy_config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not isinstance(proxy_config, dict):
            proxy_config = {}

        proxy_type = str(proxy_config.get("proxy_type") or "none").strip().lower()
        if proxy_type in {"", "none"}:
            proxy_type = "none"
        elif proxy_type not in {"http", "https", "socks5"}:
            raise ValueError(f"不支持的代理类型: {proxy_type}")

        try:
            proxy_port = int(proxy_config.get("proxy_port") or 0)
        except (TypeError, ValueError):
            proxy_port = 0

        return {
            "proxy_type": proxy_type,
            "proxy_host": str(proxy_config.get("proxy_host") or "").strip(),
            "proxy_port": proxy_port if proxy_port > 0 else 0,
            "proxy_user": str(proxy_config.get("proxy_user") or "").strip(),
            "proxy_pass": str(proxy_config.get("proxy_pass") or ""),
        }

    def _get_proxy_url(self) -> Optional[str]:
        proxy_type = self.proxy_config.get("proxy_type", "none")
        if proxy_type == "none":
            return None

        proxy_host = self.proxy_config.get("proxy_host", "")
        proxy_port = self.proxy_config.get("proxy_port", 0)
        if not proxy_host or not proxy_port:
            return None

        host_for_url = proxy_host
        if ":" in host_for_url and not host_for_url.startswith("["):
            host_for_url = f"[{host_for_url}]"

        return f"{proxy_type}://{host_for_url}:{proxy_port}"

    @staticmethod
    def is_success_response(payload: Dict[str, Any]) -> bool:
        ret_values = payload.get("ret") if isinstance(payload, dict) else None
        if not isinstance(ret_values, list):
            return False
        return any(str(item).startswith("SUCCESS::") for item in ret_values)

    @staticmethod
    def is_token_expired_response(payload: Dict[str, Any]) -> bool:
        """判断 JSON 响应是否为 token/会话过期（FAIL_SYS_TOKEN_EXOIRED::令牌过期 等）。

        这类错误和 HTML 登录页重定向是同一类问题（会话失效），只是以 JSON
        形式返回，所以同样归类为登录态失效，触发重新登录后重试。
        """
        if not isinstance(payload, dict):
            return False
        ret_values = payload.get("ret")
        if not isinstance(ret_values, list):
            ret_values = [ret_values]
        for item in ret_values:
            text = str(item or "")
            upper = text.upper()
            if (
                "令牌过期" in text
                or "TOKEN_EXOIRED" in upper
                or "TOKEN_EXPIRED" in upper
                or "SESSION_EXPIRED" in upper
                or "FAIL_SYS_TOKEN_EX" in upper
            ):
                return True
        for field in ("message", "errorMsg", "msg"):
            value = payload.get(field)
            if value:
                upper = str(value).upper()
                if "令牌过期" in str(value) or "TOKEN_EXPIRED" in upper or "SESSION_EXPIRED" in upper:
                    return True
        return False

    @staticmethod
    def extract_error_message(payload: Dict[str, Any]) -> str:
        if not isinstance(payload, dict):
            return "响应格式异常"

        ret_values = payload.get("ret")
        if isinstance(ret_values, list) and ret_values:
            return str(ret_values[0])

        error_fields = (
            payload.get("message"),
            payload.get("errorMsg"),
            payload.get("msg"),
        )
        for value in error_fields:
            if value:
                return str(value)

        return "请求失败"

    @staticmethod
    def _classify_html_response(response_text: str, final_url: str = "") -> Tuple[str, str]:
        """把接口返回的 HTML 页面分类并翻译成中文。

        返回 (类别, 中文提示)。类别：login_expired / risk_control / html。
        闲鱼接口在账号登录态失效或被风控拦截时不会返回 JSON，而是把请求
        重定向到登录页/验证页，返回整页 HTML。这里识别这种页面，让调用方
        能按类别对症处理（重登录 / 过滑块 / 报错），而不是抛一整段 HTML。
        """
        text = response_text or ""
        head = text[:4000]
        lowered_head = head.lower()
        final_url_lower = (final_url or "").lower()
        combined = f"{final_url_lower} {lowered_head}"

        # 优先区分明确的风控/滑块页与明确的登录页，避免淘宝滑块验证页导航栏含“登录”字样导致误判为登录失效
        is_explicit_risk = (
            "punish" in combined
            or "captcha" in combined
            or "baxia" in combined
            or "滑块" in head
            or "滑动验证" in head
            or "安全验证" in head
            or "验证拦截" in head
        )
        is_explicit_login = (
            "mini-login" in combined
            or "havana-login" in combined
            or "fish-pc/login" in combined
            or "/login" in final_url_lower
            or "login.taobao.com" in final_url_lower
            or "login.m.taobao.com" in final_url_lower
        )
        is_generic_login = "login" in final_url_lower or "登录" in head
        is_generic_risk = "验证" in head or "滑动" in head or "拦截" in head or "risk" in final_url_lower

        if is_explicit_risk and not is_explicit_login:
            return (
                "risk_control",
                "触发了闲鱼风控/滑块验证，接口返回了验证页面。"
                "请先完成滑块验证，或更换账号/代理后重试。",
            )
        if is_explicit_login or is_generic_login:
            return (
                "login_expired",
                "账号登录态已失效，接口被重定向到闲鱼登录页（返回 HTML 而非 JSON）。"
                "请重新登录该账号获取有效 Cookie 后再试。",
            )
        if is_generic_risk:
            return (
                "risk_control",
                "触发了闲鱼风控/滑块验证，接口返回了验证页面。"
                "请先完成滑块验证，或更换账号/代理后重试。",
            )

        is_html_doc = any(tag in lowered_head for tag in ("<!doctype", "<html", "<head", "<body", "<title"))
        title = ""
        start = lowered_head.find("<title>")
        if start != -1:
            start += len("<title>")
            end = lowered_head.find("</title>", start)
            if end != -1:
                title = head[start:end].strip()

        if title:
            return (
                "html",
                "接口返回了 HTML 页面而非 JSON（可能是登录态失效或被风控拦截），"
                f"页面标题：{title}",
            )
        if is_html_doc:
            return ("html", "接口返回了 HTML 页面而非 JSON（可能是登录态失效或被风控拦截）。")
        snippet = head.strip()[:160]
        return ("html", f"接口返回非 JSON 响应：{snippet}" if snippet else "接口返回空响应")

    @staticmethod
    def _build_html_publish_error(category: str, message: str) -> RuntimeError:
        """按 HTML 分类构造对应的类型化异常，供发布侧按类型处理。"""
        if category == "login_expired":
            return PublishLoginExpired(message)
        if category == "risk_control":
            return PublishRiskControl(message)
        return RuntimeError(message)

    @classmethod
    def is_category_path_error(cls, payload: Dict[str, Any]) -> bool:
        if not isinstance(payload, dict):
            return False
        ret_values = payload.get("ret") or []
        if not isinstance(ret_values, list):
            ret_values = [ret_values]
        return any(cls.CATEGORY_PATH_ERROR_CODE in str(item) for item in ret_values)

    @classmethod
    def build_category_path_error_message(cls, payload: Dict[str, Any]) -> str:
        raw_message = cls.extract_error_message(payload)
        return (
            "闲鱼渠道类目路径查询失败，通常是自动识别出的商品类目无效或不完整导致。"
            "请尝试修改商品标题、补充更明确的类目提示、更换首图后重试。"
            f"原始错误: {raw_message}"
        )

    @classmethod
    def is_multi_inventory_error(cls, payload: Dict[str, Any]) -> bool:
        if not isinstance(payload, dict):
            return False
        ret_values = payload.get("ret") or []
        if not isinstance(ret_values, list):
            ret_values = [ret_values]
        return any(cls.MULTI_INVENTORY_ERROR_CODE in str(item) for item in ret_values)

    @classmethod
    def build_multi_inventory_error_message(cls, payload: Dict[str, Any]) -> str:
        raw_message = cls.extract_error_message(payload)
        return (
            "当前闲鱼账号暂不支持发布多库存宝贝，请将库存数量留空（将自动按单库存 1 发布）或手动改为 1。"
            f"原始错误: {raw_message}"
        )

    @staticmethod
    def _first_present_value(data: Dict[str, Any], *keys: str) -> Any:
        for key in keys:
            value = data.get(key) if isinstance(data, dict) else None
            if value not in (None, ""):
                return value
        return ""

    @classmethod
    def _normalize_category_result(cls, category_result: Dict[str, Any]) -> Dict[str, str]:
        return {
            "catId": str(cls._first_present_value(category_result, "catId", "cat_id") or "").strip(),
            "catName": str(cls._first_present_value(category_result, "catName", "cat_name") or "").strip(),
            "channelCatId": str(cls._first_present_value(category_result, "channelCatId", "channel_cat_id") or "").strip(),
            "tbCatId": str(cls._first_present_value(category_result, "tbCatId", "tb_cat_id") or "").strip(),
        }

    @staticmethod
    def _category_name_of(value: Dict[str, Any]) -> str:
        return str(
            ItemPublisher._first_present_value(
                value, "catName", "cat_name", "channelCatName", "channel_cat_name"
            ) or ""
        ).strip()

    @classmethod
    def _extract_category_from_card_list(cls, channel_res: Dict[str, Any]) -> Dict[str, str]:
        """从推荐的属性卡片里取类目。

        平台把类目挪到了 `data.cardList[].cardData`（`propertyName` 含「类目/
        分类/品类」）的 `valuesList` 里，`categoryPredictResult` 只剩
        `{"sugShow": "1"}`。只读后者会得到一个全空结果，报「自动识别类目
        不完整」，看起来像识别失败，实际是取值位置变了。

        选值优先级：`isClicked` → `isUserClick` → `score` 最大。
        """
        data = channel_res.get("data") if isinstance(channel_res, dict) else None
        data = data if isinstance(data, dict) else {}

        for card in data.get("cardList") or []:
            if not isinstance(card, dict):
                continue
            card_data = card.get("cardData") or {}
            property_name = str(card_data.get("propertyName") or "")
            if not any(keyword in property_name for keyword in cls.CATEGORY_CARD_KEYWORDS):
                continue

            values = [
                value
                for value in (card_data.get("valuesList") or [])
                if isinstance(value, dict) and (value.get("channelCatId") or value.get("catId"))
            ]
            if not values:
                continue

            selected = next(
                (v for v in values if str(v.get("isClicked") or "").lower() in {"1", "true"}), None
            )
            if selected is None:
                selected = next(
                    (v for v in values if str(v.get("isUserClick") or "").lower() in {"1", "true"}), None
                )
            if selected is None:
                def _score(value: Dict[str, Any]) -> float:
                    try:
                        return float(value.get("score") or 0)
                    except (TypeError, ValueError):
                        return 0.0

                selected = max(values, key=_score)

            return cls._category_from_value(selected, values)

        return {}

    @classmethod
    def _category_from_value(
        cls,
        value: Dict[str, Any],
        siblings: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, str]:
        """把候选值转成 `itemCatDTO` 的四项。

        平台有时只给 `channelCatId` 不给 `catId`。`catId` 是同一批候选共用的
        父级，缺了会被 `itemCatDTO` 的必填校验挡住，但可以从同批候选里回填。
        """
        raw_cat_id = str(cls._first_present_value(value, "catId", "cat_id") or "").strip()
        channel_cat_id = str(
            cls._first_present_value(value, "channelCatId", "channel_cat_id") or ""
        ).strip()

        if not raw_cat_id and siblings:
            shared_cat_ids = {
                str(cls._first_present_value(item, "catId", "cat_id") or "").strip()
                for item in siblings
                if isinstance(item, dict)
            }
            shared_cat_ids.discard("")
            # 只在「所有候选的父级 catId 完全一致」时才回填。
            # 出现多个不同 catId 说明这批候选不属于同一个父级，此时猜一个大概率
            # 会与 channelCatId 的路径不匹配，平台回 FAIL_BIZ_CHANNEL_CAT_ID_PATH_QUERY_ERROR，
            # 反而比明确报「类目不完整」更难排查。宁可让它落到下面的缺字段报错。
            if len(shared_cat_ids) == 1:
                raw_cat_id = shared_cat_ids.pop()

        return {
            "catId": raw_cat_id,
            "catName": cls._category_name_of(value),
            "channelCatId": channel_cat_id,
            "tbCatId": str(cls._first_present_value(value, "tbCatId", "tb_cat_id") or "").strip(),
        }

    @classmethod
    def _validate_category_recommendation(cls, channel_res: Dict[str, Any]) -> Dict[str, str]:
        data = channel_res.get("data") if isinstance(channel_res, dict) else None
        category_result = cls._normalize_category_result(
            data.get("categoryPredictResult", {}) if isinstance(data, dict) else {}
        )

        # 老字段缺失时回退到属性卡片 —— 平台现在把类目放在 cardList 里。
        if not all(category_result.get(field) for field in ("catId", "catName", "channelCatId")):
            # 类目字段必须来自同一候选，不能把旧 catId 与新 channelCatId 拼成错误路径。
            category_result = cls._extract_category_from_card_list(channel_res)

        # tbCatId 在属性卡片里可能本来就没有，不作为阻塞项。
        missing_fields = [
            field for field in ("catId", "catName", "channelCatId")
            if not category_result.get(field)
        ]
        if missing_fields:
            raise ValueError(
                "自动识别类目不完整，缺少字段: "
                f"{', '.join(missing_fields)}。请调整商品标题、首图或填写类目提示后重试。"
            )
        return category_result

    @classmethod
    def _build_category_debug(cls, channel_res: Dict[str, Any], category_hint: Optional[str] = None) -> Dict[str, Any]:
        data = channel_res.get("data") if isinstance(channel_res, dict) else None
        data = data if isinstance(data, dict) else {}
        return {
            "category_hint": str(category_hint or "").strip(),
            "categoryPredictResult": data.get("categoryPredictResult") or {},
            "cardList": data.get("cardList") or [],
        }

    @staticmethod
    def _build_recommend_text(title: str, description: str, category_hint: Optional[str] = None) -> Tuple[str, str]:
        clean_title = str(title or "").strip()
        clean_description = str(description or clean_title or "").strip()
        clean_hint = str(category_hint or "").strip()
        if not clean_hint:
            return clean_title, clean_description or clean_title

        recommend_title = clean_title
        if clean_hint not in clean_title:
            recommend_title = f"{clean_hint} {clean_title}".strip()

        hint_line = f"类目提示：{clean_hint}"
        recommend_description = f"{hint_line}\n{clean_description}" if clean_description else hint_line
        return recommend_title[:120], recommend_description[:5000]

    @classmethod
    def extract_published_item_id(cls, payload: Dict[str, Any]) -> Optional[str]:
        data = payload.get("data") if isinstance(payload, dict) else None
        return cls._search_item_id(data)

    @classmethod
    def _search_item_id(cls, node: Any) -> Optional[str]:
        if isinstance(node, dict):
            for key in ("itemId", "item_id", "idleItemId", "idleId"):
                value = node.get(key)
                normalized = cls._normalize_candidate_id(value)
                if normalized:
                    return normalized

            for value in node.values():
                found = cls._search_item_id(value)
                if found:
                    return found

        if isinstance(node, list):
            for item in node:
                found = cls._search_item_id(item)
                if found:
                    return found

        return None

    @staticmethod
    def _normalize_candidate_id(value: Any) -> Optional[str]:
        text = str(value or "").strip()
        if text and text.isdigit() and len(text) >= 6:
            return text
        return None

    async def publish_item(
        self,
        *,
        title: str,
        description: str,
        images: List[Dict[str, Any]],
        current_price: Optional[float],
        original_price: Optional[float],
        delivery_choice: str,
        post_price: Optional[float],
        can_self_pickup: bool,
        category_hint: Optional[str] = None,
        sku_config: Optional[Dict[str, Any]] = None,
        quantity: Optional[int] = None,
    ) -> Dict[str, Any]:
        self.current_step = "校验发布参数"
        explicit_quantity = quantity is not None
        effective_quantity = normalize_item_quantity(quantity)
        if delivery_choice not in self.ALLOWED_DELIVERY_CHOICES:
            raise ValueError("不支持的运费方式")

        if delivery_choice == "一口价" and (post_price is None or post_price < 0):
            raise ValueError("运费方式为一口价时，邮费必须大于等于 0")

        normalized_sku_config = normalize_sku_config(sku_config)
        sku_capability = None
        if normalized_sku_config:
            self.current_step = "校验多规格发布能力"
            logger.info(f"【{self.cookie_id}】发布步骤: 校验账号多规格发布能力")
            sku_capability = await self.get_publish_capabilities()
            if not self.is_success_response(sku_capability):
                raise RuntimeError(f"获取账号多规格发布能力失败: {self.extract_error_message(sku_capability)}")
            capability_data = sku_capability.get("data") if isinstance(sku_capability, dict) else None
            if not isinstance(capability_data, dict) or capability_data.get("supportSkuOrInventory") is not True:
                raise ValueError("当前闲鱼账号暂未开放网页端多规格或库存发布能力")

        self.current_step = "准备商品图片"
        logger.info(f"【{self.cookie_id}】发布步骤: 准备商品图片 ({len(images)} 张)")
        uploaded_images = []
        for image in images:
            uploaded_images.append(await self.prepare_image_for_publish(image))

        if normalized_sku_config:
            self.current_step = "准备多规格图片"
            logger.info(f"【{self.cookie_id}】发布步骤: 准备多规格配置与规格图片")
        uploaded_sku_config = await self.prepare_sku_config_for_publish(normalized_sku_config)

        self.current_step = "校验标题与描述"
        publish_title = str(title or "").strip()
        publish_desc = str(description or title or "").strip()
        if not publish_title:
            raise ValueError("商品标题不能为空")
        if not publish_desc:
            raise ValueError("商品描述不能为空")

        self.current_step = "获取推荐类目"
        logger.info(f"【{self.cookie_id}】发布步骤: 获取推荐类目 (title={publish_title[:30]})")
        channel_res = await self.get_public_channel(publish_title, publish_desc, uploaded_images, category_hint=category_hint)
        if not self.is_success_response(channel_res):
            raise RuntimeError(f"获取发布类目失败: {self.extract_error_message(channel_res)}")

        category_result = self._validate_category_recommendation(channel_res)
        category_debug = self._build_category_debug(channel_res, category_hint=category_hint)

        self.current_step = "获取默认地址"
        logger.info(f"【{self.cookie_id}】发布步骤: 获取账号默认地址")
        location = await self.get_default_location()

        self.current_step = "组装发布参数"
        publish_data = self._build_publish_payload(
            title=publish_title,
            description=publish_desc,
            uploaded_images=uploaded_images,
            channel_res=channel_res,
            location=location,
            current_price=current_price,
            original_price=original_price,
            delivery_choice=delivery_choice,
            post_price=post_price,
            can_self_pickup=can_self_pickup,
            category_result=category_result,
            sku_config=uploaded_sku_config,
            quantity=effective_quantity,
        )

        self.current_step = "提交商品发布"
        logger.info(f"【{self.cookie_id}】发布步骤: 提交商品发布请求 (quantity={effective_quantity})")
        publish_res = await self._post_mtop(
            api_name="mtop.idle.pc.idleitem.publish",
            version="1.0",
            payload=publish_data,
            spm_cnt="a21ybx.publish.0.0",
            spm_pre="a21ybx.home.sidebar.1.46413da6EPl7v5",
        )

        quantity_fallback_info = None
        if (
            not uploaded_sku_config
            and not explicit_quantity
            and effective_quantity > 1
            and not self.is_success_response(publish_res)
            and self.is_multi_inventory_error(publish_res)
        ):
            requested_quantity = effective_quantity
            logger.warning(
                f"【{self.cookie_id}】当前账号暂不支持多库存发布 (requested={requested_quantity})，"
                f"自动降级为单库存 1 重试发布"
            )
            fallback_payload = dict(publish_data)
            fallback_payload["quantity"] = "1"
            self.current_step = "降级单库存重试发布"
            publish_res = await self._post_mtop(
                api_name="mtop.idle.pc.idleitem.publish",
                version="1.0",
                payload=fallback_payload,
                spm_cnt="a21ybx.publish.0.0",
                spm_pre="a21ybx.home.sidebar.1.46413da6EPl7v5",
            )
            effective_quantity = 1
            quantity_fallback_info = {
                "requested": requested_quantity,
                "actual": 1,
                "reason": self.MULTI_INVENTORY_ERROR_CODE,
            }

        self.current_step = None
        logger.info(
            f"【{self.cookie_id}】发布步骤: 发布接口已响应 "
            f"(success={self.is_success_response(publish_res)}, quantity={effective_quantity})"
        )

        if isinstance(publish_res, dict):
            publish_res["_uploaded_images"] = uploaded_images
            publish_res["_category_debug"] = category_debug
            publish_res["_multi_sku"] = bool(uploaded_sku_config)
            publish_res["_effective_quantity"] = effective_quantity
            if quantity_fallback_info is not None:
                publish_res["_quantity_fallback"] = quantity_fallback_info
            if sku_capability is not None:
                publish_res["_sku_capability"] = {
                    "supportSkuOrInventory": bool(
                        isinstance(sku_capability.get("data"), dict)
                        and sku_capability["data"].get("supportSkuOrInventory") is True
                    )
                }
        return publish_res

    async def get_publish_capabilities(self) -> Dict[str, Any]:
        """获取当前账号的网页端发布能力，官方页面据此决定是否展示规格库存。"""
        return await self._post_mtop(
            api_name="mtop.idle.pc.idleitem.preget",
            version="1.0",
            payload={},
            spm_cnt="a21ybx.publish.0.0",
            spm_pre="a21ybx.home.sidebar.1.46413da6EPl7v5",
        )

    async def prepare_sku_config_for_publish(
        self,
        sku_config: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        if not sku_config:
            return None

        prepared_properties: List[Dict[str, Any]] = []
        for sku_property in sku_config.get("properties") or []:
            prepared_values: List[Dict[str, Any]] = []
            for sku_value in sku_property.get("values") or []:
                prepared_image = None
                if sku_value.get("image"):
                    prepared_image = await self.prepare_image_for_publish(sku_value["image"])
                prepared_values.append(
                    {
                        "value": sku_value.get("value"),
                        "image": prepared_image,
                    }
                )
            prepared_properties.append(
                {
                    "name": sku_property.get("name"),
                    "type": sku_property.get("type"),
                    "support_image": bool(sku_property.get("support_image")),
                    "values": prepared_values,
                }
            )

        return {
            "enabled": True,
            "properties": prepared_properties,
            "items": [dict(item) for item in sku_config.get("items") or []],
        }

    @staticmethod
    def _is_remote_image_url(image_url: str) -> bool:
        lower_url = str(image_url or "").strip().lower()
        return lower_url.startswith(("http://", "https://", "//"))

    @classmethod
    def _resolve_local_image_path(cls, image_url: str) -> Optional[str]:
        """将站内上传图片路径解析为受限目录内的真实绝对路径；非法或不存在返回 None。"""
        text = str(image_url or "").strip()
        if not text or "\x00" in text or "\\" in text:
            return None
        if cls._is_remote_image_url(text) or text.lower().startswith("data:"):
            return None

        parsed = urlsplit(text)
        if parsed.scheme or parsed.netloc:
            return None

        unquoted_path = unquote(parsed.path)
        if "\x00" in unquoted_path or "\\" in unquoted_path:
            return None

        cleaned = unquoted_path.lstrip("/")
        if cleaned.startswith("static/uploads/images/"):
            relative_subpath = cleaned[len("static/uploads/images/"):]
        elif cleaned.startswith("uploads/images/"):
            relative_subpath = cleaned[len("uploads/images/"):]
        else:
            return None

        if not relative_subpath or os.path.isabs(relative_subpath):
            return None

        parts = [part for part in relative_subpath.split("/") if part]
        if not parts or any(part.startswith(".") for part in parts):
            return None

        allowed_root = os.path.realpath(UPLOAD_IMAGES_ROOT)
        candidate = os.path.realpath(os.path.join(allowed_root, *parts))
        try:
            if os.path.commonpath([allowed_root, candidate]) != allowed_root:
                return None
        except ValueError:
            return None

        if candidate == allowed_root or not os.path.isfile(candidate):
            return None

        resolved_name = os.path.basename(candidate).lower()
        if resolved_name.startswith(".") or any(
            resolved_name.startswith(prefix) for prefix in EXCLUDED_LOCAL_IMAGE_PREFIXES
        ):
            return None

        return candidate

    @staticmethod
    def _read_local_image_bytes(local_path: str, image_url: str) -> bytes:
        try:
            with open(local_path, "rb") as file_handle:
                raw_bytes = file_handle.read(MAX_LOCAL_IMAGE_BYTES + 1)
        except OSError as exc:
            raise ValueError(f"读取站内图片失败: {image_url}") from exc

        if not raw_bytes:
            raise ValueError(f"站内图片内容为空: {image_url}")
        if len(raw_bytes) > MAX_LOCAL_IMAGE_BYTES:
            raise ValueError(
                f"站内图片超过大小限制({MAX_LOCAL_IMAGE_BYTES // (1024 * 1024)}MB): {image_url}"
            )
        return raw_bytes

    async def prepare_image_for_publish(self, image: Dict[str, Any]) -> Dict[str, Any]:
        """将前端/素材中的图片描述统一转换为发布接口可用的图片信息。"""
        if not isinstance(image, dict):
            raise ValueError("图片数据格式无效")

        image_url = str(image.get("url") or image.get("image_url") or image.get("src") or "").strip()
        if image_url:
            if self._is_remote_image_url(image_url):
                return {
                    "url": image_url,
                    "width": self._parse_dimension(image.get("width") or image.get("widthSize"), 800),
                    "height": self._parse_dimension(image.get("height") or image.get("heightSize"), 800),
                }

            if image_url.lower().startswith("data:"):
                header, sep, _ = image_url.partition(",")
                lower_header = header.lower()
                if not sep or not lower_header.startswith("data:image/") or not lower_header.endswith(";base64"):
                    raise ValueError("图片 Data URI 格式无效，仅支持 Base64 图片")
                image_content = self._decode_base64_image(image_url)
                if not image_content:
                    raise ValueError("图片内容为空")
                return await self.upload_image(
                    image_bytes=image_content,
                    filename=image.get("filename") or image.get("name") or "item.jpg",
                )

            local_path = self._resolve_local_image_path(image_url)
            if not local_path:
                raise ValueError(f"站内图片不存在或路径不被允许: {image_url}")

            raw_bytes = self._read_local_image_bytes(local_path, image_url)
            safe_name = os.path.basename(local_path)
            logger.info(f"【{self.cookie_id}】站内图片转存闲鱼 CDN: {safe_name} ({len(raw_bytes)} bytes)")
            return await self.upload_image(
                image_bytes=raw_bytes,
                filename=safe_name,
            )

        image_content = image.get("content") or image.get("data") or image.get("base64")
        if isinstance(image_content, str):
            image_content = self._decode_base64_image(image_content)
        if not isinstance(image_content, (bytes, bytearray)):
            raise ValueError("图片缺少可上传内容")

        return await self.upload_image(
            image_bytes=bytes(image_content),
            filename=image.get("filename") or image.get("name") or "item.jpg",
        )

    async def upload_image(self, *, image_bytes: bytes, filename: str) -> Dict[str, Any]:
        if not image_bytes:
            raise ValueError("图片内容为空")

        await self.create_session()

        normalized_bytes, width, height = self._normalize_image(image_bytes)
        safe_filename = self._normalize_filename(filename)

        form_data = aiohttp.FormData()
        form_data.add_field(
            "file",
            normalized_bytes,
            filename=safe_filename,
            content_type="image/jpeg",
        )

        headers = self._build_headers()
        headers.pop("content-type", None)
        headers["accept"] = "*/*"
        params = {
            "floderId": "0",
            "appkey": "xy_chat",
            "_input_charset": "utf-8",
        }

        async with self.session.post(
            "https://stream-upload.goofish.com/api/upload.api",
            params=params,
            data=form_data,
            headers=headers,
            **self._build_request_kwargs(),
        ) as response:
            self._update_cookies_from_response(response)
            final_url = str(response.url)
            response_text = await response.text()

        try:
            payload = json.loads(response_text)
        except json.JSONDecodeError as exc:
            category, message = self._classify_html_response(response_text, final_url)
            raise self._build_html_publish_error(category, f"图片上传失败：{message}") from exc

        image_object = payload.get("object") or payload.get("data") or payload.get("result") or {}
        image_url = image_object.get("url") or payload.get("url")
        if not image_url:
            raise RuntimeError(f"图片上传失败: {self.extract_error_message(payload)}")

        pixel_text = image_object.get("pix") or ""
        if isinstance(pixel_text, str) and "x" in pixel_text:
            try:
                width, height = [int(part) for part in pixel_text.lower().split("x", 1)]
            except (TypeError, ValueError):
                pass

        return {
            "url": image_url,
            "width": width,
            "height": height,
        }

    async def get_public_channel(
        self,
        title: str,
        description: str,
        images_info: List[Dict[str, Any]],
        category_hint: Optional[str] = None,
    ) -> Dict[str, Any]:
        recommend_title, recommend_description = self._build_recommend_text(title, description, category_hint)
        payload = {
            "title": recommend_title,
            "lockCpv": False,
            "multiSKU": False,
            "publishScene": "mainPublish",
            "scene": "newPublishChoice",
            "description": recommend_description,
            "imageInfos": [
                {
                    "extraInfo": {
                        "isH": "false",
                        "isT": "false",
                        "raw": "false",
                    },
                    "isQrCode": False,
                    "url": image["url"],
                    "heightSize": image["height"],
                    "widthSize": image["width"],
                    "major": True,
                    "type": 0,
                    "status": "done",
                }
                for image in images_info
            ],
            "uniqueCode": self._build_unique_code(),
        }

        return await self._post_mtop(
            api_name="mtop.taobao.idle.kgraph.property.recommend",
            version="2.0",
            payload=payload,
            spm_cnt="a21ybx.publish.0.0",
            spm_pre="a21ybx.item.sidebar.1.67321598K9Vgx8",
        )

    async def get_default_location(self) -> Dict[str, Any]:
        payload = {
            "longitude": 118.78248347393424,
            "latitude": 31.91629189813543,
        }
        result = await self._post_mtop(
            api_name="mtop.taobao.idle.local.poi.get",
            version="1.0",
            payload=payload,
            spm_cnt="a21ybx.publish.0.0",
            spm_pre="a21ybx.item.sidebar.1.38262218ame5nr",
            extra_headers={
                "eagleeye-userdata": "spm-cnt=a21ybx",
            },
        )

        if not self.is_success_response(result):
            raise RuntimeError(f"获取默认地址失败: {self.extract_error_message(result)}")

        address_list = (
            result.get("data", {}).get("commonAddresses")
            if isinstance(result.get("data"), dict)
            else None
        ) or []
        if not address_list:
            raise RuntimeError("未获取到账号默认地址")
        return address_list[0]

    def _build_publish_payload(
        self,
        *,
        title: str,
        description: str,
        uploaded_images: List[Dict[str, Any]],
        channel_res: Dict[str, Any],
        location: Dict[str, Any],
        current_price: Optional[float],
        original_price: Optional[float],
        delivery_choice: str,
        post_price: Optional[float],
        can_self_pickup: bool,
        category_result: Optional[Dict[str, Any]] = None,
        sku_config: Optional[Dict[str, Any]] = None,
        quantity: int = DEFAULT_ITEM_QUANTITY,
    ) -> Dict[str, Any]:
        category_result = category_result or self._normalize_category_result(
            channel_res.get("data", {}).get("categoryPredictResult", {})
        )
        card_list = channel_res.get("data", {}).get("cardList", []) or []

        payload = {
            "freebies": False,
            "itemTypeStr": "b",
            "quantity": str(normalize_item_quantity(quantity)),
            "simpleItem": "true",
            "imageInfoDOList": [
                {
                    "extraInfo": {
                        "isH": "false",
                        "isT": "false",
                        "raw": "false",
                    },
                    "isQrCode": False,
                    "url": image["url"],
                    "heightSize": image["height"],
                    "widthSize": image["width"],
                    "major": True,
                    "type": 0,
                    "status": "done",
                }
                for image in uploaded_images
            ],
            "itemTextDTO": {
                # 默认保留原描述；显式配置后才在正文首行添加标题。
                "desc": (
                    self.build_item_desc(title, description)
                    if os.getenv("PUBLISH_PREPEND_TITLE", "").strip().lower() in {"1", "true", "yes", "on"}
                    else description
                ),
                "title": title,
                # 恒为 True。为 False 时平台会把 title 当成 desc 的前缀，
                # 读回来 title 会变成「描述前 30 字」——描述留空时
                # publish_desc 会回退成 title，两者相等，旧写法
                # `description != title` 正好落进这个分支。
                "titleDescSeparate": True,
            },
            "itemLabelExtList": self._build_item_label_list(card_list),
            "itemPriceDTO": {},
            "userRightsProtocols": [
                {
                    "enable": False,
                    "serviceCode": "SKILL_PLAY_NO_MIND",
                }
            ],
            "itemPostFeeDTO": {
                "canFreeShipping": False,
                "supportFreight": False,
                "onlyTakeSelf": False,
            },
            "itemAddrDTO": {
                "area": location.get("area", ""),
                "city": location.get("city", ""),
                "divisionId": location.get("divisionId", 0),
                "gps": f"{location.get('longitude')},{location.get('latitude')}",
                "poiId": location.get("poiId", ""),
                "poiName": location.get("poi", ""),
                "prov": location.get("prov", ""),
            },
            "defaultPrice": False,
            "itemCatDTO": {
                "catId": str(category_result.get("catId", "")),
                "catName": str(category_result.get("catName", "")),
                "channelCatId": str(category_result.get("channelCatId", "")),
                "tbCatId": str(category_result.get("tbCatId", "")),
            },
            "uniqueCode": self._build_unique_code(),
            "sourceId": "pcMainPublish",
            "bizcode": "pcMainPublish",
            "publishScene": "pcMainPublish",
        }

        self._apply_delivery_settings(
            payload=payload,
            delivery_choice=delivery_choice,
            post_price=post_price,
            can_self_pickup=can_self_pickup,
        )
        if sku_config:
            payload.update(build_sku_payload_fields(sku_config))
        else:
            self._apply_price_settings(
                payload=payload,
                current_price=current_price,
                original_price=original_price,
            )

        return payload

    def _apply_delivery_settings(
        self,
        *,
        payload: Dict[str, Any],
        delivery_choice: str,
        post_price: Optional[float],
        can_self_pickup: bool,
    ):
        post_fee = payload["itemPostFeeDTO"]

        if delivery_choice == "包邮":
            post_fee["canFreeShipping"] = True
            post_fee["supportFreight"] = True
        elif delivery_choice == "按距离计费":
            post_fee["supportFreight"] = True
            post_fee["templateId"] = "-100"
        elif delivery_choice == "一口价":
            post_fee["supportFreight"] = True
            post_fee["postPriceInCent"] = str(int(round((post_price or 0) * 100)))
            post_fee["templateId"] = "0"
        elif delivery_choice == "无需邮寄":
            post_fee["templateId"] = "0"

        if can_self_pickup:
            post_fee["onlyTakeSelf"] = True
            payload["onlyTakeSelf"] = True

    @staticmethod
    def _apply_price_settings(
        *,
        payload: Dict[str, Any],
        current_price: Optional[float],
        original_price: Optional[float],
    ):
        price_dto = payload["itemPriceDTO"]
        has_price = False

        if current_price is not None and current_price > 0:
            price_dto["priceInCent"] = str(int(round(current_price * 100)))
            has_price = True

        if original_price is not None and original_price > 0:
            price_dto["origPriceInCent"] = str(int(round(original_price * 100)))
            has_price = True

        if not has_price:
            payload["defaultPrice"] = True

    @classmethod
    def _build_item_label_list(cls, card_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        labels: List[Dict[str, Any]] = []
        for card in card_list:
            card_data = card.get("cardData") or {}
            values_list = card_data.get("valuesList") or []
            selected_value = None

            for value in values_list:
                if value.get("isClicked"):
                    selected_value = value
                    break

            if selected_value is None:
                property_name = str(card_data.get("propertyName") or "")
                looks_like_category_card = any(keyword in property_name for keyword in ("类目", "分类", "品类"))
                if looks_like_category_card:
                    selected_value = next(
                        (
                            value for value in values_list
                            if cls._first_present_value(value, "channelCatId", "channel_cat_id")
                            and cls._first_present_value(value, "catName", "cat_name", "channelCatName", "channel_cat_name")
                        ),
                        None,
                    )

            if not selected_value:
                continue

            channel_cat_id = cls._first_present_value(selected_value, "channelCatId", "channel_cat_id")
            cat_name = cls._first_present_value(selected_value, "catName", "cat_name", "channelCatName", "channel_cat_name")
            tb_cat_id = cls._first_present_value(selected_value, "tbCatId", "tb_cat_id")
            if not channel_cat_id or not cat_name:
                continue

            labels.append(
                {
                    "channelCateName": cat_name,
                    "valueId": None,
                    "channelCateId": channel_cat_id,
                    "valueName": None,
                    "tbCatId": tb_cat_id,
                    "subPropertyId": None,
                    "labelType": "common",
                    "subValueId": None,
                    "labelId": None,
                    "propertyName": card_data.get("propertyName"),
                    "isUserClick": "1",
                    "isUserCancel": None,
                    "from": "newPublishChoice",
                    "propertyId": card_data.get("propertyId"),
                    "labelFrom": "newPublish",
                    "text": cat_name,
                    "properties": (
                        f"{card_data.get('propertyId')}##{card_data.get('propertyName')}:"
                        f"{channel_cat_id}##{cat_name}"
                    ),
                }
            )
        return labels

    async def _post_mtop(
        self,
        *,
        api_name: str,
        version: str,
        payload: Dict[str, Any],
        spm_cnt: str,
        spm_pre: str,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        await self.create_session()

        data_val = json.dumps(payload, separators=(",", ":"))
        params = {
            "jsv": "2.7.2",
            "appKey": self.APP_KEY,
            "t": str(int(time.time() * 1000)),
            "sign": "",
            "v": version,
            "type": "originaljson",
            "accountSite": "xianyu",
            "dataType": "json",
            "timeout": "20000",
            "api": api_name,
            "sessionOption": "AutoLoginOnly",
            "spm_cnt": spm_cnt,
            "spm_pre": spm_pre,
            "log_id": self._build_log_id(),
        }

        token = self._get_token()
        params["sign"] = generate_sign(params["t"], token, data_val)
        headers = self._build_headers(extra_headers=extra_headers)
        url = f"https://h5api.m.goofish.com/h5/{api_name}/{version}/"

        async with self.session.post(
            url,
            params=params,
            data={"data": data_val},
            headers=headers,
            **self._build_request_kwargs(),
        ) as response:
            self._update_cookies_from_response(response)
            final_url = str(response.url)
            response_text = await response.text()

        try:
            payload = json.loads(response_text)
        except json.JSONDecodeError as exc:
            category, message = self._classify_html_response(response_text, final_url)
            raise self._build_html_publish_error(category, f"{api_name} 调用失败：{message}") from exc

        if self.is_token_expired_response(payload):
            raise PublishLoginExpired(
                f"{api_name} 调用失败：账号 token/会话已过期（{self.extract_error_message(payload)}），需要重新登录"
            )

        return payload

    def _build_request_kwargs(self) -> Dict[str, Any]:
        if not self._http_proxy_url:
            return {}

        request_kwargs: Dict[str, Any] = {"proxy": self._http_proxy_url}
        if self._http_proxy_auth:
            request_kwargs["proxy_auth"] = self._http_proxy_auth
        return request_kwargs

    def _build_headers(self, *, extra_headers: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = {
            "accept": "application/json",
            "cache-control": "no-cache",
            "content-type": "application/x-www-form-urlencoded",
            "origin": self.BASE_ORIGIN,
            "pragma": "no-cache",
            "priority": "u=1, i",
            "referer": self.BASE_REFERER,
            "sec-ch-ua": '"Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-site",
            "user-agent": self.USER_AGENT,
            "cookie": self.cookies_str,
        }
        if extra_headers:
            headers.update(extra_headers)
        return headers

    def _get_token(self) -> str:
        token_cookie = self.cookies.get("_m_h5_tk", "")
        token = str(token_cookie).split("_", 1)[0].strip()
        if not token:
            raise RuntimeError("Cookie 中缺少 _m_h5_tk，无法生成签名")
        return token

    def _update_cookies_from_response(self, response: aiohttp.ClientResponse) -> bool:
        updated = False
        for cookie_name, morsel in response.cookies.items():
            cookie_value = morsel.value
            if not cookie_value:
                continue
            if self.cookies.get(cookie_name) == cookie_value:
                continue
            self.cookies[cookie_name] = cookie_value
            updated = True

        if updated:
            self.cookies_str = self._serialize_cookies(self.cookies)
            logger.info(f"【{self.cookie_id}】发布服务已更新响应 Cookie")

        return updated

    @staticmethod
    def _serialize_cookies(cookies: Dict[str, str]) -> str:
        return "; ".join(f"{key}={value}" for key, value in cookies.items() if str(key).strip())

    @staticmethod
    def _decode_base64_image(value: str) -> bytes:
        text = str(value or "").strip()
        if not text:
            raise ValueError("图片内容为空")
        if "," in text and text.lower().startswith("data:"):
            text = text.split(",", 1)[1]
        try:
            return base64.b64decode(text, validate=False)
        except Exception as exc:
            raise ValueError("图片 Base64 内容无效") from exc

    @staticmethod
    def _parse_dimension(value: Any, default: int = 800) -> int:
        try:
            dimension = int(float(value))
            return dimension if dimension > 0 else default
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _normalize_filename(filename: str) -> str:
        stem = os.path.splitext(os.path.basename(str(filename or "item")))[0] or "item"
        safe_stem = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in stem)
        return f"{safe_stem}.jpg"

    @staticmethod
    def build_item_desc(title: str, description: str) -> str:
        """显式启用标题拼接时，将标题放在描述第一行。

        幂等：description 第一行已经是 title 时不重复拼。注意必须按**整行相等**
        判断，不能用 `startswith` —— 标题只有几个字时很容易被描述里的同字开头
        误命中（title「AI」+ 描述「AI绘画教程合集」会被判成"已包含"而完全不拼）。
        """
        clean_title = str(title or "").strip()
        clean_description = str(description or "").strip()
        if not clean_title:
            return clean_description
        if not clean_description:
            return clean_title
        first_line = clean_description.split("\n", 1)[0].strip()
        if first_line == clean_title:
            return clean_description
        return f"{clean_title}\n\n{clean_description}"

    @staticmethod
    def _build_unique_code() -> str:
        return str(int(time.time() * 1000000))

    @staticmethod
    def _build_log_id() -> str:
        return f"publish{int(time.time() * 1000)}"

    @staticmethod
    def _normalize_image(image_bytes: bytes) -> Tuple[bytes, int, int]:
        max_dimension = 2048
        image = Image.open(io.BytesIO(image_bytes))

        if image.mode in ("RGBA", "LA", "P"):
            background = Image.new("RGB", image.size, (255, 255, 255))
            if image.mode == "P":
                image = image.convert("RGBA")
            background.paste(image, mask=image.split()[-1] if image.mode in ("RGBA", "LA") else None)
            image = background
        elif image.mode != "RGB":
            image = image.convert("RGB")

        width, height = image.size
        if width > max_dimension or height > max_dimension:
            ratio = min(max_dimension / width, max_dimension / height)
            width = max(1, int(width * ratio))
            height = max(1, int(height * ratio))
            image = image.resize((width, height), Image.Resampling.LANCZOS)

        output = io.BytesIO()
        image.save(output, format="JPEG", quality=88, optimize=True)
        return output.getvalue(), width, height
