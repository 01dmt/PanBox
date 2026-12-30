"""Source-level resource queries and local management. No remote I/O during reads."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import copy
import json
import re
import sqlite3
import threading
from urllib.parse import urlsplit

from .importers import parse_episode_span
from .schema import connect, resolve_db_path
from .repository import QUALITY_GROUPS, _cached_read, _db_cache_token, _store_read_cache, utc_now
from .resource_metadata import av_code, RESOURCE_CLASSES, AVAILABILITY, json_object, masked_url, access_code, redact
from .resource_providers import provider_info, probe

TMDB_STATUSES = {'matched': '已匹配', 'review': '待确认', 'not_found': '未找到', 'unrecognized': '未识别', 'error': '匹配错误'}
RESOURCE_GROUPS = {'all', 'media', 'person', 'series', 'music', 'nsfw', 'other', 'unrecognized'}
_SIZE_DIRECTIONS = {"size_desc": "DESC", "size_asc": "ASC"}
_SOURCE_ORDERS = {
    "updated_desc": "r.updated_at DESC,r.id DESC",
    "title_asc": "r.raw_label COLLATE NOCASE,r.id DESC",
    "checked_desc": "r.last_checked_at DESC,r.id DESC",
    "created_desc": "r.created_at DESC,r.id DESC",
    **{key: f"NULLIF(r.file_size, 0) {direction} NULLS LAST, r.id {direction}"
       for key, direction in _SIZE_DIRECTIONS.items()},
}
_LOCK = threading.Lock()
_CHECKS = set()
LIST_FIELDS = """s.id,s.media_id,s.source_key,s.raw_label,s.filename,s.file_size,s.season,s.season_end,s.episode,
    s.quality,s.tags_json,s.resource_class,s.availability_status,s.last_checked_at,s.last_check_error,s.search_text,s.created_at,
    s.source_type,s.provider,s.metadata_json,s.url,
    m.title AS media_title,m.normalized_title AS media_normalized_title,m.tmdb_id,m.tmdb_media_type,m.tmdb_title,m.poster_path,m.resource_kind,
    m.media_type,m.series_id,ms.title AS series_title,
    CASE WHEN m.tmdb_status='matched' AND m.tmdb_id IS NOT NULL THEN 'matched'
         WHEN m.tmdb_status IN ('review','not_found','error') THEN m.tmdb_status ELSE 'unrecognized' END AS recognition_status,
    COALESCE(s.parsed_year,m.year,CAST(NULLIF(substr(m.release_date,1,4),'') AS INTEGER)) AS year,
    COALESCE(s.last_checked_at,s.created_at) AS updated_at,
    CASE WHEN s.source_type='ed2k' THEN 'ed2k' ELSE s.provider END AS provider_id"""
BASE_FROM = """FROM source_records s JOIN media_items m ON m.id=s.media_id
    LEFT JOIN media_series ms ON ms.id=m.series_id"""
BASE = f"""SELECT {LIST_FIELDS},
    (SELECT e.channel_name FROM ingestion_links l JOIN ingestion_events e ON e.id=l.ingestion_id
     WHERE l.source_key=s.source_key ORDER BY e.received_at DESC LIMIT 1) AS channel
    {BASE_FROM}"""
# 统计与全量筛选不需要 channel；去掉逐行相关子查询后 COUNT 会明显变快。
BASE_NO_CHANNEL = f"""SELECT {LIST_FIELDS}
    {BASE_FROM}"""
DETAIL_FIELDS = LIST_FIELDS + ", s.raw_text, s.notes"
RESOURCE_GROUP_SUFFIX = '''), resources AS (
    SELECT *, CASE
        WHEN resource_class='person' THEN 'person'
        WHEN resource_class='collection' THEN 'series'
        WHEN resource_class='music' THEN 'music'
        WHEN resource_class='nsfw' THEN 'nsfw'
        WHEN resource_class='other' THEN 'other'
        WHEN recognition_status='matched' THEN 'media'
        ELSE 'unrecognized'
    END AS resource_group FROM resource_sources
) '''
CTE = 'WITH resource_sources AS (' + BASE + RESOURCE_GROUP_SUFFIX
COUNT_CTE = 'WITH resource_sources AS (' + BASE_NO_CHANNEL + RESOURCE_GROUP_SUFFIX
DETAIL_CTE = 'WITH resource_sources AS (SELECT ' + DETAIL_FIELDS + """,
    (SELECT e.channel_name FROM ingestion_links l JOIN ingestion_events e ON e.id=l.ingestion_id
     WHERE l.source_key=s.source_key ORDER BY e.received_at DESC LIMIT 1) AS channel
    """ + BASE_FROM + RESOURCE_GROUP_SUFFIX
# Keys must agree with the normalized title persisted on every title edit.
_GROUP_KEYS = {
    "person": "'person-' || COALESCE(NULLIF(r.media_normalized_title,''), 'media-' || r.media_id)",
    "series": """CASE WHEN r.series_id IS NOT NULL THEN 'series-' || r.series_id
                 ELSE 'collection-' || COALESCE(NULLIF(r.media_normalized_title,''),r.media_id) END""",
}


def _tags(value):
    try:
        tags = json.loads(value or '[]')
        return [redact(x) for x in tags if isinstance(x, str)] if isinstance(tags, list) else []
    except (ValueError, TypeError):
        return []


def _source_episodes(row, metadata):
    season, episode = row['season'], row['episode']
    span = metadata.get('episode_range')
    if (isinstance(span, list) and len(span) == 2 and all(type(n) is int for n in span)
            and span[0] == episode and span[1] > span[0]):
        return season, episode, span

    # 旧分享可能只在缓存的标题首行保留 S01E05 或 S01E05-E08。
    # 只补缺失值，不拿简介或同一消息的其他文件推断本来源集号。
    context = metadata.get('context')
    if (row['media_type'] == 'tv' and row['source_type'] != 'ed2k'
            and row['season_end'] is None and isinstance(context, str)):
        parsed = parse_episode_span(context.partition('\n')[0])
        if parsed:
            number, first, last = parsed
            if season in (None, number) and episode in (None, first):
                return number, first, [first, last] if last > first else None
    return season, episode, None


def _summary(row, metadata):
    """Return message-derived resource facts.

    Directory snapshots are no longer read: walking a 115 share needed up to a
    dozen requests each and mass access triggered 115 access restrictions, so
    PanBox relies on what the ingested message provided.
    """
    tags = metadata.get('quality_tags')
    return {
        'total_size': row['file_size'],
        'media_info': redact(metadata.get('media_info')),
        'quality_tags': [str(tag) for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else [],
    }


def _present(row):
    metadata = json_object(row['metadata_json'])
    summary = _summary(row, metadata)
    season, episode, span = _source_episodes(row, metadata)
    if span:
        summary['episode_range'] = span
    title = row['raw_label'] or row['filename'] or row['media_title'] or '未命名资源'
    # AV 番号是作品名本身；列表不要再用日文宣传语/带日期的文件名当标题。
    if row['resource_class'] == 'nsfw' and av_code(row['media_title']):
        title = row['media_title']
    return {'id': row['id'], 'media_id': row['media_id'], 'media_type': row['media_type'], 'title': redact(title),
            'filename': redact(row['filename']), 'resource_class': row['resource_class'],
            'person_name': redact(row['media_title']) if row['resource_class'] == 'person' else '', 'tags': _tags(row['tags_json']),
            'provider': provider_info(row['provider_id']), 'availability_status': row['availability_status'],
            'last_checked_at': row['last_checked_at'], 'last_check_error': redact(row['last_check_error']),
            'created_at': row['created_at'], 'updated_at': row['updated_at'], 'year': row['year'],
            'quality': row['quality'], 'season': season, 'season_end': row['season_end'], 'episode': episode,
            'tmdb_status': row['recognition_status'], 'tmdb_id': row['tmdb_id'] if row['recognition_status']=='matched' else None,
            'tmdb_title': redact(row['tmdb_title']), 'poster_path': row['poster_path'] if row['recognition_status']=='matched' else None,
            'channel': redact(row['channel']), 'url_masked': masked_url(row['url']),
            # 列表只给「有没有访问码」，明文提取码只能通过 /api/resources/{id}/access 取得。
            'access_code_masked': '****' if access_code(row['url']) else '',
            'has_access_code': bool(access_code(row['url'])), 'summary': summary}


def _group_page(db, predicate, args, aggregate, sort, page, page_size, include_resources, detail_page, detail_size):
    """Page the group headers before loading metadata, channels or source details."""
    key = _GROUP_KEYS[aggregate]
    title = "MIN(media_title)" if aggregate == "person" else """
        CASE WHEN MIN(media_title)=MAX(media_title) THEN MIN(media_title)
             ELSE COALESCE(MAX(series_title), MIN(media_title)) END"""
    order = "fold_title(title), gid" if sort == "title_asc" else "updated_at DESC, gid DESC"
    if sort in _SIZE_DIRECTIONS:
        direction = _SIZE_DIRECTIONS[sort]
        # Carry the low-word sum before comparing the two halves. This also
        # orders group totals that exceed SQLite's signed integer range.
        order = (f"(size_hi + size_lo / 4294967296) {direction} NULLS LAST, "
                 f"(size_lo % 4294967296) {direction}, gid {direction}")
    db.create_function("fold_title", 1, lambda value: str(redact(value) or "").casefold())
    # Both heads and providers consume the same narrow rows. Materialize once
    # so searches and channel filters don't run twice for every source.
    materialized = "MATERIALIZED" if sqlite3.sqlite_version_info >= (3, 35) else ""
    # Split size sums keep totals exact above SQLite's signed 64-bit limit.
    sql = COUNT_CTE + f""",
        filtered AS {materialized} (
            SELECT {key} AS gid, r.media_id, r.media_title, r.series_title, r.updated_at, r.created_at,
                   r.provider_id, r.availability_status, NULLIF(r.file_size, 0) AS file_size, r.tags_json
            FROM resources r WHERE {predicate}
        ), heads AS (
            SELECT gid, MIN(media_id) AS media_id, {title} AS title, COUNT(*) AS n,
                   MAX(updated_at) AS updated_at, MAX(created_at) AS created_at,
                   SUM(availability_status='available') AS available,
                   SUM(availability_status='pending') AS pending,
                   SUM(availability_status='invalid') AS invalid,
                   SUM(file_size / 4294967296) AS size_hi, SUM(file_size % 4294967296) AS size_lo
            FROM filtered GROUP BY gid
        ), totals AS (
            SELECT COUNT(*) AS total, SUM(n) AS source_total FROM heads
        ), selected AS (
            SELECT * FROM heads ORDER BY {order} LIMIT ?
            OFFSET (SELECT MIN(?, ((total-1)/?)*?) FROM totals)
        ), providers AS (
            SELECT gid, provider_id, COUNT(*) AS provider_count,
                   json_group_array(DISTINCT tags_json) AS tag_sets
            FROM filtered WHERE gid IN (SELECT gid FROM selected)
            GROUP BY gid, provider_id
        )
        SELECT * FROM selected JOIN providers USING (gid) CROSS JOIN totals
        ORDER BY {order}, provider_id"""
    groups = {}
    total = source_total = 0
    for row in db.execute(sql, [*args, page_size, (page - 1) * page_size, page_size, page_size]):
        total, source_total = row["total"], row["source_total"]
        gid = row["gid"]
        if gid not in groups:
            counts = {k: row[k] or 0 for k in ("available", "pending", "invalid")}
            counts["unknown"] = row["n"] - sum(counts.values())
            groups[gid] = {
                "id": gid, "media_id": row["media_id"], "title": redact(row["title"]),
                "resource_class": "person" if aggregate == "person" else "collection",
                "tags": set(), "resources": [], "resource_count": row["n"], "providers": [],
                "availability_counts": counts, "updated_at": row["updated_at"], "created_at": row["created_at"],
                "summary": {"total_size": (row["size_hi"] or 0) * 4294967296 + (row["size_lo"] or 0)},
            }
        group = groups[gid]
        provider = provider_info(row["provider_id"])
        group["providers"].append({"id": provider["id"], "label": provider["label"], "count": row["provider_count"]})
        for tags in json.loads(row["tag_sets"]):
            group["tags"].update(_tags(tags))
    for group in groups.values():
        group["tags"] = sorted(group["tags"])
    if groups and include_resources:
        # Older clients omit pagination and still receive all members of the
        # selected groups. The Web UI requests a single page of a single group.
        query = CTE + f"""SELECT r.*, {key} AS gid FROM resources r WHERE {predicate}
                         AND {key} IN (SELECT value FROM json_each(?))
                         ORDER BY {_SOURCE_ORDERS[sort]}"""
        params = [*args, json.dumps(list(groups))]
        if detail_page is not None:
            pages = max(1, (source_total + detail_size - 1) // detail_size)
            current = min(max(1, detail_page), pages)
            next(iter(groups.values())).update(page=current, pages=pages, page_size=detail_size)
            query += " LIMIT ? OFFSET ?"
            params.extend([detail_size, (current - 1) * detail_size])
        for row in db.execute(query, params):
            groups[row["gid"]]["resources"].append(_present(row))
    pages = max(1, (total + page_size - 1) // page_size)
    return {"items": list(groups.values()), "total": total, "source_total": source_total,
            "page": min(page, pages), "pages": pages, "page_size": page_size, "aggregated": aggregate}


def _resource_summary(db):
    # Reuse the same classification CASE as the list, evaluated once per source.
    result = dict.fromkeys(("total", "available", "pending", "invalid", "media", "person",
                            "series", "music", "nsfw", "other", "unrecognized"), 0)
    for row in db.execute(COUNT_CTE + """
        SELECT resource_group, COUNT(*) AS total,
               SUM(availability_status='available') AS available,
               SUM(availability_status='pending') AS pending,
               SUM(availability_status='invalid') AS invalid
        FROM resources GROUP BY resource_group
    """):
        result[row["resource_group"]] = row["total"]
        for key in ("total", "available", "pending", "invalid"):
            result[key] += row[key] or 0
    return result


def list_resources(*, q='', resource_group='all', resource_class='all', media_type='all', provider='all', availability='all', tmdb_status='all', year='all', tag='',
                   quality='all', channel='all', updated='all', sort='updated_desc', page=1, page_size=30, aggregate=None,
                   include_resources=True, group_id=None, detail_page=None, detail_size=50, db_path=None):
    where, args = [], []
    if resource_group not in RESOURCE_GROUPS:
        raise ValueError('资源大类筛选值无效。')
    if resource_group in {'person', 'series'}:
        # Direct equality also matches the partial index for group headers.
        where.append('r.resource_class=?')
        args.append('person' if resource_group == 'person' else 'collection')
    elif resource_group != 'all':
        where.append('r.resource_group=?')
        args.append(resource_group)
    group_clause_count = len(where)
    for field, selected, choices in [
        ('resource_class', resource_class, RESOURCE_CLASSES),
        ('media_type', media_type, {'movie', 'tv'}),
        ('availability_status', availability, AVAILABILITY),
        ('recognition_status', tmdb_status, TMDB_STATUSES),
    ]:
        if selected != 'all':
            if selected not in choices:
                raise ValueError('资源筛选值无效。')
            where.append(f'r.{field}=?'); args.append(selected)
    if provider != 'all':
        where.append('r.provider_id=?'); args.append(provider)
    if year != 'all':
        if year == 'unknown': where.append('r.year IS NULL')
        else:
            if not str(year).isdigit() or not 1870 <= int(year) <= 2100: raise ValueError('年份筛选无效。')
            where.append('r.year=?'); args.append(int(year))
    if quality != 'all':
        if quality == 'unknown': where.append("NULLIF(TRIM(r.quality),'') IS NULL")
        elif quality in QUALITY_GROUPS:
            values = QUALITY_GROUPS[quality]
            where.append(f"UPPER(r.quality) IN ({','.join('?' for _ in values)})"); args.extend(values)
        else: raise ValueError('清晰度筛选无效。')
    if channel != 'all':
        where.append('EXISTS (SELECT 1 FROM ingestion_links l JOIN ingestion_events e ON e.id=l.ingestion_id WHERE l.source_key=r.source_key AND e.channel_name=?)'); args.append(channel)
    if tag:
        where.append("EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(r.tags_json) THEN r.tags_json ELSE '[]' END) WHERE value=?)"); args.append(tag)
    if updated != 'all':
        if updated not in {'7', '30', '90'}: raise ValueError('更新时间筛选无效。')
        where.append('r.updated_at>=?'); args.append((datetime.now(timezone.utc)-timedelta(days=int(updated))).isoformat(timespec='seconds'))
    terms = q.strip().split()
    if len(q) > 300: raise ValueError('搜索内容不能超过 300 字符。')
    # 纯字母/数字/CJK 且至少 3 字时走去重原文的 trigram 索引；短词和标点保持
    # 原来的 LIKE 语义（trigram 无法匹配 2 字中文）。
    fts_terms = bool(terms) and all(re.fullmatch(r'[0-9A-Za-z_\u4e00-\u9fff]{3,}', term) for term in terms)
    for term in terms:
        needle = '%' + term.replace('\\','\\\\').replace('%','\\%').replace('_','\\_') + '%'
        if fts_terms:
            match = '"' + term + '"'
            where.append("""(r.raw_label LIKE ? ESCAPE '\\' OR r.filename LIKE ? ESCAPE '\\'
                OR r.media_title LIKE ? ESCAPE '\\' OR r.tmdb_title LIKE ? ESCAPE '\\'
                OR r.search_text LIKE ? ESCAPE '\\'
                OR r.id IN (SELECT m.source_id FROM source_text_map m
                    WHERE m.text_id IN (SELECT rowid FROM search_text_fts WHERE search_text_fts MATCH ?))
                OR EXISTS (SELECT 1 FROM ingestion_links l
                    JOIN event_text_map em ON em.event_id=l.ingestion_id
                    WHERE l.source_key=r.source_key
                      AND em.text_id IN (SELECT rowid FROM search_text_fts WHERE search_text_fts MATCH ?)))""")
            args.extend([needle]*5 + [match, match])
            continue
        where.append("""(r.raw_label LIKE ? ESCAPE '\\' OR r.filename LIKE ? ESCAPE '\\' OR r.media_title LIKE ? ESCAPE '\\'
            OR r.tmdb_title LIKE ? ESCAPE '\\'
            OR r.search_text LIKE ? ESCAPE '\\'
            OR r.id IN (SELECT m.source_id FROM search_texts t CROSS JOIN source_text_map m
                WHERE m.text_id=t.id AND t.text LIKE ? ESCAPE '\\')
            OR EXISTS (SELECT 1 FROM ingestion_links l CROSS JOIN event_text_map em CROSS JOIN search_texts t
                WHERE l.source_key=r.source_key AND em.event_id=l.ingestion_id
                  AND t.id=em.text_id AND t.text LIKE ? ESCAPE '\\'))""")
        args.extend([needle]*7)
    predicate = ' AND '.join(where) or '1=1'
    if sort not in _SOURCE_ORDERS: raise ValueError('排序方式无效。')
    page_size = max(10,min(int(page_size),100)); page = max(1,int(page))
    if aggregate not in {None, '', 'person', 'series'} or (aggregate == 'person' and resource_group != 'person') or (aggregate == 'series' and resource_group != 'series'):
        raise ValueError('资源聚合方式无效。')
    if group_id is not None and (not isinstance(group_id, str) or not group_id or len(group_id) > 500):
        raise ValueError('资源分组标识无效。')
    if group_id:
        if not aggregate:
            raise ValueError("缺少资源分组类型。")
        # Give SQLite the indexed columns as well as the full computed key.
        if group_id.startswith("person-") and not group_id.startswith("person-media-"):
            predicate += " AND r.media_normalized_title=?"
            args.append(group_id[7:])
        elif group_id.startswith("series-") and group_id[7:].isascii() and group_id[7:].isdigit():
            predicate += " AND r.series_id=?"
            args.append(group_id[7:])
        elif group_id.startswith("collection-"):
            predicate += " AND r.series_id IS NULL"
            if not group_id[11:].isdigit():
                predicate += " AND r.media_normalized_title=?"
                args.append(group_id[11:])
        predicate += " AND " + _GROUP_KEYS[aggregate] + "=?"
        args.append(group_id)
    if detail_page is not None and (not group_id or not 1 <= detail_size <= 100):
        raise ValueError("分组分页参数无效。")
    path = resolve_db_path(db_path)
    token = _db_cache_token(path)
    summary = _cached_read("resource_summary", path, token)
    with closing(connect(path)) as db:
        db.execute('BEGIN')
        if summary is not None:
            # Pin the same snapshot for pagination before trusting cached totals.
            db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            if token != _db_cache_token(path):
                summary = None
        if summary is None:
            summary = _resource_summary(db)
            _store_read_cache("resource_summary", path, token, summary)
        if aggregate:
            grouped = _group_page(db, predicate, args, aggregate, sort, page, page_size,
                                  include_resources, detail_page, detail_size)
        else:
            rows = []
            if terms:
                rows = db.execute(CTE + 'SELECT *, COUNT(*) OVER() AS __total FROM resources r WHERE ' + predicate
                                  + ' ORDER BY ' + _SOURCE_ORDERS[sort] + ' LIMIT ? OFFSET ?',
                                  [*args, page_size, (page - 1) * page_size]).fetchall()
            if rows:
                source_total = int(rows[0]['__total'])
            elif terms and page == 1:
                source_total = 0
            else:
                if len(where) == group_clause_count:
                    source_total = summary['total' if resource_group == 'all' else resource_group]
                else:
                    source_total = db.execute(COUNT_CTE + 'SELECT COUNT(*) FROM resources r WHERE ' + predicate, args).fetchone()[0]
                page = min(page, max(1, (source_total + page_size - 1) // page_size))
                if source_total and not where and sort in _SIZE_DIRECTIONS:
                    # Walk the size index for the offset, then join only the selected page.
                    order = _SOURCE_ORDERS[sort]
                    rows = db.execute(CTE + f"""SELECT * FROM resources r WHERE r.id IN (
                        SELECT r.id FROM source_records r ORDER BY {order} LIMIT ? OFFSET ?
                    ) ORDER BY {order}""", (page_size, (page - 1) * page_size)).fetchall()
                elif source_total:
                    rows = db.execute(CTE + 'SELECT * FROM resources r WHERE ' + predicate
                                      + ' ORDER BY ' + _SOURCE_ORDERS[sort] + ' LIMIT ? OFFSET ?',
                                      [*args, page_size, (page - 1) * page_size]).fetchall()
    if aggregate:
        return {**grouped, "summary": summary}
    total = source_total
    pages=max(1,(total+page_size-1)//page_size);page=min(page,pages)
    return {'items':[_present(r) for r in rows], 'total':total,'page':page,'pages':pages,'page_size':page_size,'summary':summary}


def get_resource(resource_id, db_path=None):
    with connect(db_path) as db:
        row = db.execute(DETAIL_CTE+'SELECT * FROM resources WHERE id=?',(resource_id,)).fetchone()
        if row is None: return None
        result=_present(row)
        messages=db.execute("""SELECT DISTINCT e.id,e.service,e.channel_name,e.channel_username,e.message_url,
                   e.published_at,e.received_at,e.raw_text,l.status AS link_status
            FROM ingestion_links l
            JOIN ingestion_events e ON e.id=l.ingestion_id WHERE l.source_key=? ORDER BY e.received_at DESC""", (row['source_key'],)).fetchall()
        related=db.execute(CTE+'SELECT * FROM resources WHERE media_id=? AND id!=? ORDER BY id DESC LIMIT 30',(row['media_id'],resource_id)).fetchall() if row['recognition_status']=='matched' else []
    # 一条来源只归属「真正把它发出来的那条消息」；同一个链接被别的投稿重复发过时
    # 单独放在 repeat_messages 里，避免把 115 分享和 ed2k 文件的出处混成一锅。
    deliveries=[m for m in messages if m['link_status']=='inserted']
    repeats=[m for m in messages if m['link_status']!='inserted']
    if not deliveries and messages:
        deliveries=[messages[-1]]
        repeats=[m for m in messages if m['id']!=messages[-1]['id']]
    present=lambda rows:[{k:redact(m[k]) for k in m.keys() if k!='link_status'} for m in rows]
    # 详情是管理员接口，保留完整 url 作为唯一「完整链接」字段；访问码不再单独
    # 明文返回，需要时由 /api/resources/{id}/access 显式取得（写入审计日志）。
    result.update(url=row['url'], notes=redact(row['notes']), media_title=redact(row['media_title']),
                  original_messages=present(deliveries),
                  repeat_messages=present(repeats),
                  raw_text=redact(row['raw_text']), related_sources=[_present(r) for r in related])
    return result


def get_resource_filters(db_path=None):
    path = resolve_db_path(db_path)
    token = _db_cache_token(path)
    cached = _cached_read("resource_filters", path, token)
    if cached is not None:
        return cached
    with closing(connect(path)) as db:
        db.execute("BEGIN")
        providers=[r[0] for r in db.execute("SELECT DISTINCT CASE WHEN source_type='ed2k' THEN 'ed2k' ELSE provider END FROM source_records")]
        years=[r[0] for r in db.execute(COUNT_CTE+'SELECT DISTINCT year FROM resources WHERE year IS NOT NULL ORDER BY year DESC')]
        tags=[r[0] for r in db.execute("SELECT DISTINCT j.value FROM source_records s,json_each(CASE WHEN json_valid(s.tags_json) THEN s.tags_json ELSE '[]' END) j WHERE j.type='text' ORDER BY j.value")]
        # Many links share a channel. Check for one live source per distinct
        # name instead of fetching the full event for every link.
        channels = [r[0] for r in db.execute("""
            SELECT channels.channel_name FROM (
                SELECT DISTINCT channel_name FROM ingestion_events
                WHERE channel_name IS NOT NULL AND channel_name!=''
            ) channels
            WHERE EXISTS (
                SELECT 1 FROM ingestion_events e
                JOIN ingestion_links l ON l.ingestion_id=e.id
                JOIN source_records s ON s.source_key=l.source_key
                WHERE e.channel_name=channels.channel_name
            )
            ORDER BY channels.channel_name""")]
    result = {'providers':[provider_info(p) for p in sorted(providers)], 'resource_classes':RESOURCE_CLASSES,'availability':AVAILABILITY,
              'tmdb_statuses':TMDB_STATUSES,'years':years,'tags':tags,'channels':channels}
    _store_read_cache("resource_filters", path, token, result)
    return copy.deepcopy(result)


def update_resource(resource_id, values, db_path=None):
    allowed={'resource_class','tags','notes'}
    if not values or set(values)-allowed: raise ValueError('仅可编辑资源分类、标签和备注。')
    updates, args=[],[]
    if 'resource_class' in values:
        if values['resource_class'] not in RESOURCE_CLASSES: raise ValueError('资源分类无效。')
        updates.append('resource_class=?'); args.append(values['resource_class'])
    if 'tags' in values:
        tags=values['tags']
        if not isinstance(tags,list) or len(tags)>20 or any(not isinstance(t,str) or not 1<=len(t.strip())<=40 for t in tags): raise ValueError('最多 20 个标签，每个标签 1–40 字符。')
        updates.append('tags_json=?');args.append(json.dumps(list(dict.fromkeys(t.strip() for t in tags)),ensure_ascii=False))
    if 'notes' in values:
        if not isinstance(values['notes'],str) or len(values['notes'])>2000: raise ValueError('备注不能超过 2000 字符。')
        updates.append('notes=?');args.append(values['notes'])
    with connect(db_path) as db:
        db.execute('UPDATE source_records SET '+','.join(updates)+' WHERE id=?', [*args,resource_id])
    return get_resource(resource_id,db_path)


def get_resource_access(resource_id, db_path=None):
    """Explicit, audited reveal of one share link (admin route)."""
    with connect(db_path) as db:
        row=db.execute('SELECT url FROM source_records WHERE id=?',(resource_id,)).fetchone()
    if not row: return None
    scheme=urlsplit(row['url']).scheme.lower()
    return {'url':row['url'], 'access_code':access_code(row['url']), 'can_open':scheme in {'http','https'}}


def check_resource(resource_id, db_path=None):
    with connect(db_path) as db:
        row=db.execute('SELECT * FROM source_records WHERE id=?',(resource_id,)).fetchone()
    if not row: return None
    provider='ed2k' if row['source_type']=='ed2k' else row['provider']
    if not provider_info(provider)['can_check']: raise ValueError('该来源暂不支持在线检查。')
    key=(str(resolve_db_path(db_path)),provider)
    with _LOCK:
        if key in _CHECKS: raise ValueError('该网盘已有检查正在进行，请等待完成。')
        _CHECKS.add(key)
    try:
        # Persist attempt time before I/O; repeated clicks and network failures cannot create a retry storm.
        now=utc_now()
        if row['last_checked_at'] and row['last_checked_at'] > (datetime.now(timezone.utc)-timedelta(seconds=60)).isoformat(timespec='seconds'):
            raise ValueError('刚刚检查过，请至少等待 60 秒后重试。')
        with connect(db_path) as db:
            db.execute("UPDATE source_records SET last_checked_at=?, availability_status='pending', last_check_error=NULL WHERE id=?",(now,resource_id))
        try:
            state,error=probe(provider,row['url'])
        except Exception:
            state,error='pending','检查未完成，稍后可再次手动检查。'
        with connect(db_path) as db:
            db.execute('UPDATE source_records SET availability_status=?,last_checked_at=?,last_check_error=? WHERE id=? AND url=?', (state,utc_now(),error,resource_id,row['url']))
    finally:
        with _LOCK: _CHECKS.discard(key)
    return get_resource(resource_id,db_path)
