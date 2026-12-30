"""PanBox FastAPI application: routing, auth boundaries and static hosting.

Security model (see ``docs/API_SECURITY.md`` for the full matrix):

* **public**      – health check, channel avatars, SPA assets;
* **public key**  – ``GET /api/media/tmdb/{id}/resources`` (``X-API-Key``);
* **webhook key** – ``/api/v1/ingestion/messages*`` (``Authorization: Bearer``);
* **admin**       – every other ``/api`` route (``X-Admin-Token`` + admin
  network + origin check), including all writes and all internal reads.

Routes only call business services; they never build SQL.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from contextlib import asynccontextmanager
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import ingestion
from .admin_access import is_admin_client, parse_admin_networks
from .api_auth import TOKEN_HEADER, AdminAuth, AdminCredentialError, origin_allowed
from .api_dto import (
    admin_media_payload,
    public_config_payload,
    public_media_payload,
    webhook_status_payload,
)
from .api_models import (
    BatchLimitRequest,
    CandidateSearchRequest,
    ImportRequest,
    IngestionMessagePayload,
    IngestionSettingsRequest,
    MediaPatchRequest,
    PayloadStructureError,
    PayloadTooLarge,
    ResourcePatchRequest,
    TmdbLinkRequest,
    TmdbSyncRequest,
)
from .ingestion_config import INGESTION_CONFIG_PATH, read_ingestion_key, save_ingestion_key, usable_api_key
from .repository import (
    AmbiguousTmdbId, delete_candidate, get_dashboard_overview, get_media, get_media_by_tmdb_id, get_media_filters, get_series, get_stats,
    import_content, link_tmdb, list_imports, list_ingestion_records, list_media, list_series, unlink_tmdb,
    update_media_fields,
)
from .resources import (
    check_resource,
    get_resource,
    get_resource_access,
    get_resource_filters,
    list_resources,
    update_resource,
)
from .schema import ROOT_DIR, database_health, init_db, resolve_db_path
from .share115 import Share115Error
from .share_audit import audit_status, pause_audit
from .tmdb import TmdbClient, TmdbError, bulk_match, bulk_match_status, start_bulk_match, search_media
from .telegram_avatar import cache_channel_avatar, cached_channel_avatar, normalize_channel_username

DIST_DIR = ROOT_DIR / "frontend" / "dist"
logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("panbox.audit")


def _omit_access_query(record: logging.LogRecord) -> bool:
    # Both Uvicorn HTTP implementations pass (client, method, target, version, status).
    # Strip before formatting so additional handlers cannot see query values either.
    args = record.args
    if not isinstance(args, tuple):
        return True
    if record.name == "uvicorn.access" and len(args) == 5 and isinstance(args[2], str):
        record.args = (*args[:2], args[2].partition("?")[0], *args[3:])
    # Uvicorn sends WebSocket upgrade results (including 403) to its error logger.
    elif (record.name == "uvicorn.error" and len(args) in (2, 3)
          and str(record.msg).startswith('%s - "WebSocket %s"') and isinstance(args[1], str)):
        record.args = (args[0], args[1].partition("?")[0], *args[2:])
    return True


def _configure_http_logging() -> None:
    # Applies to app.py, --legacy and the lazy ASGI entry point. Leave the
    # root level alone: dependency logs can include full external URLs.
    logging.getLogger("uvicorn.access").addFilter(_omit_access_query)
    logging.getLogger("uvicorn.error").addFilter(_omit_access_query)
    if not audit_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        audit_logger.addHandler(handler)
    audit_logger.setLevel(logging.INFO)
    audit_logger.propagate = False


DEFAULT_MAX_BODY_BYTES = 8 * 1024 * 1024
TRUTHY = {"1", "true", "yes", "on"}
# The TMDB search proxy fans out to a paid third party; a small in-process
# budget keeps a stuck browser (or a retry loop) from hammering it.
DEFAULT_TMDB_SEARCH_PER_MINUTE = 30
# Business validation messages are shown to the browser; anything that looks
# like an internal failure (path, SQL, traceback) must not leave the process.
UNSAFE_ERROR_MARKERS = (
    "/Users/", "/mnt/", "/home/", "/tmp/", "\\", "Traceback", "SELECT ",
    "INSERT ", "UPDATE ", "DELETE ", "sqlite3", ".py", "http://", "https://",
    "file://", "password=", "access_code", "receive_code", "Bearer ",
)


def _client_host(request: Request) -> str:
    return request.client.host if request.client else ""


def public_error_text(exc: BaseException) -> str:
    text = str(exc).strip()
    if not text or len(text) > 300:
        return "请求参数无效。"
    if any(marker in text for marker in UNSAFE_ERROR_MARKERS):
        return "请求参数无效。"
    return text


_LONG_NUMBER = re.compile(rb"(?<![0-9])[0-9]{4301,}")


class BodyLimitMiddleware:
    """Reject oversized request bodies, including chunked bodies without ``Content-Length``.

    ``Content-Length`` is only a hint: ASGI allows a body to arrive in several
    ``http.request`` chunks with ``more_body`` set and no length header at all.
    Counting those chunks is therefore the only reliable limit. The body is
    accumulated (bounded by ``max_bytes``) and replayed to the application, so
    the limit applies before JSON decoding and before any route dependency runs.
    """

    def __init__(self, app: Any, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    def _too_large(self) -> JSONResponse:
        limit = self.max_bytes
        human = f"{limit // (1024 * 1024)} MB" if limit >= 1024 * 1024 else f"{max(limit // 1024, 1)} KB"
        return JSONResponse({"error": f"请求体不能超过 {human}。"}, status_code=413)

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        for key, value in scope.get("headers") or []:
            if key == b"content-length":
                try:
                    declared = int(value.decode("latin-1", "replace"))
                except ValueError:
                    declared = -1
                if declared > self.max_bytes:
                    await self._too_large()(scope, receive, send)
                    return
                break
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return
            chunk = message.get("body") or b""
            total += len(chunk)
            if total > self.max_bytes:
                await self._too_large()(scope, receive, send)
                return
            if chunk:
                chunks.append(chunk)
            if not message.get("more_body"):
                break
        body = b"".join(chunks)
        # CPython < 3.11 parses arbitrarily long integer literals quadratically
        # (int("9"*2e6) takes ~12 s); the JSON is decoded before authentication,
        # so one anonymous request could stall the event loop. Real payloads
        # never carry a 4301-digit number - that is the CPython 3.11 default cap.
        if _LONG_NUMBER.search(body):
            await JSONResponse({"error": "请求 JSON 中的数字过长。"}, status_code=400)(scope, receive, send)
            return
        replayed = False

        async def replay() -> dict:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


class SecurityHeadersMiddleware:
    """Attach the response headers a token-in-localStorage SPA depends on."""

    CSP = (
        "default-src 'self'; "
        "base-uri 'none'; "
        "object-src 'none'; "
        "frame-ancestors 'none'; "
        "img-src 'self' data: https://image.tmdb.org https://*.tmdb.org https://*.telesco.pe; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; "
        "font-src 'self' data:; "
        "connect-src 'self'"
    )
    HEADERS = (
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"DENY"),
        (b"referrer-policy", b"no-referrer"),
        (b"content-security-policy", CSP.encode("latin-1")),
    )

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: dict) -> None:
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers") or [])
                existing = {key.lower() for key, _ in headers}
                headers.extend((key, value) for key, value in self.HEADERS if key not in existing)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


class RateLimiter:
    """Sliding-window limiter used for the TMDB search proxy."""

    def __init__(self, limit: int, window_seconds: float = 60.0) -> None:
        self.limit = max(int(limit), 1)
        self.window = float(window_seconds)
        self._hits: deque[float] = deque()
        self._lock = threading.Lock()

    def allow(self) -> bool:
        now = time.monotonic()
        with self._lock:
            while self._hits and now - self._hits[0] > self.window:
                self._hits.popleft()
            if len(self._hits) >= self.limit:
                return False
            self._hits.append(now)
            return True


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _docs_enabled() -> bool:
    return os.getenv("MEDIA_ENABLE_API_DOCS", "").strip().lower() in TRUTHY


def _max_body_bytes() -> int:
    value = _env_int("MEDIA_MAX_BODY_BYTES", DEFAULT_MAX_BODY_BYTES)
    return value if value > 0 else DEFAULT_MAX_BODY_BYTES


def create_app(
    db_path=None,
    static_dir=None,
    *,
    admin_auth: AdminAuth | None = None,
    start_worker: bool = True,
    ingestion_config_path: Path | None = None,
) -> FastAPI:
    _configure_http_logging()
    database = resolve_db_path(db_path)
    static_root = Path(static_dir).resolve() if static_dir else DIST_DIR.resolve()
    admin = admin_auth or AdminAuth.from_environment()
    configured_networks = admin.networks or parse_admin_networks()
    init_db(database)
    if start_worker:
        ingestion.start_validation_worker(database)
    if admin.token_source == "generated":
        logger.warning(
            "已生成新的管理访问令牌，请读取 %s 并粘贴到管理页面。", getattr(admin, "token_path", "data/admin-token")
        )

    docs_enabled = _docs_enabled()
    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            if start_worker:
                # Stop admission first, then give active ingestion tasks a
                # bounded grace period. Durable event/link rows remain
                # recoverable by the next startup retry scan.
                ingestion.shutdown_task_queue(database, timeout=10.0)

    app = FastAPI(
        title="PanBox API",
        version="1.0",
        docs_url=None,
        redoc_url=None,
        # The schema is served by an explicitly network-gated route below; letting
        # FastAPI register its own would bypass that check.
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.db_path = database
    app.state.static_dir = static_root
    app.state.admin_auth = admin
    app.state.ingestion_config_path = Path(ingestion_config_path or INGESTION_CONFIG_PATH)
    app.state.body_limit_bytes = _max_body_bytes()
    app.state.tmdb_search_limiter = RateLimiter(
        _env_int("MEDIA_TMDB_SEARCH_PER_MINUTE", DEFAULT_TMDB_SEARCH_PER_MINUTE)
    )
    app.state.avatar_limiter = RateLimiter(_env_int("MEDIA_AVATAR_FETCH_PER_MINUTE", 60))
    # Empty whitelist => no CORS headers at all, i.e. same-origin only.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(admin.allowed_origins),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
        allow_headers=["Content-Type", "X-Admin-Token", "X-API-Key"],
        expose_headers=["WWW-Authenticate"],
        max_age=600,
    )
    app.add_middleware(BodyLimitMiddleware, max_bytes=app.state.body_limit_bytes)
    app.add_middleware(SecurityHeadersMiddleware)

    @app.exception_handler(AdminCredentialError)
    async def admin_credential_error(_: Request, exc: AdminCredentialError):
        return JSONResponse(
            {"error": "需要有效的管理令牌。", "code": "admin_token_required"},
            status_code=401,
            headers={"WWW-Authenticate": "PanBox-Admin"},
        )

    @app.exception_handler(PayloadTooLarge)
    async def payload_too_large(_: Request, exc: PayloadTooLarge):
        return JSONResponse({"error": str(exc)}, status_code=413)

    @app.exception_handler(PayloadStructureError)
    async def payload_structure_error(_: Request, exc: PayloadStructureError):
        return JSONResponse(
            {"error": "请求参数无效。", "fields": [{"field": "body", "message": str(exc)}]},
            status_code=422,
        )

    @app.exception_handler(ValueError)
    async def value_error(_: Request, exc: ValueError):
        return JSONResponse({"error": public_error_text(exc)}, status_code=400)

    @app.exception_handler(TmdbError)
    async def tmdb_error(_: Request, exc: TmdbError):
        # Do not relay TMDB's status_message or request details.  Those strings
        # are third-party controlled and may contain URLs, credentials or proxy
        # diagnostics.  Keep only a stable operator-facing category.
        if "未配置" in str(exc):
            message = "TMDB 尚未配置，请先设置本机 API 凭据。"
            status = 503
        elif getattr(exc, "status_code", None) == 429:
            message = "TMDB 请求过于频繁，请稍后重试。"
            status = 502
        elif getattr(exc, "status_code", 0) in range(400, 500):
            message = "TMDB 请求参数无效。"
            status = 502
        else:
            message = "TMDB 服务暂时不可用，请稍后重试。"
            status = 502
        return JSONResponse({"error": message}, status_code=status)

    @app.exception_handler(Share115Error)
    async def share115_error(_: Request, exc: Share115Error):
        if getattr(exc, "risk_control", False):
            message = "115 服务暂时不可用，请稍后重试。"
            status = 503
        elif getattr(exc, "terminal", False):
            message = "分享链接或访问码无效。"
            status = 502
        else:
            message = "115 分享校验失败，请稍后重试。"
            status = 502
        return JSONResponse(
            {"error": message}, status_code=status
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException):
        detail = public_error_text(exc.detail) if isinstance(exc.detail, str) else "请求无法完成。"
        return JSONResponse({"error": detail}, status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError):
        fields = [
            {
                "field": ".".join(str(part) for part in error.get("loc", ())),
                "message": str(error.get("msg", "无效值")),
            }
            for error in exc.errors()[:10]
        ]
        return JSONResponse({"error": "请求参数无效。", "fields": fields}, status_code=422)

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception):
        logger.exception("未处理的服务端错误 %s %s", request.method, request.url.path)
        # ServerErrorMiddleware sits outside SecurityHeadersMiddleware, so a 500
        # has to attach the headers itself.
        return JSONResponse(
            {"error": "服务器处理请求时发生错误。"},
            status_code=500,
            headers={key.decode(): value.decode() for key, value in SecurityHeadersMiddleware.HEADERS},
        )

    def db(): return app.state.db_path

    def media_payload(media_id: int) -> dict[str, Any]:
        item = get_media(media_id, db())
        if not item:
            raise HTTPException(404, "媒体记录不存在。")
        return admin_media_payload(item)

    def require_media_key(key: Optional[str]):
        expected = os.getenv("MEDIA_API_KEY", "")
        if not usable_api_key(expected):
            raise HTTPException(503, "公共资源接口尚未配置 MEDIA_API_KEY。")
        if not key or not key.isascii() or not hmac.compare_digest(key, expected):
            raise HTTPException(401, "需要有效的 API Key。", headers={"WWW-Authenticate": "ApiKey"})

    def require_ingestion_key(authorization: Optional[str]):
        expected, _ = read_ingestion_key(app.state.ingestion_config_path)
        if not expected:
            raise HTTPException(503, "接收接口尚未配置 INGESTION_API_KEY。")
        provided = str(authorization or "")
        if not provided.isascii() or not hmac.compare_digest(provided, f"Bearer {expected}"):
            raise HTTPException(401, "需要有效的接入凭据。")

    async def require_admin(request: Request) -> bool:
        """The single admin gate: token, then admin network, then origin."""
        if not admin.verify_token(request.headers.get(TOKEN_HEADER)):
            raise AdminCredentialError("需要有效的管理令牌。")
        host = request.client.host if request.client else ""
        if not is_admin_client(host, configured_networks):
            raise HTTPException(403, "此管理接口仅允许管理网段访问。")
        if not origin_allowed(
            request.headers.get("origin"), request.headers.get("host"), admin.allowed_origins
        ):
            raise HTTPException(403, "请求来源不被允许。")
        if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
            raise HTTPException(403, "请求来源不被允许。")
        return True

    admin_only = [Depends(require_admin)]

    if docs_enabled:
        # The schema itself is the sensitive part (it lists every admin route), so
        # it is gated exactly like an admin route: token + network + origin.
        # The interactive Swagger page is not served: a browser cannot attach the
        # token header, and a query-string token would leak into history/logs.
        @app.get("/api/openapi.json", include_in_schema=False, dependencies=admin_only)
        def api_openapi():
            return JSONResponse(app.openapi())

    @app.get("/api/health/live")
    async def health_live():
        """Low-cost process liveness probe for the container runtime.

        The full health endpoint intentionally runs SQLite integrity and write
        checks. Those checks can take several seconds on a large NAS database,
        so Docker must not use them as its tight process-level probe.
        """
        return {"ok": True, "process": "ok"}

    @app.get("/api/health")
    def health():
        """Report process, database, queue, and external-service health.

        SQLite quick-check and the write probe are synchronous operations. Keep
        this handler synchronous so FastAPI runs it in its worker pool instead
        of blocking the event loop while a large NAS database is checked.
        """
        queue = ingestion.task_queue_stats(database)
        db_details = database_health(database)
        db_status = "ok" if db_details["quick_check"] == "ok" and db_details["writable"] else "error"
        capacity = int(queue.get("capacity") or 0)
        pending = int(queue.get("pending") or 0)
        queue["saturation"] = round(pending / capacity, 4) if capacity else 0
        queue["saturated"] = bool(capacity and pending >= capacity)
        return {
            "ok": db_status == "ok",
            "process": "ok",
            "database": db_status,
            "database_detail": db_details,
            "queue": queue,
            "external": {"tmdb": "configured" if TmdbClient().configured else "not_configured"},
        }

    @app.get("/api/channel-avatar/{username}")
    def channel_avatar(username: str):
        """Public avatar cache.

        Only channels that actually delivered a message are served, the cache is
        read before any network call, and a global budget bounds how many
        anonymous requests may start a download. Unknown usernames get 404
        without touching Telegram.
        """
        normalized = normalize_channel_username(username)
        if not normalized:
            raise HTTPException(404, "频道不存在。")
        cached = cached_channel_avatar(normalized)
        if cached:
            return FileResponse(cached, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})
        if not ingestion.known_channel_username(normalized, db()):
            raise HTTPException(404, "频道头像暂不可用。")
        if not app.state.avatar_limiter.allow():
            raise HTTPException(429, "请求过于频繁，请稍后再试。")
        path = cache_channel_avatar(normalized)
        if not path or not path.exists():
            raise HTTPException(404, "频道头像暂不可用。")
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})

    # ---------------------------------------------------------------- admin: settings
    @app.get("/api/v1/settings/ingestion", dependencies=admin_only)
    def ingestion_config():
        key, source = read_ingestion_key(app.state.ingestion_config_path)
        return {"configured": bool(key), "source": source}

    @app.post("/api/v1/settings/ingestion", dependencies=admin_only)
    def save_ingestion_config(payload: IngestionSettingsRequest):
        try:
            save_ingestion_key(payload.api_key, app.state.ingestion_config_path)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "configured": True, "source": "file"}

    # ---------------------------------------------------------------- admin: read
    @app.get("/api/config", dependencies=admin_only)
    def config():
        return public_config_payload(TmdbClient())

    @app.get("/api/stats", dependencies=admin_only)
    def stats(): return get_stats(db())

    @app.get("/api/dashboard/overview", dependencies=admin_only)
    def dashboard_overview(days: int = Query(30, ge=7, le=90)):
        return get_dashboard_overview(db(), days)

    @app.get("/api/share-audit", dependencies=admin_only)
    def share_status(): return audit_status(db())

    @app.get("/api/imports", dependencies=admin_only)
    def imports(limit: int = Query(50, ge=1, le=250)):
        # ``source_path`` is an absolute host path: the UI only shows the file
        # name, so it never leaves the process (docs/API_SECURITY.md §6).
        return {
            "items": [{k: v for k, v in row.items() if k != "source_path"} for row in list_imports(limit, db())]
        }

    @app.get("/api/ingestion/records", dependencies=admin_only)
    def ingestion_records(
        limit: int = Query(100, ge=1, le=250),
        status: Optional[str] = Query(None, max_length=40),
        q: Optional[str] = Query(None, max_length=200),
    ):
        return list_ingestion_records(limit, db(), status, q)

    @app.get("/api/ingestion/records/{ingestion_id}", dependencies=admin_only)
    def ingestion_record_detail(ingestion_id: str):
        event = ingestion.get_event(ingestion_id, db())
        if not event: raise HTTPException(404, "入库记录不存在。")
        return event

    @app.get("/api/media/filters", dependencies=admin_only)
    def media_filters(): return get_media_filters(db())

    @app.get("/api/media", dependencies=admin_only)
    def media(
        q: str = Query("", max_length=200),
        status: str = Query("all", max_length=40),
        type: str = Query("all", max_length=40),
        category: str = Query("all", max_length=40),
        resource_kind: str = Query("all", max_length=40),
        source: str = Query("all", max_length=40),
        availability: str = Query("all", max_length=40),
        year: str = Query("all", max_length=20),
        genre: str = Query("all", max_length=40),
        country: str = Query("all", max_length=20),
        quality: str = Query("all", max_length=40),
        codec: str = Query("all", max_length=20),
        hdr: str = Query("all", max_length=20),
        multi_source: bool = False,
        sort: str = Query("updated_desc", max_length=40),
        page: int = Query(1, ge=1, le=10_000),
        page_size: int = Query(30, ge=1, le=100),
    ):
        return list_media(query=q, status=status, media_type=type, category=category, resource_kind=resource_kind, source_type=source, availability=availability, year=year, genre=genre, country=country, quality=quality, codec=codec, hdr=hdr, multi_source_only=multi_source, sort=sort, page=page, page_size=page_size, db_path=db())

    @app.get("/api/resources/filters", dependencies=admin_only)
    def resource_filters():
        return get_resource_filters(db())

    @app.get("/api/resources", dependencies=admin_only)
    def resources(
        q: str = Query("", max_length=200),
        resource_group: str = Query("all", max_length=40),
        resource_class: str = Query("all", max_length=40),
        media_type: str = Query("all", max_length=20),
        provider: str = Query("all", max_length=40),
        availability: str = Query("all", max_length=40),
        tmdb_status: str = Query("all", max_length=40),
        year: str = Query("all", max_length=20),
        tag: str = Query("", max_length=40),
        quality: str = Query("all", max_length=40),
        channel: str = Query("all", max_length=200),
        updated: str = Query("all", max_length=20),
        sort: str = Query("updated_desc", max_length=40),
        page: int = Query(1, ge=1, le=10_000),
        page_size: int = Query(30, ge=1, le=100),
        aggregate: str = Query("", max_length=20),
        include_resources: bool = True,
    ):
        return list_resources(q=q, resource_group=resource_group, resource_class=resource_class, media_type=media_type,
                              provider=provider, availability=availability,
                              tmdb_status=tmdb_status, year=year, tag=tag, quality=quality, channel=channel,
                              updated=updated, sort=sort, page=page, page_size=page_size, aggregate=aggregate,
                              include_resources=include_resources, db_path=db())

    @app.get("/api/resources/group", dependencies=admin_only)
    def resource_group(
        group_id: str = Query(..., min_length=1, max_length=200),
        q: str = Query("", max_length=200),
        resource_group: str = Query("all", max_length=40),
        resource_class: str = Query("all", max_length=40),
        media_type: str = Query("all", max_length=20),
        provider: str = Query("all", max_length=40),
        availability: str = Query("all", max_length=40),
        tmdb_status: str = Query("all", max_length=40),
        year: str = Query("all", max_length=20),
        tag: str = Query("", max_length=40),
        quality: str = Query("all", max_length=40),
        channel: str = Query("all", max_length=200),
        updated: str = Query("all", max_length=20),
        sort: str = Query("updated_desc", max_length=40),
        aggregate: str = Query("person", max_length=20),
        page: Optional[int] = Query(None, ge=1, le=10_000),
        page_size: int = Query(50, ge=1, le=100),
    ):
        if aggregate not in {"person", "series"}:
            raise ValueError("资源分组类型无效。")
        if resource_group == "all":
            resource_group = aggregate
        result = list_resources(
            q=q, resource_group=resource_group, resource_class=resource_class, media_type=media_type, provider=provider,
            availability=availability, tmdb_status=tmdb_status, year=year, tag=tag, quality=quality,
            channel=channel, updated=updated, sort=sort, page=1, page_size=10, aggregate=aggregate,
            include_resources=True, group_id=group_id, detail_page=page, detail_size=page_size, db_path=db(),
        )
        if not result["items"]:
            raise HTTPException(404, "资源分组不存在。")
        return result["items"][0]

    @app.get("/api/resources/{resource_id}", dependencies=admin_only)
    def resource_detail(resource_id: int, request: Request):
        item = get_resource(resource_id, db())
        if not item:
            raise HTTPException(404, "资源来源不存在。")
        audit_logger.info("管理详情读取 resource_id=%s client=%s", resource_id, _client_host(request))
        return item

    @app.get("/api/resources/{resource_id}/access", dependencies=admin_only)
    def resource_access_route(resource_id: int, request: Request):
        """Explicit reveal of the full share link and its access code."""
        access = get_resource_access(resource_id, db())
        if not access:
            raise HTTPException(404, "资源来源不存在。")
        audit_logger.info(
            "管理接口返回完整分享链接 resource_id=%s client=%s", resource_id, _client_host(request)
        )
        return access

    @app.get("/api/series", dependencies=admin_only)
    def series(q: str = Query("", max_length=200)):
        return {"items": list_series(q, db())}

    @app.get("/api/series/{series_id}", dependencies=admin_only)
    def series_detail(series_id: int):
        item = get_series(series_id, db())
        if not item: raise HTTPException(404, "系列不存在。")
        return item

    @app.get("/api/media/{media_id}", dependencies=admin_only)
    def media_detail(media_id: int, request: Request):
        item = get_media(media_id, db())
        if not item: raise HTTPException(404, "媒体记录不存在。")
        audit_logger.info("管理详情读取 media_id=%s client=%s", media_id, _client_host(request))
        # GET 详情必须保持本地只读：季集缓存通过下面的显式管理操作刷新，
        # 避免打开页面时意外联网、写库或因 TMDB 暂时不可用而变慢。
        return admin_media_payload(item) if item else None

    @app.post("/api/media/{media_id}/seasons/refresh", dependencies=admin_only)
    def refresh_media_seasons(media_id: int):
        """Explicitly refresh cached TV season metadata; GET stays local/read-only."""
        item = get_media(media_id, db())
        if not item:
            raise HTTPException(404, "媒体记录不存在。")
        if item.get("media_type") != "tv" or not item.get("tmdb_id"):
            raise HTTPException(409, "只有已匹配的剧集支持刷新季集信息。")
        from .tmdb import ensure_tmdb_seasons
        if not ensure_tmdb_seasons(item, db(), force=True):
            raise HTTPException(502, "季集信息暂时无法刷新，请稍后重试。")
        return admin_media_payload(get_media(media_id, db()))

    @app.get("/api/tmdb/search", dependencies=admin_only)
    def tmdb_search(
        q: str = Query(..., min_length=1, max_length=120),
        type: str = Query("multi", pattern="^(multi|movie|tv)$"),
        page: int = Query(1, ge=1, le=20),
        include_adult: bool = False,
    ):
        limiter: RateLimiter = app.state.tmdb_search_limiter
        if not limiter.allow():
            raise HTTPException(429, "TMDB 搜索过于频繁，请稍后重试。")
        return TmdbClient().manual_search(q, media_type=type, page=page, include_adult=include_adult)

    # ---------------------------------------------------------------- admin: writes
    @app.post("/api/ingestion/reprocess", dependencies=admin_only)
    def reprocess_ingestion(payload: Optional[BatchLimitRequest] = None):
        try:
            return ingestion.reprocess_ignored(payload.limit if payload else 100, db())
        except ingestion.QueueFullError as exc:
            raise HTTPException(503, str(exc), headers={"Retry-After": "5"})

    @app.post("/api/ingestion/retry-failed", dependencies=admin_only)
    def retry_failed_ingestion(payload: Optional[BatchLimitRequest] = None):
        try:
            return ingestion.retry_failed_ingestions(payload.limit if payload else 100, db())
        except ingestion.QueueFullError as exc:
            raise HTTPException(503, str(exc), headers={"Retry-After": "5"})

    @app.post("/api/ingestion/records/{ingestion_id}/retry", dependencies=admin_only)
    def retry_ingestion_record(ingestion_id: str):
        try:
            return ingestion.retry_ingestion_event(ingestion_id, db())
        except ingestion.QueueFullError as exc:
            raise HTTPException(503, str(exc), headers={"Retry-After": "5"})
        except ValueError as exc:
            raise HTTPException(404, str(exc))

    @app.post("/api/resources/{resource_id}/check", dependencies=admin_only)
    def resource_check(resource_id: int):
        item = check_resource(resource_id, db())
        if not item:
            raise HTTPException(404, "资源来源不存在。")
        return item

    @app.patch("/api/resources/{resource_id}", dependencies=admin_only)
    def patch_resource(resource_id: int, payload: ResourcePatchRequest):
        item = update_resource(resource_id, payload.as_updates(), db())
        if not item:
            raise HTTPException(404, "资源来源不存在。")
        return item

    @app.post("/api/import", status_code=201, dependencies=admin_only)
    def import_api(payload: ImportRequest):
        result = import_content(payload.content, payload.name, kind=payload.kind, db_path=db())
        result["auto_match"] = ingestion.auto_match_media(result.get("media_ids") or (), db())
        return result

    @app.post("/api/tmdb/sync", dependencies=admin_only)
    def tmdb_sync(payload: Optional[TmdbSyncRequest] = None):
        return bulk_match(payload.limit if payload else 20, db_path=db())

    @app.post("/api/tmdb/sync/background", dependencies=admin_only)
    def tmdb_sync_background(payload: Optional[TmdbSyncRequest] = None):
        return start_bulk_match(payload.limit if payload else 20, db_path=db())

    @app.get("/api/tmdb/sync/background", dependencies=admin_only)
    def tmdb_sync_background_status():
        return bulk_match_status(db())

    @app.post("/api/share-audit/pause", dependencies=admin_only)
    def pause(): pause_audit(db()); return audit_status(db())

    @app.post("/api/media/{media_id}/candidates", dependencies=admin_only)
    def candidates(media_id: int, payload: Optional[CandidateSearchRequest] = None):
        result = search_media(media_id, auto_link=bool(payload and payload.auto_link), db_path=db())
        # 取消的分享会在匹配过程中被清理：此时 item 为空，但 removed 状态仍要如实返回。
        item = get_media(int(result.get("media_id") or media_id), db())
        result["item"] = admin_media_payload(item) if item else None
        return result

    @app.post("/api/media/{media_id}/candidates/{candidate_id}/reject", dependencies=admin_only)
    def reject(media_id: int, candidate_id: int):
        delete_candidate(media_id, candidate_id, db())
        return media_payload(media_id)

    @app.post("/api/media/{media_id}/tmdb/link", dependencies=admin_only)
    def link(media_id: int, payload: TmdbLinkRequest):
        details = TmdbClient().details(payload.media_type, payload.tmdb_id)
        linked_id = link_tmdb(media_id, details, payload.confidence, payload.method, db())
        if linked_id is None:
            if not get_media(media_id, db()):
                raise HTTPException(404, "媒体记录不存在。")
            raise HTTPException(409, "作品状态已变化，请刷新后再操作。")
        return media_payload(linked_id)

    @app.post("/api/media/{media_id}/tmdb/unlink", dependencies=admin_only)
    def unlink(media_id: int):
        unlink_tmdb(media_id, db())
        return media_payload(media_id)

    @app.patch("/api/media/{media_id}", dependencies=admin_only)
    def patch_media(media_id: int, payload: MediaPatchRequest):
        # 只提交请求里真正出现的字段：year: null 表示清空年份，不能当成「未修改」。
        fields = {name: getattr(payload, name) for name in payload.model_fields_set}
        item = update_media_fields(media_id, fields, db())
        if not item: raise HTTPException(404, "媒体记录不存在。")
        # 改片名/年份等于重新识别：未确认的作品立即重新搜索；已确认的关联不自动推翻。
        if item.get("tmdb_status") != "matched" and any(key in fields for key in ("title", "year")):
            ingestion.auto_match_media({media_id}, db())
            item = get_media(media_id, db())
        return admin_media_payload(item) if item else None

    # ---------------------------------------------------------------- public keyed API
    @app.get("/api/media/tmdb/{tmdb_id}/resources")
    def public_resources(
        tmdb_id: int,
        request: Request,
        include_links: bool = False,
        media_type: Optional[str] = Query(None, pattern="^(movie|tv)$"),
        x_api_key: Optional[str] = Header(None),
    ):
        require_media_key(x_api_key)
        try:
            item = get_media_by_tmdb_id(tmdb_id, db(), media_type=media_type)
        except AmbiguousTmdbId as exc:
            raise HTTPException(409, str(exc)) from exc
        if not item: raise HTTPException(404, "未找到对应 TMDB ID 的媒体或本地资源。")
        # ``include_links`` is retained as an ignored compatibility query
        # parameter so old callers receive a safe masked response instead of a
        # confusing 422.  Public credentials must never unlock plaintext links.
        return public_media_payload(item)

    # ---------------------------------------------------------------- webhook
    @app.post("/api/v1/ingestion/messages", status_code=202)
    def receive_ingestion(payload: IngestionMessagePayload, authorization: Optional[str] = Header(None)):
        require_ingestion_key(authorization)
        try:
            return ingestion.receive(payload.as_body(), db())
        except ingestion.QueueFullError as exc:
            raise HTTPException(503, str(exc), headers={"Retry-After": "5"})

    @app.get("/api/v1/ingestion/messages/{ingestion_id}")
    def ingestion_detail(ingestion_id: str, authorization: Optional[str] = Header(None)):
        require_ingestion_key(authorization)
        event = ingestion.get_event(ingestion_id, db())
        if not event: raise HTTPException(404, "接收记录不存在。")
        return webhook_status_payload(event)

    @app.get("/{path:path}")
    def static(path: str = ""):
        clean = unquote(path).lstrip("/")
        if clean == "api" or clean.startswith("api/"):
            raise HTTPException(404, "API 路径不存在。")
        candidate = (static_root / clean).resolve()
        if candidate != static_root and static_root not in candidate.parents: raise HTTPException(400, "非法静态文件路径。")
        if candidate.is_file(): return FileResponse(candidate, headers={"Cache-Control": "no-cache"})
        index = static_root / "index.html"
        if index.is_file(): return FileResponse(index, headers={"Cache-Control": "no-cache"})
        raise HTTPException(503, "前端尚未构建。")

    return app


def __getattr__(name: str):
    """Create the ASGI app lazily for ``uvicorn backend.fastapi_app:app``.

    Importing this module must not touch the database, so tests and CLI
    commands can import ``create_app`` without initialising ``data/media.db``.
    """
    if name == "app":
        return create_app()
    raise AttributeError(name)
