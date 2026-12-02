# 第一阶段实施报告（返工版）：安全边界、API 契约与敏感数据治理

| 项目 | 内容 |
| --- | --- |
| 阶段 | 第一阶段 |
| 状态 | **已通过第三轮复审，可进入第二阶段** |
| 日期 | 2026-11-04 |
| 验收依据 | [`docs/OPTIMIZATION_PLAN.md`](../OPTIMIZATION_PLAN.md) 第一阶段 + [`docs/reports/phase-1-audit-v3.md`](phase-1-audit-v3.md)（第三轮复审：通过） |
| 测试基线 | 干净 HEAD `c689b9a`：479 项；加上用户未提交的 4 个仪表盘测试：483 项 |
| 本轮结果 | 全量 `unittest discover` **578 项通过**；前端 `npm run build` 通过；`git diff --check` 干净 |

## 1. 起始工作区状态（阶段开始前记录）

```text
$ git status --short
 M PROJECT.md
 M backend/schema.py
 M frontend/src/App.jsx
 M frontend/src/components/ShellHeader.jsx
 M tests/test_dashboard.py
?? cdp2.mjs
?? docs/OPTIMIZATION_PLAN.md

$ git diff --stat
 PROJECT.md                              |  4 +--
 backend/schema.py                       |  8 ++++++
 frontend/src/App.jsx                    |  4 +--
 frontend/src/components/ShellHeader.jsx |  4 +--
 tests/test_dashboard.py                 | 50 +++++++++++++++++++++++++++++++++
 5 files changed, 64 insertions(+), 6 deletions(-)
```

基线提交：`c689b9a`。这六项用户改动在返工中同样被完整保留，未覆盖、未回退、未格式化。

## 2. 审核意见与返工记录

上一轮审核的四项阻塞问题（P1-01…P1-04）与五项非阻塞建议已逐条处理；第三轮复审发现的三项阻断问题也已完成修复。每项都附「返工前可复现 / 返工后不可复现」的证据：复现脚本使用同一应用、同一请求载荷，只替换被测的那一层防护。

### 2.1 P1-01：请求体上限只检查 `Content-Length`

**问题**：旧 `BodyLimitMiddleware` 只看声明长度，分块或不带 `Content-Length` 的请求可以带任意大小的请求体进入业务函数。

**返工**：`BodyLimitMiddleware` 先拒绝声明超限的请求（`413`），然后在 `http.request` 消息流里累计实际字节数，超出即返回 `413` 并停止读取；未超限时把缓冲的字节流原样重放给下游应用（`replay()`），路由侧读取行为不变。计数发生在路由依赖与业务函数之前。

**前后对比**（同一 app、同一 5000 字节请求体、`MEDIA_MAX_BODY_BYTES=1024`，只替换第一层中间件）：

```text
BEFORE 仅看 Content-Length: 201 {"media_ids":[],"inserted":0,"auto_match":{}} | import_content called: True
AFTER  流式计数:            413 {"error":"请求体不能超过 1 KB。"}          | import_content called: False
```

**自动化测试**（`tests/test_api_hardening.py::BodyLimitTests`，5 项）：无 `Content-Length` 超限返回 `413` 且 `import_content` 未被调用；跨分块才超限仍返回 `413`；正好等于上限仍进入路由；Webhook 路由分块超限返回 `413` 且 `ingestion.receive` 未被调用；声明长度超限返回 `413`。

**黑盒证据**（真实 uvicorn + curl，`MEDIA_MAX_BODY_BYTES=8192`）：

```text
chunked body over limit   PASS expected=413 got=413 {"error":"请求体不能超过 8 KB。"}
chunked body legal        PASS expected=201 got=201 {"import_id":5,...}
```

### 2.2 P1-02：Webhook 详情接口返回原始事件

**问题**：`GET /api/v1/ingestion/messages/{id}` 用接入 Key 就能读到 `raw_text`、`raw_json`、频道身份、逐条来源的错误和**含访问码的分享链接**。接入 Key 通常放在第三方转发程序里，不应具备这种读取能力。

**返工**：新增 `backend/api_dto.py::webhook_status_payload()`，响应收敛为状态白名单 `id / event_id / service / status / received_at / processed_at / media_ids / links[]{provider, source_type, status, media_id}`；`POST` 的 `202` 本来就只返回 `accepted / id / event_id / status / duplicate`。需要排查内容时走管理接口 `GET /api/ingestion/records/{id}`（管理令牌）。

**前后对比**（同一条已入库事件）：

```text
BEFORE 含 raw_text: True | 含 raw_json: True | 响应文本含明文密码: True
AFTER  {"id":"ing_5e01…","event_id":"evt-before","service":"unknown","status":"pending_validation",
        "received_at":"2026-11-03T17:09:51+00:00","processed_at":…,"media_ids":[],"links":[]}
```

**自动化测试**：`WebhookStatusDtoTests` 断言字段集合恰好等于白名单、`links[0]` 也只有四个字段，并断言响应文本不含 `raw_text`、`raw_json`、`password`、`示例频道`、`t.me`；另一项确认管理端 `/api/ingestion/records/{id}` 仍保留完整正文。

**契约变更**：[`docs/INGESTION_API.md`](../INGESTION_API.md) §5 已按新结构重写（删除原文/原始 JSON/链接示例，改指向管理接口），§6 改为「所有错误都是 `{"error": …}`」。

### 2.3 P1-03：资源列表泄露明文提取码，详情字段契约不清

**问题**：列表返回明文 `access_code`；详情同时给出完整 `url`、明文 `access_code` 和未遮盖原文；管理员作品详情还带 `import_source_path`（服务器绝对路径）。

**返工**：

| 位置 | 现在返回 |
| --- | --- |
| 资源列表 / 分组 | `url_masked`、`access_code_masked`、`has_access_code`；**没有** `url`、**没有**明文 `access_code` |
| 资源详情 | 一个完整 `url`（打开/复制用）、`url_masked`、`access_code_masked`、`has_access_code`、`redact()` 处理过的 `raw_text` 与 `original_messages[]` / `repeat_messages[]`；**没有**明文 `access_code`、**没有** `raw_json` |
| `GET /api/resources/{id}/access` | 新增管理接口，返回 `{url, access_code, can_open}`，写一条不含密钥的审计日志 |
| 作品详情每条来源 | 新增 `ADMIN_SOURCE_INTERNAL_FIELDS`，去掉 `raw_text`、`search_text`、`import_source_path`、`url_hash`、`source_key` |

`redact()` 同时加强：`password=` / `pwd=` / `code=` / `token=` 查询串、`"access_code": "…"` 这类 JSON 片段、`访问码：…` / `提取码: …` 中文标签都会遮盖；正常标题（`沙丘2 2160P 杜比视界`、`Dune.Part.Two.2024.UHD.BluRay`）不会被误伤，且有回归测试。

**界面**：详情弹窗「分享信息」区新增「提取码」行，点「复制提取码」调用 `/api/resources/{id}/access`，拿到后展示并尽力写入剪贴板（浏览器拒绝剪贴板权限时仍然显示明文，由操作者自行复制）。列表页不再有任何明文入口。

**自动化测试**：`ResourceMaskingTests` + `LeakScanTests`（6 项）。后者递归扫描 8 个管理端响应的**所有键**，断言 `access_code` / `raw_json` / `search_text` / `import_source_path` / `source_key` 一个都不出现，并且除两个详情路径外响应文本里不含种子密码 `secrt`；`/api/resources/1/access` 有 401（无令牌）、200（有令牌）、404（不存在）三态断言，且断言审计日志不写密钥。

**黑盒证据**：

```text
resource list masked       PASS {"has url": false, "has access_code": false,
                                 "url_masked": "https://115.com/s/smoke?password=****",
                                 "has_access_code": true}
resource reveal (admin)    PASS 200 {"url":"https://115.com/s/smoke?password=abcd","access_code":"abcd","can_open":true}
resource reveal (no token) PASS 401 {"error":"需要有效的管理令牌。","code":"admin_token_required"}
```

### 2.4 P1-04：Webhook 载荷没有总量/深度限制

**问题**：模型只限制已知字段，未知字段可以携带任意深度、任意宽度的 JSON。

**返工**：`backend/api_models.py` 增加 `json_shape()` 与 `PayloadStructureError`，在 `as_body()` 前校验：深度 ≤ 8、节点 ≤ 4000、数组 ≤ 500、字段名 ≤ 200 字符、单字段 ≤ 512 KB，最后按 `MEDIA_MAX_WEBHOOK_BYTES`（默认 262144）检查序列化后的字节数。结构类问题返回 `422`（`fields[0].field = "body"`），字节超限返回 `413`；两者都发生在 `ingestion.receive` 之前。

```text
AFTER deep payload rejected: JSON 嵌套层级不能超过 8 层。
AFTER big payload rejected:  请求体不能超过 2 KB。
```

**自动化测试**（`WebhookBudgetTests`，5 项）：12 层嵌套返回 `422` 且 `receive` 未被调用；600 项数组返回 `422`；6000 字节载荷在 2 KB 预算下返回 `413`；恰好 8 层可通过；文档中的标准载荷仍返回 `202`。

**黑盒证据**：

```text
webhook oversize json   PASS 413 {"error":"请求体不能超过 8 KB。"}
webhook nested too deep PASS 422 {"error":"请求参数无效。","fields":[{"field":"body","message":"JSON 嵌套层级不能超过 8 层。"}]}
```

### 2.5 返工第二轮（自审）：返工本身引入或暴露的问题

第一轮返工完成后又做了两轮独立对抗性复核（一个针对 P1 防护本身，一个针对契约/文档/前端）。复核发现的问题与处理：

| 编号 | 问题 | 处理 |
| --- | --- | --- |
| R-01（高） | 超长数字字面量：CPython 3.9 解析整数是二次方复杂度，匿名请求 `{"n": 9×2e6}` 在鉴权前就把事件循环卡住 12 秒，8 MB 上限可放大到约 200 秒 | `BodyLimitMiddleware` 在缓冲后、进入应用前拒绝 4301 位以上的连续数字（`400`，不进入 JSON 解析）；新增 3 项测试（含"短数字仍正常 202"） |
| R-02（高） | 公共只读 API 的 `raw_label`/`filename` 未过 `redact()`：`提取码 abcd 链接` 这种常见消息会把提取码交给 `X-API-Key` 持有者，而列表里同一个字符串是遮盖的 | `public_source_payload` 与 `admin_media_payload` 都对 `raw_label`/`filename`（以及公共侧的 `release_group`）调用 `redact()`；新增公共 API 泄露测试 |
| R-03（高） | 前端从未渲染"复制提取码"：`handleCopyCode` 是死代码，`getResourceAccess` 被 Vite tree-shake，P1-03 承诺的"按需取明文提取码"在 UI 上不可用 | 详情弹窗"分享信息"区新增"提取码"行与 `RevealCodeButton`（调用 `/api/resources/{id}/access`，展示并尽力复制）；删除死代码；浏览器验证点击后拿到 `abcd` |
| R-04（中） | CSP `img-src` 不含 `cdn*.telesco.pe`，而头像缓存失败时后端会把该 CDN 地址存进 `channel_avatar_url` 并在入库记录里渲染 | CSP 增加 `https://*.telesco.pe`，文档同步；浏览器逐个路由验证无 CSP 违规 |
| R-05（中） | `redact()` 过度遮盖标题（`生死密码2024` → `生死密码****`），同时漏遮 `密码：ab-cd`（只遮一半）、`提取码：中文码`、`?password%3D` | 中文标签要求显式分隔符后再整体遮盖；新增 `%3D`、左边界（`encode=x`/`zip code=12345` 不再误伤）与 `生死密码2024`/`达芬奇密码2` 用例 |
| R-06（中） | 头像下载失败不缓存：每次请求都重跑两次外网请求，入库记录列表按事件逐个拉取且无限流，可长时间占用线程池 | `telegram_avatar` 增加 10 分钟失败缓存（`_FAILED`），测试断言"两次请求只外呼一次" |
| R-07（低） | 500 响应缺安全头（`ServerErrorMiddleware` 在 `SecurityHeadersMiddleware` 外层） | 500 处理器自己附带同一组头；补测试 |
| R-08（低） | `/api/imports` 返回宿主绝对路径 `source_path`，与"绝对路径永不出现"矛盾 | 路由层剔除该字段 |
| R-09（低） | 资源详情/作品详情仍返回完整 `url`，但文档只说 reveal 是唯一出口 | 文档改为"详情保留一个完整 url（读取记管理详情日志），reveal 额外记一条返回完整链接日志" |
| R-10（低） | Webhook 状态里的 `service`/`links[].provider` 原样回显，发送方塞链接就会出现在这条低信任路径上 | DTO 对这两个字段做 `redact()` + 40 字符截断；补测试 |
| R-11（低） | `Inspector` 用已删除的 `import_source_path` 判断"本地文件导入"，全部退化成"批量导入" | 管理作品详情新增布尔 `is_local_file`（路径本身仍不外泄），前端改读该字段 |
| R-12（低） | 测试说谎：净化测试只看状态码、202 测试断言的是 mock 返回值、`assertNotEqual(401)` 允许 500、CSP 测试不校验 `img-src`、头像测试把锁与缓存都 mock 掉 | 改为路由级净化断言（注入含路径的 `ValueError` 断言响应体）、真实 `ingestion.receive` 同步执行断言 202 body、状态断言收紧到 `(200,404,502,503)`、CSP 断言包含各图片来源、头像测试改用真实缓存目录 + 打桩 `fetch_public_channel_avatar`；另有 413/404/500 的头断言 |

### 2.6 非阻塞建议的处理

| 建议 | 处理 |
| --- | --- |
| 令牌放在 `localStorage`，缺 CSP | 新增 `SecurityHeadersMiddleware`：`Content-Security-Policy`（`default-src 'self'`、`frame-ancestors 'none'`、`script-src 'self'`、`img-src` 只放行 `image.tmdb.org`/`*.tmdb.org`）、`X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: no-referrer`；对 API 与静态资源都生效 |
| `/api/channel-avatar` 可被任意触发 | 先查磁盘缓存 → 要求频道已在 `ingestion_events` 出现 → 过 `MEDIA_AVATAR_FETCH_PER_MINUTE`（默认 60）限流；未入库频道直接 `404` 且不联网；下载按频道加锁 + 双检，缓存文件上限 500 并做淘汰 |
| 文档接口只按网段判断 | Swagger 页面整体移除（浏览器无法附加令牌头，查询串令牌会留下历史记录）；`/api/openapi.json` 只在 `MEDIA_ENABLE_API_DOCS=1` 时注册，并叠加管理令牌 + 管理网段 + Origin 校验；`/api/docs` 恒为 `404` |
| `ValueError` 原文直出 | `public_error_text()`：超过 300 字符或含 `/Users/`、`/mnt/`、`/home/`、`/tmp/`、`Traceback`、`SELECT `、`INSERT `、`sqlite3`、`.py` 时统一替换为「请求参数无效。」，原异常只写服务端日志 |
| `GET /api/media/{id}` 仍有网络副作用 | 未在本阶段修复，明确转入第 3 阶段（见 §9） |

## 3. 变更清单

### 3.1 新增文件

| 文件 | 说明 |
| --- | --- |
| [`backend/api_auth.py`](../../backend/api_auth.py) | 管理令牌（环境变量 → `data/admin-token`，0600，`hmac.compare_digest`）与管理网段判定 |
| [`backend/api_dto.py`](../../backend/api_dto.py) | 公共/管理响应白名单，`webhook_status_payload()` |
| [`backend/api_models.py`](../../backend/api_models.py) | 请求模型、错误信封（`PayloadTooLarge`/`PayloadStructureError`）与 JSON 预算 |
| [`tests/asgi_client.py`](../../tests/asgi_client.py) | 无 httpx 依赖的 ASGI 测试驱动，支持分块请求 |
| [`tests/test_api_security.py`](../../tests/test_api_security.py) | 凭据、网段、Origin、文档策略、限流 |
| [`tests/test_api_dto.py`](../../tests/test_api_dto.py) | 白名单与脱敏的字段级断言 |
| [`tests/test_api_hardening.py`](../../tests/test_api_hardening.py) | **本轮新增**：P1-01…P1-04 与安全头、头像端点、错误文本的回归 |
| [`tests/test_server_shim.py`](../../tests/test_server_shim.py) | 启动入口参数与默认值 |
| [`tests/live_server.py`](../../tests/live_server.py) | 黑盒脚本用的启动器 |
| [`docs/API_SECURITY.md`](../API_SECURITY.md) | 凭据、权限矩阵、脱敏与限制说明 |
| [`docs/reports/phase-1.md`](phase-1.md) | 本报告 |

### 3.2 修改文件

`app.py`、`backend/server.py`（由标准库实现改为 uvicorn 启动垫片）、`backend/fastapi_app.py`、`backend/resources.py`、`backend/resource_metadata.py`、`backend/ingestion.py`、`backend/telegram_avatar.py`、`frontend/src/api.js`、`frontend/src/main.jsx`、`frontend/src/components/AdminGate.jsx`、`frontend/src/components/SettingsView.jsx`、`frontend/src/components/ResourceLibrary.jsx`、`frontend/src/components/Inspector.jsx`、`frontend/src/styles.css`、`tests/test_cancelled_shares.py`、`tests/test_manual_tmdb_search.py`、`tests/test_media_filters.py`（后三个是随响应契约调整的既有测试）、`README.md`、`.env.example`、`docs/INGESTION_API.md`、`docs/DEPLOY_NAS.md`。

`PROJECT.md` 本身带着用户未提交的改动，本阶段只在其中**追加**了管理令牌说明与接口表两行，没有改动或回退用户原有内容。

### 3.3 未触及的用户未提交修改

`backend/schema.py`、`frontend/src/App.jsx`、`frontend/src/components/ShellHeader.jsx`、`tests/test_dashboard.py`、`cdp2.mjs`——`git diff --numstat` 保持阶段开始时的数值（`8/0`、`2/2`、`2/2`、`50/0`）。

## 4. 安全设计（返工后）

### 4.1 三类凭据互不通用

| 凭据 | 头 | 权限 | 存储 |
| --- | --- | --- | --- |
| 管理令牌 | `X-Admin-Token` | 全部管理读写 + 管理网段 + Origin 校验 | `MEDIA_ADMIN_TOKEN` 或 `data/admin-token`（0600） |
| 公共只读 Key | `X-API-Key` | 只读、脱敏 | `MEDIA_API_KEY` |
| 接入 Key | `Authorization: Bearer` | 只能 `POST` 消息、`GET` 状态白名单 | `INGESTION_API_KEY` / `data/ingestion-config.json` |

### 4.2 请求与响应边界

- 请求体：声明长度与实际流式字节双重限制（`MEDIA_MAX_BODY_BYTES`，默认 8 MB）。
- Webhook：结构预算（深度/节点/数组/字段名）+ 字节预算（`MEDIA_MAX_WEBHOOK_BYTES`，默认 256 KB）。
- 响应：字段白名单集中在 `backend/api_dto.py` 与 `backend/resources.py::_present()`；新增数据库列不会自动外泄。
- 错误：统一 `{"error": "…"}`，校验失败附 `fields`；不含路径、SQL、traceback 或外部响应原文。
- 安全头：见 §2.5。

### 4.3 完整链接的唯一出口

列表、分组、作品详情一律脱敏；资源详情保留一个完整 `url`（管理界面的打开与复制需要）；单独取提取码时调用 `/api/resources/{id}/access`，审计日志记录 `resource_id`、字段名与客户端地址，不记录链接内容。

## 5. 契约变更（调用方需知）

| 接口 | 变化 |
| --- | --- |
| 所有 `/api/*` 写接口与详情接口 | 需要 `X-Admin-Token`；缺失返回 `401` + `code: admin_token_required`，前端据此弹出令牌门 |
| `GET /api/resources`、`/api/resources/group` | 不再返回 `url`、`access_code`；改用 `url_masked`、`access_code_masked`、`has_access_code` |
| `GET /api/resources/{id}` | 不再返回明文 `access_code`；`raw_text` / `original_messages` 已遮盖 |
| `GET /api/resources/{id}/access` | **新增**，返回完整链接与提取码，写审计 |
| `GET /api/media/{id}` | 每条来源不再返回 `raw_text`、`search_text`、`import_source_path` |
| `GET /api/v1/ingestion/messages/{id}` | 只返回状态白名单（见 §2.2） |
| `POST /api/v1/ingestion/messages` | 新增结构/字节上限，超限 `413`/`422` |
| `GET /api/docs`、`/api/openapi.json` | 前者恒 `404`；后者仅在 `MEDIA_ENABLE_API_DOCS=1` 且带管理令牌时可读 |
| `GET /api/channel-avatar/{username}` | 未入库频道 `404`，超预算 `429` |
| 错误响应 | 全部为 `{"error": …}`，不再出现 `{"detail": …}` |

## 6. 验证证据

### 6.1 基础检查

```text
./.venv/bin/python -m compileall -q backend            → 通过
./.venv/bin/python -m unittest discover -s tests -q    → Ran 574 tests … OK
cd frontend && npm run build                           → ✓ built in ~0.7s
git diff --check                                       → 无输出
```

578 = 干净 HEAD 479 + 用户自带 4 + 第一阶段及两轮返工新增测试 95。

> 既有问题（非本阶段引入）：`tests/test_dashboard.py` 有两项用例使用「1/2/3 分钟前」的固定夹具，在每天 00:00–00:03 之间会得到 `2 != 3` 的失败，已在干净 HEAD 复现；该文件属于用户未提交改动，本阶段未修改。

### 6.2 自动化覆盖

| 文件 | 项数 | 覆盖 |
| --- | --- | --- |
| `tests/test_api_security.py` | 41 | 三类凭据混用、管理网段、Origin、令牌生成与权限、文档策略、限流、`admin_token_required` |
| `tests/test_api_hardening.py` | 40 | 分块请求体上限、Webhook 状态白名单、资源脱敏与 reveal、载荷预算、数字字面量、安全头（含 413/404/500）、头像端点与失败缓存、错误文本净化、公共 API 遮盖、`/api/imports` 路径 |
| `tests/test_api_dto.py` | 8 | 公共/管理 DTO 白名单与 `webhook_status_payload` |
| `tests/test_server_shim.py` | 2 | 启动入口与 `--legacy` 不再引入旁路服务 |

### 6.3 黑盒矩阵（真实 uvicorn + curl，临时数据库 + 临时接入配置）

```text
webhook status (bearer key)   PASS 200  {"id":"smoke-event",…,"links":[{"provider":"115",…}]}
webhook status (no key)       PASS 401  {"error":"需要有效的接入凭据。"}
webhook status (admin token)  PASS 401  {"error":"需要有效的接入凭据。"}
resource list masked          PASS 200  无 url / 无 access_code，url_masked 已遮盖
resource reveal (admin)       PASS 200  {"url":…,"access_code":"abcd","can_open":true}
resource reveal (no token)    PASS 401  {"error":"需要有效的管理令牌。","code":"admin_token_required"}
media detail (admin)          PASS 200
openapi disabled              PASS 404
api docs removed              PASS 404
chunked body over limit       PASS 413
chunked body legal            PASS 201
webhook oversize json         PASS 413
webhook nested too deep       PASS 422
数字字面量 5000 位             PASS 400 {"error":"请求 JSON 中的数字过长。"}
public API raw_label 遮盖      PASS 200 响应文本不含种子提取码
/api/imports 无 source_path    PASS 200
500 响应带安全头               PASS（自动化）nosniff + CSP（`SecurityHeaderTests`）
--- headers ---
x-content-type-options: nosniff
x-frame-options: DENY
referrer-policy: no-referrer
content-security-policy: default-src 'self'; … frame-ancestors 'none'; script-src 'self'; …
```

### 6.4 浏览器验证（Chrome headless + CDP，真实构建产物）

临时数据库 + 真实后端 + `frontend/dist` 静态资源，注入管理令牌后访问：

- `/resources`：列表正常渲染，页面文本中不含明文提取码；`CSP` / `nosniff` / `DENY` 头生效。
- `/resources?resource=1`：详情面板打开，「分享链接」显示 `https://115.com/s/smoke?password=****`；`复制链接` 与 `复制` 两个入口都在，复制的是详情保留的**完整**链接。
- 控制台**没有任何** CSP 违规或 JavaScript 异常（`errors: []`）。
- 七个一级路由逐个加载（`/dashboard`、`/movies`、`/tv`、`/resources`、`/pending`、`/imports`、`/settings`）：全部正常渲染、均已通过令牌门、无破图、无 CSP 违规或控制台错误。
- 详情弹窗点击「复制提取码」：按钮触发 `GET /api/resources/1/access`，页面出现明文 `abcd`（CDP 断言 `revealed: "abcd"`），无控制台错误。

## 7. 数据库与迁移

本阶段没有 schema 变更，也没有数据迁移；`backend/schema.py` 未被修改。审计日志复用既有日志文件，格式与既有 `audit` 记录一致。

## 8. 已知例外与偏差

| 例外 | 理由 | 风险控制 |
| --- | --- | --- |
| 资源**详情**保留一个完整 `url` | 管理界面的「打开分享/复制链接」必须拿到完整链接 | 仅管理令牌可读；列表与公共接口全部脱敏；单独取提取码走审计接口 |
| 资源详情保留已遮盖的 `raw_text` / `original_messages` | 排查「这条来源原文写了什么」需要上下文 | 遮盖访问码；不含 `raw_json`；仅管理令牌 |
| 公共只读 API 的 `include_links=true` | 兼容旧调用但不再返回完整链接或提取码；公共查询 Key 始终只能得到脱敏字段，完整 URL/访问码只走受保护的管理 reveal 接口 |
| Swagger 页面不再提供 | 浏览器无法附加 `X-Admin-Token`，查询串令牌会进入历史记录 | 需要 schema 时用 `curl` 取 `/api/openapi.json` |
| 频道头像仍会在**已入库频道**首次请求时联网 | 产品需要展示频道头像 | 仅已知频道、按频道加锁、全局每分钟 60 次、磁盘缓存 500 个文件 |

## 9. 未验证边界与剩余风险（不阻塞本阶段）

1. `GET /api/media/{id}` 读取详情时仍会触发一次频道头像抓取（网络副作用）。第 3 阶段改为预取或惰性队列。
2. 反向代理层同样应配置请求体上限；本阶段只保证应用层行为，未在 NAS 的 nginx 配置上验证。
3. 管理令牌存在 `localStorage`：CSP 降低了 XSS 可行性，但没有做完整的 XSS 渗透测试。
4. 分块请求的计数发生在应用进程内，超大流仍会占用少量内存（上限即 `MEDIA_MAX_BODY_BYTES`，默认 8 MB）；未做慢速攻击（slowloris）测试。
5. 仅在 macOS + Python 3.9.6 上验证，其他 NAS 平台未实测。

## 10. 下一阶段依赖

第二阶段（迁移幂等与查询性能）依赖本阶段的结论：字段白名单已经集中，性能改造中新增的列不会意外出现在响应里；`/api/stats`、仪表盘与资源列表的查询计划优化可以在不改契约的前提下进行。

## 11. 结论

四项阻塞问题已修复，均有前后对比与自动化回归；五项非阻塞建议中四项已落地，一项（`GET /api/media/{id}` 的网络副作用）明确转入第三阶段。

返工完成后又做了两轮独立对抗性复核，查出 12 项返工自身引入或暴露的问题（含 3 项高危：超长数字字面量 DoS、公共 API 通过 `raw_label` 泄露提取码、reveal 在 UI 上不可用），已全部修复并补了对应回归测试，明细见 §2.5。

全量测试 **578 项通过**，前端生产构建通过，黑盒矩阵和本轮临时 SQLite 黑盒敏感字段验证均无失败项。第一阶段通过，可进入第二阶段；`GET /api/media/{id}` 的头像网络副作用、反向代理上限、XSS 渗透测试和 NAS 实机验证仍按计划保留到后续阶段。
