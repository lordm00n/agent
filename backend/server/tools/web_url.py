"""公网 URL 安全校验与屏蔽规则:供 web_search / web_extract / view_image 共享。"""

import asyncio
import ipaddress
import posixpath
import socket
from collections.abc import Awaitable, Callable, Sequence
from urllib.parse import unquote, urlsplit

import httpx

MAX_RAW_BYTES = 1 * 1024 * 1024  # 1MB:防止大文件/流媒体撑爆后端内存
MAX_REDIRECTS = 5
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=10.0)

HostResolver = Callable[[str, int], Awaitable[list[str]]]


def _is_public_ip(raw_ip: str) -> bool:
    addr = ipaddress.ip_address(raw_ip)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


async def default_resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


def parse_block_rule(rule: str) -> tuple[str, str] | None:
    """将域名或 host/path 屏蔽规则规范化为 (host, path_prefix);无效规则返回 None。"""
    cleaned = rule.strip()
    if not cleaned:
        return None
    if "://" not in cleaned:
        cleaned = "https://" + cleaned
    parts = urlsplit(cleaned)
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return None
    raw_path = unquote(parts.path or "").strip("/")
    path = posixpath.normpath("/" + raw_path).lower() if raw_path else ""
    return host, "" if path == "/" else path


def is_blocked_url(url: str, rules: Sequence[str]) -> bool:
    """按域名(含子域)或路径段前缀判断 URL 是否命中屏蔽规则。"""
    if not rules:
        return False
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return False
    path = posixpath.normpath("/" + unquote(parts.path or "").lstrip("/")).lower()
    for rule in rules:
        parsed = parse_block_rule(rule)
        if parsed is None:
            continue
        rule_host, rule_path = parsed
        if host != rule_host and not host.endswith("." + rule_host):
            continue
        if not rule_path or path == rule_path or path.startswith(rule_path + "/"):
            return True
    return False


async def validate_public_url(
    url: str, resolver: HostResolver, *, blocked_urls: Sequence[str] = (),
) -> str:
    # ponytail: pre-connect DNS check; pin resolved IP in a custom transport if defending against active DNS rebinding.
    cleaned = url.strip()
    parts = urlsplit(cleaned)
    if parts.scheme not in ("http", "https"):
        raise ValueError("url must use http or https")
    if parts.username is not None or parts.password is not None:
        raise ValueError("url must not contain embedded credentials")
    host = parts.hostname
    if not host:
        raise ValueError("url must include a hostname")
    if blocked_urls and is_blocked_url(cleaned, blocked_urls):
        raise ValueError(f"blocked url: {host}")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as e:
        raise ValueError("url has an invalid port") from e

    try:
        ipaddress.ip_address(host)
        ips = [host]
    except ValueError:
        try:
            ips = await resolver(host, port)
        except OSError as e:
            raise ValueError(f"failed to resolve host {host!r}: {e}") from e
    if not ips:
        raise ValueError(f"failed to resolve host {host!r}")
    for ip in ips:
        if not _is_public_ip(ip):
            raise ValueError(f"blocked non-public host: {host}")
    return cleaned
