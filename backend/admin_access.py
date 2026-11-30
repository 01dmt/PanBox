from __future__ import annotations

import ipaddress
import os
import re
from typing import Callable, Iterable, Union
from urllib.parse import urlsplit

DEFAULT_ADMIN_NETWORKS = "127.0.0.1/32,::1/128"
Network = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]


def parse_admin_networks(value: str | None = None) -> tuple[Network, ...]:
    raw = value if value is not None else os.getenv("MEDIA_ADMIN_NETWORKS", DEFAULT_ADMIN_NETWORKS)
    if not raw.strip():
        raw = DEFAULT_ADMIN_NETWORKS
    networks: list[Network] = []
    for chunk in raw.replace(",", " ").split():
        try:
            networks.append(ipaddress.ip_network(chunk, strict=False))
        except ValueError as exc:
            raise ValueError(f"MEDIA_ADMIN_NETWORKS 包含无效网段：{chunk}") from exc
    if not networks:
        raise ValueError("MEDIA_ADMIN_NETWORKS 不能为空；默认只允许本机 127.0.0.1/32,::1/128")
    return tuple(networks)


ADMIN_DENIED_MESSAGE = "此接口仅允许管理网段访问，请检查 MEDIA_ADMIN_NETWORKS。"
CROSS_SITE_DENIED_MESSAGE = "管理接口不接受来自其他网站的请求。"

# 不走管理网段白名单的接口：健康检查，以及各自凭 Key 鉴权的消息推送和对外资源查询。
_PUBLIC_API_RE = re.compile(
    r"^/api/(?:health|v1/ingestion/messages(?:/[^/]+)?|media/tmdb/\d+/resources)/?$"
)


def is_public_api_path(path: str) -> bool:
    return bool(_PUBLIC_API_RE.match(path or ""))


def requires_admin(path: str) -> bool:
    """管理界面用到的全部读写接口都要求管理网段；静态页面本身不含数据，不拦。"""
    path = path or ""
    if path == "/openapi.json":
        return True
    if path != "/api" and not path.startswith("/api/"):
        return False
    return not is_public_api_path(path)


def is_cross_site_request(get_header: Callable[[str], str | None]) -> bool:
    """浏览器从别的网站发起的请求。

    管理网段内的浏览器打开恶意网页时，请求同样来自白名单 IP；只看 IP 拦不住。
    现代浏览器都会带 ``Sec-Fetch-Site``，缺失时退回比较 ``Origin`` 与 ``Host``。
    命令行等非浏览器客户端两个头都不带，不受影响。
    """
    site = (get_header("sec-fetch-site") or "").strip().lower()
    if site:
        return site not in {"same-origin", "none"}
    origin = (get_header("origin") or "").strip()
    if not origin:
        return False
    try:
        origin_host = urlsplit(origin).netloc.lower()
    except ValueError:
        return True
    return not origin_host or origin_host != (get_header("host") or "").strip().lower()


def admin_denial(
    path: str,
    client_host: str | None,
    get_header: Callable[[str], str | None],
    networks: Iterable[Network],
) -> str | None:
    """返回拒绝原因；允许访问时返回 None。FastAPI 与旧版服务共用同一套判定。"""
    if not requires_admin(path):
        return None
    if not is_admin_client(client_host, networks):
        return ADMIN_DENIED_MESSAGE
    if is_cross_site_request(get_header):
        return CROSS_SITE_DENIED_MESSAGE
    return None


def is_admin_client(host: str | None, networks: Iterable[Network]) -> bool:
    if not host:
        return False
    if host in {"localhost", "testclient"}:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return any(address.version == network.version and address in network for network in networks)
