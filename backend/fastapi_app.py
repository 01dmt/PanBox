from __future__ import annotations

import hmac
import mimetypes
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from . import ingestion
from .admin_access import admin_denial, is_admin_client, parse_admin_networks
from .ingestion_config import INGESTION_CONFIG_PATH, read_ingestion_key, save_ingestion_key
from .repository import (
    AmbiguousTmdbId, delete_candidate, get_dashboard_overview, get_media, get_media_by_tmdb_id, get_media_filters, get_series, get_stats,
    import_content, link_tmdb, list_imports, list_ingestion_records, list_media, list_series, unlink_tmdb,
    update_media_fields,
)
from .resources import check_resource, get_resource, get_resource_filters, list_resources, update_resource
from .schema import ROOT_DIR, init_db, resolve_db_path
from .share115 import Share115Error, ShareRequestGate
from .share_audit import audit_status, pause_audit
from .tmdb import TmdbClient, TmdbError, bulk_match_status, ensure_tmdb_seasons, search_media, start_bulk_match
from .telegram_avatar import AVATAR_CACHE_DIR, cache_channel_avatar, normalize_channel_username

DIST_DIR = ROOT_DIR / "frontend" / "dist"


def create_app(db_path=None, static_dir=None) -> FastAPI:
    database = resolve_db_path(db_path)
    static_root = Path(static_dir).resolve() if static_dir else DIST_DIR.resolve()
    admin_networks = parse_admin_networks()
    init_db(database)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        # 后台重试线程只在真正对外服务时启动；仅创建应用对象（测试、命令行导入模块）不启动。
        ingestion.start_validation_worker(database)
        yield

    app = FastAPI(title="PanBox API", version="1.0", docs_url="/api/docs", redoc_url=None, lifespan=lifespan)
    app.state.db_path = database
    app.state.static_dir = static_root
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST", "PATCH", "OPTIONS"], allow_headers=["*"])

    @app.middleware("http")
    async def admin_gate(request: Request, call_next):
        # 除健康检查和两类凭 Key 的接口外，全部读写接口只对管理网段开放，且不接受跨站请求。
        reason = admin_denial(
            request.url.path, request.client.host if request.client else "", request.headers.get, admin_networks,
        )
        if reason:
            return JSONResponse({"error": reason, "detail": reason}, status_code=403)
        return await call_next(request)

    @app.exception_handler(ValueError)
    async def value_error(_: Request, exc: ValueError):
        return JSONResponse({"error": str(exc)}, status_code=400)

    @app.exception_handler(TmdbError)
    async def tmdb_error(_: Request, exc: TmdbError):
        return JSONResponse({"error": str(exc)}, status_code=502)

    def db(): return app.state.db_path

    def require_media_key(key: Optional[str]):
        expected = os.getenv("MEDIA_API_KEY", "")
        if not expected:
            raise HTTPException(503, "公共资源接口尚未配置 MEDIA_API_KEY。")
        if not key or not hmac.compare_digest(key.encode(), expected.encode()):
            raise HTTPException(401, "需要有效的 API Key。")

    def _local_only(request: Request):
        host = request.client.host if request.client else ""
        if not is_admin_client(host, admin_networks):
            raise HTTPException(403, "此设置接口仅允许管理网段访问，请检查 MEDIA_ADMIN_NETWORKS。")

    def require_ingestion_key(authorization: Optional[str]):
        expected, _ = read_ingestion_key(INGESTION_CONFIG_PATH)
        if not expected:
            raise HTTPException(503, "接收接口尚未配置 INGESTION_API_KEY。")
        if not hmac.compare_digest((authorization or "").encode(), f"Bearer {expected}".encode()):
            raise HTTPException(401, "需要有效的接入凭据。")

    @app.get("/api/health")
    async def health(): return {"ok": True}

    @app.get("/api/channel-avatar/{username}")
    def channel_avatar(username: str):
        normalized = normalize_channel_username(username)
        if not normalized:
            raise HTTPException(404, "频道不存在。")
        path = cache_channel_avatar(normalized)
        if not path or not path.exists():
            raise HTTPException(404, "频道头像暂不可用。")
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/api/v1/settings/ingestion")
    def ingestion_config(request: Request):
        _local_only(request)
        _, source = read_ingestion_key(INGESTION_CONFIG_PATH)
        return {"configured": source != "none", "source": source}

    @app.post("/api/v1/settings/ingestion")
    def save_ingestion_config(request: Request, body: dict[str, Any]):
        _local_only(request)
        key = body.get("api_key")
        if not isinstance(key, str):
            raise HTTPException(400, "API Key 至少需要 16 个字符。")
        try:
            save_ingestion_key(key, INGESTION_CONFIG_PATH)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "configured": True, "source": "file"}

    @app.get("/api/config")
    def config():
        tmdb = TmdbClient()
        return {"tmdb_configured": tmdb.configured, "tmdb_auth_mode": tmdb.auth_mode, "db_path": str(db())}

    @app.get("/api/stats")
    def stats(): return get_stats(db())

    @app.get("/api/dashboard/overview")
    def dashboard_overview(days: int = Query(30, ge=7, le=90)):
        return get_dashboard_overview(db(), days)

    @app.get("/api/share-audit")
    def share_status(): return audit_status(db())

    @app.get("/api/share-gate")
    def share_gate(): return ShareRequestGate().status()

    @app.post("/api/share-gate/resume")
    def share_gate_resume(): return ShareRequestGate().resume()

    @app.get("/api/imports")
    def imports(limit: int = Query(50, ge=1, le=250)): return {"items": list_imports(limit, db())}

    @app.get("/api/ingestion/records")
    def ingestion_records(
        limit: int = Query(100, ge=1, le=250),
        status: Optional[str] = Query(None),
        q: Optional[str] = Query(None),
    ):
        return list_ingestion_records(limit, db(), status, q)

    @app.get("/api/ingestion/records/{ingestion_id}")
    def ingestion_record_detail(ingestion_id: str):
        event = ingestion.get_event(ingestion_id, db())
        if not event: raise HTTPException(404, "入库记录不存在。")
        return event

    @app.post("/api/ingestion/reprocess")
    def reprocess_ingestion(body: dict[str, Any]):
        return ingestion.reprocess_ignored(int(body.get("limit") or 100), db())

    @app.post("/api/ingestion/records/{ingestion_id}/retry")
    def retry_ingestion_record(ingestion_id: str):
        try:
            return ingestion.retry_ingestion_event(ingestion_id, db())
        except ValueError as exc:
            raise HTTPException(404, str(exc))

    @app.post("/api/ingestion/retry-failed")
    def retry_failed_ingestion(body: dict[str, Any]):
        return ingestion.retry_failed_ingestions(int(body.get("limit") or 100), db())

    @app.get("/api/media/filters")
    def media_filters(): return get_media_filters(db())

    @app.get("/api/media")
    def media(q: str = "", status: str = "all", type: str = "all", category: str = "all", resource_kind: str = "all", source: str = "all", availability: str = "all", year: str = "all", genre: str = "all", country: str = "all", quality: str = "all", codec: str = "all", hdr: str = "all", multi_source: bool = False, sort: str = "updated_desc", page: int = 1, page_size: int = 30):
        return list_media(query=q, status=status, media_type=type, category=category, resource_kind=resource_kind, source_type=source, availability=availability, year=year, genre=genre, country=country, quality=quality, codec=codec, hdr=hdr, multi_source_only=multi_source, sort=sort, page=page, page_size=page_size, db_path=db())

    @app.get("/api/resources/filters")
    def resource_filters():
        return get_resource_filters(db())

    @app.get("/api/resources")
    def resources(
        q: str = "", resource_group: str = "all", resource_class: str = "all", provider: str = "all", availability: str = "all",
        tmdb_status: str = "all", year: str = "all", tag: str = "", quality: str = "all",
        channel: str = "all", updated: str = "all", sort: str = "updated_desc", page: int = 1,
        page_size: int = 30, aggregate: str = "", include_resources: bool = True,
    ):
        return list_resources(q=q, resource_group=resource_group, resource_class=resource_class, provider=provider, availability=availability,
                              tmdb_status=tmdb_status, year=year, tag=tag, quality=quality, channel=channel,
                              updated=updated, sort=sort, page=page, page_size=page_size, aggregate=aggregate,
                              include_resources=include_resources, db_path=db())

    @app.get("/api/resources/group")
    def resource_group(
        group_id: str, q: str = "", resource_group: str = "all", resource_class: str = "all", provider: str = "all",
        availability: str = "all", tmdb_status: str = "all", year: str = "all", tag: str = "", quality: str = "all",
        channel: str = "all", updated: str = "all", sort: str = "updated_desc", aggregate: str = "person",
    ):
        if aggregate not in {"person", "series"}:
            raise ValueError("资源分组类型无效。")
        if resource_group == "all":
            resource_group = aggregate
        result = list_resources(
            q=q, resource_group=resource_group, resource_class=resource_class, provider=provider,
            availability=availability, tmdb_status=tmdb_status, year=year, tag=tag, quality=quality,
            channel=channel, updated=updated, sort=sort, page=1, page_size=10, aggregate=aggregate,
            include_resources=True, group_id=group_id, db_path=db(),
        )
        if not result["items"]:
            raise HTTPException(404, "资源分组不存在。")
        return result["items"][0]

    @app.get("/api/resources/{resource_id}")
    def resource_detail(resource_id: int):
        item = get_resource(resource_id, db())
        if not item:
            raise HTTPException(404, "资源来源不存在。")
        return item

    @app.post("/api/resources/{resource_id}/check")
    def resource_check(resource_id: int):
        item = check_resource(resource_id, db())
        if not item:
            raise HTTPException(404, "资源来源不存在。")
        return item

    @app.patch("/api/resources/{resource_id}")
    def patch_resource(resource_id: int, body: dict[str, Any]):
        item = update_resource(resource_id, body, db())
        if not item:
            raise HTTPException(404, "资源来源不存在。")
        return item

    @app.get("/api/series")
    def series(q: str = ""):
        return {"items": list_series(q, db())}

    @app.get("/api/series/{series_id}")
    def series_detail(series_id: int):
        item = get_series(series_id, db())
        if not item: raise HTTPException(404, "系列不存在。")
        return item

    @app.get("/api/media/{media_id}")
    def media_detail(media_id: int):
        item = get_media(media_id, db())
        if not item: raise HTTPException(404, "媒体记录不存在。")
        # 已匹配剧集缺季集基准时懒回填一次，供覆盖格子图使用；失败不影响详情展示。
        if item.get("media_type") == "tv" and not item.get("seasons_json"):
            if ensure_tmdb_seasons(item, db()):
                item = get_media(media_id, db())
        return item

    @app.get("/api/media/tmdb/{tmdb_id}/resources")
    def public_resources(tmdb_id: int, type: Optional[str] = None, x_api_key: Optional[str] = Header(None)):
        require_media_key(x_api_key)
        try:
            item = get_media_by_tmdb_id(tmdb_id, db(), type)
        except AmbiguousTmdbId as exc:
            raise HTTPException(409, str(exc)) from exc
        if not item: raise HTTPException(404, "未找到对应 TMDB ID 的媒体或本地资源。")
        return {"media": {key: value for key, value in item.items() if key != "sources"}, "resources": item["sources"]}

    @app.post("/api/import", status_code=201)
    def import_api(body: dict[str, Any]):
        content = body.get("content")
        if not isinstance(content, str) or not content.strip(): raise ValueError("没有可导入的文本内容。")
        result = import_content(content, str(body.get("name") or "browser-import.txt"), kind=str(body.get("kind") or "auto"), db_path=db())
        result["auto_match"] = ingestion.auto_match_media(result.get("media_ids") or (), db())
        return result

    @app.post("/api/tmdb/sync")
    def tmdb_sync(body: dict[str, Any]):
        # 后台执行并立即返回进度；前端轮询 GET /api/tmdb/sync 直到 running 为 false。
        return start_bulk_match(min(max(int(body.get("limit") or 20), 1), 100), db_path=db())

    @app.get("/api/tmdb/sync")
    def tmdb_sync_status(): return bulk_match_status(db())

    @app.post("/api/share-audit/pause")
    def pause(): pause_audit(db()); return audit_status(db())

    @app.get("/api/tmdb/search")
    def tmdb_search(q: str, type: str = "multi", page: int = 1, include_adult: bool = False): return TmdbClient().manual_search(q, media_type=type, page=page, include_adult=include_adult)

    @app.post("/api/media/{media_id}/candidates")
    def candidates(media_id: int, body: dict[str, Any]):
        result = search_media(media_id, auto_link=bool(body.get("auto_link", False)), db_path=db())
        result["item"] = get_media(result.get("media_id", media_id), db())
        return result

    @app.post("/api/media/{media_id}/candidates/{candidate_id}/reject")
    def reject(media_id: int, candidate_id: int):
        delete_candidate(media_id, candidate_id, db()); return get_media(media_id, db())

    @app.post("/api/media/{media_id}/tmdb/link")
    def link(media_id: int, body: dict[str, Any]):
        details = TmdbClient().details(str(body.get("media_type")), int(body.get("tmdb_id")))
        return get_media(link_tmdb(media_id, details, float(body.get("confidence") or 1), str(body.get("method") or "manual"), db()), db())

    @app.post("/api/media/{media_id}/tmdb/unlink")
    def unlink(media_id: int): unlink_tmdb(media_id, db()); return get_media(media_id, db())

    @app.patch("/api/media/{media_id}")
    def patch_media(media_id: int, body: dict[str, Any]):
        item = update_media_fields(media_id, body, db())
        if not item: raise HTTPException(404, "媒体记录不存在。")
        # 改片名/年份等于重新识别：未确认的作品立即重新搜索；已确认的关联不自动推翻。
        if item.get("tmdb_status") != "matched" and any(key in body for key in ("title", "year")):
            ingestion.auto_match_media({media_id}, db())
            item = get_media(media_id, db())
        return item

    @app.post("/api/v1/ingestion/messages", status_code=202)
    def receive_ingestion(body: dict[str, Any], authorization: Optional[str] = Header(None)):
        require_ingestion_key(authorization); return ingestion.receive(body, db())

    @app.get("/api/v1/ingestion/messages/{ingestion_id}")
    def ingestion_detail(ingestion_id: str, authorization: Optional[str] = Header(None)):
        require_ingestion_key(authorization)
        event = ingestion.get_event(ingestion_id, db())
        if not event: raise HTTPException(404, "接收记录不存在。")
        return event

    @app.get("/{path:path}")
    def static(path: str = ""):
        clean = unquote(path).lstrip("/")
        candidate = (static_root / clean).resolve()
        if candidate != static_root and static_root not in candidate.parents: raise HTTPException(400, "非法静态文件路径。")
        if candidate.is_file(): return FileResponse(candidate, headers={"Cache-Control": "no-cache"})
        index = static_root / "index.html"
        if index.is_file(): return FileResponse(index, headers={"Cache-Control": "no-cache"})
        raise HTTPException(503, "前端尚未构建。")

    return app


def __getattr__(name: str):
    # `backend.fastapi_app:app` 仍可用，但改为首次访问时才创建：导入本模块（任何命令行
    # 子命令都会导入）不再顺带建库、起后台线程。
    if name == "app":
        instance = create_app()
        globals()["app"] = instance
        return instance
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
