"""Response DTOs: one place that decides which fields may leave the process.

Two audiences exist for a work record:

* the keyed public resource API (``GET /api/media/tmdb/{tmdb_id}/resources``),
  which gets a field whitelist and masked share links by default;
* the authenticated admin UI, which may see operational fields (full URL,
  original messages, candidate evidence) but still has no use for the raw
  message body stored on every source row.

Keeping the two payloads next to each other means a new column cannot "leak by
accident" into the public response: it is absent from the whitelist until
someone adds it here on purpose.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, Optional

from .resource_metadata import access_code, masked_url, redact

# Whitelisted work fields for the keyed read-only API.
PUBLIC_MEDIA_FIELDS = (
    "id",
    "title",
    "original_title",
    "year",
    "media_type",
    "resource_kind",
    "tmdb_id",
    "tmdb_media_type",
    "tmdb_title",
    "tmdb_status",
    "overview",
    "poster_path",
    "backdrop_path",
    "release_date",
    "vote_average",
    "genres_json",
    "origin_country_json",
    "is_bundle",
    "is_metadata",
    "source_count",
)

# Whitelisted source fields: everything except raw bodies, local import paths
# and internal search/materialised columns.
PUBLIC_SOURCE_FIELDS = (
    "id",
    "media_id",
    "source_type",
    "provider",
    "raw_label",
    "filename",
    "file_size",
    "ed2k_hash",
    "season",
    "season_end",
    "episode",
    "parsed_year",
    "quality",
    "codec",
    "hdr",
    "audio",
    "release_group",
    "resource_class",
    "availability_status",
    "last_checked_at",
    "created_at",
)

# Fields that exist for querying/auditing inside the process only. The admin UI
# never reads them (raw bodies are served by the ingestion-record endpoints),
# and an absolute import path is never part of any payload.
ADMIN_SOURCE_INTERNAL_FIELDS = ("raw_text", "search_text", "import_source_path", "url_hash", "source_key")

# Webhook status response: the bearer key belongs to a forwarder, not to an
# operator, so this payload is a status whitelist only. Raw bodies, channel
# identities and share links stay behind the admin token.
WEBHOOK_STATUS_FIELDS = (
    "id",
    "event_id",
    "service",
    "status",
    "received_at",
    "processed_at",
    "media_ids",
)
WEBHOOK_LINK_FIELDS = ("provider", "source_type", "status", "media_id")


def _pick(row: Dict[str, Any], fields: Iterable[str]) -> Dict[str, Any]:
    return {field: row[field] for field in fields if field in row}


def _tags(value: Any) -> list:
    try:
        tags = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return [str(tag) for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else []


def public_source_payload(source: Dict[str, Any]) -> Dict[str, Any]:
    """One source for the keyed read-only API.

    A public query key is deliberately never sufficient to retrieve a share
    credential.  Full URLs and access codes are an admin-only reveal action;
    this DTO therefore has no opt-in plaintext branch.
    """
    payload = _pick(source, PUBLIC_SOURCE_FIELDS)
    # ``raw_label``/``filename`` are free text taken from the channel message:
    # "提取码 abcd 链接 …" would otherwise hand the access code to the keyed
    # consumer even while ``url_masked`` hides it.
    for field in ("raw_label", "filename", "release_group"):
        if payload.get(field):
            payload[field] = redact(payload[field])
    payload["tags"] = _tags(source.get("tags_json"))
    code = access_code(source.get("url") or "")
    payload["url_masked"] = masked_url(source.get("url") or "")
    payload["access_code_masked"] = "****" if code else ""
    payload["has_access_code"] = bool(code)
    payload["last_check_error"] = redact(source.get("last_check_error")) if source.get("last_check_error") else None
    return payload


def public_media_payload(item: Dict[str, Any]) -> Dict[str, Any]:
    """Keyed read-only work detail: whitelisted fields, masked links.

    The response keeps the documented ``{"media": ..., "resources": [...]}``
    envelope.  It always contains masked links; plaintext credentials are not
    part of the public API contract.
    """
    media = _pick(item, PUBLIC_MEDIA_FIELDS)
    return {
        "media": media,
        "resources": [
            public_source_payload(source)
            for source in item.get("sources") or []
        ],
    }


def admin_media_payload(item: Dict[str, Any]) -> Dict[str, Any]:
    """Admin work detail: keeps UI fields, drops per-source raw bodies."""
    payload = dict(item)
    sources = []
    for source in item.get("sources") or []:
        cleaned = dict(source)
        # The absolute import path never leaves the process; the UI only needs to
        # know whether the source came from a local file.
        cleaned["is_local_file"] = bool(cleaned.get("import_source_path"))
        for field in ADMIN_SOURCE_INTERNAL_FIELDS:
            cleaned.pop(field, None)
        for field in ("raw_label", "filename"):
            if cleaned.get(field):
                cleaned[field] = redact(cleaned[field])
        sources.append(cleaned)
    payload["sources"] = sources
    messages = []
    for message in item.get("original_messages") or []:
        cleaned = dict(message)
        cleaned.pop("raw_json", None)
        # Original webhook text can contain a share URL or a code written in
        # prose.  Keep the diagnostic context for administrators, but apply the
        # same redaction rule as the resource detail endpoint.
        if cleaned.get("raw_text") is not None:
            cleaned["raw_text"] = redact(cleaned["raw_text"])
        messages.append(cleaned)
    payload["original_messages"] = messages
    return payload


def public_config_payload(tmdb: Any) -> Dict[str, Any]:
    """``/api/config`` without the absolute database path or credentials."""
    return {
        "tmdb_configured": bool(getattr(tmdb, "configured", False)),
        "tmdb_auth_mode": getattr(tmdb, "auth_mode", None),
        "db_location": "local-sqlite",
    }


def webhook_status_payload(event: Dict[str, Any]) -> Dict[str, Any]:
    """Minimal status view for ``GET /api/v1/ingestion/messages/{id}``.

    The sender only needs to know whether its event was accepted and what
    happened to it. ``raw_text``, ``raw_json``, channel identity, error strings
    and share links (which embed access codes) are admin-only.
    """
    payload = _pick(event, WEBHOOK_STATUS_FIELDS)
    # Sender-controlled strings: keep the shape, drop anything that looks like a
    # link or a credential, and cap the length.
    for field in ("service", "status"):
        if payload.get(field):
            payload[field] = redact(str(payload[field]))[:40]
    payload["media_ids"] = list(event.get("media_ids") or [])
    links = []
    for link in event.get("links") or []:
        item = _pick(link, WEBHOOK_LINK_FIELDS)
        if item.get("provider"):
            item["provider"] = redact(str(item["provider"]))[:40]
        links.append(item)
    payload["links"] = links
    return payload


def admin_debug_fields() -> Dict[str, Any]:
    """Field-level description of what admin-only payloads add (for docs/tests)."""
    return {
        "raw_message_bodies": "只通过 /api/ingestion/records 与来源详情返回",
        "source_links": "完整 URL 与访问码只通过受保护的管理接口返回",
        "match_evidence": "候选证据与 IMDb 核验只通过受保护的管理接口返回",
    }


def _assert_no_leak(payload: Any, forbidden: Optional[Iterable[str]] = None) -> None:
    """Test helper: raise when a forbidden key appears anywhere in ``payload``."""
    keys = set(forbidden or ())
    stack = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            hit = keys.intersection(node)
            if hit:
                raise AssertionError(f"敏感字段泄露：{sorted(hit)}")
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
