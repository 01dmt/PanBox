from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import uuid
import os
import queue
import time
import fcntl
import hashlib
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from .importers import detect_source_kind, iter_sources
from .repository import import_content, save_candidates
from .resource_metadata import clean_person_name, redact
from .resource_pages import PageProgress, expand_resource_pages, supported_page_urls
from .schema import connect, ensure_initialized, resolve_db_path
from .share115 import Share115Client, Share115Error
from .share123 import Share123Client, Share123Error
from .share_guangya import ShareGuangyaClient, ShareGuangyaError
from .tmdb import TmdbClient, search_media
from .telegram_avatar import cache_channel_avatar, fetch_public_channel_avatar, normalize_channel_username


class IngestionError(ValueError):
    pass


logger = logging.getLogger(__name__)


_WORKER_LOCK = threading.Lock()
_WORKERS: dict[str, "IngestionTaskQueue"] = {}
_PROCESSING_LOCK = threading.Lock()
_PROCESSING_EVENTS: set[str] = set()
_PERSON_RESOURCE_CHANNEL_USERNAME = "lsp115"
_PERSON_RESOURCE_CHANNEL_NAME = "115网盘资源分享频道"
_PERSON_LABEL_MARKERS = "🎂🏠📚🔖🤖🔍✈️📎🍿🍄"
# Retryable validation failures back off to one hour; after ~7 days of real
# attempts the link stops auto-retrying and stays inspectable as `error`.
VALIDATION_MAX_ATTEMPTS = 168


@contextmanager
def _event_lock(ingestion_id: str, db_path=None):
    """Nonblocking cross-process ownership of an event; the OS releases it on exit."""
    key = hashlib.sha256(ingestion_id.encode()).hexdigest()
    lock_dir = os.path.join(str(resolve_db_path(db_path).parent), ".ingestion-locks")
    os.makedirs(lock_dir, mode=0o700, exist_ok=True)
    # Lock striping bounds the number of files while preserving shared-volume
    # coordination between the server container and import processes.
    with open(os.path.join(lock_dir, key[:2]), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


class QueueFullError(RuntimeError):
    """Raised when accepting another background ingestion would exceed bounds."""


class IngestionTaskQueue:
    """Small durable-aware queue with fixed workers and bounded admission.

    The event and link rows are persisted before a task is submitted.  If the
    process stops, the next startup's retry scan finds queued/pending rows and
    resubmits them; no unbounded daemon thread is created per webhook.
    """

    def __init__(self, db_path=None, *, workers: int | None = None, max_pending: int | None = None):
        self.db_path = db_path
        self.worker_count = max(1, int(workers or os.getenv("MEDIA_INGESTION_WORKERS", "4")))
        capacity = int(max_pending or os.getenv("MEDIA_INGESTION_QUEUE_SIZE", "64"))
        self.max_pending = max(self.worker_count, capacity)
        self._queue: queue.Queue[tuple[str | None, Any, tuple, dict]] = queue.Queue(maxsize=self.max_pending)
        self._stop = threading.Event()
        self._accepting = True
        self._active = 0
        self._task_keys: set[str] = set()
        self._lock = threading.Lock()
        self._metrics = {"accepted": 0, "deduplicated": 0, "completed": 0,
                         "failed": 0, "rejected": 0}
        # These are a fixed, bounded set of daemon workers rather than one
        # daemon per request.  The FastAPI lifespan still performs an explicit
        # graceful shutdown; daemon mode also keeps direct library/test users
        # from being held hostage when they never create an app lifespan.
        self._threads = [threading.Thread(target=self._run, name=f"panbox-ingestion-{i}", daemon=True)
                         for i in range(self.worker_count)]
        for thread in self._threads:
            thread.start()

    def _run(self):
        while not self._stop.is_set() or not self._queue.empty():
            try:
                task_key, fn, args, kwargs = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            with self._lock:
                self._active += 1
            try:
                fn(*args, **kwargs)
            except Exception:
                with self._lock:
                    self._metrics["failed"] += 1
                logger.exception("后台入库任务失败 task=%s", getattr(fn, "__name__", "unknown"))
            else:
                with self._lock:
                    self._metrics["completed"] += 1
            finally:
                with self._lock:
                    self._active -= 1
                    if task_key:
                        self._task_keys.discard(task_key)
                self._queue.task_done()

    def submit(self, fn, *args, task_key: str | None = None, **kwargs) -> bool:
        with self._lock:
            if not self._accepting:
                self._metrics["rejected"] += 1
                raise QueueFullError("后台入库队列正在关闭，请稍后重试。")
            if task_key and task_key in self._task_keys:
                # A retry scan can overlap a slow validation task. Treat the
                # second admission as an idempotent no-op rather than placing
                # the same event in the bounded queue again.
                self._metrics["deduplicated"] += 1
                return False
            if task_key:
                self._task_keys.add(task_key)
            # Keep admission and the accepting-state check atomic with respect
            # to shutdown.  Otherwise shutdown could flip _accepting after
            # the check but before put_nowait(), leaving work stranded in a
            # queue whose workers are already being joined.
            try:
                self._queue.put_nowait((task_key, fn, args, kwargs))
            except queue.Full as exc:
                if task_key:
                    self._task_keys.discard(task_key)
                self._metrics["rejected"] += 1
                raise QueueFullError("后台入库队列已满，请稍后重试。") from exc
            self._metrics["accepted"] += 1
        return True

    def stats(self) -> dict[str, int | bool]:
        with self._lock:
            return {"running": self._active, "pending": self._queue.qsize(),
                    "capacity": self.max_pending, "workers": self.worker_count,
                    "accepting": self._accepting, **self._metrics}

    def is_accepting(self) -> bool:
        with self._lock:
            return self._accepting

    def wait_for_stop(self, timeout: float) -> bool:
        """Return whether shutdown was requested during the wait."""
        return self._stop.wait(max(float(timeout), 0.0))

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Wait until queued and active work has drained (mainly for shutdown/tests)."""
        deadline = time.monotonic() + max(float(timeout), 0.0)
        while time.monotonic() < deadline:
            with self._lock:
                if self._active == 0 and self._queue.unfinished_tasks == 0:
                    return True
            # Do not use Event.wait here: after shutdown the event is set and
            # that would turn this into a busy loop until the timeout expires.
            time.sleep(0.02)
        with self._lock:
            return self._active == 0 and self._queue.unfinished_tasks == 0

    def shutdown(self, timeout: float = 10.0) -> None:
        with self._lock:
            self._accepting = False
        self._stop.set()
        deadline = datetime.now().timestamp() + max(float(timeout), 0.0)
        for thread in self._threads:
            remaining = max(0.0, deadline - datetime.now().timestamp())
            thread.join(remaining)


def get_task_queue(db_path=None) -> IngestionTaskQueue:
    key = str(db_path or "default")
    with _WORKER_LOCK:
        queue_instance = _WORKERS.get(key)
        if queue_instance is None:
            queue_instance = IngestionTaskQueue(db_path)
            _WORKERS[key] = queue_instance
        return queue_instance


def shutdown_task_queue(db_path=None, timeout: float = 10.0) -> None:
    key = str(db_path or "default")
    with _WORKER_LOCK:
        # Stop the scheduler first. Otherwise it can wake while the worker
        # queue is shutting down and submit a new retry into a queue that is
        # no longer accepting work.
        queue_instances = [_WORKERS.pop(key + ":scheduler", None), _WORKERS.pop(key, None)]
    for queue_instance in queue_instances:
        if queue_instance:
            queue_instance.shutdown(timeout)


def task_queue_stats(db_path=None) -> dict[str, int | bool]:
    key = str(db_path or "default")
    with _WORKER_LOCK:
        queue_instance = _WORKERS.get(key)
    return queue_instance.stats() if queue_instance else {
        "running": 0, "pending": 0, "capacity": 0, "workers": 0,
        "accepting": False, "accepted": 0, "deduplicated": 0,
        "completed": 0, "failed": 0, "rejected": 0,
    }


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


def _safe_persisted_error(value: Exception | str, limit: int = 300) -> str:
    """Keep operator-facing failure text useful without storing secrets/paths.

    Detailed exceptions remain in the structured application log. Database
    status fields are intentionally short-lived business diagnostics and must
    not become a second channel for URLs, credentials, or host paths.
    """
    text = redact(str(value or "")).strip()
    text = re.sub(r"(?i)(?:https?|file)://[^\s]+", "[外部地址]", text)
    text = re.sub(r"(?<![\w])(?:/Users/|/home/|/mnt/|/tmp/|[A-Za-z]:[\\/])[^\s]+", "[本地路径]", text)
    return text[:limit] or "处理失败，请查看服务日志。"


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
            db.execute("UPDATE ingestion_events SET channel_avatar_url = ? WHERE channel_username = ? AND channel_avatar_url IS NOT ?", (avatar_url, username, avatar_url))


def receive(body: dict[str, Any], db_path=None, *, background: bool = True, auto_match: bool = True, resume_queued: bool = False) -> dict[str, Any]:
    """接收一条消息；``background=False`` 时在调用线程里同步处理完再返回。

    Webhook 用默认的后台线程模式立刻返回 202；批量导入（`import-telegram`）用
    同步模式，这样调用方能用自己的线程池限制并发，而不是每条消息开一个线程。

    ``auto_match=False`` 跳过 TMDB 自动匹配，作品保持待匹配，导入结束后可以批量
    跑 `app.py match`，避免大批量导入时每条消息都打一次 TMDB。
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
    ingestion_id = _event_id()
    resumed = False
    with connect(db_path) as db:
        ensure_initialized(db, db_path)
        cursor = db.execute(
            """INSERT INTO ingestion_events
            (id,event_id,service,channel_id,channel_name,channel_username,message_id,message_url,published_at,raw_text,raw_json,status,received_at,auto_match)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,'queued',?,?)
            ON CONFLICT(service, event_id) DO NOTHING""",
            (ingestion_id, event_id, service, source["channel_id"], source["channel_name"], source["channel_username"], source["message_id"], source["message_url"], source["published_at"], text, json.dumps(body, ensure_ascii=False), _now(), int(auto_match)),
        )
        if cursor.rowcount == 0:
            existing = db.execute("SELECT id,status FROM ingestion_events WHERE service=? AND event_id=?", (service, event_id)).fetchone()
            if existing and not (resume_queued and existing["status"] == "queued"):
                return {"accepted": True, "id": existing["id"], "event_id": event_id, "status": existing["status"], "duplicate": True}
            if not existing:
                raise sqlite3.IntegrityError("ingestion event was ignored but could not be read")
            ingestion_id = existing["id"]
            if not auto_match:
                db.execute("UPDATE ingestion_events SET auto_match=0 WHERE id=? AND status='queued'", (ingestion_id,))
            resumed = True
    if background:
        try:
            get_task_queue(db_path).submit(
                process, ingestion_id, text, db_path,
                auto_match=auto_match, _queued_only=True, task_key=f"event:{ingestion_id}"
            )
        except QueueFullError:
            with connect(db_path) as db:
                db.execute("UPDATE ingestion_events SET error=? WHERE id=? AND status='queued'",
                           ("后台入库队列已满，请稍后重试。", ingestion_id))
            raise
        return {"accepted": True, "id": ingestion_id, "event_id": event_id, "status": "queued", "duplicate": False}
    process(ingestion_id, text, db_path, auto_match=auto_match, _queued_only=resumed)
    with connect(db_path) as db:
        row = db.execute("SELECT status FROM ingestion_events WHERE id=?", (ingestion_id,)).fetchone()
    return {
        "accepted": True,
        "id": ingestion_id,
        "event_id": event_id,
        "status": str(row["status"]) if row else "queued",
        "duplicate": False,
    }


def _retry_time(attempts: int, *, gate_blocked: bool = False) -> str:
    delay = 3600 if gate_blocked else min(3600, 30 * (2 ** min(max(attempts - 1, 0), 7)))
    return datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() + delay, timezone.utc).isoformat(timespec="seconds")


def _validation_error(exc: Exception) -> tuple[str, bool]:
    """Return a user-safe reason and whether the failure is terminal."""
    if isinstance(exc, Share115Error):
        terminal = (not exc.risk_control) and (
            bool(exc.terminal) or exc.errno in {4100008, 4100009, 4100010, 4100012} or "HTTP 404" in str(exc)
        )
        return _safe_persisted_error(exc), terminal
    if isinstance(exc, Share123Error):
        return _safe_persisted_error(exc), exc.terminal
    if isinstance(exc, ShareGuangyaError):
        return _safe_persisted_error(exc), exc.terminal
    return _safe_persisted_error(exc), False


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


def _finalize_event(ingestion_id: str, db_path=None) -> None:
    # Keep the summary and the source IDs consistent with concurrent media merges.
    with connect(db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("""SELECT status, media_id, COALESCE(validation_error, error) AS reason
                             FROM ingestion_links WHERE ingestion_id=? ORDER BY id""", (ingestion_id,)).fetchall()
        pages = db.execute("SELECT status, error FROM ingestion_pages WHERE ingestion_id=? AND status!='done'",
                           (ingestion_id,)).fetchall()
        status, media_ids, error = _event_outcome(rows, pages)
        db.execute("UPDATE ingestion_events SET status=?, media_ids_json=?, error=?, processed_at=? WHERE id=?",
                   (status, json.dumps(sorted(media_ids)), error, _now(), ingestion_id))


def _event_outcome(rows, pages):
    media_ids = {int(row["media_id"]) for row in rows if row["media_id"] is not None}
    statuses = {row["status"] for row in rows}
    if any(page["status"] == "pending" for page in pages):
        status = "pending_validation"
        error = next(page["error"] for page in pages if page["status"] == "pending")
    elif "pending_validation" in statuses or "validated" in statuses:
        status = "pending_validation"
        error = next((row["reason"] for row in rows if row["status"] == "pending_validation" and row["reason"]), None)
    elif pages:
        status, error = "failed", pages[0]["error"]
    elif not rows:
        status, error = "ignored", "未提取到支持的 115、123、光鸭或 ED2K 资源。"
    elif "error" in statuses:
        status = "failed"
        error = next((row["reason"] for row in rows if row["status"] == "error" and row["reason"]), "资源入库失败。")
    elif "inserted" in statuses or "duplicate" in statuses:
        status = "imported" if "inserted" in statuses else "duplicate"
        error = next((row["reason"] for row in rows if row["status"] == "invalid" and row["reason"]), None)
    else:
        status = "failed"
        error = next((row["reason"] for row in rows if row["reason"]), "链接暂未通过校验。")
    return status, media_ids, error


def _validate_and_import(ingestion_id: str, text: str, sources, db_path=None, *, auto_match: bool = True, _lock_held: bool = False, trusted_keys=frozenset()) -> None:
    """Run one event's validation unless another thread already owns it.

    The retry worker can see an event's freshly created ``pending_validation``
    links while the first probe is still running. Without this guard the second
    run imports the same sources again and downgrades them to ``duplicate``.
    """
    if not _lock_held:
        with _event_lock(ingestion_id, db_path) as acquired:
            if acquired:
                _validate_and_import(ingestion_id, text, sources, db_path, auto_match=auto_match, _lock_held=True, trusted_keys=trusted_keys)
        return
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


def _run_validation_and_import(ingestion_id: str, text: str, sources, db_path=None, *, auto_match: bool = True, trusted_keys=frozenset()) -> None:
    """Validate extracted cloud shares, then import only the confirmed ones."""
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
        state, reason, count_attempt = ("valid", None, False) if source.source_key in trusted_keys else _validate_source(source)
        with connect(db_path) as db:
            if state == "valid":
                valid_sources.append(source)
                db.execute(
                    "UPDATE ingestion_links SET status='validated', validation_error=NULL, next_retry_at=NULL WHERE ingestion_id=? AND source_key=?",
                    (ingestion_id, source.source_key),
                )
            elif state == "invalid":
                db.execute(
                    "UPDATE ingestion_links SET status='invalid', next_retry_at=NULL, validation_error=?, error=? WHERE ingestion_id=? AND source_key=?",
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
                        "UPDATE ingestion_links SET status='error', next_retry_at=NULL, validation_attempts=?, validation_error=?, error=? WHERE ingestion_id=? AND source_key=?",
                        (attempts, note, note, ingestion_id, source.source_key),
                    )
                    continue
                retry_at = _retry_time(attempts, gate_blocked=not count_attempt)
                db.execute(
                    "UPDATE ingestion_links SET status='pending_validation', validation_attempts=?, next_retry_at=?, validation_error=?, error=? WHERE ingestion_id=? AND source_key=?",
                    (attempts, retry_at, reason, reason, ingestion_id, source.source_key),
                )

    media_ids: set[int] = set()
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
        with connect(db_path) as db:
            for source in valid_sources:
                row = db.execute(
                    "SELECT id, media_id, import_id FROM source_records WHERE source_key=?",
                    (source.source_key,),
                ).fetchone()
                media_id = int(row["media_id"]) if row else None
                if row and source.source_type != "ed2k":
                    db.execute("UPDATE source_records SET availability_status='available', last_checked_at=?, last_check_error=NULL WHERE id=?", (_now(), row["id"]))
                if media_id:
                    media_ids.add(media_id)
                status = "inserted" if source.source_key in inserted_keys else "duplicate" if source.source_key in duplicate_keys else "error"
                if status == "duplicate" and row and db.execute(
                    "SELECT 1 FROM imports WHERE id=? AND source_name=?",
                    (row["import_id"], f"webhook:{ingestion_id}.txt"),
                ).fetchone():
                    # This event stores the source itself, so a re-run of the
                    # same event must not downgrade its own successful import.
                    status = "inserted"
                db.execute(
                    "UPDATE ingestion_links SET status=?,"
                    " media_id=COALESCE(?, (SELECT media_id FROM source_records WHERE source_key=?)),"
                    " error=?, validation_error=NULL WHERE ingestion_id=? AND source_key=?",
                    (status, media_id, source.source_key, "来源入库失败。" if status == "error" else None, ingestion_id, source.source_key),
                )

    _finish_import(ingestion_id, media_ids, auto_match, db_path)


def _finish_import(ingestion_id, media_ids, auto_match, db_path):
    # _finalize_event collects all prior IDs. Only new results need recognition.
    try:
        # Bare episode suffixes (「凡人修仙传173」) are common on this channel.
        # Normalize only the rows from this event, using the already matched
        # base title as context; this keeps future episodes out of the queue.
        from .retitle import normalize_episode_suffix_titles

        if media_ids:
            normalize_episode_suffix_titles(apply=True, media_ids=media_ids, db_path=db_path)
    except Exception:
        logger.exception("episode suffix normalization failed ingestion_id=%s", ingestion_id)

    _finalize_event(ingestion_id, db_path)

    if media_ids and auto_match:
        try:
            _auto_match_media(media_ids, db_path)
        except Exception:
            logger.warning("自动匹配未完成 ingestion_id=%s", ingestion_id)


def process(ingestion_id: str, text: str, db_path=None, *, auto_match: bool = True, _queued_only: bool = False, repair_orphans: bool = False) -> None:
    with _event_lock(ingestion_id, db_path) as acquired:
        if not acquired:
            return
        if _queued_only:
            with connect(db_path) as db:
                row = db.execute("SELECT status FROM ingestion_events WHERE id=?", (ingestion_id,)).fetchone()
            if not row or row["status"] != "queued":
                return
        _process_owned(ingestion_id, text, db_path, auto_match=auto_match, repair_orphans=repair_orphans)


def _expand_event_pages(ingestion_id, text, person_context, db_path):
    pages = {}
    with connect(db_path) as db:
        for row in db.execute("""SELECT url, depth, status, section, attempts, next_retry_at, error
                                 FROM ingestion_pages WHERE ingestion_id=? ORDER BY rowid""", (ingestion_id,)):
            values = dict(row)
            url = values.pop("url")
            pages[url] = PageProgress(**values)
    before = {url: vars(page).copy() for url, page in pages.items()}
    expanded = expand_resource_pages(text, inherited_heading=person_context, progress=pages)
    changed = [(ingestion_id, url, page.depth, page.status, page.section, page.attempts, page.next_retry_at, page.error)
               for url, page in pages.items() if before.get(url) != vars(page)]
    if changed:
        # A crash between expanding a page and registering its links must
        # replay the saved source lines, even if no page is due any more.
        with connect(db_path) as db:
            db.executemany("""
                INSERT INTO ingestion_pages(ingestion_id,url,depth,status,section,attempts,next_retry_at,error)
                VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(ingestion_id,url) DO UPDATE SET
                    status=excluded.status,section=excluded.section,attempts=excluded.attempts,
                    next_retry_at=excluded.next_retry_at,error=excluded.error""", changed)
            db.execute("UPDATE ingestion_events SET status='queued' WHERE id=?", (ingestion_id,))
    return expanded


def _process_owned(ingestion_id: str, text: str, db_path=None, *, auto_match: bool = True, repair_orphans=False) -> None:
    try:
        with connect(db_path) as db:
            row = db.execute(
                """SELECT service, channel_id, channel_name, channel_username, message_id, message_url,
                          published_at, auto_match, raw_text, status, media_ids_json FROM ingestion_events WHERE id=?""",
                (ingestion_id,),
            ).fetchone()
            if not row:
                return
            links = {r["source_key"]: r for r in db.execute(
                "SELECT source_key,status,next_retry_at,validation_attempts,media_id FROM ingestion_links WHERE ingestion_id=?",
                (ingestion_id,),
            )}
        event_source = dict(row)
        # Older interrupted Telegram exports sometimes contain only a placeholder.
        # Once links exist, the original message is authoritative.
        if links:
            text = row["raw_text"]
        person_context = _lsp115_person_context(text, event_source)
        if repair_orphans and row["status"] == "ignored":
            with connect(db_path) as db:
                db.execute("""UPDATE ingestion_pages SET status='pending', attempts=0
                              WHERE ingestion_id=? AND status='done' AND section=''""", (ingestion_id,))
        expanded = _expand_event_pages(ingestion_id, text, person_context, db_path)
        now = _now()
        due = {key for key, link in links.items()
               if link["status"] in {"validated", "pending_validation", "extracted"}
               and (not link["next_retry_at"] or link["next_retry_at"] <= now)}
        if repair_orphans:
            due.update(key for key, link in links.items()
                       if link["status"] in {"inserted", "duplicate"} and link["media_id"] is None)
        sources = {}
        for source in iter_sources(expanded, detect_source_kind(expanded), person_context=person_context,
                                   **_channel_parse_kwargs(event_source)):
            if source.source_key not in links or source.source_key in due:
                sources.setdefault(source.source_key, source)
        missing = due - sources.keys()
        if missing:
            with connect(db_path) as db:
                for key in missing:
                    link = links[key]
                    attempts = int(link["validation_attempts"] or 0) + 1
                    status = "validated" if link["status"] == "validated" else "pending_validation"
                    if attempts >= VALIDATION_MAX_ATTEMPTS:
                        status = "error"
                    reason = "无法从原始消息重新提取链接，请检查资源页或解析规则。"
                    db.execute("""UPDATE ingestion_links SET status=?, validation_attempts=?, next_retry_at=?,
                                  validation_error=?, error=? WHERE ingestion_id=? AND source_key=?""",
                               (status, attempts, _retry_time(attempts) if status != "error" else None,
                                reason, reason, ingestion_id, key))
        auto_match = auto_match and bool(row["auto_match"])
        if sources:
            trusted = frozenset(key for key in due if links[key]["status"] == "validated")
            _validate_and_import(ingestion_id, expanded, list(sources.values()), db_path,
                                 auto_match=auto_match, _lock_held=True, trusted_keys=trusted)
        else:
            # A crash may leave committed links without the event summary or
            # title normalization. Do not run matching for old, summarized IDs.
            recovered = set()
            if row["status"] in {"queued", "pending_validation"}:
                recovered = {link["media_id"] for link in links.values()
                             if link["status"] == "inserted" and link["media_id"] is not None}
                if recovered:
                    try:
                        previous = json.loads(row["media_ids_json"] or "[]")
                    except (TypeError, json.JSONDecodeError):
                        previous = []
                    if isinstance(previous, list):
                        recovered.difference_update(x for x in previous if isinstance(x, int))
            _finish_import(ingestion_id, recovered, auto_match, db_path)
    except Exception as exc:
        with connect(db_path) as db:
            db.execute("UPDATE ingestion_events SET status='failed', error=?, processed_at=? WHERE id=?", (_safe_persisted_error(exc, 500), _now(), ingestion_id))
        return
    if sources:
        try:
            _refresh_channel_avatar(ingestion_id, event_source, db_path)
        except Exception as exc:
            logger.warning("频道头像缓存失败 ingestion_id=%s error=%s", ingestion_id, type(exc).__name__)


def _retry_event(ingestion_id: str, db_path=None) -> None:
    with _event_lock(ingestion_id, db_path) as acquired:
        if not acquired:
            return
        with connect(db_path) as db:
            row = db.execute("SELECT raw_text FROM ingestion_events WHERE id=?", (ingestion_id,)).fetchone()
        if row:
            _process_owned(ingestion_id, row["raw_text"], db_path)


def retry_pending_validations(limit: int = 100, db_path=None) -> dict[str, int]:
    """Resume durable pending or validated links through the bounded queue."""
    bounded = min(max(int(limit), 1), 250)
    task_queue = get_task_queue(db_path)
    with task_queue._lock:
        busy = [key[6:] for key in task_queue._task_keys if key.startswith("event:")]
    excluded = " AND e.id NOT IN (" + ",".join("?" for _ in busy) + ")" if busy else ""
    with connect(db_path) as db:
        # Recover a pending event even if the process exited after committing
        # its last link result but before refreshing the event summary.
        now = _now()
        rows = db.execute("""
            SELECT e.id FROM ingestion_events e JOIN (
                SELECT ingestion_id FROM ingestion_links WHERE status IN ('pending_validation','validated')
                    AND (next_retry_at IS NULL OR next_retry_at <= ?)
                UNION
                SELECT ingestion_id FROM ingestion_pages WHERE status='pending'
                    AND (next_retry_at IS NULL OR next_retry_at <= ?)
                UNION
                SELECT id FROM ingestion_events p WHERE status='pending_validation'
                    AND NOT EXISTS (SELECT 1 FROM ingestion_links l WHERE l.ingestion_id=p.id
                                    AND l.status IN ('pending_validation','validated'))
                    AND NOT EXISTS (SELECT 1 FROM ingestion_pages g WHERE g.ingestion_id=p.id AND g.status='pending')
            ) due ON due.ingestion_id=e.id WHERE 1=1""" + excluded + " ORDER BY e.received_at LIMIT ?",
            (now, now, *busy, bounded)).fetchall()
    queued = 0
    for row in rows:
        try:
            queued += int(task_queue.submit(_retry_event, row["id"], db_path, task_key=f"event:{row['id']}"))
        except QueueFullError:
            break
    return {"queued": queued}


def start_validation_worker(db_path=None, interval: float = 30.0) -> None:
    """Start bounded workers and a stoppable retry scheduler per database."""
    get_task_queue(db_path)
    key = str(db_path or "default")
    with _WORKER_LOCK:
        # A single scheduler is enough; task execution remains bounded by the
        # queue's fixed worker pool.
        scheduler_key = key + ":scheduler"
        if scheduler_key in _WORKERS:
            return
        scheduler = IngestionTaskQueue(db_path, workers=1, max_pending=2)
        _WORKERS[scheduler_key] = scheduler

    # Recover durable work immediately. The scheduler below is only for future
    # due retries, not for work accepted by a previous process.
    try:
        resume_queued_ingestions(100, db_path)
        retry_pending_validations(100, db_path)
    except Exception:
        logger.exception("启动时恢复入库任务失败 db=%s", db_path)

    def schedule() -> None:
        while scheduler.is_accepting() and not scheduler.wait_for_stop(max(5.0, interval)):
            try:
                # Keep draining both work accepted before a restart and links
                # whose durable retry time has arrived. Both helpers are
                # bounded by the main queue's admission limit.
                resume_queued_ingestions(100, db_path)
                retry_pending_validations(100, db_path)
            except Exception:
                logger.exception("入库校验重试调度失败 db=%s", db_path)
    scheduler.submit(schedule)


def known_channel_username(username: str, db_path=None) -> bool:
    """Whether a channel username ever delivered a message to this instance."""
    if not username:
        return False
    with connect(db_path) as db:
        row = db.execute(
            "SELECT 1 FROM ingestion_events WHERE lower(ltrim(channel_username,'@')) = lower(?) LIMIT 1",
            (username,),
        ).fetchone()
    return bool(row)


def _retryable_pages(db, ingestion_id, event):
    states = {row[0] for row in db.execute("SELECT status FROM ingestion_pages WHERE ingestion_id=?", (ingestion_id,))}
    if states:
        return bool(states & {"pending", "error"})
    # Pre-migration page timeouts were recorded as ignored, without links.
    return event["status"] in {"ignored", "failed"} and bool(supported_page_urls(event["raw_text"]))


def get_event(ingestion_id: str, db_path=None) -> dict[str, Any] | None:
    with connect(db_path) as db:
        event = db.execute("SELECT * FROM ingestion_events WHERE id=?", (ingestion_id,)).fetchone()
        if not event:
            return None
        links = db.execute("SELECT * FROM ingestion_links WHERE ingestion_id=? ORDER BY id", (ingestion_id,)).fetchall()
        retryable_pages = _retryable_pages(db, ingestion_id, event)
    result = dict(event)
    result["retryable_pages"] = retryable_pages
    result["raw_json"] = json.loads(result["raw_json"]) if result.get("raw_json") else None
    result["media_ids"] = json.loads(result.pop("media_ids_json") or "[]")
    result["links"] = [dict(link) for link in links]
    return result


def reprocess_ignored(limit: int = 100, db_path=None) -> dict[str, int]:
    """Retry ignored or orphaned ingestion events with the current recognizer."""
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
               )
            ORDER BY received_at DESC
            LIMIT ?
            """,
            (bounded,),
        ).fetchall()
    queued = 0
    for row in rows:
        try:
            admitted = get_task_queue(db_path).submit(
                process, row["id"], row["raw_text"], db_path,
                repair_orphans=True, task_key=f"event:{row['id']}"
            )
            queued += int(admitted)
        except QueueFullError:
            break
    return {"queued": queued}


def resume_queued_ingestions(limit: int = 100, db_path=None) -> dict[str, int]:
    """Re-submit events accepted before a process restart."""
    bounded = min(max(int(limit), 1), 250)
    with connect(db_path) as db:
        rows = db.execute(
            "SELECT id, raw_text FROM ingestion_events "
            "WHERE status='queued' ORDER BY received_at LIMIT ?",
            (bounded,),
        ).fetchall()
    queued = 0
    for row in rows:
        try:
            admitted = get_task_queue(db_path).submit(
                process, row["id"], row["raw_text"], db_path,
                _queued_only=True, task_key=f"event:{row['id']}"
            )
            queued += int(admitted)
        except QueueFullError:
            break
    return {"queued": queued}


RETRYABLE_LINK_STATUSES = ("invalid", "error", "pending_validation")


def retry_ingestion_event(ingestion_id: str, db_path=None) -> dict[str, Any]:
    """Re-validate and import one event's unsuccessful links.

    Links already imported keep their state and are never probed again.
    ``invalid``/``error`` links get a fresh validation budget because an
    explicit retry is a human decision to try again.
    """
    with _event_lock(ingestion_id, db_path) as acquired:
        if not acquired:
            return {"queued": 0}
        with connect(db_path) as db:
            row = db.execute("SELECT raw_text,status FROM ingestion_events WHERE id=?", (ingestion_id,)).fetchone()
            if not row:
                raise ValueError("入库记录不存在。")
            placeholders = ",".join("?" * len(RETRYABLE_LINK_STATUSES))
            links = db.execute(
                f"UPDATE ingestion_links SET status='pending_validation', validation_attempts=0,"
                f" next_retry_at=NULL, validation_error=NULL, error=NULL"
                f" WHERE ingestion_id=? AND status IN ({placeholders})",
                (ingestion_id, *RETRYABLE_LINK_STATUSES),
            ).rowcount
            if _retryable_pages(db, ingestion_id, row):
                db.execute("""UPDATE ingestion_pages SET status='pending', attempts=0, next_retry_at=NULL, error=NULL
                              WHERE ingestion_id=? AND status IN ('error','pending')""", (ingestion_id,))
            elif not links:
                return {"queued": 0}
            db.execute("UPDATE ingestion_events SET status='queued', error=NULL WHERE id=?", (ingestion_id,))
    admitted = get_task_queue(db_path).submit(_retry_event, ingestion_id, db_path, task_key=f"event:{ingestion_id}")
    return {"queued": int(admitted)}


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
