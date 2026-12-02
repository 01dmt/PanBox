"""Explicit request models for every non-trivial PanBox HTTP write route.

The routes used to accept ``body: dict[str, Any]`` and only learned about bad
input once it reached the repository. These models put the same limits in one
place so FastAPI rejects oversized text, unknown fields, invalid ids and wrong
types before any database work happens.

``extra="forbid"`` is deliberate: an accidental field name (``auto_links``)
must fail loudly instead of being silently ignored.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

STRICT = ConfigDict(extra="forbid")

MAX_IMPORT_TEXT = 4_000_000
MAX_MESSAGE_TEXT = 512 * 1024
# A webhook payload is stored verbatim in ``ingestion_events.raw_json``, so the
# whole document (not only the message text) needs a byte budget; without one a
# sender can post a small number of huge nested fields and make the receiver
# serialise and persist megabytes per event.
DEFAULT_MAX_WEBHOOK_BYTES = 256 * 1024
MAX_WEBHOOK_DEPTH = 8
MAX_WEBHOOK_NODES = 4000
MAX_WEBHOOK_ARRAY = 500
MAX_WEBHOOK_KEY = 200


class PayloadTooLarge(ValueError):
    """Raised when a request payload exceeds its documented byte budget."""


class PayloadStructureError(ValueError):
    """Raised when a JSON payload is too deep, too wide or has oversized keys."""


def webhook_byte_limit() -> int:
    """Byte budget for one webhook payload (``MEDIA_MAX_WEBHOOK_BYTES``)."""
    raw = (os.environ.get("MEDIA_MAX_WEBHOOK_BYTES") or "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_WEBHOOK_BYTES
    return value if value > 0 else DEFAULT_MAX_WEBHOOK_BYTES


def json_shape(value: Any, depth: int = 0) -> int:
    """Count JSON nodes and reject too-deep, too-wide or over-long structures."""
    if depth > MAX_WEBHOOK_DEPTH:
        raise PayloadStructureError(f"JSON 嵌套层级不能超过 {MAX_WEBHOOK_DEPTH} 层。")
    nodes = 1
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and len(key) > MAX_WEBHOOK_KEY:
                raise PayloadStructureError(f"JSON 字段名不能超过 {MAX_WEBHOOK_KEY} 个字符。")
            nodes += json_shape(item, depth + 1)
    elif isinstance(value, list):
        if len(value) > MAX_WEBHOOK_ARRAY:
            raise PayloadStructureError(f"JSON 数组不能超过 {MAX_WEBHOOK_ARRAY} 项。")
        for item in value:
            nodes += json_shape(item, depth + 1)
    elif isinstance(value, str):
        if len(value) > MAX_MESSAGE_TEXT:
            raise PayloadStructureError("单个字段不能超过 512 KB。")
    if nodes > MAX_WEBHOOK_NODES:
        raise PayloadStructureError(f"请求 JSON 不能超过 {MAX_WEBHOOK_NODES} 个节点。")
    return nodes


class ImportRequest(BaseModel):
    model_config = STRICT

    content: str = Field(min_length=1, max_length=MAX_IMPORT_TEXT)
    name: str = Field(default="browser-import.txt", max_length=200)
    kind: Literal["auto", "115", "ed2k", "mixed"] = "auto"

    @field_validator("content")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("没有可导入的文本内容。")
        return value

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        return value.strip() or "browser-import.txt"


class BatchLimitRequest(BaseModel):
    """Used by reprocess / retry-failed / tmdb sync."""

    model_config = STRICT

    limit: int = Field(default=100, ge=1, le=1000)


class TmdbSyncRequest(BaseModel):
    model_config = STRICT

    limit: int = Field(default=20, ge=1, le=100)


class CandidateSearchRequest(BaseModel):
    model_config = STRICT

    auto_link: bool = False


class MediaPatchRequest(BaseModel):
    model_config = STRICT

    title: Optional[str] = Field(default=None, min_length=1, max_length=500)
    year: Optional[int] = Field(default=None, ge=1878, le=2100)
    media_type: Optional[Literal["movie", "tv", "unknown"]] = None

    @field_validator("title")
    @classmethod
    def strip_title(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("片名不能为空。")
        return cleaned

    @model_validator(mode="after")
    def require_field(self) -> "MediaPatchRequest":
        if not self.model_fields_set:
            raise ValueError("没有可更新的字段。")
        if "title" in self.model_fields_set and self.title is None:
            raise ValueError("片名不能为空。")
        if "media_type" in self.model_fields_set and self.media_type is None:
            raise ValueError("媒体类型不能为空。")
        return self


class TmdbLinkRequest(BaseModel):
    model_config = STRICT

    tmdb_id: int = Field(ge=1, le=2_147_483_647)
    media_type: Literal["movie", "tv"]
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    method: Literal["manual", "manual_message", "message_evidence", "auto"] = "manual"


class ResourcePatchRequest(BaseModel):
    model_config = STRICT

    resource_class: Optional[Literal["media", "collection", "music", "person", "nsfw", "other"]] = None
    tags: Optional[List[str]] = Field(default=None, max_length=20)
    notes: Optional[str] = Field(default=None, max_length=2000)

    @field_validator("tags")
    @classmethod
    def check_tags(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        if value is None:
            return None
        cleaned = []
        for tag in value:
            text = str(tag).strip()
            if not 1 <= len(text) <= 40:
                raise ValueError("每个标签需要 1–40 个字符。")
            cleaned.append(text)
        return list(dict.fromkeys(cleaned))

    @model_validator(mode="after")
    def require_field(self) -> "ResourcePatchRequest":
        if not self.model_fields_set:
            raise ValueError("仅可编辑资源分类、标签和备注。")
        return self

    def as_updates(self) -> Dict[str, Any]:
        updates: Dict[str, Any] = {}
        if "resource_class" in self.model_fields_set and self.resource_class is not None:
            updates["resource_class"] = self.resource_class
        if "tags" in self.model_fields_set and self.tags is not None:
            updates["tags"] = self.tags
        if "notes" in self.model_fields_set and self.notes is not None:
            updates["notes"] = self.notes
        return updates


class IngestionSettingsRequest(BaseModel):
    model_config = STRICT

    api_key: str = Field(min_length=16, max_length=400)

    @field_validator("api_key")
    @classmethod
    def strip_key(cls, value: str) -> str:
        return value.strip()


class IngestionMessageSource(BaseModel):
    """Ingress metadata is free-form by contract; only shape is enforced."""

    model_config = ConfigDict(extra="allow")

    service: Optional[str] = Field(default=None, max_length=60)
    channel_id: Optional[str] = Field(default=None, max_length=120)
    channel_name: Optional[str] = Field(default=None, max_length=300)
    channel_username: Optional[str] = Field(default=None, max_length=120)
    message_id: Optional[str] = Field(default=None, max_length=120)
    message_url: Optional[str] = Field(default=None, max_length=2000)


class IngestionMessagePayload(BaseModel):
    """Webhook payload: ``event_id`` is required, everything else is passed on.

    Extra keys are allowed because the sender may add fields the receiver does
    not know yet, but the payload must stay a JSON object and the raw text is
    capped so one message cannot exhaust memory or the database.
    """

    model_config = ConfigDict(extra="allow")

    event_id: Union[str, int, float] = Field(description="发送方幂等键")
    source: Optional[Dict[str, Any]] = None
    message: Optional[Union[str, Dict[str, Any]]] = None

    @field_validator("event_id")
    @classmethod
    def normalize_event_id(cls, value: Union[str, int, float]) -> str:
        text = str(value).strip()
        if not 1 <= len(text) <= 200:
            raise ValueError("event_id 必须是 1 至 200 个字符。")
        return text

    @field_validator("message")
    @classmethod
    def check_message(cls, value: Optional[Union[str, Dict[str, Any]]]) -> Optional[Union[str, Dict[str, Any]]]:
        if value is None:
            return None
        if isinstance(value, str):
            if len(value) > MAX_MESSAGE_TEXT:
                raise ValueError("原始消息不能超过 512 KB。")
            return value
        text = value.get("text") if isinstance(value.get("text"), str) else value.get("caption")
        if isinstance(text, str) and len(text) > MAX_MESSAGE_TEXT:
            raise ValueError("原始消息不能超过 512 KB。")
        return value

    def as_body(self) -> Dict[str, Any]:
        """Return the original mapping with ``event_id`` normalized to text.

        The result is bounded before it reaches ``ingestion.receive``: extra
        fields are allowed for forward compatibility, but they must fit the
        documented depth/node/array/byte budget. The business function is never
        called for a payload that exceeds it.
        """
        body = dict(self.model_extra or {})
        body["event_id"] = self.event_id
        if self.source is not None:
            body["source"] = self.source
        if self.message is not None:
            body["message"] = self.message
        json_shape(body)
        encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        limit = webhook_byte_limit()
        if len(encoded) > limit:
            raise PayloadTooLarge(f"请求体不能超过 {limit // 1024} KB。")
        return body
