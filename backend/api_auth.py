"""Unified admin authentication for the PanBox HTTP API.

Three credential scopes are kept strictly separate:

* ``X-Admin-Token``     – browser / operator administration (this module).
* ``X-API-Key``         – read-only public resource query API.
* ``Authorization: Bearer`` – raw-message ingestion webhook.

The admin token is a real secret: it is read from ``MEDIA_ADMIN_TOKEN`` or from
``data/admin-token`` (generated on first start, mode ``0600``) and is never
returned by an API response or written to a log. The browser stores what the
operator pastes in ``localStorage``; a request from another site cannot read
that value, and a non-GET admin request also needs a matching ``Origin``.

Admin writes are additionally limited to ``MEDIA_ADMIN_NETWORKS``. Network
membership alone is *not* a credential: every admin route still requires the
token, so a reverse proxy that rewrites the client address cannot turn a public
visitor into an administrator.
"""

from __future__ import annotations

import hmac
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlsplit

from .admin_access import Network, is_admin_client, parse_admin_networks

TOKEN_HEADER = "x-admin-token"
MIN_TOKEN_LENGTH = 16
DEFAULT_TOKEN_PATH = Path(__file__).resolve().parents[1] / "data" / "admin-token"
TOKEN_FILENAME = "admin-token"

# Origins are scheme + host + port. Empty means "same-origin only", which is
# what a production deployment wants: no CORS headers are emitted at all.
DEFAULT_ALLOWED_ORIGINS = ""


def parse_allowed_origins(value: str | None = None) -> tuple[str, ...]:
    """Return the configured CORS/admin origin whitelist.

    ``MEDIA_ALLOWED_ORIGINS`` is a comma or space separated list such as
    ``https://panbox.example.com http://127.0.0.1:5173`` (the second one is the
    Vite dev server). Wildcards are intentionally unsupported.
    """
    raw = value if value is not None else os.getenv("MEDIA_ALLOWED_ORIGINS", DEFAULT_ALLOWED_ORIGINS)
    origins: list[str] = []
    for chunk in raw.replace(",", " ").split():
        parsed = urlsplit(chunk.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"MEDIA_ALLOWED_ORIGINS 包含无效来源：{chunk}")
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise ValueError(f"MEDIA_ALLOWED_ORIGINS 只接受 scheme://host[:port]：{chunk}")
        origins.append(f"{parsed.scheme}://{parsed.netloc}")
    return tuple(dict.fromkeys(origins))


def normalize_host(host_header: str | None) -> str:
    """Return ``scheme://host`` for a ``Host`` header, or ``''`` when invalid."""
    value = str(host_header or "").strip()
    if not value:
        return ""
    try:
        parsed = urlsplit("http://" + value)
    except ValueError:
        return ""
    if not parsed.netloc or parsed.username or parsed.password or parsed.path not in {"", "/"}:
        return ""
    return parsed.netloc


def origin_allowed(origin: str | None, host_header: str | None, allowed_origins: Iterable[str]) -> bool:
    """Whether ``Origin`` may drive an admin request.

    A missing ``Origin`` is accepted (same-origin GET navigations do not send
    one). A non-HTTP ``Origin`` (``null``) and any other site is rejected unless
    it is explicitly whitelisted.
    """
    value = str(origin or "").strip()
    if not value:
        return True
    if value == "null":
        return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    normalized = f"{parsed.scheme}://{parsed.netloc}"
    host = normalize_host(host_header)
    if host and parsed.netloc == host:
        return True
    return normalized in set(allowed_origins)


def load_or_create_token(path: Path = DEFAULT_TOKEN_PATH, *, env_value: str | None = None) -> tuple[str, str]:
    """Return ``(token, source)`` where ``source`` is ``env``/``file``/``generated``."""
    env_token = (env_value if env_value is not None else os.getenv("MEDIA_ADMIN_TOKEN", "")).strip()
    if env_token:
        if len(env_token) < MIN_TOKEN_LENGTH:
            raise ValueError(f"MEDIA_ADMIN_TOKEN 至少需要 {MIN_TOKEN_LENGTH} 个字符。")
        return env_token, "env"

    try:
        existing = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        existing = ""
    except OSError as exc:
        raise ValueError(f"管理令牌文件不可读：{path}（{exc.strerror}）") from exc
    if existing:
        if len(existing) < MIN_TOKEN_LENGTH:
            raise ValueError(f"管理令牌文件内容过短，请删除 {path} 后重启以重新生成。")
        return existing, "file"

    token = secrets.token_urlsafe(32)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(token + "\n", encoding="utf-8")
        os.chmod(path, 0o600)
    except OSError as exc:
        raise ValueError(f"无法写入管理令牌文件：{path}（{exc.strerror}）") from exc
    return token, "generated"


class AdminCredentialError(Exception):
    """Raised when an admin request carries no valid token.

    Distinct from ``HTTPException`` so the API can answer with a stable
    machine-readable ``code`` that the SPA uses to reopen the token prompt.
    """


@dataclass(frozen=True)
class AdminAuth:
    """Resolved admin credential plus its network/origin boundaries."""

    token: str
    token_source: str = "env"
    networks: tuple[Network, ...] = field(default_factory=tuple)
    allowed_origins: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_environment(cls, *, token_path: Path = DEFAULT_TOKEN_PATH) -> "AdminAuth":
        token, source = load_or_create_token(token_path)
        return cls(
            token=token,
            token_source=source,
            networks=parse_admin_networks(),
            allowed_origins=parse_allowed_origins(),
        )

    def verify_token(self, provided: Optional[str]) -> bool:
        candidate = str(provided or "").strip()
        if not candidate:
            return False
        return hmac.compare_digest(candidate, self.token)

    def client_allowed(self, host: Optional[str]) -> bool:
        return is_admin_client(host, self.networks)
