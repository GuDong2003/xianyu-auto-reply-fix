"""网络工具：异步探测本机 IPv6 出网能力，决定 aiohttp 应使用的地址族。"""
import asyncio
import os
import socket
import time

# 优先探测国内阿里公共 DNS IPv6（与闲鱼同属阿里系网络），再兜底 Cloudflare
_IPV6_PROBE_HOSTS = ("2400:3200::1", "2606:4700:4700::1111")
_CACHE_TTL_SECONDS = 300.0
_detected_family = None
_detected_at = 0.0


def reset_aiohttp_family_cache() -> None:
    """重置 IPv6 探测缓存（供测试或网络变更后使用）。"""
    global _detected_family, _detected_at
    _detected_family = None
    _detected_at = 0.0


async def _probe_ipv6_host(host: str, timeout: float = 1.0) -> bool:
    writer = None
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, 53, family=socket.AF_INET6),
            timeout=timeout,
        )
        return True
    except Exception:
        return False
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


async def detect_aiohttp_family() -> int:
    """返回 aiohttp TCPConnector 应使用的地址族（异步、非阻塞、跨平台、带 TTL 缓存）。

    支持环境变量 AIOHTTP_IP_FAMILY=ipv4|auto 强制覆盖；
    无 IPv6 出网时返回 socket.AF_INET（强制 IPv4，避免 IPv6 黑洞超时）；
    有 IPv6 出网时返回 socket.AF_UNSPEC（保持默认 happy-eyeballs）。
    """
    global _detected_family, _detected_at

    override = str(os.getenv("AIOHTTP_IP_FAMILY", "")).strip().lower()
    if override in ("ipv4", "4", "inet"):
        return socket.AF_INET
    if override in ("auto", "unspec", "any"):
        return socket.AF_UNSPEC

    now = time.monotonic()
    if _detected_family is not None and (now - _detected_at) < _CACHE_TTL_SECONDS:
        return _detected_family

    ipv6_ok = False
    for host in _IPV6_PROBE_HOSTS:
        if await _probe_ipv6_host(host, timeout=0.8):
            ipv6_ok = True
            break

    _detected_family = socket.AF_UNSPEC if ipv6_ok else socket.AF_INET
    _detected_at = time.monotonic()
    return _detected_family
