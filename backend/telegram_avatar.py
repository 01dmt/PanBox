from __future__ import annotations

import html
import re
import threading
import time
from pathlib import Path
from urllib.request import Request, urlopen


USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")
OG_IMAGE_RE = re.compile(
    r'<meta\s+[^>]*property=["\'](?:og:image|twitter:image)["\'][^>]*content=["\']([^"\']+)',
    re.IGNORECASE,
)
OG_IMAGE_RE_REVERSED = re.compile(
    r'<meta\s+[^>]*content=["\']([^"\']+)["\'][^>]*property=["\'](?:og:image|twitter:image)["\']',
    re.IGNORECASE,
)
PHOTO_RE = re.compile(r'<img\s+[^>]*class=["\'][^"\']*tgme_page_photo_image[^"\']*["\'][^>]*src=["\']([^"\']+)', re.IGNORECASE)
ALLOWED_IMAGE_HOST_RE = re.compile(r"^cdn\d+\.telesco\.pe$", re.IGNORECASE)
ROOT_DIR = Path(__file__).resolve().parents[1]
AVATAR_CACHE_DIR = ROOT_DIR / "data" / "avatar-cache"
AVATAR_TTL_SECONDS = 7 * 24 * 60 * 60
MAX_CACHE_FILES = 500
# A missing avatar (private channel, deleted account, network hiccup) is
# remembered briefly: without it every page load re-runs two outbound requests,
# parking a threadpool worker for up to 16 s each time.
FAILED_TTL_SECONDS = 10 * 60
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()
_FAILED: dict[str, float] = {}


def _username_lock(username: str) -> threading.Lock:
    """One in-flight download per username, so a burst cannot multiply requests."""
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(username.casefold(), threading.Lock())


def _prune_cache(directory: Path) -> None:
    try:
        files = sorted(directory.glob("*.jpg"), key=lambda item: item.stat().st_mtime)
    except OSError:
        return
    for stale in files[: max(len(files) - MAX_CACHE_FILES, 0)]:
        try:
            stale.unlink()
        except OSError:
            pass


def normalize_channel_username(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    username = value.strip().lstrip("@").strip()
    return username if USERNAME_RE.fullmatch(username) else None


def fetch_public_channel_avatar(username: str | None) -> str | None:
    """Resolve a public Telegram channel username to its preview avatar URL.

    This intentionally uses Telegram's public preview page and only accepts
    Telegram's own CDN as the returned image host. Private channels require a
    Telegram API client and are left unresolved.
    """
    username = normalize_channel_username(username)
    if not username:
        return None
    request = Request(
        f"https://t.me/{username}",
        headers={"User-Agent": "Mozilla/5.0 (PanBox channel preview)", "Accept": "text/html"},
    )
    try:
        with urlopen(request, timeout=8) as response:
            page = response.read(512 * 1024).decode("utf-8", errors="replace")
    except Exception:
        return None
    match = OG_IMAGE_RE.search(page) or OG_IMAGE_RE_REVERSED.search(page) or PHOTO_RE.search(page)
    if not match:
        return None
    value = html.unescape(match.group(1)).strip()
    if not value.startswith("https://"):
        return None
    from urllib.parse import urlparse

    parsed = urlparse(value)
    if parsed.scheme != "https" or not ALLOWED_IMAGE_HOST_RE.fullmatch(parsed.hostname or ""):
        return None
    return value


def cached_channel_avatar(username: str | None) -> Path | None:
    """Return an already cached avatar without touching the network."""
    username = normalize_channel_username(username)
    if not username:
        return None
    target = AVATAR_CACHE_DIR / f"{username.casefold()}.jpg"
    return target if target.exists() else None


def cache_channel_avatar(username: str | None, *, force: bool = False) -> Path | None:
    """Download a Telegram avatar locally and reuse it for a bounded TTL."""
    username = normalize_channel_username(username)
    if not username:
        return None
    AVATAR_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    target = AVATAR_CACHE_DIR / f"{username.casefold()}.jpg"
    if target.exists() and not force and time.time() - target.stat().st_mtime < AVATAR_TTL_SECONDS:
        return target
    if not force and _recently_failed(username):
        return target if target.exists() else None
    with _username_lock(username):
        # Re-check under the lock: a concurrent request may have just finished.
        if target.exists() and not force and time.time() - target.stat().st_mtime < AVATAR_TTL_SECONDS:
            return target
        if not force and _recently_failed(username):
            return target if target.exists() else None
        return _download_avatar(username, target, force=force)


def _recently_failed(username: str) -> bool:
    until = _FAILED.get(username.casefold())
    if until is None:
        return False
    if until <= time.time():
        _FAILED.pop(username.casefold(), None)
        return False
    return True


def _remember_failure(username: str, target: Path) -> None:
    if not target.exists():
        _FAILED[username.casefold()] = time.time() + FAILED_TTL_SECONDS


def _download_avatar(username: str, target: Path, *, force: bool) -> Path | None:
    remote = fetch_public_channel_avatar(username)
    if not remote:
        _remember_failure(username, target)
        return target if target.exists() else None
    try:
        request = Request(remote, headers={"User-Agent": "Mozilla/5.0 (PanBox avatar cache)"})
        with urlopen(request, timeout=8) as response:
            payload = response.read(5 * 1024 * 1024)
        if payload:
            target.write_bytes(payload)
            _prune_cache(AVATAR_CACHE_DIR)
            return target
    except Exception:
        _remember_failure(username, target)
        return target if target.exists() else None
    return target if target.exists() else None
