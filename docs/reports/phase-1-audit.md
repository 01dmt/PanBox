# 第一阶段验收报告：安全边界、API 契约与敏感数据治理

> 审核对象：`docs/reports/phase-1.md`
>
> 审核日期：2026-11-04
>
> 审核结论：**不通过，需返工后重新验收**
>
> 说明：本次只做审查和验证，没有修改生产代码，也没有调用任何生产写接口。工作区中已有的用户修改均予以保留。

---

## 1. 审核范围与结论摘要

本次覆盖：

- 第一阶段实施报告、`docs/API_SECURITY.md`；
- FastAPI 路由、认证依赖、CORS/Origin、请求模型、DTO 脱敏；
- legacy server 启动路径；
- 前端管理令牌闸门和 API 封装；
- 自动化测试、生产构建、空 `Content-Length` 的请求体边界；
- 工作区状态和用户原有未提交修改保护。

| 类别 | 结论 |
| --- | --- |
| 管理写接口是否统一鉴权 | **通过（静态路由覆盖和测试均通过）** |
| 三类凭据是否互不通用 | **通过** |
| legacy server 是否存在原 HTTP 鉴权旁路 | **通过** |
| CORS/Origin 基础策略 | **基本通过，但仍有部署边界问题** |
| 请求体大小限制 | **不通过：可用无 `Content-Length` 的请求绕过** |
| 公共 DTO 默认脱敏 | **通过（默认响应）** |
| 全部敏感字段治理 | **不通过：Webhook 及部分管理详情仍是宽响应** |
| 前端构建/现有测试 | **通过** |
| 第一阶段是否可进入第二阶段 | **否** |

### 阻断项

- **P1-01：`BodyLimitMiddleware` 只检查 `Content-Length`，无该头时完全不限制实际读取字节数。** 这直接违反第一阶段请求体大小验收标准，且可绕过 Pydantic 前的保护，造成内存、CPU 和数据库写入压力。

### 需要返工的高风险项

- **P1-02：Webhook 响应仍可返回未做 DTO 白名单的原始入库事件。** 外部接入 Key 持有者可能读取原始正文、原始 JSON、频道和内部处理字段；报告声称“响应 DTO 与脱敏治理”完成，但没有覆盖这条数据边界。
- **P1-03：管理资源详情仍直接返回 `access_code` 明文、完整 URL 和原始消息摘要，脱敏边界没有统一。** 管理接口本身需要完整链接可以成立，但必须明确“管理员详情”与“公共详情”的字段合同，且不能把明文访问码和 raw 数据混在默认详情响应中；当前实现和文档的描述不一致。
- **P1-04：请求模型允许任意额外嵌套字段，Webhook 的总 JSON 大小和结构深度没有约束。** 即使修复 `Content-Length`，`message`/`source`/额外字段仍可构造很大的嵌套对象，导致解析和持久化资源消耗不可控。

### 非阻断但必须记录的偏差

- 管理令牌存于 `localStorage`，当前没有 CSP/安全响应头；一旦前端出现 XSS，令牌可被读取。
- `/api/channel-avatar/{username}` 为未鉴权、同步联网并写缓存的公共端点，缺少速率限制和并发保护，存在资源消耗风险。
- `/api/docs` 开启后只做管理网段限制，不要求管理令牌；这是已记录但尚未形成明确批准的策略例外。
- `GET /api/media/{id}` 仍可能外部联网并写库；实施报告已正确标为第三阶段遗留，不作为本阶段阻断项，但不能宣称全项目已完成无副作用 GET。

---

## 2. 已确认通过的部分

### 2.1 管理路由覆盖

静态核对 `backend/fastapi_app.py` 后，管理 API 使用统一的 `admin_only = [Depends(require_admin)]`，以下类别均已挂载：

- `/api/config`、`/api/stats`、dashboard、导入/入库记录、媒体/资源/系列读取；
- `/api/import`、TMDB 同步、重处理/重试、资源检查/编辑；
- 候选搜索、候选拒绝、TMDB link/unlink、媒体编辑。

测试 `tests/test_api_security.py` 对无凭据、错误令牌、正确令牌和非管理网段进行了覆盖；在本次重跑中相关测试通过。

### 2.2 三类凭据分离

实现分别使用：

- `X-Admin-Token`；
- `X-API-Key`；
- `Authorization: Bearer`。

`hmac.compare_digest` 和互不通用测试均存在。legacy `backend/server.py` 已成为 FastAPI 启动垫片，未发现旧 `BaseHTTPRequestHandler`/`ThreadingHTTPServer` 旁路。

### 2.3 默认公共资源响应脱敏

`backend/api_dto.py::public_media_payload()` 默认只返回 `url_masked`、`access_code_masked`、`has_access_code`，测试确认默认公共响应不含明文访问码、`raw_text`、`metadata_json` 和导入路径。`/api/config` 也不再返回实际数据库路径。

注意：这是“默认公共响应”通过，不等于所有受保护详情和 Webhook 响应都完成统一字段治理。

---

## 3. 发现详情

## P1-01：请求体大小限制可被无 `Content-Length` 请求绕过

**位置**：`backend/fastapi_app.py:71-99`

### 现象

`BodyLimitMiddleware` 只读取 `content-length`：

```python
for key, value in scope.get("headers") or []:
    if key == b"content-length":
        raw = value.decode(...)
...
if length > self.max_bytes:
    return 413
await self.app(scope, receive, send)
```

如果请求没有 `Content-Length`，middleware 直接把原始 `receive` 交给 FastAPI。ASGI/HTTP 允许分块或流式请求不携带该头，后续 Starlette 会继续读取并把完整 body 交给 JSON/Pydantic 解析。

### 复现证据

使用临时 SQLite 和 `MEDIA_MAX_BODY_BYTES=1024`，构造一个没有 `Content-Length` 的 ASGI 请求，提交约 5 KB 的 `/api/import` body；实际返回：

```text
HTTP 201
{"media_ids": [], "inserted": 0, "auto_match": {}}
```

同一配置下带正确 `Content-Length` 的测试才会返回 `413`。因此现有 `test_rejects_oversized_request_bodies` 只证明了 header 路径，没有证明真实读取路径安全。

### 风险

攻击者只需要持有一个可调用的凭据（尤其是 Webhook Bearer Key），或通过代理发送 chunked body，就可绕过应用层 body limit。大 JSON 会在 JSON 解码和 Pydantic 校验前后占用内存；重复请求还会消耗 CPU。Webhook 的额外字段还可能被 `as_body()` 继续传入业务层。

### 修复建议

优先使用 ASGI 流式计数 middleware：

1. 包装 `receive`，累计每个 `http.request` chunk 的字节数；
2. 超过上限立即停止读取并返回 `413`；
3. 正确处理 `more_body`、空 chunk、断开和已有 `Content-Length`；
4. 在认证前拒绝超大 body 是可接受的，但必须避免错误响应泄露内部信息；
5. 增加无 `Content-Length`、分多个 chunk、超限发生在第二个 chunk、合法边界值四组测试。

同时在反向代理/Unicorn/容器入口配置同等或更小的 body limit，应用层不能依赖代理一定存在。

### 验收标准

- 无 `Content-Length` 的超限请求返回 `413`；
- 分块请求在超过阈值的 chunk 到达后不再继续解析/写库；
- 合法大小请求仍可正常处理；
- 测试可证明超限请求不会调用 `import_content` 或 `ingestion.receive`。

---

## P1-02：Webhook 查询返回原始入库事件，未使用 DTO/字段白名单

**位置**：`backend/fastapi_app.py:577-582`

```python
@app.get("/api/v1/ingestion/messages/{ingestion_id}")
def ingestion_detail(...):
    require_ingestion_key(authorization)
    event = ingestion.get_event(ingestion_id, db())
    if not event: ...
    return event
```

### 现象

`ingestion.get_event()` 返回内容没有经过 `api_dto` 字段白名单。根据事件表和既有契约，响应可能包含：

- `raw_text`；
- `raw_json`；
- `event_id`、频道身份、消息链接；
- 处理状态和内部错误/重试字段；
- 其它未来新增列（会随 `SELECT *` 或 dict 结构自动暴露）。

第一阶段报告把脱敏描述集中在公共 API 和管理媒体详情，但没有对这一条使用外部接入 Key 的读取接口做同等级合同测试。

### 风险

接入 Key 通常交给外部转发程序，而不是交给管理员。任何获得该 Key 的调用方都能按事件 ID 查询原始消息和内部处理信息，且字段边界会随数据库增加字段而漂移。原始消息可能包含分享链接、访问码和第三方个人信息。

### 修复建议

根据调用方真实需求拆分：

- `WebhookStatusDTO`：只返回 `id/event_id/status/received_at/processed_at/error_code/retryable` 等状态字段；
- 原始正文、原始 JSON 和频道内部信息留在管理 API，必须使用管理令牌；或为 webhook 设计独立的最小 scope；
- 采用显式字段列表，禁止 `SELECT *` 结果直接序列化；
- 对不存在的事件继续返回统一 `404`，不通过错误文本枚举额外信息；
- 增加 webhook 读取响应的禁泄露测试，至少断言不含 `raw_text`、`raw_json`、访问码、绝对路径和内部 traceback。

如果产品确实要求外部调用方读取原文，必须在 `docs/API_SECURITY.md` 明确记录这是有意授权，并加入字段级、调用方级和轮换策略；当前报告不能默认视为完成脱敏。

---

## P1-03：管理资源详情的敏感字段治理与文档不一致

**位置**：`backend/resources.py:124-141`、`backend/resources.py:399-418`、`backend/fastapi_app.py:434-439`

### 现象

`GET /api/resources/{resource_id}` 直接返回 `get_resource()`。`_present()` 默认生成：

```python
"url_masked": masked_url(row["url"]),
"access_code": access_code(row["url"]),
"access_code_masked": "****" if access_code(row["url"]) else "",
```

详情随后又追加：

```python
result.update(
    url=row["url"],
    original_messages=...,
    raw_text=redact(row["raw_text"]),
)
```

### 风险与边界问题

该接口是管理员保护的，所以这不是“无凭据公开泄露”；但第一阶段的目标不是只加一个总令牌，而是建立明确、可维护的 DTO 和敏感字段治理。当前资源列表、资源详情、媒体详情、Webhook 详情使用不同策略：

- 列表中仍有名为 `access_code` 的字段（内容是明文）；
- 详情返回完整 URL 和明文访问码；
- 原始消息通过正则 `redact()` 处理，不能作为结构化秘密保护的唯一依据；
- 未来新增字段可能再次随 dict 直接暴露。

这与“公共/管理员响应字段白名单和脱敏”交付物不完全一致，也容易让前端在不必要的场景读取明文。

### 修复建议

明确分层：

```text
AdminResourceListDTO      # 默认 masked URL/access code
AdminResourceDetailDTO    # 默认 masked；显式 reveal 操作才返回明文
AdminResourceRevealDTO    # 单独受保护动作，带审计、用途和短时返回
```

如果产品决定管理员详情必须直接有完整 URL，也要：

1. 去掉含义冲突的 `access_code` 字段，改为 `access_code_masked` + `has_access_code`；
2. 让完整 URL 只在一个明确字段合同中出现；
3. 对 `raw_text`、`raw_json`、`import_source_path` 做统一字段白名单；
4. 增加列表、详情、媒体、Webhook 四种响应的泄露断言。

### 验收标准

- 默认资源列表/详情不返回明文 access code；
- 需要完整链接时走显式、受审计的 reveal 路径，或有书面批准的管理员例外；
- 文档和实现字段一致；
- `raw_text` 中的秘密遮盖测试覆盖 query 参数、中文“访问码/提取码”和 JSON 字段等形式。

---

## P1-04：Webhook 请求模型允许任意额外数据，缺少总量/深度约束

**位置**：`backend/api_models.py:162-205`

### 现象

`IngestionMessagePayload` 使用 `ConfigDict(extra="allow")`，并将额外字段重新放回 body：

```python
body = dict(self.model_extra or {})
body["event_id"] = self.event_id
...
return body
```

模型只限制了 `event_id` 和 `message.text/caption` 的字符串长度，没有限制：

- `source` 内的任意字段和嵌套结构；
- 顶层额外字段数量/字节数；
- JSON 嵌套深度、数组长度；
- `message` 字典中除 `text/caption` 外的任意大字段。

### 风险

这使 webhook 的“512 KB 原始正文限制”不等于“512 KB 请求限制”。攻击者可以提交大量未检查字段或深层对象，消耗 JSON 解析、Pydantic 建模、复制 `model_extra` 和后续数据库序列化资源。

### 修复建议

- 明确 webhook 最小契约，拒绝未知顶层字段，或允许字段采用显式大小/类型表；
- 对完整原始 JSON 做流式字节限制，而不是只检查正文字符串；
- 对 `source`、`message`、数组、嵌套对象设置数量/深度限制；
- `raw_json` 存储前重新序列化并按 byte 长度检查；
- 增加超大额外字段、深层 JSON、巨大数组和多 chunk 测试。

### 验收标准

- 总 body、正文、source、extra 各有清楚上限；
- 超限在业务函数调用前返回 `413/422`；
- 合法协议中已有字段不回归；
- 事件表不会出现超出合同的原始 JSON。

---

## 4. 非阻断改进项

### P2-01：公共头像接口可以被匿名调用并同步触发外部网络/写缓存

**位置**：`backend/fastapi_app.py:294-302`、`backend/telegram_avatar.py:75-98`

`GET /api/channel-avatar/{username}` 对任意合法用户名调用 Telegram 预览页和 CDN，且同步写入 `data/avatar-cache`。用户名格式校验减少了路径穿越，但没有速率限制、单用户名并发锁或总缓存容量上限。

建议：

- 只为数据库中已知频道提供头像，未知用户名直接 `404`；
- 使用 per-username lock/in-flight cache；
- 对匿名头像请求加低频限流；
- 限制缓存文件数量/总大小，下载响应检查 `Content-Type` 和真实图片格式；
- 让入库后台任务负责刷新，HTTP GET 只读取已有缓存。

### P2-02：API docs 开启后只做网段保护，没有管理令牌

**位置**：`backend/fastapi_app.py:274-289`

报告把 `/api/docs` 设计为 network-gated。此策略可以作为本地部署例外，但必须在文档中明确：文档内容会暴露完整 API schema，允许网段内任意用户查看。更稳妥的做法是 docs/openapi 同时要求管理令牌，或者默认永远关闭，仅通过临时运维开关启用。

### P2-03：管理令牌在 localStorage，缺少安全响应头/CSP

**位置**：`frontend/src/api.js:1-36`、`frontend/src/components/AdminGate.jsx:11-15`

localStorage 令牌便于本地优先部署，但 XSS 可直接读取。当前代码未见 CSP、`X-Content-Type-Options`、`frame-ancestors`/`X-Frame-Options` 等响应头。建议至少增加：

- 严格 CSP（先以 report-only 方式评估）；
- `X-Content-Type-Options: nosniff`；
- `Content-Security-Policy: frame-ancestors 'none'` 或等价防点击劫持策略；
- 必要时考虑内存 token 或 HttpOnly、SameSite Cookie + CSRF 方案。

### P2-04：统一错误处理仍会直接返回部分 `ValueError` 文本

**位置**：`backend/fastapi_app.py:198-200`

全局 `ValueError` handler 直接把 `str(exc)` 放进客户端响应。当前多数文本是可接受业务提示，但未来/已有底层错误可能包含路径、第三方响应或内部状态。建议区分可预期用户错误和内部错误，只对明确的业务异常返回白名单消息。

### P2-05：缺少管理批量接口限流/并发预算

TMDB 搜索有独立滑动窗口，但 import、reprocess、retry、sync 等管理动作没有频率限制或并发预算。管理令牌本身是强凭据，这不是未授权问题，但被盗后可造成高负载。可在第三阶段与有界任务队列一并处理。

---

## 5. 复核的自动化验证

### 5.1 通过

```text
./.venv/bin/python -m compileall -q backend       PASS
./.venv/bin/python -m unittest discover -s tests -q PASS (532 tests)
cd frontend && npm run build                       PASS
cd .. && git diff --check                          PASS
```

实际测试输出：

```text
Ran 532 tests in 14.045s
OK
```

前端构建输出摘要：

```text
vite v6.4.3 building for production...
✓ built in 708ms
JS gzip: 122.65 kB
CSS gzip: 29.63 kB
```

运行时噪音：`websockets` deprecation、`zhconv` ResourceWarning、测试故意触发的 `RuntimeError: boom` traceback；没有因此判定失败。

### 5.2 额外黑盒验证

使用临时数据库、临时管理令牌、ASGI 直接调用，没有使用真实凭证和生产数据库：

1. `MEDIA_MAX_BODY_BYTES=1024`；
2. `/api/import` body 约 5 KB；
3. 不设置 `Content-Length`；
4. 业务函数用 mock 替代；
5. 返回 `201`，证明 body limit 可绕过。

### 5.3 工作区保护

审核前后，以下用户原有修改仍保留，未被本次审核覆盖：

```text
PROJECT.md
backend/schema.py
frontend/src/App.jsx
frontend/src/components/ShellHeader.jsx
tests/test_dashboard.py
cdp2.mjs
```

阶段实施新增/修改文件均保留，未执行 reset、checkout、clean 或任何生产写接口。

---

## 6. 返工顺序

实施模型下一轮只需处理以下顺序：

1. 修复流式/分块 body limit，并补四类测试（对应 P1-01）；
2. 为 webhook detail 和 webhook payload 建立显式 DTO/总量限制（对应 P1-02、P1-04）；
3. 统一资源列表/详情字段合同，明确管理员是否默认可见明文访问码；补响应禁泄露测试（对应 P1-03）；
4. 选择并记录 `/api/docs` 的令牌策略；
5. 增加安全响应头和头像端点保护（可与第三阶段/部署加固合并）；
6. 重新提交阶段报告，必须附失败复现修复前后对比和完整测试输出。

## 7. 最终结论

第一阶段的核心认证路由改造是有效的，自动化测试和基础构建均通过；但实施报告把“请求体限制”和“敏感响应治理”宣称为完成，当前证据不足且已实测发现 body limit 绕过。因此本阶段不能标记为通过，也不能进入第二阶段。

**状态：需返工（P1-01、P1-02、P1-03、P1-04 修复并复验后，方可进入第二阶段）。**
