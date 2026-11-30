# 2026-11-30 统一页面骨架（待匹配 / 入库记录 / 仪表盘 / 设置）

## What was done

- 新增 `frontend/src/components/PageShell.jsx`，提供三个共用组件：
  - `PageHeader`：页面标题 + 右侧动作区，统一字号、位置和按钮样式（`page-btn`）。
  - `StatTile`：指标块，可带图标色调和点击跳转；仪表盘三张指标卡、入库记录两张统计卡改用它。
  - `EmptyState`：空状态（图标 + 一句话 + 可选下一步按钮），`compact` 用于仪表盘卡片内的小空状态。
- 四个页面改用统一骨架：
  - 待匹配：去掉英文小标题和说明段落，动作按钮和 TMDB 未配置提示进页头右侧；空列表改用 `EmptyState`。
  - 入库记录：原渐变大卡片拆成「页头 + 指标条」，两个动作按钮进页头右侧；列表空状态改用 `EmptyState`，去掉说明句。
  - 仪表盘：页头（含骨架屏、加载失败两种状态）改用 `PageHeader`；指标卡改用 `StatTile`，「点击排查」字样由箭头图标承担；五处图表空状态改用 `EmptyState compact`。
  - 设置：不再使用旧版 `Topbar` 小标题，改用 `PageHeader`。
- 页面外边距统一为 `.page-shell`（桌面 22/24/32px，手机 16/12/88px）。
- `styles.css` 末尾新增「统一页面骨架」样式区块；删除被替换后无人引用的旧样式（`dash-top`、`dash-kpi*`、`dash-empty`、`pending-top*`、`pending-empty`、`ingestion-hero*`、`ingestion-stat*`、`ingestion-empty*`、`ingestion-action-button` 及其响应式规则）。

## Testing

- `cd frontend && npm run build`：通过。
- `git diff --check`：通过。
- 在演示库（`data/demo/demo.db`）上起服务，桌面 1440×900 下逐页检查：四页标题位置和字号完全一致（x=24、y=89、25px），不再出现旧版英文小标题和顶栏。
- 手机 375×812 下逐页截图：页头换行正常，入库记录指标两列，设置页分区纵向排列。
- 仪表盘三张指标卡点击分别跳到 `/pending`、`/resources`、`/imports?status=failed`；浏览器控制台无报错。
- 未运行后端 `unittest`：本次只改前端文件。

## Notes

- 资源库、电影、剧集页不在本次范围内，未改动。
- 仪表盘内的消息详情弹窗仍使用 `dash-kicker` 等原样式，未纳入本次统一。
- Changed files：`frontend/src/App.jsx`、`frontend/src/components/PageShell.jsx`（新增）、`frontend/src/components/PendingView.jsx`、`frontend/src/components/ImportView.jsx`、`frontend/src/components/Dashboard.jsx`、`frontend/src/components/SettingsView.jsx`、`frontend/src/styles.css`、本日志。
- Rollback：回退本次提交即可，无数据和接口变化。
