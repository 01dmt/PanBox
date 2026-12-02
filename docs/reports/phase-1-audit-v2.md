# 第一阶段复审报告：安全边界、API 契约与敏感数据治理

> 审核对象：`docs/reports/phase-1.md`
>
> 审核日期：2026-11-04
>
> 审核方式：代码审查、临时 SQLite、ASGI 黑盒请求、全量后端测试、前端生产构建
>
> 审核结论：**不通过，需再次返工；暂不得进入第二阶段**

## 1. 结论摘要

返工已经真实修复了上一轮的四个核心问题：

- 无 `Content-Length` / 分块请求的请求体上限绕过已修复；
- Webhook 状态查询已改为状态白名单 DTO；
- 资源列表已去除明文 URL/访问码，并增加受保护的 reveal 路径；
- Webhook JSON 已增加总字节、深度、节点、数组和字段长度预算。

但本次复审仍发现 **3 个阻断项**。其中第一个是可实际复现的敏感数据泄露，第二个是公共凭据可以显式取得完整访问码，第三个是外部错误原文仍可返回客户端。返工报告和安全文档对这三处的描述与实际行为不一致，因此不能按“已完成”验收。

| 编号 | 严重度 | 结论 |
| --- | --- | --- |
| P1-01 | 高 | `/api/media/{id}` 的管理响应仍把未脱敏的 `original_messages[].raw_text` 返回给客户端，可泄露访问码 |
| P1-02 | 高 | `X-API-Key` + `include_links=true` 可取得完整 URL 和明文访问码，与“完整链接只走受保护 reveal”及阶段验收标准冲突 |
| P1-03 | 中高 | `TmdbError`、`Share115Error` 及部分 `HTTPException` 仍直接返回原始异常文本，绕过 `public_error_text()` |

## 2. 已独立验证通过的内容

### 2.1 基础验证

以下命令均已重新执行：

```text
./.venv/bin/python -m compileall -q backend       PASS
./.venv/bin/python -m unittest discover -s tests -q PASS — Ran 574 tests in 8.969s
cd frontend && npm run build                       PASS — vite build 成功
cd .. && git diff --check                          PASS
```

测试期间出现的 traceback 来自测试主动注入的 `RuntimeError`，不是测试失败；全量结果仍为 `OK`。

### 2.2 上轮四个阻断问题的复核

- `BodyLimitMiddleware` 会读取 ASGI `http.request` 的所有 chunk，并在超限前阻止业务函数执行；无 `Content-Length`、跨多个 chunk 和声明长度超限场景均通过。
- Webhook 状态响应字段被限制为 `id/event_id/service/status/received_at/processed_at/media_ids/links`，`links` 也限制为四个字段；原始正文、原始 JSON 和分享 URL 未出现在该响应中。
- `/api/resources` 和分组响应使用 `url_masked/access_code_masked/has_access_code`，没有明文 URL 或 `access_code`；`/api/resources/{id}/access` 无管理令牌返回 401，正确令牌返回 reveal 数据。
- Webhook 的深度、数组、节点、字段名和序列化后字节预算均能在 `ingestion.receive` 前拒绝异常输入。

这些通过项不能抵消下列新发现。

## 3. 阻断项

## P1-01：管理媒体详情仍泄露未脱敏原始消息

### 位置

- `backend/repository.py:1422-1444`
- `backend/api_dto.py:148-170`
- `backend/fastapi_app.py:604-613`

### 现象

`get_media()` 查询 `ingestion_events.raw_text` 后放入 `original_messages`。`admin_media_payload()` 只删除了 `raw_json`，没有对 `original_messages[].raw_text` 调用 `redact()`，也没有从管理 DTO 中删除该字段。

当前代码的效果是：

```python
cleaned = dict(message)
cleaned.pop("raw_json", None)
messages.append(cleaned)
```

返工报告却声称作品详情中的原始消息已遮盖访问码，且 `docs/API_SECURITY.md` 将“原始消息”列为脱敏边界。

### 独立复现

使用临时数据库写入一条带有 `password=SECRETMEDIA` 的入库事件，调用：

```text
GET /api/media/1
X-Admin-Token: <临时管理令牌>
```

实际响应为 200，且响应文本包含：

```text
"original_messages":[{"raw_text":"raw https://115.com/s/x?password=SECRETMEDIA", ...}]
```

因此不是静态推断，而是管理端点黑盒确认的泄露。

### 风险

管理令牌确实是受保护凭据，但该响应已经有明确的字段治理承诺：原始消息可以作为上下文保留，但访问码必须遮盖。当前实现让一个详情接口绕过了同一文件中 `get_resource()` 使用的 `redact()` 规则，也会使未来调用该 DTO 的前端或日志工具意外接触明文访问码。

### 必须修复

二选一，但必须统一文档和测试：

1. 保留 `original_messages[].raw_text`，在 DTO 层统一调用 `redact()`，并对消息中的 URL 查询参数、中文“提取码/访问码”和 JSON 形式做回归测试；或
2. 默认管理媒体详情删除 `raw_text`，另设明确的管理员调试 reveal 接口并记录审计。

同时扩展递归泄露测试，不能只检查 `sources[]`，必须检查 `original_messages[]` 和所有嵌套字段。

## P1-02：公共查询 Key 可以取得明文访问码

### 位置

- `backend/fastapi_app.py:705-723`
- `backend/api_dto.py:105-145`
- `docs/API_SECURITY.md:48,166`
- `docs/reports/phase-1.md:293`

### 现象

公共接口接受：

```text
GET /api/media/tmdb/{tmdb_id}/resources?include_links=true
X-API-Key: <公共查询 Key>
```

`public_source_payload(..., include_links=True)` 会追加：

```python
payload["url"] = source.get("url") or ""
payload["access_code"] = code
```

现有测试还明确断言该行为通过。也就是说，公共 Key 持有者可以直接取得完整分享链接和明文访问码。

这与返工报告中的“完整链接/提取码走 `/api/resources/{id}/access`”不一致，也与阶段计划的自动化验收标准“响应断言中不存在完整访问码、完整 Key 等不应公开字段”冲突。审计日志只能记录调用，不能降低明文凭据已经交给公共调用方的事实。

### 风险

`X-API-Key` 的语义是公共只读资源查询。它不是管理令牌，也没有管理网段和 Origin 约束；一旦该 Key 被嵌入第三方集成、前端配置或转发给合作方，所有持有者都可以批量读取 115/123/光鸭访问码。访问码通常就是资源可访问凭据，不能按普通元数据处理。

### 必须修复

推荐方案：

- 删除 `include_links` 的明文分支，公共接口始终只返回 masked 字段；
- 完整 URL 和访问码统一通过 `/api/resources/{id}/access`，该接口继续要求管理令牌、管理网段和审计；
- 删除或更新对应文档、前端和测试中的 `include_links=true` 合同。

如果业务确实需要第三方取完整链接，则不能继续把它称为普通公共 Key：必须设计独立、最小权限、可轮换、按资源或调用方授权的 scoped credential，并单独记录批准的安全边界。仅保留一个全局 `X-API-Key` 不足以作为阶段验收例外。

## P1-03：外部错误和部分 HTTP 错误未经过统一净化

### 位置

- `backend/fastapi_app.py:323-340`
- `backend/tmdb.py:661-672`
- `backend/share115.py:207-225`
- `backend/fastapi_app.py:637-641`

### 现象

返工新增的 `public_error_text()` 只被 `ValueError` handler 使用：

```python
@app.exception_handler(ValueError)
def value_error(...):
    return JSONResponse({"error": public_error_text(exc)}, status_code=400)
```

但 `TmdbError` 和 `Share115Error` 仍直接使用 `str(exc)`：

```python
return JSONResponse({"error": str(exc)}, status_code=502)
return JSONResponse({"error": str(exc)}, status_code=503/502)
```

而 `HTTPException` handler 也直接返回字符串 detail。某些管理路由还把底层 `ValueError` 文本直接放入 `HTTPException`，例如单条重试路由。

### 独立复现

在临时应用中 mock 外部服务抛出：

```text
TmdbError("upstream password=LEAKED /Users/secret.db")
Share115Error("upstream password=LEAKED /Users/secret.db")
```

实际客户端响应分别为：

```text
502 {"error":"upstream password=LEAKED /Users/secret.db"}
502 {"error":"upstream password=LEAKED /Users/secret.db"}
```

这证明 `ValueError` 的净化测试不能代表全部异常边界。

### 风险

外部 API 的错误文本可能包含请求 URL、第三方返回的状态信息、文件路径、认证参数、内部代理信息或原始服务响应。项目规范和 `docs/API_SECURITY.md` 均要求不把外部响应原文、路径、SQL、traceback 或凭证返回客户端。

### 必须修复

- 所有客户端可见错误统一经过一个按异常类型/错误码分类的 sanitizer；
- `TmdbError` 只返回固定的“未配置 / 请求失败 / 暂时不可用 / 请求超时”等业务消息，不返回 `status_message` 原文；
- `Share115Error` 只返回固定的业务分类消息，风险控制状态可用稳定错误码表达，不返回第三方原文；
- `HTTPException` 仅允许代码中定义的固定安全 detail，或使用同一 sanitizer；
- 增加对 `TmdbError`、`Share115Error`、含路径/URL/凭证的 `HTTPException` 的路由级响应断言。

## 4. 非阻断观察项

### 4.1 Webhook `event_id` 是任意发送方字符串

`event_id` 只限制长度，不限制内容；状态接口原样返回它。发送方可以把 URL 或任意字符串放进 `event_id`，使状态响应携带不必要的敏感内容。建议限制为明确的幂等键字符集（例如字母、数字、`:`、`_`、`-`、`.`），或对显示值做脱敏/长度限制。该项不作为本轮阻断，因为这是调用方主动提交的标识而非数据库原文旁路。

### 4.2 GET 详情的外部网络/写库副作用仍存在

`GET /api/media/{id}` 对缺少剧集季集数据的条目可能调用 `ensure_tmdb_seasons()`；返工报告已明确将它列入第三阶段遗留。本轮不重复将其判为第一阶段阻断，但第二阶段/第三阶段验收时必须按计划复核。

### 4.3 头像缓存文件未验证内容类型

Telegram 头像来源域名已限制为 `cdn*.telesco.pe`，未知频道不再触发网络请求，也有速率限制、按用户名锁和失败缓存。但下载内容只按字节写入 `.jpg`，没有校验响应 `Content-Type` 或图片魔数；建议在后续稳定性/部署阶段补上，避免缓存错误内容被静态文件响应。

### 4.4 自动化测试存在覆盖空洞

当前 574 项测试全部通过，但以下测试边界缺失：

- 管理作品详情没有扫描 `original_messages[].raw_text` 中的访问码；
- 公共 API 测试把 `include_links=true` 视为正常合同，没有安全门槛测试；
- 错误净化只测试 `ValueError`，未覆盖 `TmdbError`、`Share115Error`、底层错误转 `HTTPException`；
- 报告中的浏览器验证不能证明后端响应 DTO 已经没有嵌套敏感字段。

## 5. 验收要求与下一步

返工模型下一轮必须提交：

1. P1-01 至 P1-03 的代码修复；
2. 更新后的 API 安全文档和契约变更说明；
3. 每个问题至少一个真实路由级回归测试，不得只测 serializer 单元函数；
4. 重新运行完整基础检查，并提供完整输出；
5. 使用临时数据库验证：
   - `/api/media/{id}` 递归无明文访问码；
   - 公共 Key 无法取得完整 URL/访问码；
   - 外部异常响应不含路径、URL、SQL、traceback 或凭证。

**最终结论：第一阶段仍未通过。修复并复审通过后，才能进入第二阶段。**
