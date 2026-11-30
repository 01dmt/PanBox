from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from .importers import detect_source_kind, iter_sources
from .repository import import_content, save_candidates
from .resource_metadata import clean_person_name
from .resource_pages import expand_resource_pages
from .schema import connect, ensure_db
from .share115 import Share115Client, Share115Error
from .share123 import Share123Client, Share123Error
from .share_guangya import ShareGuangyaClient, ShareGuangyaError
from .tmdb import TmdbClient, search_media
from .telegram_avatar import cache_channel_avatar, fetch_public_channel_avatar, normalize_channel_username


class IngestionError(ValueError):
    pass


logger = logging.getLogger(__name__)


# 正在本进程里处理的事件。停在 queued 的记录只有不在这个集合里才算“没人管”。
_ACTIVE_LOCK = threading.Lock()
_ACTIVE_EVENTS: set[str] = set()
# 进程重启或导入被打断会把事件留在 queued；超过这个时长仍未处理完就由后台线程接管。
# 留出余量是因为另一个进程（如正在跑的批量导入）可能还在正常处理较新的记录。
QUEUED_RECOVERY_AGE_SECONDS = 600
_WORKER_LOCK = threading.Lock()
_WORKERS: set[str] = set()
_PROCESSING_LOCK = threading.Lock()
_PROCESSING_EVENTS: set[str] = set()
_PERSON_RESOURCE_CHANNEL_USERNAME = "lsp115"
_PERSON_RESOURCE_CHANNEL_NAME = "115网盘资源分享频道"
_PERSON_LABEL_MARKERS = "🎂🏠📚🔖🤖🔍✈️📎🍿🍄"
# Retryable validation failures back off to one hour; after ~7 days of real
# attempts the link stops auto-retrying and stays inspectable as `error`.
VALIDATION_MAX_ATTEMPTS = 168


def _is_person_resource_channel(source: dict[str, Any]) -> bool:
    """Return whether an event came from the channel with person entries.

    This rule is intentionally scoped to Lsp115.  Other channels may use the
    same emoji for an unrelated heading and must keep the normal parser.
    """
    username = str(source.get("channel_username") or "").strip().lstrip("@").casefold()
    if username == _PERSON_RESOURCE_CHANNEL_USERNAME:
        return True
    channel_name = re.sub(r"\s+", "", str(source.get("channel_name") or ""))
    if channel_name == _PERSON_RESOURCE_CHANNEL_NAME:
        return True
    try:
        path_parts = [part for part in urlsplit(str(source.get("message_url") or "")).path.split("/") if part]
    except ValueError:
        path_parts = []
    return bool(path_parts and path_parts[0].lstrip("@").casefold() == _PERSON_RESOURCE_CHANNEL_USERNAME)


def _channel_parse_kwargs(source: dict[str, Any]) -> dict[str, str | None]:
    """Pass the event's channel identity to the parser.

    Channel layouts differ, so a channel's own rules must stay scoped to it.
    Every parse entry point (webhook, retry, per-record reprocess) resolves the
    channel the same way from the stored event.
    """
    return {
        "channel": str(source.get("channel_username") or source.get("channel_name") or "") or None,
        "message_url": str(source.get("message_url") or "") or None,
    }


def _lsp115_person_context(text: str, source: dict[str, Any]) -> str | None:
    """Extract a compact person heading for Lsp115's inline profile format."""
    if not _is_person_resource_channel(source):
        return None
    match = re.search(r"(?m)^\s*👤\s*(.+?)\s*$", str(text or ""))
    if not match:
        return None

    profile = match.group(1).strip()
    name = re.split(rf"\s*(?=[{_PERSON_LABEL_MARKERS}])", profile, maxsplit=1)[0].strip()
    # 「👤 浅野心，🎂 生日：…」里姓名后的逗号要洗掉，否则同一个人会被拆成多个条目。
    name = clean_person_name(name)
    if not name:
        return None

    # Keep the useful profile fields in the context so the existing importer
    # can persist them as resource metadata, while leaving airport/bot links
    # out of the searchable title.
    context_lines = [f"👤 {name}"]
    # The channel uses both a compact one-line profile and a multi-line
    # profile. Search the complete message so the latter keeps its metadata.
    field_source = str(text or "")
    for label, icon in (("生日", "🎂"), ("出生地", "🏠"), ("代表作", "📚")):
        field = re.search(
            rf"(?:{re.escape(icon)}\s*)?{label}\s*[：:]\s*(.*?)(?=\s*(?:[{_PERSON_LABEL_MARKERS}])|$)",
            field_source,
            re.DOTALL,
        )
        if field and field.group(1).strip():
            context_lines.append(f"{icon} {label}：{field.group(1).strip()}")
    return "\n".join(context_lines)


def auto_match_media(media_ids, db_path=None) -> dict[int, str]:
    """Run high-confidence TMDB matching for media created or retitled by any entry point."""
    return _auto_match_media({int(value) for value in media_ids or ()}, db_path)


def _auto_match_media(media_ids: set[int], db_path=None) -> dict[int, str]:
    """Run the normal TMDB matcher for media created by an incoming message.

    Matching is deliberately best-effort: ingestion has already succeeded if
    the source was stored, and a temporary TMDB/network error must not turn a
    valid webhook into a failed delivery. ``search_media`` still enforces the
    confidence and ambiguity rules, so only high-confidence candidates are
    linked automatically; everything else stays in review state, and matcher
    failures are recorded as errors instead of silently remaining pending.
    """
    if not media_ids:
        return {}
    client = TmdbClient()
    if not client.configured:
        logger.warning("TMDB 未配置，入库作品未自动匹配 media_ids=%s", sorted(media_ids))
        return {}
    results: dict[int, str] = {}
    with connect(db_path) as db:
        kinds = {
            int(row["id"]): (
                str(row["resource_kind"]),
                int(row["is_bundle"] or 0),
                int(row["is_metadata"] or 0),
            )
            for row in db.execute(
                "SELECT id, resource_kind, is_bundle, is_metadata FROM media_items WHERE id IN (%s)" % ",".join("?" * len(media_ids)),
                sorted(media_ids),
            )
        }
    for media_id in sorted(media_ids):
        # 人物条目不是 TMDB 影视作品：不参与匹配，也不记录“匹配错误”。
        if (kinds.get(media_id) or ("media", 0, 0))[0] == "person":
            results[media_id] = "skipped_person"
            continue
        # 整个系列打成一个分享时拆不出成员，按单片匹配只会错绑其中一部。
        if (kinds.get(media_id) or ("media", 0, 0))[1]:
            results[media_id] = "skipped_bundle"
            continue
        # 纯海报/NFO/字幕/歌词包没有可匹配的影视内容，直接跳过。
        if (kinds.get(media_id) or ("media", 0, 0))[2]:
            results[media_id] = "skipped_metadata"
            continue
        try:
            result = search_media(
                media_id,
                auto_link=True,
                # Recognition must not probe or remove 115 sources. Link
                # validity belongs to the separate low-frequency audit.
                check_share=False,
                db_path=db_path,
                client=client,
            )
            results[media_id] = str(result.get("status") or "unknown")
        except Exception as exc:
            # Keep delivery processing resilient to a matcher failure, but
            # never fail silently: record and log the reason so the error is
            # visible and the media can be retried instead of lingering as a
            # pending item without a poster.
            logger.exception("TMDB 自动匹配失败 media_id=%s", media_id)
            try:
                save_candidates(media_id, [], "error", str(exc), db_path)
            except Exception:
                logger.exception("记录匹配错误失败 media_id=%s", media_id)
            results[media_id] = "error"
    return results


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _event_id() -> str:
    return f"ing_{uuid.uuid4().hex}"


def _text(body: dict[str, Any]) -> str:
    message = body.get("message")
    if isinstance(message, str):
        return message.strip()
    if isinstance(message, dict):
        for key in ("text", "caption"):
            if isinstance(message.get(key), str) and message[key].strip():
                return message[key].strip()
    for key in ("text", "caption"):
        if isinstance(body.get(key), str) and body[key].strip():
            return body[key].strip()
    raise IngestionError("消息必须包含 message.text 或 message.caption。")


def _source_info(body: dict[str, Any]) -> dict[str, str | None]:
    source = body.get("source") if isinstance(body.get("source"), dict) else {}
    return {key: str(source[key]) if source.get(key) is not None else None for key in (
        "service", "channel_id", "channel_name", "channel_username", "message_id", "message_url", "published_at",
    )}


def _refresh_channel_avatar(ingestion_id: str, source: dict[str, str | None], db_path=None) -> None:
    username = normalize_channel_username(source.get("channel_username"))
    if not username:
        return
    with connect(db_path) as db:
        cached = db.execute(
            """SELECT channel_avatar_url FROM ingestion_events
               WHERE channel_username = ? AND channel_avatar_url IS NOT NULL AND channel_avatar_url != ''
               ORDER BY received_at DESC LIMIT 1""",
            (username,),
        ).fetchone()
    cached_path = cache_channel_avatar(username)
    avatar_url = f"/api/channel-avatar/{username}" if cached_path else (cached["channel_avatar_url"] if cached else fetch_public_channel_avatar(username))
    if avatar_url:
        with connect(db_path) as db:
            # 只补还没有这个头像地址的记录；否则每条新消息都会把该频道的全部历史记录重写一遍。
            db.execute(
                "UPDATE ingestion_events SET channel_avatar_url = ? WHERE channel_username = ?"
                " AND (channel_avatar_url IS NULL OR channel_avatar_url != ?)",
                (avatar_url, username, avatar_url),
            )


def _older_than(timestamp: str | None, seconds: float) -> bool:
    try:
        moment = datetime.fromisoformat(str(timestamp))
    except (TypeError, ValueError):
        return True
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - moment).total_seconds() >= seconds


def _is_active(ingestion_id: str) -> bool:
    with _ACTIVE_LOCK:
        return ingestion_id in _ACTIVE_EVENTS


def receive(
    body: dict[str, Any],
    db_path=None,
    *,
    background: bool = True,
    auto_match: bool = True,
    resume_queued: bool = False,
) -> dict[str, Any]:
    """接收一条消息；``background=False`` 时在调用线程里同步处理完再返回。

    Webhook 用默认的后台线程模式立刻返回 202；批量导入（`import-telegram`）用
    同步模式，这样调用方能用自己的线程池限制并发，而不是每条消息开一个线程。

    ``auto_match=False`` 跳过 TMDB 自动匹配，作品保持待匹配，导入结束后可以批量
    跑 `app.py match`，避免大批量导入时每条消息都打一次 TMDB。

    同一 ``event_id`` 重复送达时只回放已有状态。例外是停在 ``queued`` 的半截记录
    （上次处理被重启或中断打断）：本进程没有线程在处理它、且已超过接管时限时接着
    处理；``resume_queued=True``（批量导入重跑）不等时限，并用本次送来的内容刷新记录。
    """
    if not isinstance(body, dict):
        raise IngestionError("请求必须是 JSON 对象。")
    event_id = str(body.get("event_id") or "").strip()
    if not event_id or len(event_id) > 200:
        raise IngestionError("event_id 必须是 1 至 200 个字符。")
    text = _text(body)
    if len(text) > 512 * 1024:
        raise IngestionError("原始消息不能超过 512 KB。")
    source = _source_info(body)
    service = source["service"] or "unknown"
    # The API initializes the schema at startup, but receive() is also used
    # directly by importers and tests; ensure_db serializes the one-time setup.
    ensure_db(db_path)
    ingestion_id = _event_id()
    resumed = False
    with connect(db_path) as db:
        cursor = db.execute(
            """INSERT INTO ingestion_events
            (id,event_id,service,channel_id,channel_name,channel_username,message_id,message_url,published_at,raw_text,raw_json,status,received_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,'queued',?)
            ON CONFLICT(service, event_id) DO NOTHING""",
            (ingestion_id, event_id, service, source["channel_id"], source["channel_name"], source["channel_username"], source["message_id"], source["message_url"], source["published_at"], text, json.dumps(body, ensure_ascii=False), _now()),
        )
        if cursor.rowcount == 0:
            existing = db.execute(
                "SELECT id,status,received_at,raw_text FROM ingestion_events WHERE service=? AND event_id=?",
                (service, event_id),
            ).fetchone()
            if not existing:
                raise sqlite3.IntegrityError("ingestion event was ignored but could not be read")
            orphaned = (
                existing["status"] == "queued"
                and not _is_active(existing["id"])
                and (resume_queued or _older_than(existing["received_at"], QUEUED_RECOVERY_AGE_SECONDS))
            )
            if not orphaned:
                return {"accepted": True, "id": existing["id"], "event_id": event_id, "status": existing["status"], "duplicate": True}
            ingestion_id = existing["id"]
            resumed = True
            if resume_queued:
                db.execute(
                    """UPDATE ingestion_events SET channel_id=?, channel_name=?, channel_username=?, message_id=?,
                       message_url=?, published_at=?, raw_text=?, raw_json=? WHERE id=?""",
                    (source["channel_id"], source["channel_name"], source["channel_username"], source["message_id"],
                     source["message_url"], source["published_at"], text, json.dumps(body, ensure_ascii=False), ingestion_id),
                )
            else:
                text = existing["raw_text"]
    if background:
        thread = threading.Thread(target=process, args=(ingestion_id, text, db_path), kwargs={"auto_match": auto_match}, daemon=True)
        thread.start()
        return {"accepted": True, "id": ingestion_id, "event_id": event_id, "status": "queued", "duplicate": resumed}
    process(ingestion_id, text, db_path, auto_match=auto_match)
    with connect(db_path) as db:
        row = db.execute("SELECT status FROM ingestion_events WHERE id=?", (ingestion_id,)).fetchone()
    return {
        "accepted": True,
        "id": ingestion_id,
        "event_id": event_id,
        "status": str(row["status"]) if row else "queued",
        "duplicate": resumed,
    }


def _validation_error(exc: Exception) -> tuple[str, bool]:
    """Return a user-safe reason and whether the failure is terminal."""
    if isinstance(exc, Share115Error):
        terminal = (not exc.risk_control) and (
            bool(exc.terminal) or exc.errno in {4100008, 4100009, 4100010, 4100012} or "HTTP 404" in str(exc)
        )
        return str(exc)[:300], terminal
    if isinstance(exc, Share123Error):
        return str(exc)[:300], exc.terminal
    if isinstance(exc, ShareGuangyaError):
        return str(exc)[:300], exc.terminal
    return str(exc)[:300], False


def _validate_source(source) -> tuple[str, str | None, bool]:
    """Return state, reason and whether the attempt counts toward the retry cap."""
    if source.source_type == "ed2k":
        return "valid", None, False
    try:
        if source.provider == "115":
            Share115Client().probe_share(source.url)
        elif source.provider == "123":
            Share123Client().probe_share(source.url)
        elif source.provider == "guangya":
            ShareGuangyaClient().probe_share(source.url)
        return "valid", None, True
    except Exception as exc:
        reason, terminal = _validation_error(exc)
        # A local gate refusal never reached the network and proves nothing
        # about the link, so it must not consume the retry budget.
        return ("invalid" if terminal else "pending"), reason, not getattr(exc, "gate_blocked", False)


def _set_event_status(ingestion_id: str, status: str, media_ids: set[int], error: str | None, db_path=None) -> None:
    with connect(db_path) as db:
        db.execute(
            "UPDATE ingestion_events SET status=?, media_ids_json=?, error=?, processed_at=? WHERE id=?",
            (status, json.dumps(sorted(media_ids)), error, _now(), ingestion_id),
        )


def _event_media_ids(ingestion_id: str, db_path=None) -> set[int]:
    with connect(db_path) as db:
        return {
            int(row["media_id"]) for row in db.execute(
                "SELECT media_id FROM ingestion_links WHERE ingestion_id=? AND media_id IS NOT NULL", (ingestion_id,),
            )
        }


def _finalize_event_status(ingestion_id: str, media_ids: set[int], db_path=None) -> str:
    """按该事件全部链接的最新状态定事件状态，而不是只看本次重跑涉及的那几条。

    重试通常只带上次没通过的链接；如果只看这一轮，早先已入库的链接会被忽略，
    “部分成功”的事件会被标成失败。
    """
    with connect(db_path) as db:
        counts = db.execute(
            """SELECT SUM(status='pending_validation') AS pending, SUM(status='inserted') AS inserted,
                      SUM(status='duplicate') AS duplicate, SUM(status='error') AS errors,
                      SUM(status='invalid') AS invalid
               FROM ingestion_links WHERE ingestion_id=?""",
            (ingestion_id,),
        ).fetchone()

        def reason(link_status: str) -> str | None:
            row = db.execute(
                "SELECT COALESCE(validation_error, error) AS reason FROM ingestion_links"
                " WHERE ingestion_id=? AND status=? ORDER BY id LIMIT 1",
                (ingestion_id, link_status),
            ).fetchone()
            return row["reason"] if row else None

        if counts["pending"]:
            status, error = "pending_validation", reason("pending_validation") or "暂时无法确认链接状态。"
        elif counts["invalid"]:
            status = "imported" if (counts["inserted"] or counts["duplicate"]) else "failed"
            error = reason("invalid") or "链接无效或访问密码错误。"
        elif counts["errors"]:
            status, error = "failed", reason("error")
        elif counts["inserted"]:
            status, error = "imported", None
        elif counts["duplicate"]:
            status, error = "duplicate", None
        else:
            status, error = "failed", "链接暂未通过校验。"
    _set_event_status(ingestion_id, status, media_ids, error, db_path)
    return status


def _retry_delay(attempts: int) -> int:
    return min(3600, 30 * (2 ** min(max(attempts - 1, 0), 6)))


def _retry_at(delay: float) -> str:
    return datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() + delay, timezone.utc).isoformat(timespec="seconds")


def _validate_and_import(
    ingestion_id: str, text: str, sources, db_path=None, *, auto_match: bool = True,
    trusted_keys: frozenset[str] = frozenset(),
) -> None:
    """Run one event's validation unless another thread already owns it.

    The retry worker can see an event's freshly created ``pending_validation``
    links while the first probe is still running. Without this guard the second
    run imports the same sources again and downgrades them to ``duplicate``.
    """
    with _PROCESSING_LOCK:
        busy = ingestion_id in _PROCESSING_EVENTS
        if not busy:
            _PROCESSING_EVENTS.add(ingestion_id)
    if busy:
        return
    try:
        _run_validation_and_import(ingestion_id, text, sources, db_path, auto_match=auto_match, trusted_keys=trusted_keys)
    finally:
        with _PROCESSING_LOCK:
            _PROCESSING_EVENTS.discard(ingestion_id)


def _run_validation_and_import(
    ingestion_id: str, text: str, sources, db_path=None, *, auto_match: bool = True,
    trusted_keys: frozenset[str] = frozenset(),
) -> None:
    """Validate extracted cloud shares, then import only the confirmed ones.

    ``trusted_keys`` 是此前已校验并入库的来源：重新处理时只刷新解析字段，不再访问网盘。
    """
    with connect(db_path) as db:
        for source in sources:
            db.execute(
                """
                INSERT INTO ingestion_links(ingestion_id,source_key,provider,source_type,url,status,media_id)
                -- 来源若是重复投稿（同一 URL 之前已入库），这里先把已登记的作品带上，
                -- 否则入库记录只显示「未知作品」，看不出这条消息入到了哪一部。
                VALUES(?,?,?,?,?,'pending_validation',
                       (SELECT media_id FROM source_records WHERE source_key=?))
                ON CONFLICT(ingestion_id, source_key) DO UPDATE SET
                    provider=excluded.provider, source_type=excluded.source_type, url=excluded.url,
                    media_id=COALESCE(ingestion_links.media_id, excluded.media_id)
                """,
                (ingestion_id, source.source_key, source.provider, source.source_type, source.url, source.source_key),
            )

    valid_sources = []
    for source in sources:
        if source.source_key in trusted_keys:
            valid_sources.append(source)
            continue
        state, reason, count_attempt = _validate_source(source)
        with connect(db_path) as db:
            if state == "valid":
                valid_sources.append(source)
                db.execute(
                    "UPDATE ingestion_links SET status='validated', validation_error=NULL, next_retry_at=NULL WHERE ingestion_id=? AND source_key=?",
                    (ingestion_id, source.source_key),
                )
            elif state == "invalid":
                db.execute(
                    "UPDATE ingestion_links SET status='invalid', validation_error=?, error=? WHERE ingestion_id=? AND source_key=?",
                    (reason, reason, ingestion_id, source.source_key),
                )
            else:
                row = db.execute(
                    "SELECT validation_attempts FROM ingestion_links WHERE ingestion_id=? AND source_key=?",
                    (ingestion_id, source.source_key),
                ).fetchone()
                attempts = int(row["validation_attempts"] or 0) if row else 0
                if count_attempt:
                    attempts += 1
                if count_attempt and attempts >= VALIDATION_MAX_ATTEMPTS:
                    # Unrecognised transient failures must not retry forever;
                    # keep the record so a manual re-check can still revive it.
                    note = f"{reason}（连续 {attempts} 次校验未通过，已停止自动重试，请人工检查）"
                    db.execute(
                        "UPDATE ingestion_links SET status='error', validation_attempts=?, validation_error=?, error=? WHERE ingestion_id=? AND source_key=?",
                        (attempts, note, note, ingestion_id, source.source_key),
                    )
                    continue
                # Access is locally restricted: back off slowly without
                # consuming the retry budget.
                delay = _retry_delay(attempts) if count_attempt else 3600
                db.execute(
                    "UPDATE ingestion_links SET status='pending_validation', validation_attempts=?, next_retry_at=?, validation_error=?, error=? WHERE ingestion_id=? AND source_key=?",
                    (attempts, _retry_at(delay), reason, reason, ingestion_id, source.source_key),
                )

    if valid_sources:
        result = import_content(
            text,
            f"webhook:{ingestion_id}.txt",
            kind="mixed",
            db_path=db_path,
            parsed_sources=valid_sources,
        )
        inserted_keys = set(result.get("inserted_source_keys") or ())
        duplicate_keys = set(result.get("duplicate_source_keys") or ())
        error_reasons = result.get("error_source_errors") or {}
        with connect(db_path) as db:
            for source in valid_sources:
                row = db.execute(
                    "SELECT id, media_id, import_id FROM source_records WHERE source_key=?",
                    (source.source_key,),
                ).fetchone()
                media_id = int(row["media_id"]) if row else None
                if row and source.source_type != "ed2k" and source.source_key not in trusted_keys:
                    db.execute("UPDATE source_records SET availability_status='available', last_checked_at=?, last_check_error=NULL WHERE id=?", (_now(), row["id"]))
                status = "inserted" if source.source_key in inserted_keys else "duplicate" if source.source_key in duplicate_keys else "error"
                if status == "duplicate" and row and db.execute(
                    "SELECT 1 FROM imports WHERE id=? AND source_name=?",
                    (row["import_id"], f"webhook:{ingestion_id}.txt"),
                ).fetchone():
                    # This event stores the source itself, so a re-run of the
                    # same event must not downgrade its own successful import.
                    status = "inserted"
                error = (error_reasons.get(source.source_key) or "写入作品库时出错。") if status == "error" else None
                db.execute(
                    "UPDATE ingestion_links SET status=?,"
                    " media_id=COALESCE(?, (SELECT media_id FROM source_records WHERE source_key=?)),"
                    " error=?, validation_error=NULL WHERE ingestion_id=? AND source_key=?",
                    (status, media_id, source.source_key, error, ingestion_id, source.source_key),
                )

    # A retry may only contain the links that were pending; retain media IDs
    # from sources that were already validated by an earlier attempt.
    media_ids = _event_media_ids(ingestion_id, db_path)

    try:
        # Bare episode suffixes (「凡人修仙传173」) are common on this channel.
        # Normalize only the rows from this event, using the already matched
        # base title as context; this keeps future episodes out of the queue.
        from .retitle import normalize_episode_suffix_titles

        normalize_episode_suffix_titles(apply=True, media_ids=media_ids, db_path=db_path)
    except Exception:
        logger.exception("episode suffix normalization failed ingestion_id=%s", ingestion_id)

    _finalize_event_status(ingestion_id, media_ids, db_path)

    if media_ids and auto_match:
        _auto_match_media(media_ids, db_path)


def process(ingestion_id: str, text: str, db_path=None, *, auto_match: bool = True) -> None:
    with _ACTIVE_LOCK:
        if ingestion_id in _ACTIVE_EVENTS:
            return
        _ACTIVE_EVENTS.add(ingestion_id)
    try:
        _process_event(ingestion_id, text, db_path, auto_match=auto_match)
    except Exception as exc:
        with connect(db_path) as db:
            db.execute("UPDATE ingestion_events SET status='failed', error=?, processed_at=? WHERE id=?", (str(exc)[:500], _now(), ingestion_id))
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE_EVENTS.discard(ingestion_id)


def _process_event(ingestion_id: str, text: str, db_path=None, *, auto_match: bool = True) -> None:
    with connect(db_path) as db:
        event_source_row = db.execute(
            "SELECT service, channel_id, channel_name, channel_username, message_id, message_url, published_at FROM ingestion_events WHERE id = ?",
            (ingestion_id,),
        ).fetchone()
        known_links = db.execute(
            """SELECT l.source_key, l.status,
                      EXISTS(SELECT 1 FROM source_records s WHERE s.source_key = l.source_key) AS stored
               FROM ingestion_links l WHERE l.ingestion_id = ?""",
            (ingestion_id,),
        ).fetchall()
    event_source = dict(event_source_row) if event_source_row else {}
    person_context = _lsp115_person_context(text, event_source)
    expanded_text = expand_resource_pages(text, inherited_heading=person_context)
    kind = detect_source_kind(expanded_text)
    sources = list(iter_sources(expanded_text, kind, person_context=person_context, **_channel_parse_kwargs(event_source)))
    if not sources:
        # 资源页抓取失败时原文里就没有来源；写明原因，之后“重新识别”可以补回来。
        reason = (
            "资源页暂时无法访问，可稍后重新识别。"
            if getattr(expanded_text, "failed_urls", None)
            else "未提取到支持的 115、123、光鸭或 ED2K 资源。"
        )
        with connect(db_path) as db:
            db.execute("UPDATE ingestion_events SET status='ignored', error=?, processed_at=? WHERE id=?", (reason, _now(), ingestion_id))
        return
    # 重新处理已有明细的事件时：已判定失效的链接不再探测（要重验请用单条“重试”），
    # 已入库且来源仍在的链接不再访问网盘，只刷新解析结果。
    dead_keys = {row["source_key"] for row in known_links if row["status"] == "invalid"}
    trusted_keys = frozenset(
        row["source_key"] for row in known_links if row["status"] in ("inserted", "duplicate") and row["stored"]
    )
    live_sources = [source for source in sources if source.source_key not in dead_keys]
    if live_sources:
        _validate_and_import(ingestion_id, expanded_text, live_sources, db_path, auto_match=auto_match, trusted_keys=trusted_keys)
    else:
        _finalize_event_status(ingestion_id, _event_media_ids(ingestion_id, db_path), db_path)
    # Do this after the import transaction is committed. A webhook should
    # acknowledge and retain its resources even if TMDB is unavailable;
    # successful matches are linked automatically by search_media.
    _refresh_channel_avatar(ingestion_id, event_source, db_path)


UNREPRODUCIBLE_LINK_REASON = "无法从原始消息重新提取该链接（资源页暂时不可访问或解析规则已变化）。"


def _defer_unreproducible_links(ingestion_id: str, source_keys: set[str], db_path=None) -> None:
    """待校验链接这一轮没能从原文重新解析出来：计一次尝试并退避。

    否则它永远处于“到期”状态：每个周期都重抓资源页、次数不涨、到不了上限，
    还一直占着最靠前的重试名额。
    """
    with connect(db_path) as db:
        for source_key in source_keys:
            row = db.execute(
                "SELECT validation_attempts FROM ingestion_links WHERE ingestion_id=? AND source_key=?",
                (ingestion_id, source_key),
            ).fetchone()
            attempts = (int(row["validation_attempts"] or 0) if row else 0) + 1
            if attempts >= VALIDATION_MAX_ATTEMPTS:
                note = f"{UNREPRODUCIBLE_LINK_REASON}（连续 {attempts} 次未能处理，已停止自动重试，请人工检查）"
                db.execute(
                    "UPDATE ingestion_links SET status='error', validation_attempts=?, validation_error=?, error=? WHERE ingestion_id=? AND source_key=?",
                    (attempts, note, note, ingestion_id, source_key),
                )
            else:
                db.execute(
                    "UPDATE ingestion_links SET status='pending_validation', validation_attempts=?, next_retry_at=?, validation_error=?, error=? WHERE ingestion_id=? AND source_key=?",
                    (attempts, _retry_at(_retry_delay(attempts)), UNREPRODUCIBLE_LINK_REASON, UNREPRODUCIBLE_LINK_REASON, ingestion_id, source_key),
                )


def retry_pending_validations(limit: int = 100, db_path=None) -> dict[str, int]:
    """Resume due validation links; state is durable across process restarts.

    ``validated`` 是“已校验、还没写入作品库”的中间态，进程在这一步被打断就会留下它，
    这里和待校验链接一起接着处理。
    """
    bounded = min(max(int(limit), 1), 250)
    with connect(db_path) as db:
        due = db.execute(
            """
            SELECT e.id
            FROM ingestion_events e JOIN ingestion_links l ON l.ingestion_id=e.id
            WHERE l.status IN ('pending_validation', 'validated')
              AND (l.next_retry_at IS NULL OR l.next_retry_at <= ?)
            GROUP BY e.id ORDER BY e.received_at
            """,
            (_now(),),
        ).fetchall()
    # 正在处理中的事件先排除，再截取名额：否则它们每个周期都占着前排，后面的永远轮不到。
    with _PROCESSING_LOCK:
        busy = set(_PROCESSING_EVENTS)
    with _ACTIVE_LOCK:
        busy |= _ACTIVE_EVENTS
    event_ids = [row["id"] for row in due if row["id"] not in busy][:bounded]
    queued = 0
    for event_id in event_ids:
        with connect(db_path) as db:
            row = db.execute(
                "SELECT id, raw_text, channel_name, channel_username, message_url FROM ingestion_events WHERE id=?",
                (event_id,),
            ).fetchone()
            pending_keys = {
                item["source_key"] for item in db.execute(
                    "SELECT source_key FROM ingestion_links WHERE ingestion_id=? AND status IN ('pending_validation', 'validated')",
                    (event_id,),
                ).fetchall()
            }
        if not row:
            continue
        event_source = dict(row)
        person_context = _lsp115_person_context(row["raw_text"], event_source)
        expanded = expand_resource_pages(row["raw_text"], inherited_heading=person_context)
        sources = list(iter_sources(expanded, detect_source_kind(expanded), person_context=person_context, **_channel_parse_kwargs(event_source)))
        sources = [source for source in sources if source.source_key in pending_keys]
        missing = pending_keys - {source.source_key for source in sources}
        if missing:
            _defer_unreproducible_links(event_id, missing, db_path)
        if sources:
            threading.Thread(target=_validate_and_import, args=(event_id, expanded, sources, db_path), daemon=True).start()
            queued += 1
        elif missing:
            _finalize_event_status(event_id, _event_media_ids(event_id, db_path), db_path)
    return {"queued": queued}


def recover_queued_events(limit: int = 100, db_path=None, *, min_age_seconds: float = QUEUED_RECOVERY_AGE_SECONDS) -> dict[str, int]:
    """接管停在 ``queued`` 的事件。

    处理线程是进程内的守护线程：进程在处理完之前重启，事件就永远停在 queued，
    而发送方按同一 event_id 重投又只会被当作重复。这里把超过时限仍没处理完、
    且本进程没有线程在处理的事件重新送进处理流程。
    """
    bounded = min(max(int(limit), 1), 250)
    cutoff = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() - min_age_seconds, timezone.utc).isoformat(timespec="seconds")
    with connect(db_path) as db:
        rows = db.execute(
            "SELECT id, raw_text FROM ingestion_events WHERE status='queued' AND received_at <= ? ORDER BY received_at LIMIT ?",
            (cutoff, bounded),
        ).fetchall()
    queued = 0
    for row in rows:
        if _is_active(row["id"]):
            continue
        threading.Thread(target=process, args=(row["id"], row["raw_text"], db_path), daemon=True).start()
        queued += 1
    return {"queued": queued}


def start_validation_worker(db_path=None, interval: float = 30.0) -> None:
    """Start one lightweight retry loop per database, if the server is running."""
    key = str(db_path or "default")
    with _WORKER_LOCK:
        if key in _WORKERS:
            return
        _WORKERS.add(key)

    def worker() -> None:
        while True:
            for task in (recover_queued_events, retry_pending_validations):
                try:
                    task(100, db_path)
                except Exception:
                    logger.exception("入库后台任务失败 task=%s", task.__name__)
            threading.Event().wait(max(5.0, interval))

    threading.Thread(target=worker, name="panbox-validation-worker", daemon=True).start()


def get_event(ingestion_id: str, db_path=None) -> dict[str, Any] | None:
    with connect(db_path) as db:
        event = db.execute("SELECT * FROM ingestion_events WHERE id=?", (ingestion_id,)).fetchone()
        if not event:
            return None
        links = db.execute("SELECT * FROM ingestion_links WHERE ingestion_id=? ORDER BY id", (ingestion_id,)).fetchall()
    result = dict(event)
    result["raw_json"] = json.loads(result["raw_json"]) if result.get("raw_json") else None
    result["media_ids"] = json.loads(result.pop("media_ids_json") or "[]")
    result["links"] = [dict(link) for link in links]
    return result


def reprocess_ignored(limit: int = 100, db_path=None) -> dict[str, int]:
    """Retry ignored or orphaned ingestion events with the current recognizer.

    “孤立”指链接显示已处理、却没有挂到任何作品上；明确失效、出错或仍在排队校验的
    链接各有自己的重试入口，不算在内。按最久没处理过的排在前面，反复点击会轮到
    后面的记录，而不是每次都是同一批。
    """
    bounded = min(max(int(limit), 1), 250)
    with connect(db_path) as db:
        rows = db.execute(
            """
            SELECT id, raw_text
            FROM ingestion_events AS e
            WHERE e.status = 'ignored'
               OR EXISTS (
                   SELECT 1 FROM ingestion_links AS l
                   WHERE l.ingestion_id = e.id AND l.media_id IS NULL
                     AND l.status NOT IN ('invalid', 'error', 'pending_validation')
               )
            ORDER BY COALESCE(e.processed_at, e.received_at), e.received_at
            LIMIT ?
            """,
            (bounded,),
        ).fetchall()
    rows = [row for row in rows if not _is_active(row["id"])]
    for row in rows:
        threading.Thread(target=process, args=(row["id"], row["raw_text"], db_path), daemon=True).start()
    return {"queued": len(rows)}


RETRYABLE_LINK_STATUSES = ("invalid", "error", "pending_validation")


def retry_ingestion_event(ingestion_id: str, db_path=None) -> dict[str, Any]:
    """Re-validate and import one event's unsuccessful links.

    Links already imported keep their state and are never probed again.
    ``invalid``/``error`` links get a fresh validation budget because an
    explicit retry is a human decision to try again.
    """
    with connect(db_path) as db:
        row = db.execute(
            "SELECT raw_text, channel_name, channel_username, message_url FROM ingestion_events WHERE id=?",
            (ingestion_id,),
        ).fetchone()
        if not row:
            raise ValueError("入库记录不存在。")
        placeholders = ",".join("?" * len(RETRYABLE_LINK_STATUSES))
        target_keys = {
            item["source_key"] for item in db.execute(
                f"SELECT source_key FROM ingestion_links WHERE ingestion_id=? AND status IN ({placeholders})",
                (ingestion_id, *RETRYABLE_LINK_STATUSES),
            ).fetchall()
        }
        if target_keys:
            db.execute(
                f"UPDATE ingestion_links SET status='pending_validation', validation_attempts=0,"
                f" next_retry_at=NULL, validation_error=NULL, error=NULL"
                f" WHERE ingestion_id=? AND status IN ({placeholders})",
                (ingestion_id, *RETRYABLE_LINK_STATUSES),
            )
    if not target_keys:
        return {"queued": 0}
    person_context = _lsp115_person_context(row["raw_text"], dict(row))
    expanded = expand_resource_pages(row["raw_text"], inherited_heading=person_context)
    sources = [
        source for source in iter_sources(expanded, detect_source_kind(expanded), person_context=person_context, **_channel_parse_kwargs(dict(row)))
        if source.source_key in target_keys
    ]
    if sources:
        threading.Thread(target=_validate_and_import, args=(ingestion_id, expanded, sources, db_path), daemon=True).start()
    return {"queued": len(sources)}


def retry_failed_ingestions(limit: int = 100, db_path=None) -> dict[str, int]:
    """Bulk re-validate failed events, retrying only their unsuccessful links."""
    bounded = min(max(int(limit), 1), 250)
    with connect(db_path) as db:
        rows = db.execute(
            "SELECT id FROM ingestion_events WHERE status='failed' ORDER BY received_at DESC LIMIT ?",
            (bounded,),
        ).fetchall()
    events = 0
    links = 0
    for row in rows:
        result = retry_ingestion_event(row["id"], db_path)
        if result["queued"]:
            events += 1
            links += result["queued"]
    return {"queued": events, "links": links}
