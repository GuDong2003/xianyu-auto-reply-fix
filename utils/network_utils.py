"""网络工具：探测本机 IPv6 出网能力，统一决定 HTTP 客户端应使用的地址族。

原则：只探测一次「本机是否具备 IPv6 出网」，作为唯一事实源缓存起来，
由 aiohttp（detect_aiohttp_family）和 requests/urllib3（configure_urllib3_ip_family）
两个入口共享；有 IPv6 出网的环境保持默认双栈策略，不受影响。

环境变量 AIOHTTP_IP_FAMILY 覆盖开关（两个客户端共享）：
  - 未设置/为空：按探测结果自动决定，无 IPv6 时降级 IPv4（默认）
  - ipv4（或 4/inet）：跳过探测，强制走 IPv4
  - auto（或 unspec/any）：跳过探测，保持默认双栈策略（不降级）
"""
import asyncio
import logging
import os
import socket
import time


def _log_info(message: str) -> None:
    try:
        from loguru import logger
        logger.info(message)
    except Exception:
        logging.getLogger(__name__).info(message)

# 优先探测国内阿里公共 DNS IPv6（与闲鱼同属阿里系网络），再兜底 Cloudflare
_IPV6_PROBE_HOSTS = ("2400:3200::1", "2606:4700:4700::1111")
_CACHE_TTL_SECONDS = 300.0

# 唯一事实源：本机是否具备 IPv6 出网能力（None=未探测）
_ipv6_available = None
_ipv6_available_at = 0.0

# urllib3 allowed_gai_family 原始实现（用于恢复）
_original_gai_family = None


def reset_ip_family_cache() -> None:
    """重置 IPv6 探测缓存（供测试或网络变更后使用）。"""
    global _ipv6_available, _ipv6_available_at
    _ipv6_available = None
    _ipv6_available_at = 0.0


def reset_aiohttp_family_cache() -> None:
    """重置 IPv6 探测缓存（向后兼容旧名字）。"""
    reset_ip_family_cache()


def _probe_ipv6_host_sync(host: str, timeout: float = 1.0) -> bool:
    """同步探测单个 IPv6 地址的 TCP 出网能力。"""
    sock = None
    try:
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect((host, 53))
        return True
    except Exception:
        return False
    finally:
        if sock is not None:
            sock.close()


def ipv6_available(timeout: float = 1.0) -> bool:
    """本机是否具备 IPv6 出网能力（同步，带 TTL 缓存）。

    这是所有 IPv6 降级判断共享的唯一事实源。
    """
    global _ipv6_available, _ipv6_available_at

    now = time.monotonic()
    if _ipv6_available is not None and (now - _ipv6_available_at) < _CACHE_TTL_SECONDS:
        return _ipv6_available

    ok = False
    for host in _IPV6_PROBE_HOSTS:
        if _probe_ipv6_host_sync(host, timeout=timeout):
            ok = True
            break

    _ipv6_available = ok
    _ipv6_available_at = time.monotonic()
    return ok


async def detect_aiohttp_family() -> int:
    """返回 aiohttp TCPConnector 应使用的地址族（异步、非阻塞、带缓存）。

    支持环境变量 AIOHTTP_IP_FAMILY=ipv4|auto 强制覆盖；
    无 IPv6 出网时返回 socket.AF_INET（强制 IPv4，避免 IPv6 黑洞超时）；
    有 IPv6 出网时返回 socket.AF_UNSPEC（保持默认 happy-eyeballs）。
    """
    override = str(os.getenv("AIOHTTP_IP_FAMILY", "")).strip().lower()
    if override in ("ipv4", "4", "inet"):
        return socket.AF_INET
    if override in ("auto", "unspec", "any"):
        return socket.AF_UNSPEC

    global _ipv6_available, _ipv6_available_at
    now = time.monotonic()
    if _ipv6_available is not None and (now - _ipv6_available_at) < _CACHE_TTL_SECONDS:
        return socket.AF_INET if not _ipv6_available else socket.AF_UNSPEC

    # 缓存 miss：用线程池跑同步探测，直接接住返回值，避免事件循环内二次同步调用
    ok = await asyncio.to_thread(ipv6_available)
    return socket.AF_INET if not ok else socket.AF_UNSPEC


def _restore_urllib3_gai(_urllib3_conn) -> None:
    """恢复 urllib3 原始的 allowed_gai_family。"""
    global _original_gai_family
    if _original_gai_family is not None:
        _urllib3_conn.allowed_gai_family = _original_gai_family
        _original_gai_family = None
        _log_info("urllib3 已恢复默认地址族")


def configure_urllib3_ip_family() -> None:
    """本机无 IPv6 出网时，强制 urllib3(requests) 走 IPv4。

    与 detect_aiohttp_family 共享同一份 IPv6 探测结果；通过替换 urllib3 的
    allowed_gai_family() 扩展点实现（保留原始实现，支持恢复），不全局 monkeypatch socket。
    环境变量 AIOHTTP_IP_FAMILY=ipv4 跳过探测强制降级，auto 跳过探测恢复默认双栈；
    未设置时按探测结果自动处理，有 IPv6 出网不受影响。
    """
    try:
        from urllib3.util import connection as _urllib3_conn
    except Exception:
        return

    override = str(os.getenv("AIOHTTP_IP_FAMILY", "")).strip().lower()
    if override in ("auto", "unspec", "any"):
        _restore_urllib3_gai(_urllib3_conn)
        return

    env_force_ipv4 = override in ("ipv4", "4", "inet")
    force_ipv4 = env_force_ipv4 or not ipv6_available()
    if force_ipv4:
        global _original_gai_family
        first_apply = _original_gai_family is None
        if first_apply:
            _original_gai_family = _urllib3_conn.allowed_gai_family
        _urllib3_conn.allowed_gai_family = lambda: socket.AF_INET
        if first_apply:
            if env_force_ipv4:
                _log_info("已按 AIOHTTP_IP_FAMILY=ipv4 强制 urllib3 走 IPv4")
            else:
                _log_info("本机无 IPv6 出网，urllib3 已降级走 IPv4")
    else:
        _restore_urllib3_gai(_urllib3_conn)
