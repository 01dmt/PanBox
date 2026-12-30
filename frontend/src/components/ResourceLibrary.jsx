import { useRef, useState } from "react";
import {
  Archive,
  ArrowDown,
  ArrowLeft,
  ArrowUp,
  ArrowUpDown,
  ChevronRight,
  Clipboard,
  Cloud,
  Disc,
  ExternalLink,
  File,
  FileText,
  Film,
  Folder,
  Link,
  LoaderCircle,
  Monitor,
  Music2,
  RefreshCw,
  ScanText,
  Send,
  Subtitles,
  UserRound,
  X,
} from "lucide-react";
import { getResourceAccess } from "../api";
import { displayMediaType, formatBytes, formatDate, formatDateTime, formatNumber, formatSeasonEpisode, posterUrl, SOURCE_LABELS } from "../lib/format";
import { safeHttpUrl } from "../lib/links";
import { useDialogFocus } from "../lib/a11y";

const CLASS_LABELS = { media: "影视", collection: "合集", music: "音乐", person: "人物", nsfw: "成人/NSFW", other: "其他" };
const TMDB_LABELS = { matched: "TMDB 已匹配", review: "待确认", not_found: "未找到", error: "匹配错误", unrecognized: "未识别" };
const AVAILABILITY_LABELS = { available: "可用", pending: "待检查", invalid: "失效", unknown: "未知" };

const PROVIDER_LOGOS = {
  "115": "/providers/115.png",
  "123": "/providers/123.png",
  guangya: "/providers/guangya.png",
};

function classIcon(value) {
  if (value === "collection") return <Folder size={18} />;
  if (value === "music") return <Music2 size={18} />;
  if (value === "person") return <UserRound size={18} />;
  if (value === "other") return <File size={18} />;
  return <Film size={18} />;
}

function ProviderMark({ provider, compact = false }) {
  const logo = PROVIDER_LOGOS[provider?.id];
  return (
    <span className={`resource-provider-badge ${compact ? "compact" : ""}`} style={{ "--provider-color": provider?.color || "#7b8791" }}>
      {logo ? (
        <img className="resource-provider-logo" src={logo} alt="" width={14} height={14} />
      ) : provider?.icon === "file" ? (
        <Link size={13} />
      ) : (
        <Cloud size={13} />
      )}
      <b>{provider?.label || "未知来源"}</b>
    </span>
  );
}

function resourceHeading(item) {
  const title = item.title || item.filename || "未命名资源";
  const type = item.media_type;
  const label = type === "movie" || type === "tv" ? displayMediaType(type) : "";
  const code = type === "tv" ? formatSeasonEpisode(item, item.summary?.episode_range) : "";
  const showEpisode = code && !title.toUpperCase().includes(code);
  return {
    title,
    detailLabel: `查看${label} ${title}${showEpisode ? ` ${code}` : ""} 详情`,
    badge: label && <span className="resource-media-type" data-type={type}>{label}</span>,
    episode: showEpisode && <span className="resource-episode">{code}</span>,
  };
}

function StatusDot({ status }) {
  return (
    <span className={`resource-availability resource-availability-${status || "unknown"}`}>
      <i aria-hidden="true" />
      <span>{AVAILABILITY_LABELS[status] || "未知"}</span>
    </span>
  );
}

function extractResourceFacts(item) {
  const summary = item.summary || {};
  const qualityTags = Array.isArray(summary.quality_tags) ? summary.quality_tags : [];
  const facts = [];

  // 1. Resolution / Quality
  const rawQuality = item.quality || qualityTags.find((t) => /2160p|4k|1080p|1080i|720p|480p/i.test(t));
  if (rawQuality) {
    const qUpper = String(rawQuality).toUpperCase();
    facts.push({
      type: "quality",
      label: qUpper.replace("2160P", "4K"),
      Icon: Monitor,
    });
  }

  // 2. Audio & Subtitles
  const audioSubParts = [];
  const audioSubTag = qualityTags.find((t) => /中字|双语|内封|简中|繁中|国配|国语|粤语|dtsx|atmos|ddp|flac/i.test(t));
  if (audioSubTag) audioSubParts.push(audioSubTag);
  if (audioSubParts.length > 0) {
    facts.push({
      type: "audio_sub",
      label: audioSubParts.slice(0, 1).join(" · "),
      Icon: Subtitles,
    });
  }

  // 3. Source Version & Codec (片源/压制)
  const versionParts = [];
  const verTag = qualityTags.find((t) => /remux|bluray|web-dl|bdrip|uhd|hdr|dv|dolby|h\.265|hevc|h\.264|av1/i.test(t));
  if (verTag) versionParts.push(verTag.toUpperCase());
  if (versionParts.length > 0) {
    facts.push({
      type: "version",
      label: versionParts.slice(0, 1).join(" · "),
      Icon: Disc,
    });
  }

  return facts;
}

/* ==========================================================================
   High-Density Table Row Component (高信息密度行)
   ========================================================================== */
function ResourceTableRow({
  item,
  selectedId,
  onSelect,
  onAction,
  onCheck,
  checkingId,
  onCopyNotice,
}) {
  const { title, detailLabel, badge, episode } = resourceHeading(item);
  const facts = extractResourceFacts(item);
  const isSelected = selectedId === item.id;
  const isChecking = checkingId === item.id;
  const summary = item.summary || {};

  const handleCopyLink = (e) => {
    e.stopPropagation();
    onAction(item.id, "copy");
  };

  const handleOpenLink = (e) => {
    e.stopPropagation();
    onAction(item.id, "open");
  };

  const handleRecheck = (e) => {
    e.stopPropagation();
    onCheck(item.id);
  };

  return (
    <div
      className={`resource-table-row ${isSelected ? "selected" : ""}`}
      onClick={() => onSelect(item.id)}
      role="row"
      tabIndex={0}
      onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && (e.preventDefault(), onSelect(item.id))}
      aria-label={detailLabel}
    >
      {/* 1. Main: Thumbnail + Title + TMDB relation subline */}
      <div className="table-col col-main">
        <div className="table-thumb">
          {item.poster_path ? (
            <img src={posterUrl(item.poster_path, "w92")} alt="" loading="lazy" />
          ) : (
            <div className={`table-icon-box ${item.resource_class || "other"}`}>
              {classIcon(item.resource_class)}
            </div>
          )}
        </div>
        <div className="table-title-meta">
          <div className="resource-title-line">
            {badge}
            <strong className="table-title" title={title}>
              {title}
            </strong>
            {episode}
          </div>
          {item.tmdb_title ? (
            <span className="table-subline" title={`关联影视: ${item.tmdb_title} (${item.year || "未知"})`}>
              关联: {item.tmdb_title} {item.year ? `(${item.year})` : ""}
            </span>
          ) : item.person_name ? (
            <span className="table-subline">人物: {item.person_name}</span>
          ) : null}
        </div>
      </div>

      {/* 2. Provider Badge */}
      <div className="table-col col-provider">
        <ProviderMark provider={item.provider} compact />
      </div>

      {/* 3. Specifications & Facts Pills */}
      <div className="table-col col-facts">
        {facts.map((fact, idx) => (
          <span key={idx} className={`dense-fact-tag ${fact.type}`} title={fact.label}>
            {fact.label}
          </span>
        ))}
        {facts.length === 0 && <span className="table-empty-dash">—</span>}
      </div>

      {/* 4. File Size */}
      <div className="table-col col-size">
        {summary.total_size ? formatBytes(summary.total_size) : "—"}
      </div>

      {/* 5. Ingestion Channel */}
      <div className="table-col col-channel" title={item.channel || "未知频道"}>
        <span>{item.channel || "未知频道"}</span>
      </div>

      {/* 6. Status */}
      <div className="table-col col-status">
        <StatusDot status={item.availability_status} />
        {item.tmdb_status && item.tmdb_status !== "matched" && (
          <span className={`dense-tmdb-tag ${item.tmdb_status}`}>
            {TMDB_LABELS[item.tmdb_status] || "未识别"}
          </span>
        )}
      </div>

      {/* 7. Date */}
      <div className="table-col col-date" title={item.last_checked_at || item.updated_at}>
        <span>{formatDate(item.last_checked_at || item.updated_at || item.created_at)}</span>
      </div>

      {/* 8. Fast Actions */}
      <div className="table-col col-actions" onClick={(e) => e.stopPropagation()}>
        <button
          type="button"
          className="table-action-icon"
          title="复制分享链接"
          aria-label="复制分享链接"
          onClick={handleCopyLink}
        >
          <Clipboard size={14} />
        </button>
        <button
          type="button"
          className="table-action-icon"
          title="在浏览器中直接打开网盘分享"
          aria-label="打开分享"
          onClick={handleOpenLink}
        >
          <ExternalLink size={14} />
        </button>
        <button
          type="button"
          className="table-action-icon"
          title="单条重新检测链接可用性"
          aria-label="检查有效性"
          disabled={isChecking || !item.provider?.can_check}
          onClick={handleRecheck}
        >
          <RefreshCw size={14} className={isChecking ? "spin" : ""} />
        </button>
        <button
          type="button"
          className="table-action-icon details-btn"
          title="查看完整详情"
          aria-label="查看详情"
          onClick={() => onSelect(item.id)}
        >
          <ChevronRight size={14} />
        </button>
      </div>
    </div>
  );
}

/* ==========================================================================
   High-Density Table View Wrapper
   ========================================================================== */
function ResourceTableView({
  items,
  sort,
  onSort,
  selectedId,
  onSelect,
  onAction,
  onCheck,
  checkingId,
  onCopyNotice,
}) {
  const descending = sort === "size_desc";
  const sizeOrder = descending ? "descending" : sort === "size_asc" ? "ascending" : "none";
  const SizeIcon = descending ? ArrowDown : sort === "size_asc" ? ArrowUp : ArrowUpDown;
  return (
    <div className="resource-table-container" role="table" aria-label="资源清单表格">
      <div className="resource-table-head" role="row">
        <div className="table-col col-main" role="columnheader">资源名称 / 关联影视</div>
        <div className="table-col col-provider" role="columnheader">网盘</div>
        <div className="table-col col-facts" role="columnheader">规格标签</div>
        <div className="table-col col-size" role="columnheader" aria-sort={sizeOrder}>
          <button
            type="button"
            className="resource-size-sort"
            onClick={() => onSort(descending ? "size_asc" : "size_desc")}
            title={descending ? "按体积从小到大排序" : "按体积从大到小排序"}
          >
            体积 <SizeIcon size={13} aria-hidden="true" />
          </button>
        </div>
        <div className="table-col col-channel" role="columnheader">来源频道</div>
        <div className="table-col col-status" role="columnheader">状态</div>
        <div className="table-col col-date" role="columnheader">时间</div>
        <div className="table-col col-actions" role="columnheader">操作</div>
      </div>
      <div className="resource-table-body" role="rowgroup">
        {items.map((item) => (
          <ResourceTableRow
            key={item.id}
            item={item}
            selectedId={selectedId}
            onSelect={onSelect}
            onAction={onAction}
            onCheck={onCheck}
            checkingId={checkingId}
            onCopyNotice={onCopyNotice}
          />
        ))}
      </div>
    </div>
  );
}

/* ==========================================================================
   Optional Asset Cards (Grid View)
   ========================================================================== */
function ResourceAssetCard({
  item,
  selectedId,
  onSelect,
  onAction,
  onCheck,
  checkingId,
}) {
  const { title, detailLabel, badge, episode } = resourceHeading(item);
  const facts = extractResourceFacts(item);
  const isSelected = selectedId === item.id;
  const isChecking = checkingId === item.id;

  return (
    <article
      className={`resource-asset-card ${isSelected ? "selected" : ""}`}
      onClick={() => onSelect(item.id)}
      role="button"
      tabIndex={0}
      onKeyDown={(e) => {
        if (e.key !== "Enter" && e.key !== " ") return;
        e.preventDefault();
        onSelect(item.id);
      }}
      aria-label={detailLabel}
    >
      <div className="resource-card-top">
        <div className="resource-card-provider">
          <ProviderMark provider={item.provider} />
          {item.channel && (
            <span className="resource-card-channel" title={item.channel}>
              {item.channel}
            </span>
          )}
        </div>
        <div className="resource-card-top-badges">
          <StatusDot status={item.availability_status} />
        </div>
      </div>

      <div className="resource-card-body">
        <div className="resource-card-thumb">
          {item.poster_path ? (
            <img src={posterUrl(item.poster_path, "w185")} alt="" loading="lazy" />
          ) : (
            <div className={`resource-card-icon-box ${item.resource_class || "other"}`}>
              {classIcon(item.resource_class)}
            </div>
          )}
        </div>
        <div className="resource-card-main">
          <div className="resource-title-line">
            {badge}
            <h3 className="resource-card-title" title={title}>
              {title}
            </h3>
            {episode}
          </div>
          {item.tmdb_title && item.tmdb_title !== title && (
            <p className="resource-card-relation" title={item.tmdb_title}>
              关联作品: {item.tmdb_title} {item.year ? `(${item.year})` : ""}
            </p>
          )}
        </div>
      </div>

      <div className="resource-card-dotted-divider" aria-hidden="true" />

      <div className="resource-card-facts">
        {item.summary?.total_size > 0 && (
          <span className="resource-fact-pill" title="文件体积">{formatBytes(item.summary.total_size)}</span>
        )}
        {facts.map((fact, idx) => (
          <span key={idx} className={`resource-fact-pill ${fact.type}`} title={fact.label}>
            <span>{fact.label}</span>
          </span>
        ))}
      </div>

      <div className="resource-card-actions" onClick={(e) => e.stopPropagation()}>
        <button type="button" className="resource-card-btn" onClick={() => onAction(item.id, "copy")}>
          <Clipboard size={13} />
          <span>复制</span>
        </button>
        <button type="button" className="resource-card-btn" onClick={() => onAction(item.id, "open")}>
          <ExternalLink size={13} />
          <span>打开</span>
        </button>
        <button
          type="button"
          className="resource-card-btn icon-only"
          disabled={isChecking || !item.provider?.can_check}
          onClick={() => onCheck(item.id)}
        >
          <RefreshCw size={13} className={isChecking ? "spin" : ""} />
        </button>
      </div>
    </article>
  );
}

/* ==========================================================================
   High-Density Person Row Component
   ========================================================================== */
function GroupRow({ group, onOpen, kind = "person" }) {
  const availability = group.availability_counts || {};
  const isSeries = kind === "series";
  const Icon = isSeries ? Folder : UserRound;
  return (
    <div
      className="resource-person-dense-row"
      role="row"
      tabIndex={0}
      onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && (e.preventDefault(), onOpen(group.id))}
      aria-label={`查看 ${group.title} 的全部资源`}
      onClick={() => onOpen(group.id)}
    >
      <div className="person-avatar-col">
        <Icon size={16} />
      </div>

      <strong className="person-name-col" title={group.title}>
        {group.title}
      </strong>

      <div className="person-count-col">
        <span>
          {formatNumber(group.resource_count)} 条{isSeries ? "链接" : "资源"} <small>({formatNumber(availability.available || 0)} 可用)</small>
        </span>
        {group.summary?.total_size > 0 && <small>已知体积 {formatBytes(group.summary.total_size)}</small>}
      </div>

      <div className="person-tags-col">
        {(group.tags || []).slice(0, 3).map((tag) => (
          <span key={tag} className="person-tag-pill">
            {tag}
          </span>
        ))}
      </div>

      <div className="person-providers-col">
        {(group.providers || []).map((p) => (
          <span key={p.id} className="person-prov-pill">
            {p.label} {p.count}
          </span>
        ))}
      </div>

      <div className="person-arrow-col">
        <ChevronRight size={16} />
      </div>
    </div>
  );
}

export function PersonResources({
  group,
  sort,
  onSort,
  loading = false,
  onBack,
  onPageChange,
  backLabel,
  selectedId,
  onSelect,
  onAction,
  onCheck,
  checkingId,
}) {
  const availability = group.availability_counts || {};
  const isSeries = group.resource_class === "collection";
  const resolvedBackLabel = backLabel || (isSeries ? "返回合集列表" : "返回人物列表");
  const resources = group.resources || [];
  const pages = group.pages ?? 1;
  const current = group.page ?? 1;

  return (
    <section className="resource-library-main" aria-label={`${group.title} 的资源`}>
      <div className="resource-person-detail-top">
        <button type="button" className="resource-back-btn" onClick={onBack}>
          <ArrowLeft size={16} />
          <span>{resolvedBackLabel}</span>
        </button>
        <div className="resource-person-head-info">
          <h2>{group.title}</h2>
          <p>
            {formatNumber(group.resource_count)} 条相关资源 · {formatNumber(availability.available || 0)} 个可用来源
            {group.summary?.total_size > 0 && ` · 已知体积 ${formatBytes(group.summary.total_size)}`}
            {(group.providers || []).length
              ? ` · ${group.providers.map((p) => `${p.label} ${p.count}`).join(" / ")}`
              : ""}
          </p>
        </div>
      </div>

      {loading && !resources.length ? (
        <div className="resource-list-loading" role="status">
          正在加载该分组的资源…
        </div>
      ) : (
        <ResourceTableView
          items={resources}
          sort={sort}
          onSort={onSort}
          selectedId={selectedId}
          onSelect={onSelect}
          onAction={onAction}
          onCheck={onCheck}
          checkingId={checkingId}
        />
      )}

      {pages > 1 && (
        <footer className="resource-library-pagination">
          <button type="button" disabled={loading || current <= 1} onClick={() => onPageChange(current - 1)}>
            上一页
          </button>
          <span>
            第 {current} / {pages} 页 · 共 {formatNumber(group.resource_count)} 条
          </span>
          <button type="button" disabled={loading || current >= pages} onClick={() => onPageChange(current + 1)}>
            下一页
          </button>
        </footer>
      )}
    </section>
  );
}

/* ==========================================================================
   Main Resource Library Component
   ========================================================================== */
export default function ResourceLibrary({
  items = [],
  sort,
  onSort,
  loading,
  grouped = "",
  selectedId,
  onSelect,
  total = 0,
  page = 1,
  pages = 1,
  pageSize = 30,
  onPageChange,
  onPageSizeChange,
  onAction,
  onCheck,
  checkingId,
  layoutMode: layoutModeProp,
  onClearFilters,
  onOpenGroup,
}) {
  const groupKind = grouped === true ? "person" : grouped;
  const isGrouped = Boolean(groupKind);
  const [internalLayoutMode, setInternalLayoutMode] = useState(() => {
    if (typeof window === "undefined") return "table";
    try {
      return localStorage.getItem("panbox-resource-layout-mode") || "table";
    } catch {
      return "table";
    }
  });
  const layoutMode = layoutModeProp || internalLayoutMode;

  const [toast, setToast] = useState("");

  const showToast = (msg) => {
    setToast(msg);
    setTimeout(() => setToast(""), 2000);
  };

  const handleLayoutModeChange = (mode) => {
    setInternalLayoutMode(mode);
    try {
      localStorage.setItem("panbox-resource-layout-mode", mode);
    } catch {}
  };

  return (
    <section
      className="resource-library-main"
      aria-label="资源库"
    >
      {toast && <div className="resource-toast">{toast}</div>}

      {/* Header bar */}
      <header className="resource-library-header">
        <div className="resource-header-left">
          <h1 className="resource-header-title">资源库</h1>
          <p className="resource-header-desc">
            {groupKind === "person"
              ? "按人物自动归类，一览全部人物创作者及其关联的跨网盘资源。"
              : groupKind === "series"
                ? "按系列/合集自动归类，点开一条合集即可查看它的全部来源链接。"
                : "高信息密度资产清单，一屏纵览各网盘资源、技术规格与健康状态。"}
          </p>
        </div>
        <div className="resource-header-count">
          <strong>{formatNumber(total)}</strong>
          <span>{groupKind === "person" ? "位人物" : groupKind === "series" ? "个合集" : "条来源"}</span>
        </div>
      </header>

      {/* Loading state */}
      {loading && (
        <div className="resource-loading-state">
          <LoaderCircle size={24} className="spin" />
          <span>正在检索网盘资产...</span>
        </div>
      )}

      {/* Empty state */}
      {!loading && !items.length && (
        <div className="resource-empty-state">
          <Archive size={36} />
          <strong>没有找到符合条件的资源来源</strong>
          <p>尝试调整网盘筛选、清空搜索词，或等待频道抓取入库</p>
          <button type="button" className="re0-btn re0-btn-primary small" onClick={onClearFilters}>
            清除全部筛选
          </button>
        </div>
      )}

      {/* Grouped Person / Series Rows */}
      {!loading && items.length > 0 && isGrouped && (
        <div className="resource-person-table" role="table" aria-label={groupKind === "series" ? "合集列表" : "人物列表"}>
          <div className="resource-person-table-head" role="row">
            <span className="col-avatar">{groupKind === "series" ? "合集" : "头像"}</span>
            <span className="col-name">{groupKind === "series" ? "合集名称" : "姓名"}</span>
            <span className="col-count">资源与可用</span>
            <span className="col-tags">标签</span>
            <span className="col-providers">网盘平台分布</span>
            <span className="col-arrow">操作</span>
          </div>
          <div className="resource-person-table-body" role="rowgroup">
            {items.map((group) => (
              <GroupRow key={group.id} group={group} onOpen={onOpenGroup} kind={groupKind} />
            ))}
          </div>
        </div>
      )}

      {/* Standard High-Density Table or Optional Grid Cards */}
      {!loading && items.length > 0 && !isGrouped && (
        layoutMode === "table" ? (
          <ResourceTableView
            items={items}
            sort={sort}
            onSort={onSort}
            selectedId={selectedId}
            onSelect={onSelect}
            onAction={onAction}
            onCheck={onCheck}
            checkingId={checkingId}
            onCopyNotice={showToast}
          />
        ) : (
          <div className="resource-asset-grid" role="list" aria-label="来源资产列表">
            {items.map((item) => (
              <ResourceAssetCard
                key={item.id}
                item={item}
                selectedId={selectedId}
                onSelect={onSelect}
                onAction={onAction}
                onCheck={onCheck}
                checkingId={checkingId}
              />
            ))}
          </div>
        )
      )}

      {/* Pagination Footer */}
      {total > 0 && (
        <footer className="resource-library-pagination">
          <div className="resource-page-size">
            <span>每页</span>
            <select
              value={pageSize}
              onChange={(e) => onPageSizeChange?.(Number(e.target.value))}
              aria-label="每页显示条数"
            >
              <option value={30}>30 条</option>
              <option value={50}>50 条 (推荐)</option>
              <option value={100}>100 条 (高密度)</option>
            </select>
          </div>

          <div className="resource-page-nav">
            <button
              type="button"
              className="resource-page-btn"
              disabled={page <= 1}
              onClick={() => onPageChange(page - 1)}
              aria-label="上一页"
            >
              上一页
            </button>
            <span className="resource-page-indicator">
              第 <b>{page}</b> / {pages} 页
            </span>
            <button
              type="button"
              className="resource-page-btn"
              disabled={page >= pages}
              onClick={() => onPageChange(page + 1)}
              aria-label="下一页"
            >
              下一页
            </button>
          </div>

          <div className="resource-page-total">
            共 {formatNumber(total)} {groupKind === "person" ? "位人物" : groupKind === "series" ? "个合集" : "条来源"}
          </div>
        </footer>
      )}
    </section>
  );
}

function DetailValue({ label, children }) {
  return (
    <div className="resource-detail-fact">
      <dt>{label}</dt>
      <dd>{children || "—"}</dd>
    </div>
  );
}

function MessageSource({ message, item }) {
  const { service, channel_name, channel_username, published_at, received_at } = message || {};
  const username = channel_username && "@" + channel_username.replace(/^@+/, "");
  const channel = message ? channel_name : item?.channel;
  return (
    <section className="resource-message-source">
      <div className="resource-section-head">
        <h3><Send size={16} />消息来源</h3>
        {service && service !== "unknown" && <span>{SOURCE_LABELS[service] || service}</span>}
      </div>
      <strong>{channel || username || "未记录频道"}</strong>
      {channel && username && channel !== username && <span>{username}</span>}
      <dl className="resource-detail-facts">
        {published_at && <DetailValue label="发布时间">
          <time dateTime={published_at}>{formatDateTime(published_at, { full: true })}</time>
        </DetailValue>}
        {received_at && <DetailValue label="接收时间">
          <time dateTime={received_at}>{formatDateTime(received_at, { full: true })}</time>
        </DetailValue>}
        {!published_at && !received_at && item?.created_at && <DetailValue label="入库时间">
          <time dateTime={item.created_at}>{formatDateTime(item.created_at, { full: true })}</time>
        </DetailValue>}
      </dl>
    </section>
  );
}

function Recognition({ item, onViewMedia }) {
  const { badge } = resourceHeading(item);
  const matched = item.tmdb_status === "matched";
  const title = (matched && item.tmdb_title) || item.media_title || item.title;
  const summary = item.summary || {};
  const specs = summary.quality_tags?.length ? summary.quality_tags : [item.quality].filter(Boolean);
  return (
    <section className="resource-recognition">
      <div className="resource-section-head">
        <h3><ScanText size={17} />识别结果</h3>
        {matched && item.media_id && onViewMedia && (
          <button type="button" className="resource-text-link" onClick={() => onViewMedia(item.media_id)}>
            在影视库查看 <ChevronRight size={13} />
          </button>
        )}
      </div>
      <div className="resource-recognized-title">
        {badge || <span className="resource-media-type">{CLASS_LABELS[item.resource_class] || "其他"}</span>}
        <strong>{title}{item.year ? " (" + item.year + ")" : ""}</strong>
      </div>
      <div className="resource-recognition-meta">
        {matched ? "TMDB #" + item.tmdb_id : TMDB_LABELS[item.tmdb_status] || "未识别"}
        {summary.total_size > 0 && <span> · 体积 {formatBytes(summary.total_size)}</span>}
      </div>
      {specs.length > 0 && <div className="resource-detail-specs" aria-label="技术标签">
        {specs.map((spec) => <span key={spec}>{spec}</span>)}
      </div>}
    </section>
  );
}

function OriginalMessage({ message, fallback }) {
  const url = safeHttpUrl(message?.message_url);
  const text = message?.raw_text || fallback;
  return (
    <section className="resource-original">
      <div className="resource-section-head">
        <h3><FileText size={16} />原始消息</h3>
        {url && <a className="resource-text-link" href={url} target="_blank" rel="noopener noreferrer">
          查看原帖 <ExternalLink size={13} />
        </a>}
      </div>
      {text ? <pre>{text}</pre> : <p>没有保存原始消息。</p>}
    </section>
  );
}

function MoreMessages({ title, messages }) {
  if (!messages?.length) return null;
  return (
    <details className="resource-fold">
      <summary><ChevronRight size={15} />{title}<span>{messages.length}</span></summary>
      {messages.map((message) => (
        <article key={message.id} className="resource-inspection">
          <MessageSource message={message} />
          <OriginalMessage message={message} />
        </article>
      ))}
    </details>
  );
}

/**
 * Explicit reveal of one share link.
 *
 * Lists and details only carry ``access_code_masked``; the plaintext code comes
 * from ``GET /api/resources/{id}/access``, which the server records in its audit
 * log. The code is shown once revealed (the operator asked for it) and copied to
 * the clipboard on a best-effort basis, because clipboard access can be denied.
 */
function RevealCodeButton({ resourceId }) {
  const [code, setCode] = useState("");
  const [status, setStatus] = useState("idle"); // idle | loading | copied | shown | error

  const reveal = async () => {
    setStatus("loading");
    try {
      const access = await getResourceAccess(resourceId);
      if (!access?.access_code) throw new Error("这条来源没有提取码。");
      setCode(access.access_code);
      try {
        await navigator.clipboard.writeText(access.access_code);
        setStatus("copied");
      } catch {
        setStatus("shown");
      }
    } catch {
      setStatus("error");
    }
  };

  const label = {
    idle: "复制提取码",
    loading: "获取中…",
    copied: "已复制提取码",
    shown: "重新获取",
    error: "重试取提取码",
  }[status];

  return (
    <span className="resource-access-reveal">
      {code && <code>{code}</code>}
      <button
        type="button"
        className="re0-btn small"
        onClick={reveal}
        disabled={status === "loading"}
        title="读取完整提取码（服务端会记录一次审计日志）"
      >
        {label}
      </button>
    </span>
  );
}

function ResourceSettings({ item, onUpdate, onCheck, checking }) {
  const [editing, setEditing] = useState(false);

  function save(event) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    onUpdate(item.id, {
      resource_class: data.get("resource_class"),
      tags: data.get("tags").split(/[\s,，]+/).filter(Boolean),
      notes: data.get("notes"),
    });
    setEditing(false);
  }

  return (
    <details className="resource-fold">
      <summary>
        <ChevronRight size={15} />分享信息与备注
        {item.has_access_code && <span>含提取码</span>}
        {item.last_check_error && <span className="resource-check-error">检查异常</span>}
      </summary>
      <div className="resource-settings">
        <dl className="resource-detail-facts">
          <DetailValue label="分享链接">{item.url_masked}</DetailValue>
          {item.has_access_code && <DetailValue label="提取码">
            <RevealCodeButton resourceId={item.id} />
          </DetailValue>}
          {item.last_checked_at && <DetailValue label="上次检查">
            {formatDateTime(item.last_checked_at, { full: true })}
          </DetailValue>}
          {!editing && <>
            <DetailValue label="资源分类">{CLASS_LABELS[item.resource_class]}</DetailValue>
            {item.tags?.length > 0 && <DetailValue label="标签">{item.tags.join(" · ")}</DetailValue>}
            {item.notes && <DetailValue label="备注">{item.notes}</DetailValue>}
          </>}
        </dl>
        {item.last_check_error && <p className="resource-check-error">{item.last_check_error}</p>}
        {editing ? (
          <form className="resource-edit-form" onSubmit={save}>
            <label>资源分类
              <select name="resource_class" defaultValue={item.resource_class}>
                {Object.entries(CLASS_LABELS).map(([value, label]) => (
                  <option value={value} key={value}>{label}</option>
                ))}
              </select>
            </label>
            <label>标签（空格分隔）<input name="tags" defaultValue={item.tags?.join(" ")} /></label>
            <label>备注<textarea name="notes" defaultValue={item.notes} rows="3" /></label>
            <div className="resource-detail-actions">
              <button type="submit" className="re0-btn re0-btn-primary small">保存修改</button>
              <button type="button" className="re0-btn small" onClick={() => setEditing(false)}>取消</button>
            </div>
          </form>
        ) : (
          <div className="resource-detail-actions">
            <button type="button" className="re0-btn small" onClick={() => setEditing(true)}>编辑</button>
            {item.provider?.can_check && (
              <button type="button" className="re0-btn small" disabled={checking} onClick={() => onCheck(item.id)}>
                <RefreshCw size={13} className={checking ? "spin" : ""} />
                {checking ? "检查中…" : "检查链接"}
              </button>
            )}
          </div>
        )}
      </div>
    </details>
  );
}

function RelatedResources({ sources, onAction }) {
  if (!sources?.length) return null;
  return (
    <details className="resource-fold">
      <summary><ChevronRight size={15} />同作品的其他资源<span>{sources.length}</span></summary>
      <div className="resource-related-grid">
        {sources.map((source) => (
          <button
            type="button"
            key={source.id}
            className="resource-related-item"
            onClick={() => onAction(source.id, "select")}
          >
            <ProviderMark provider={source.provider} compact />
            <span className="resource-title-line">
              <span className="related-title" title={source.title}>{source.title}</span>
              {resourceHeading(source).episode}
            </span>
            <StatusDot status={source.availability_status} />
          </button>
        ))}
      </div>
    </details>
  );
}

export function ResourceDetail({
  item,
  loadError,
  onRetry,
  onClose,
  onAction,
  onCheck,
  checking,
  onUpdate,
  onViewMedia,
  open = false,
}) {
  const dialogRef = useRef(null);
  useDialogFocus({ open, dialogRef, onClose });
  if (!open) return null;

  const [original, ...others] = item?.original_messages || [];
  const heading = item && resourceHeading(item);
  return (
    <div className="resource-modal-overlay" data-modal-overlay onClick={onClose} role="presentation">
      <div
        className="resource-modal-dialog"
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="resource-modal-title"
        tabIndex={-1}
        onClick={(e) => e.stopPropagation()}
      >
        <header className="resource-modal-head">
          <h2 id="resource-modal-title">
            <span title={heading?.title}>{heading?.title || "资源详情"}</span>
            {heading?.episode}
          </h2>
          {item && <span className="resource-modal-id">来源 #{item.id}</span>}
          <button type="button" className="icon-only" onClick={onClose} aria-label="关闭详情弹窗">
            <X size={18} />
          </button>
        </header>
        {loadError ? (
          <div className="resource-detail-error" role="alert">
            <strong>资源详情加载失败</strong>
            <span>{loadError}</span>
            <button type="button" className="re0-btn re0-btn-primary" onClick={() => {
              dialogRef.current?.focus();
              onRetry();
            }}>
              <RefreshCw size={14} />重试
            </button>
          </div>
        ) : !item ? (
          <div className="resource-detail-loading" role="status">
            <LoaderCircle size={20} className="spin" />正在载入来源详情…
          </div>
        ) : (
          <>
            <div className="resource-modal-body">
              <div className="resource-inspection">
                <div className="resource-overview">
                  <MessageSource message={original} item={item} />
                  <Recognition item={item} onViewMedia={onViewMedia} />
                </div>
                <OriginalMessage message={original} fallback={item.raw_text} />
              </div>
              <MoreMessages title="其他原始消息" messages={others} />
              <MoreMessages title="重复投稿" messages={item.repeat_messages} />
              <ResourceSettings item={item} onUpdate={onUpdate} onCheck={onCheck} checking={checking} />
              <RelatedResources sources={item.related_sources} onAction={onAction} />
            </div>
            <footer className="resource-modal-foot">
              <div className="resource-detail-actions">
                <ProviderMark provider={item.provider} compact />
                <StatusDot status={item.availability_status} />
              </div>
              <div className="resource-detail-actions">
                {item.provider?.id !== "ed2k" && (
                  <button type="button" className="re0-btn re0-btn-ghost" onClick={() => onAction(item.id, "open")}>
                    <ExternalLink size={14} />打开分享
                  </button>
                )}
                <button type="button" className="re0-btn re0-btn-primary" onClick={() => onAction(item.id, "copy")}>
                  <Clipboard size={14} />复制链接
                </button>
              </div>
            </footer>
          </>
        )}
      </div>
    </div>
  );
}
