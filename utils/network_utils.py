"""网络工具：探测本机 IPv6 出网能力，统一决定 HTTP 客户端应使用的地址族。

原则：只探测一次「本机是否具备 IPv6 出网」，作为唯一事实源缓存起来，
由 aiohttp（detect_aiohttp_family）和 requests/urllib3（configure_urllib3_ip_family）
两个入口共享；有 IPv6 出网的环境保持默认 happy-eyeballs，不受影响。
"""
import asyncio
import os
import socket
import time

# 优先探测国内阿里公共 DNS IPv6（与闲鱼同属阿里系网络），再兜底 Cloudflare
_IPV6_PROBE_HOSTS = ("2400:3200::1", "2606:4700:4700::1111")
_CACHE_TTL_SECONDS = 300.0

# 唯一事实源：本机是否具备 IPv6 出网能力（None=未探测）
_ipv6_available = None
_ipv6_available_at = 0.0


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
    if _ipv6_available is None or (now - _ipv6_available_at) >= _CACHE_TTL_SECONDS:
        # 缓存 miss：用线程池跑同步探测，避免阻塞事件循环
        await asyncio.to_thread(ipv6_available)

    return socket.AF_INET if not ipv6_available() else socket.AF_UNSPEC


def configure_urllib3_ip_family() -> None:
    """本机无 IPv6 出网时，强制 urllib3(requests) 走 IPv4。

    与 detect_aiohttp_family 共享同一份 IPv6 探测结果；
    通过 urllib3 官方的 allowed_gai_family() 扩展点实现，不全局 monkeypatch socket。
    有 IPv6 出网的环境保持默认 happy-eyeballs，不受影响。
    """
    if ipv6_available():
        return
    try:
        from urllib3.util import connection as _urllib3_conn
        if getattr(_urllib3_conn, "HAS_IPV6", True):
            _urllib3_conn.HAS_IPV6 = False
    except Exception:
        pass
