"""网络工具：异步探测本机 IPv6 出网能力，决定 aiohttp 应使用的地址族。"""
import asyncio
import socket

_IPV6_PROBE_HOST = "2606:4700:4700::1111"  # Cloudflare DNS
_detected_family = None


async def detect_aiohttp_family() -> int:
    """返回 aiohttp TCPConnector 应使用的地址族（异步、非阻塞、跨平台）。

    无 IPv6 出网时返回 socket.AF_INET（强制 IPv4，避免 IPv6 连接超时）；
    有 IPv6 出网时返回 socket.AF_UNSPEC（保持默认 happy-eyeballs）。
    探测只在首次调用时执行一次，结果缓存复用；不使用 /proc（仅 Linux 有）。
    """
    global _detected_family
    if _detected_family is not None:
        return _detected_family
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(_IPV6_PROBE_HOST, 53, family=socket.AF_INET6),
            timeout=1.5,
        )
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        _detected_family = socket.AF_UNSPEC
    except Exception:
        _detected_family = socket.AF_INET
    return _detected_family
