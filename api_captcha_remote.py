"""
远程过滑块 API 路由
提供受秘钥保护的远程过滑块服务端接口
"""

import asyncio
import hmac
import os
import re
from typing import Optional, Tuple

from fastapi import APIRouter
from loguru import logger
from pydantic import BaseModel

from utils.outbound_guard import (
    OutboundURLBlockedError,
    SLIDER_ALLOWED_DOMAINS,
    validate_outbound_url,
)
from utils.security_helpers import is_safe_account_id


# 创建路由器
router = APIRouter(prefix="/api/captcha", tags=["captcha"])

_SLIDER_SEMAPHORE_STATE: Optional[Tuple[int, int, asyncio.Semaphore]] = None


def _get_slider_concurrency_limit() -> int:
    raw = (os.environ.get("XY_SLIDER_REMOTE_MAX_CONCURRENCY") or "2").strip()
    try:
        limit = int(raw)
    except ValueError:
        limit = 2
    return max(1, min(limit, 10))


def _get_slider_semaphore() -> asyncio.Semaphore:
    """获取绑定到当前事件循环的并发限流信号量。"""
    global _SLIDER_SEMAPHORE_STATE
    loop_id = id(asyncio.get_running_loop())
    limit = _get_slider_concurrency_limit()
    if (
        _SLIDER_SEMAPHORE_STATE is None
        or _SLIDER_SEMAPHORE_STATE[0] != loop_id
        or _SLIDER_SEMAPHORE_STATE[1] != limit
    ):
        _SLIDER_SEMAPHORE_STATE = (loop_id, limit, asyncio.Semaphore(limit))
    return _SLIDER_SEMAPHORE_STATE[2]


def _is_valid_remote_account_id(account_id: str) -> bool:
    return is_safe_account_id(account_id, allow_cjk=False)


class SliderSolveRequest(BaseModel):
    """远程过滑块请求。"""
    secret_key: str
    url: str
    account_id: str = "external"
    browser_timeout: int = 60
    show_browser: bool = False


# =============================================================================
# 远程过滑块接口
# =============================================================================

@router.post("/slider-solve")
async def slider_solve(request: SliderSolveRequest):
    """远程过滑块服务端接口。

    需要配置环境变量 XY_SLIDER_REMOTE_SECRET；调用方传入相同 secret_key 后，
    服务端使用本机 Playwright + DrissionPage 兜底处理 punish 链接。
    """
    configured_secret = os.environ.get("XY_SLIDER_REMOTE_SECRET", "").strip()
    if not configured_secret:
        return {"success": False, "message": "远程过滑块服务未启用：缺少 XY_SLIDER_REMOTE_SECRET", "data": None}
    if not request.secret_key or not hmac.compare_digest(request.secret_key, configured_secret):
        return {"success": False, "message": "无效的秘钥", "data": None}

    target_url = str(request.url or "").strip()
    if not target_url:
        return {"success": False, "message": "punish 链接不能为空", "data": None}
    if not target_url.lower().startswith(("http://", "https://")):
        return {"success": False, "message": "punish 链接必须以 http:// 或 https:// 开头", "data": None}
    try:
        validate_outbound_url(target_url, allowed_domains=SLIDER_ALLOWED_DOMAINS)
    except OutboundURLBlockedError as sec_err:
        logger.warning(f"远程过滑块目标地址被安全策略拦截: {sec_err}")
        return {"success": False, "message": f"punish 链接不合法或不在允许域名白名单内: {sec_err}", "data": None}

    account_id = str(request.account_id or "external").strip() or "external"
    if not _is_valid_remote_account_id(account_id):
        return {"success": False, "message": "非法的 account_id 格式", "data": None}

    allow_headful = os.environ.get("XY_SLIDER_REMOTE_ALLOW_HEADFUL", "").strip().lower() in (
        "1", "true", "yes", "on",
    )
    headless = not (bool(request.show_browser) and allow_headful)

    semaphore = _get_slider_semaphore()
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=0.5)
    except asyncio.TimeoutError:
        return {"success": False, "message": "远程过滑块任务繁忙，请稍后重试", "data": None}

    try:
        from utils.xianyu_slider_stealth import XianyuSliderStealth
        from utils.slider_orchestrator import run_slider_async_with_fallback

        slider = XianyuSliderStealth(
            user_id=account_id,
            enable_learning=True,
            headless=headless,
        )
        result = await run_slider_async_with_fallback(
            slider,
            target_url,
            engine="playwright",
            remote_enabled=False,  # 防止远程接口指回本机时递归调用
            remote_timeout=max(20, min(int(request.browser_timeout or 60), 180)),
        )
        if result.success:
            return {
                "success": True,
                "message": result.message,
                "data": {
                    "engine": result.engine,
                    "cookies": result.cookies,
                    "x5_cookies": result.x5_cookies,
                },
            }
        return {
            "success": False,
            "message": result.message,
            "data": {"engine": result.engine, "x5_cookies": result.x5_cookies},
        }
    except Exception as exc:
        logger.error(f"远程过滑块失败: {exc}")
        return {"success": False, "message": "过滑块处理失败，请查看服务端日志", "data": None}
    finally:
        semaphore.release()
