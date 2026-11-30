import { ChevronRight } from "lucide-react";

// 统一页面骨架：待匹配、入库记录、仪表盘、设置共用的页头、指标块和空状态。
// 样式集中在 styles.css 的「统一页面骨架」区块。

export function PageHeader({ title, children }) {
  return (
    <header className="page-head">
      <h1>{title}</h1>
      {children ? <div className="page-head-actions">{children}</div> : null}
    </header>
  );
}

// tone 只给图标上色：accent / amber / green / coral；onClick 存在时整块可点击。
export function StatTile({ icon, label, value, note, tone = "accent", onClick }) {
  const body = (
    <>
      <span className="stat-tile-head">
        {icon ? <span className={`stat-tile-icon ${tone}`}>{icon}</span> : null}
        <span>{label}</span>
        {onClick ? <ChevronRight size={13} aria-hidden="true" /> : null}
      </span>
      <strong>{value}</strong>
      {note ? <small>{note}</small> : null}
    </>
  );
  return onClick
    ? <button type="button" className="stat-tile" onClick={onClick}>{body}</button>
    : <div className="stat-tile">{body}</div>;
}

// compact 用于卡片内部的小空状态（如仪表盘图表无数据）。
export function EmptyState({ icon, title, children, compact = false }) {
  return (
    <div className={`empty-state ${compact ? "compact" : ""}`}>
      {icon ? <span className="empty-state-icon" aria-hidden="true">{icon}</span> : null}
      <strong>{title}</strong>
      {children}
    </div>
  );
}
