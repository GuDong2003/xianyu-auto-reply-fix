"""网络工具：动态探测本机 IPv6 出网能力，决定 aiohttp 应使用的地址族。"""
import socket
from functools import lru_cache

_IPV6_DEFAULT_ROUTE_PREFIX = "00000000000000000000000000000000"
_IPV6_PROBE_HOST = "2606:4700:4700::1111"  # Cloudflare DNS


def _has_ipv6_default_route() -> bool:
    """检查 /proc/net/ipv6_route 是否有默认路由（目的地址全 0）。"""
    try:
        with open("/proc/net/ipv6_route", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.strip().split()
                if parts and parts[0] == _IPV6_DEFAULT_ROUTE_PREFIX:
                    return True
    except Exception:
        pass
    return False


def _ipv6_reachable() -> bool:
    """实际连通性探测：连一个公网 IPv6 地址，短超时。"""
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s.settimeout(1.5)
        s.connect((_IPV6_PROBE_HOST, 53))
        s.close()
        return True
    except Exception:
        return False


@lru_cache(maxsize=1)
def detect_aiohttp_family() -> int:
    """返回 aiohttp TCPConnector 应使用的地址族。

    无 IPv6 出网时返回 socket.AF_INET（强制 IPv4，避免 IPv6 连接超时）；
    有 IPv6 出网时返回 socket.AF_UNSPEC（保持默认 happy-eyeballs）。
    """
    if not _has_ipv6_default_route():
        return socket.AF_INET
    if not _ipv6_reachable():
        return socket.AF_INET
    return socket.AF_UNSPEC
