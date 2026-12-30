# PanBox API 安全边界与部署说明

本文档描述当前 FastAPI 服务的凭据体系、权限矩阵、CORS/CSRF 策略、输入限制与脱敏规则，是第一阶段（安全边界、API 契约与敏感数据治理）的交付物之一。任何新增路由都必须先在这里归类，再实现。

## 1. 三类凭据，互不通用

| 凭据 | 传输方式 | 作用范围 | 说明 |
| --- | --- | --- | --- |
| 管理令牌 | `X-Admin-Token` 请求头 | 全部管理读写接口 | 浏览器与运维脚本使用；服务端首次启动生成，绝不通过 API 返回 |
| 公共查询 Key | `X-API-Key` 请求头 | `GET /api/media/tmdb/{tmdb_id}/resources` | 只读资源查询；始终返回脱敏结果；兼容接受 `include_links=true` 但忽略该参数 |
| 接入 Key | `Authorization: Bearer <key>` | `POST /api/v1/ingestion/messages`、`GET /api/v1/ingestion/messages/{id}` | 外部消息转发方使用；由设置页或 `INGESTION_API_KEY` 配置 |

服务端对三类凭据分别使用常量时间比较（`hmac.compare_digest`），任何一类凭据都不能通过另一类接口：`X-API-Key` 打不开管理接口，管理令牌不能当接入 Key，接入 Key 也不能读管理数据。

### 1.1 管理令牌的来源与轮换

优先级：环境变量 `MEDIA_ADMIN_TOKEN` → 文件 `data/admin-token` → 首次启动自动生成（权限 `600`）。

```bash
# 查看当前令牌（服务器本机执行）
cat data/admin-token

# 轮换：删除文件后重启，服务会生成新令牌；浏览器下次请求会重新要求输入
rm data/admin-token && ./scripts/start.sh
```

- 令牌至少 16 个字符；`MEDIA_ADMIN_TOKEN` 过短会让服务启动失败（fail closed），而不是静默放开。
- 令牌写进 `data/`（已在 `.gitignore` 中），不进入镜像、不入库、不写日志。
- 浏览器把令牌存在 `localStorage`（键名 `panbox.admin-token`），设置页「管理访问 → 更换管理令牌」可随时清除重填。
- 忘记令牌时不需要改代码：`cat data/admin-token` 或删除文件重启即可。

## 2. 权限矩阵

`admin` = 同时满足「管理令牌正确」「来源 IP 在 `MEDIA_ADMIN_NETWORKS` 内」「`Origin` 为空或同源（或在 `MEDIA_ALLOWED_ORIGINS` 白名单）」。任何一个条件不满足都会被拒绝。

### 2.1 公开（无凭据）

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/health` | 部署就绪检查，返回数据库、队列和外部服务配置状态。HTTP 200 时仍需检查 `ok` 和 `database` |
| `GET /api/health/live` | 容器存活检查，只检查服务进程 |
| `GET /api/channel-avatar/{username}` | 频道头像缓存图，不含内部字段 |
| `GET /`、`GET /assets/*` 等静态路径 | 前端构建产物 |

### 2.2 公共查询 Key

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/media/tmdb/{tmdb_id}/resources` | 可传 `media_type=movie` 或 `tv`，省略且同号有歧义时返回 409。无论是否携带 `?include_links=true` 都只返回脱敏结果。完整链接/访问码不通过公共查询 Key 暴露 |

公共响应中的 `url_masked` 仅显示受支持的网盘域名及占位符，ED2K 仅显示协议及占位符，不返回文件哈希。公共查询与接入 Key 留空时相应接口停用，旧模板固定值也会被拒绝。

### 2.3 接入 Key（Webhook）

| 方法与路径 | 说明 |
| --- | --- |
| `POST /api/v1/ingestion/messages` | 保存原始消息并异步处理，返回 `202`（只含 `accepted`/`id`/`event_id`/`status`/`duplicate`） |
| `GET /api/v1/ingestion/messages/{id}` | 查询接收结果，只返回状态白名单：`id`、`event_id`、`service`、`status`、`received_at`、`processed_at`、`media_ids`、`links[]`（`provider`/`source_type`/`status`/`media_id`） |

接入 Key 交给外部转发程序，不等于管理员：原文、原始 JSON、频道身份、错误文本和分享链接（含访问码）都不在这条读取路径上，需要时用管理令牌调用 `/api/ingestion/records/{id}`。

### 2.4 管理接口（`X-Admin-Token` + 网段 + 来源）

读写一律需要管理凭据；`GET` 不会因为「只是读取」而放宽。

```text
GET    /api/config                 GET    /api/stats
GET    /api/dashboard/overview     GET    /api/share-audit
GET    /api/imports                GET    /api/ingestion/records
GET    /api/ingestion/records/{id} GET    /api/media/filters
GET    /api/media                  GET    /api/media/{id}
GET    /api/resources              GET    /api/resources/group
GET    /api/resources/filters      GET    /api/resources/{id}
GET    /api/series                 GET    /api/series/{id}
GET    /api/tmdb/search            GET    /api/v1/settings/ingestion
POST   /api/import                 POST   /api/tmdb/sync
POST   /api/share-audit/pause      POST   /api/ingestion/reprocess
POST   /api/ingestion/retry-failed POST   /api/ingestion/records/{id}/retry
POST   /api/media/{id}/candidates  POST   /api/media/{id}/candidates/{cid}/reject
POST   /api/media/{id}/tmdb/link   POST   /api/media/{id}/tmdb/unlink
PATCH  /api/media/{id}             POST   /api/resources/{id}/check
PATCH  /api/resources/{id}         POST   /api/v1/settings/ingestion
GET    /api/resources/{id}/access  GET    /api/openapi.json（仅 MEDIA_ENABLE_API_DOCS=1）
```

`GET /api/openapi.json` 只在 `MEDIA_ENABLE_API_DOCS=1` 时注册，并且同样需要管理令牌 + 管理网段。不提供 Swagger 页面：浏览器无法附加令牌头，查询串令牌会留在历史记录里，需要 schema 时用 `curl -H 'X-Admin-Token: …'`。

### 2.5 完整链接（reveal）

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/resources/{id}/access` | 返回 `url`、`access_code`、`can_open`；需要管理令牌，写审计日志 |

列表、分组和公共接口只有 `url_masked`、`access_code_masked`、`has_access_code`。资源详情与作品详情保留一个完整 `url` 字段（管理界面的打开/复制需要，读取时记一条「管理详情读取」日志）；单独取提取码走这个 reveal 接口，它会额外记一条「返回完整分享链接」日志，两条日志都不写链接内容。

默认启动时，`panbox.audit` 将操作类型、资源或作品 ID 和客户端地址写入标准错误流。Uvicorn 的 HTTP 访问日志和 WebSocket 握手日志省略查询参数。反向代理需单独配置日志字段，避免记录查询参数和认证请求头。

## 3. CORS、CSRF 与来源控制

```
MEDIA_ALLOWED_ORIGINS=            # 默认空 = 只允许同源，不发送任何 CORS 头
MEDIA_ALLOWED_ORIGINS=http://127.0.0.1:5173   # 开发模式（Vite）
```

- 默认配置下 `Access-Control-Allow-Origin` 完全不下发，浏览器跨站脚本读不到任何 API 响应。
- 管理令牌放在自定义请求头里，跨站请求会触发预检；预检不通过就不可能发出写请求。
- 每个管理请求另外校验：`Origin` 缺失或与 `Host` 同源、或在白名单内；`Sec-Fetch-Site: cross-site` 一律拒绝；`Origin: null` 一律拒绝。
- 全程不使用 Cookie，因此不存在基于 Cookie 的 CSRF；令牌本身就是 CSRF 凭据。
- `*` 通配符不被支持，配置阶段直接报错。
- 反向代理必须保留原始 `Host` 头，否则同源判断会失败（API 返回 `403 请求来源不被允许。`）。

`MEDIA_ADMIN_NETWORKS` 现在约束**全部管理接口**（不再只是两个设置接口）：

```
MEDIA_ADMIN_NETWORKS=127.0.0.1/32,::1/128       # 默认仅本机
MEDIA_ADMIN_NETWORKS=127.0.0.1/32,10.10.10.0/24 # NAS 局域网
```

网段只是第二道边界。经过反向代理时客户端地址可能都变成 `127.0.0.1`，此时仍然必须有管理令牌才能调用管理接口；不要因为「在内网」而关闭令牌。

## 4. 输入限制

| 限制 | 默认值 | 配置 |
| --- | --- | --- |
| 单次请求体上限（含无 `Content-Length` 的分块请求） | 8 MB | `MEDIA_MAX_BODY_BYTES` |
| Webhook 整个 JSON（序列化后字节） | 256 KB | `MEDIA_MAX_WEBHOOK_BYTES` |
| Webhook JSON 嵌套深度 / 节点数 / 数组长度 / 字段名 | 8 层 / 4000 / 500 / 200 字符 | 常量（`backend/api_models.py`） |
| 请求 JSON 中的数字字面量 | 4300 位（超出直接 `400`，不进入解析） | 常量（`BodyLimitMiddleware`） |
| 导入文本 | 4,000,000 字符 | 模型常量 `MAX_IMPORT_TEXT` |
| Webhook 原始消息 | 512 KB | `MAX_MESSAGE_TEXT`（与 `ingestion.receive` 一致） |
| 批量 limit | 1–1000（重处理/重试）、1–100（TMDB 同步） | 请求模型 |
| 列表分页 | `page ≥ 1`、`1 ≤ page_size ≤ 100` | 查询参数 |
| 排序/筛选枚举 | 非法值返回 `400`；未知字段返回 `422` | repository + 模型 |
| TMDB 搜索 | 每分钟 30 次，`q ≤ 120` 字符，`page ≤ 20` | `MEDIA_TMDB_SEARCH_PER_MINUTE` |
| 频道头像下载 | 每分钟 60 次，未入库频道不联网；失败结果缓存 10 分钟 | `MEDIA_AVATAR_FETCH_PER_MINUTE` |
| 资源标签 | 最多 20 个，每个 1–40 字符 | 请求模型 |

请求模型统一 `extra="forbid"`：拼错字段名会得到 `422`，不会被静默忽略。

## 5. 错误响应

所有错误都是 JSON，并且一定带 `error` 字段：

```json
{"error": "请求参数无效。", "fields": [{"field": "body.media_type", "message": "Input should be 'movie', 'tv' or 'unknown'"}]}
{"error": "需要有效的管理令牌。", "code": "admin_token_required"}
{"error": "服务器处理请求时发生错误。"}
```

| 状态码 | 含义 |
| --- | --- |
| `400` | 业务参数/枚举非法 |
| `401` | 缺少或错误的凭据（`WWW-Authenticate` 说明凭据类型） |
| `403` | 网段或来源不允许 |
| `404` | 资源不存在；也用于未启用的 API 路径（含默认关闭的文档） |
| `413` | 请求体或 Webhook JSON 超过上限（分块请求同样生效） |
| `422` | 请求模型校验失败，`fields` 指出具体字段 |
| `429` | TMDB 搜索超出预算 |
| `502` / `503` | 外部服务失败 / 未配置 |

`400` 只会回显「像业务提示」的文本：长度不超过 300 字符、且不含路径/SQL/traceback 片段，否则统一替换为「请求参数无效。」。不返回 traceback、SQL、文件路径或外部响应原文；服务端异常只写日志。

## 6. 响应脱敏

| 场景 | 规则 |
| --- | --- |
| 公共查询 API 默认 | 字段白名单；`url_masked`、`access_code_masked`、`has_access_code`；不返回 `raw_text`、`metadata_json`、`import_source_path`、候选证据、原始消息 |
| 管理资源列表 / 分组 | 只有 `url_masked`、`access_code_masked`、`has_access_code`；没有 `url`、没有明文 `access_code` |
| 管理资源详情 | 保留一个完整 `url`（打开/复制用）与已遮盖的原文；没有独立明文 `access_code` 字段，完整链接/提取码走 `/api/resources/{id}/access` |
| Webhook 状态读取 | 只有状态白名单，不含原文、原始 JSON、频道、链接、错误文本 |
| 公共查询 API `include_links=true` | 为旧客户端保留的兼容参数；参数被忽略，仍只返回 `url_masked`、`access_code_masked`、`has_access_code`，不追加明文字段 |
| 管理作品详情 | 保留 `url`、候选证据；去掉每条来源的 `raw_text`/`search_text`/`import_source_path`（本地绝对路径永不出现）和原始消息的 `raw_json` |
| 管理来源详情 | 保留运维需要的原文，但访问码/密码经 `redact()` 处理 |
| 入库记录 | 原始正文与接收 JSON 只通过管理接口返回 |
| `/api/imports` | 不返回 `source_path`（宿主绝对路径），只给文件名、类型、哈希与计数 |
| `/api/config` | 只返回 `tmdb_configured`、`tmdb_auth_mode`、`db_location: "local-sqlite"`，不含真实路径与凭据 |

字段白名单集中在 `backend/api_dto.py`；新增数据库列不会自动出现在公共响应里。

### 6.1 安全响应头

所有响应（API 与静态资源）都带：

```text
X-Content-Type-Options: nosniff
X-Frame-Options: DENY
Referrer-Policy: no-referrer
Content-Security-Policy: default-src 'self'; base-uri 'none'; object-src 'none';
  frame-ancestors 'none'; img-src 'self' data: https://image.tmdb.org https://*.tmdb.org https://*.telesco.pe;
  style-src 'self' 'unsafe-inline'; script-src 'self'; font-src 'self' data:; connect-src 'self'
```

管理令牌存在 `localStorage`，所以 XSS 的后果是令牌泄露——CSP 把可执行脚本限制在同源构建产物上，`frame-ancestors` 防点击劫持。新增外部图片域名或第三方脚本时必须同步修改这里的 CSP。

## 7. legacy 入口

`backend/server.py` 已不再实现 HTTP 路由。`python app.py serve --legacy` 仍可启动，但它只会打印废弃提示并启动**同一个**受保护的 FastAPI 应用，因此不存在绕过鉴权的旁路服务。`tests/test_server_shim.py` 会在这条路径被重新引入时失败。

## 8. 部署检查清单

1. `.env` 设置 `MEDIA_ADMIN_TOKEN`（推荐，便于容器化轮换）或首次启动后从 `data/admin-token` 读取并妥善保存。
2. 通过 HTTPS 反向代理暴露时，只放行 `/api/v1/ingestion/messages*` 与公共查询接口；管理接口建议只在内网/VPN 可达。
3. 反向代理保留 `Host` 头，设置请求体上限（建议与 `MEDIA_MAX_BODY_BYTES` 一致），并启用访问日志。
4. 不要公开 `/api/openapi.json`；如确需调试，临时设置 `MEDIA_ENABLE_API_DOCS=1`，用 `curl -H 'X-Admin-Token: …'` 取 schema，并确保只有管理网段可访问。
5. 轮换任一 Key 后，检查浏览器是否需要重新输入管理令牌（设置页「更换管理令牌」）。
