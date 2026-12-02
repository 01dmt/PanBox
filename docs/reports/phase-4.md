# 第四阶段实施报告：前端交互、无障碍与浏览器验收

| 项目 | 结果 |
| --- | --- |
| 状态 | 已通过最终验收 |
| 范围 | 安全链接打开、键盘交互、请求取消/超时、响应式构建 |

## 已完成

- 新增 `frontend/src/lib/links.js`：仅允许 HTTP/HTTPS 新窗口打开；ED2K 改为复制并提示使用下载客户端；非法 scheme 拒绝。
- App、Inspector、电影详情使用统一链接 helper，避免 ED2K 进入 `window.open`。
- API 请求统一支持外部 `signal` 和默认 timeout；卸载/新请求可取消，超时转为稳定中文错误提示。
- 品牌入口改为原生 button；卡片已有键盘行为补齐 Space，避免只支持 Enter 的伪按钮交互。
- 资源列表字段继续拆分，避免前端详情需求驱动列表读取 raw_text。
- 新增无依赖 `useDialogFocus()`：打开时进入 dialog、Tab/Shift+Tab 循环、Escape 关闭、关闭后回到触发元素，并使用 `inert` 隔离背景；已接入入库详情、手动入库、资源详情和移动端 Inspector Drawer。
- 自定义 tablist 支持 ArrowLeft/ArrowRight/Home/End，tab/tabpanel 关联、`aria-selected`、roving `tabIndex` 和 Enter/Space 行为已覆盖。
- 最终浏览器复测发现资源库有数据时存在 `filters is not defined` 白屏，已在 `ResourceLibrary.jsx` 修复为使用 `groupKind`，并补齐资源卡片 Space 键行为；重新 build 后资源库正常渲染。
- 资源库布局切换统一由 `App.jsx` 传入受控状态，紧凑清单/资产卡片模式实际切换并在刷新后保持；资产卡片模式已实测可打开详情。

## 浏览器验收证据

- Chrome 本地服务使用脱敏临时数据库、mock 数据和临时管理令牌验收，未连接生产数据库或真实外部写接口。七个一级页面 × 六种视口的验收矩阵如下：

  | 页面 | 375×812 | 768×1024 | 1024×768 | 1280×800 | 1440×900 | 1960×1113 |
  | --- | :---: | :---: | :---: | :---: | :---: | :---: |
  | `/dashboard` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
  | `/movies` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
  | `/tv` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
  | `/resources` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
  | `/pending` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
  | `/imports` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
  | `/settings` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |

  每个单元均确认有实际 DOM 内容、`scrollWidth === clientWidth` 且无横向溢出；应用控制台 error/warn 为 0。深链接 `/resources?group=all&resource=1` 和 `/imports?status=imported` 可直接加载。
- 六种视口（375×812、768×1024、1024×768、1280×800、1440×900、1960×1113）均已检查无横向溢出；视口工具与浏览器 `innerWidth` 有轻微差异，但每个尺寸均通过。
- 资源分类 tab 的 ArrowRight、浏览器前进/后退与 URL 状态恢复通过；消息详情和资源详情均实测 Tab 不逃出弹窗、Escape 关闭、焦点返回原触发按钮。
- 手动入库弹窗实测打开后焦点进入关闭按钮，Tab 在弹窗内循环，Escape 关闭并回到「手动入库」按钮；打开时背景 header、页面主体和移动导航均为 `inert`，关闭后恢复。
- 资源详情弹窗实测打开焦点留在 dialog 内，Tab 在内部移动，Escape 关闭并回到原资源行；详情内容和复制/打开/重新检查操作可见。
- 资源库资产卡片模式实测渲染来源卡片，使用 Space 键可打开详情；清单模式和卡片模式均无应用错误。
- 新标签页最终控制台无应用错误/警告；历史日志中的 `ReferenceError: filters is not defined` 来自修复前构建，已不再复现。剩余的 `chrome-extension://nngceckbapebfimnlniiiahkandclblb` `insertBefore` 错误来自 Chrome autofill 扩展，不是 PanBox 应用代码。
- 前端 `npm test` 6/6 通过，覆盖 API signal/取消、URL 状态、ED2K/安全链接、tablist 键盘行为和链接 helper；最终 `npm run build` 成功（1607 modules transformed），`git diff --check` 通过。

## 边界与后续观察

- 本轮以 Chrome 为主，未覆盖 Safari/Firefox；未使用真实生产数据库和真实外部写接口。
- 浏览器验收使用临时脱敏数据，未声称代表生产数据规模下的视觉密度或网络性能。
