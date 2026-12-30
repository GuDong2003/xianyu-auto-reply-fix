"""统一出站 SSRF 防护：校验外部 HTTP/HTTPS URL 与 SMTP 主机，默认拦截回环、内网与云元数据地址。"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
from typing import Iterable, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlsplit

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]
IPNetwork = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]

DEFAULT_ALLOWLIST_ENV = "ALLOW_INTERNAL_OUTBOUND_HOSTS"

# 本地 Ollama 默认端口（仅在明确使用 Ollama 类型时放行，避免开放宿主机其他本地端口）
OLLAMA_LOCAL_ALLOWLIST: Tuple[str, ...] = (
    "127.0.0.1:11434",
    "localhost:11434",
    "[::1]:11434",
)

# 远程过滑块接口允许访问的闲鱼/阿里系域名白名单
SLIDER_ALLOWED_DOMAINS: Tuple[str, ...] = (
    "goofish.com",
    "taobao.com",
    "tmall.com",
    "alibaba.com",
    "aliyun.com",
    "alicdn.com",
)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")
_IPV4_THIS_NET = ipaddress.IPv4Network("0.0.0.0/8")
# Clash / Mihomo / Surge / sing-box TUN Fake-IP 默认保留段（RFC 2544）
# 仅在合法多级公网域名经本机 DNS 解析落入该网段时放行，直连字面量 IP 仍拦截
_PROXY_FAKE_IP_NET = ipaddress.IPv4Network("198.18.0.0/15")

_BLOCKED_EXACT_HOSTS = frozenset({
    "localhost",
    "metadata",
    "metadata.goog",
    "metadata.google.internal",
    "host.docker.internal",
    "gateway.docker.internal",
})

_BLOCKED_HOST_SUFFIXES: Tuple[str, ...] = (
    ".localhost",
    ".local",
    ".internal",
    ".localdomain",
    ".home.arpa",
)


class OutboundURLBlockedError(ValueError):
    """出站地址被 SSRF 防护策略拦截时抛出的异常。"""


def _unwrap_ip(ip_obj: IPAddress) -> List[IPAddress]:
    """展开 IPv4-mapped / 6to4 / Teredo 等嵌套地址，确保全部参与安全校验。"""
    results: List[IPAddress] = [ip_obj]
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            results.append(ip_obj.ipv4_mapped)
        if ip_obj.sixtofour is not None:
            results.append(ip_obj.sixtofour)
        if ip_obj.teredo is not None:
            results.extend(ip_obj.teredo)
    return results


def is_blocked_ip(ip_obj: IPAddress, *, allow_proxy_fake_ip: bool = False) -> bool:
    """判断 IP 是否属于回环、内网、链路本地、元数据、CGNAT 或其他非公网地址。"""
    for candidate in _unwrap_ip(ip_obj):
        if (
            allow_proxy_fake_ip
            and isinstance(candidate, ipaddress.IPv4Address)
            and candidate in _PROXY_FAKE_IP_NET
        ):
            continue
        if (
            candidate.is_private
            or candidate.is_loopback
            or candidate.is_link_local
            or candidate.is_multicast
            or candidate.is_reserved
            or candidate.is_unspecified
            or not candidate.is_global
        ):
            return True
        if isinstance(candidate, ipaddress.IPv4Address):
            if candidate in _CGNAT_NET or candidate in _IPV4_THIS_NET:
                return True
    return False


def _parse_ip_literal(host: str) -> Optional[IPAddress]:
    """尝试将主机名解析为 IP 字面量（含标准 IPv4/IPv6 及十进制/八进制/简写 IPv4）。"""
    clean = host.strip()
    if clean.startswith("[") and clean.endswith("]"):
        clean = clean[1:-1]
    if not clean:
        return None
    try:
        return ipaddress.ip_address(clean)
    except ValueError:
        pass
    # 检测十进制（2130706433）、十六进制（0x7f000001）、八进制（0177.0.0.1）、简写（127.1）IPv4
    if ":" not in clean and all(ch in "0123456789abcdefABCDEFxX." for ch in clean):
        try:
            packed = socket.inet_aton(clean)
            return ipaddress.IPv4Address(packed)
        except OSError:
            pass
    return None


def _split_allowlist_entry(raw_entry: str) -> Tuple[Optional[str], Optional[IPNetwork], Optional[int]]:
    """解析单条白名单规则，支持 `*`、`host`、`host:port`、`[ipv6]:port`、`cidr`。"""
    entry = raw_entry.strip().lower()
    if not entry:
        return None, None, None
    if entry == "*":
        return "*", None, None

    if "/" in entry:
        try:
            return None, ipaddress.ip_network(entry, strict=False), None
        except ValueError:
            return None, None, None

    host_part = entry
    port_part: Optional[int] = None
    if entry.startswith("["):
        closing = entry.find("]")
        if closing != -1:
            host_part = entry[1:closing]
            rest = entry[closing + 1 :]
            if rest.startswith(":"):
                try:
                    port_part = int(rest[1:])
                except ValueError:
                    return None, None, None
    elif entry.count(":") == 1:
        maybe_host, maybe_port = entry.rsplit(":", 1)
        if maybe_port.isdigit():
            host_part = maybe_host
            port_part = int(maybe_port)

    return host_part.rstrip("."), None, port_part


def _load_allowlist(
    allow_hosts_env: Optional[str],
    extra_allowed_hosts: Optional[Iterable[str]],
) -> List[Tuple[Optional[str], Optional[IPNetwork], Optional[int]]]:
    raw_items: List[str] = []
    if allow_hosts_env:
        env_val = os.environ.get(allow_hosts_env, "") or ""
        for token in re.split(r"[\s,;]+", env_val):
            token = token.strip()
            if token:
                raw_items.append(token)
    if extra_allowed_hosts:
        for item in extra_allowed_hosts:
            text = str(item or "").strip()
            if text:
                raw_items.append(text)

    parsed: List[Tuple[Optional[str], Optional[IPNetwork], Optional[int]]] = []
    for item in raw_items:
        host_part, net_part, port_part = _split_allowlist_entry(item)
        if host_part is not None or net_part is not None:
            parsed.append((host_part, net_part, port_part))
    return parsed


def _is_allowlisted(
    norm_host: str,
    port: Optional[int],
    candidate_ips: Sequence[IPAddress],
    allowlist: Sequence[Tuple[Optional[str], Optional[IPNetwork], Optional[int]]],
) -> bool:
    for allowed_host, allowed_net, allowed_port in allowlist:
        if allowed_host == "*":
            return True
        if allowed_port is not None and port is not None and allowed_port != port:
            continue
        if allowed_port is not None and port is None:
            continue
        if allowed_host is not None and norm_host == allowed_host:
            return True
        if allowed_net is not None and candidate_ips:
            if all(
                all(c in allowed_net for c in _unwrap_ip(ip_obj) if c.version == allowed_net.version)
                and any(c.version == allowed_net.version for c in _unwrap_ip(ip_obj))
                for ip_obj in candidate_ips
            ):
                return True
    return False


def _matches_allowed_domains(norm_host: str, allowed_domains: Iterable[str]) -> bool:
    for domain in allowed_domains:
        d = str(domain or "").strip().rstrip(".").lower()
        if not d:
            continue
        if norm_host == d or norm_host.endswith("." + d):
            return True
    return False


def validate_outbound_host(
    host: str,
    port: Optional[int] = None,
    *,
    allow_hosts_env: Optional[str] = DEFAULT_ALLOWLIST_ENV,
    extra_allowed_hosts: Optional[Iterable[str]] = None,
    allowed_domains: Optional[Iterable[str]] = None,
    strict_dns: bool = False,
) -> str:
    """校验出站目标主机名/IP 与端口，拦截内网、回环与云元数据地址。"""
    raw_host = str(host or "").strip()
    if not raw_host:
        raise OutboundURLBlockedError("目标主机不能为空")
    if _CONTROL_CHAR_RE.search(raw_host) or any(ch in raw_host for ch in (" ", "\t", "/", "\\", "@", "?", "#")):
        raise OutboundURLBlockedError("目标主机包含非法字符")

    norm_host = raw_host
    if norm_host.startswith("[") and norm_host.endswith("]"):
        norm_host = norm_host[1:-1]
    norm_host = norm_host.rstrip(".").lower()
    if not norm_host:
        raise OutboundURLBlockedError("目标主机不能为空")

    if port is not None and (not isinstance(port, int) or port < 1 or port > 65535):
        raise OutboundURLBlockedError(f"目标端口无效: {port}")

    # 域名白名单优先级最高，不受内网放行列表绕过
    if allowed_domains is not None and not _matches_allowed_domains(norm_host, allowed_domains):
        raise OutboundURLBlockedError(f"目标域名不在允许列表中: {norm_host}")

    # IPv6 zone-id 仅对本地链路有效，除显式白名单外直接拒绝
    if "%" in norm_host:
        allowlist = _load_allowlist(allow_hosts_env, extra_allowed_hosts)
        if _is_allowlisted(norm_host, port, (), allowlist):
            return norm_host
        raise OutboundURLBlockedError(f"禁止访问包含本地链路区域标识的地址: {norm_host}")

    literal_ip = _parse_ip_literal(norm_host)
    allowlist = _load_allowlist(allow_hosts_env, extra_allowed_hosts)

    if literal_ip is not None:
        if _is_allowlisted(norm_host, port, [literal_ip], allowlist) or _is_allowlisted(
            str(literal_ip), port, [literal_ip], allowlist
        ):
            return str(literal_ip)
        if is_blocked_ip(literal_ip):
            raise OutboundURLBlockedError(f"禁止访问回环、内网或受限 IP 地址: {literal_ip}")
        return str(literal_ip)

    # 非 IP 域名：先检查显式主机名白名单
    if _is_allowlisted(norm_host, port, (), allowlist):
        return norm_host

    # 拦截常见内网/本地保留域名以及无点号的单标签容器服务名（如 redis、metadata）
    if (
        norm_host in _BLOCKED_EXACT_HOSTS
        or any(norm_host.endswith(suffix) for suffix in _BLOCKED_HOST_SUFFIXES)
        or "." not in norm_host
    ):
        raise OutboundURLBlockedError(f"禁止访问本地或内网保留主机名: {norm_host}")

    # DNS 解析校验，防御解析指向回环/内网/元数据 IP
    try:
        addr_infos = socket.getaddrinfo(norm_host, port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        if strict_dns:
            raise OutboundURLBlockedError(f"无法解析目标主机: {norm_host}") from exc
        return norm_host
    except OSError as exc:
        if strict_dns:
            raise OutboundURLBlockedError(f"解析目标主机失败: {norm_host}") from exc
        return norm_host

    resolved_ips: List[IPAddress] = []
    for info in addr_infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ips.append(ipaddress.ip_address(ip_str))
        except ValueError:
            continue

    if resolved_ips:
        if _is_allowlisted(norm_host, port, resolved_ips, allowlist):
            return norm_host
        for resolved_ip in resolved_ips:
            if is_blocked_ip(resolved_ip, allow_proxy_fake_ip=True):
                raise OutboundURLBlockedError(
                    f"目标主机 {norm_host} 解析到受限回环/内网 IP，已拦截"
                )

    return norm_host


def validate_outbound_url(
    url: str,
    *,
    allowed_schemes: Iterable[str] = ("http", "https"),
    allow_hosts_env: Optional[str] = DEFAULT_ALLOWLIST_ENV,
    extra_allowed_hosts: Optional[Iterable[str]] = None,
    allowed_domains: Optional[Iterable[str]] = None,
    strict_dns: bool = False,
) -> str:
    """校验出站 URL 协议与目标主机，默认仅允许公网 http/https 请求。"""
    raw_url = str(url or "").strip()
    if not raw_url:
        raise OutboundURLBlockedError("请求 URL 不能为空")
    if _CONTROL_CHAR_RE.search(raw_url):
        raise OutboundURLBlockedError("请求 URL 包含非法控制字符或换行符")

    parsed = urlsplit(raw_url)
    scheme = (parsed.scheme or "").lower()
    valid_schemes = {str(s).strip().lower() for s in allowed_schemes if str(s).strip()}
    if scheme not in valid_schemes:
        raise OutboundURLBlockedError(f"不支持的请求协议: {scheme or '空'}")

    hostname = parsed.hostname
    if not hostname:
        raise OutboundURLBlockedError("请求 URL 缺少有效主机名")

    try:
        explicit_port = parsed.port
    except ValueError as exc:
        raise OutboundURLBlockedError("请求 URL 端口格式无效") from exc

    effective_port = explicit_port if explicit_port is not None else (443 if scheme == "https" else 80)

    validate_outbound_host(
        hostname,
        effective_port,
        allow_hosts_env=allow_hosts_env,
        extra_allowed_hosts=extra_allowed_hosts,
        allowed_domains=allowed_domains,
        strict_dns=strict_dns,
    )
    return raw_url
