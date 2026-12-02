# 第一阶段第三轮复审报告：安全边界、API 契约与敏感数据治理

> 审核日期：2026-11-04
>
> 审核对象：第一阶段返工代码、`docs/API_SECURITY.md` 和 `docs/reports/phase-1.md`
>
> 审核方式：代码复核、临时 SQLite、ASGI 黑盒请求、全量后端测试、前端生产构建、敏感字段黑盒扫描
>
> 审核结论：**通过，可进入第二阶段**

## 1. 上轮阻断项复核

上一轮 [`phase-1-audit-v2.md`](phase-1-audit-v2.md) 的三项阻断问题均已闭环：

| 编号 | 问题 | 修复与证据 | 结论 |
| --- | --- | --- | --- |
| P1-01 | 管理媒体详情的 `original_messages[].raw_text` 可泄露访问码 | `admin_media_payload()` 对原始消息正文统一调用 `redact()`；`tests/test_api_security.py`、`tests/test_api_hardening.py` 与 `tests/test_api_dto.py` 均覆盖媒体详情和嵌套消息。临时 SQLite 黑盒请求确认响应不含 `secrt`。 | 通过 |
| P1-02 | 公共 Key 携带 `include_links=true` 可取完整 URL/访问码 | `public_source_payload()` 删除明文分支；公共接口保留查询参数仅为兼容旧调用，始终返回 `url_masked`、`access_code_masked`、`has_access_code`。公共 API 回归测试和黑盒请求均确认没有 `url`、`access_code` 或明文密码。 | 通过 |
| P1-03 | TMDB/115/HTTP 错误原文可能回显 | `TmdbError`、`Share115Error` 使用固定业务提示；`HTTPException` 统一经过 `public_error_text()`；覆盖含 URL、路径、密码的异常路由测试。黑盒响应不含 `https://`、`file://`、`/Users/`、密码、SQL 或 traceback。 | 通过 |

保留 [`phase-1-audit-v2.md`](phase-1-audit-v2.md) 作为历史不通过记录，不覆盖历史结论。

## 2. 代码和契约检查

- `backend/api_dto.py` 是公共/管理响应的字段白名单和脱敏集中点。
- `GET /api/media/tmdb/{tmdb_id}/resources` 不论是否携带 `include_links=true` 都不返回明文凭据。
- `GET /api/resources/{id}/access` 仍然是受管理令牌、管理网段和来源控制保护的明文 reveal 接口，并保留审计日志；公共查询 Key、Webhook Bearer Key 和管理令牌不互通。
- `GET /api/media/{id}` 的 `original_messages[].raw_text` 已遮盖；来源详情中的内部搜索字段、绝对导入路径和原始 JSON 不外泄。
- `docs/API_SECURITY.md`、`docs/reports/phase-1.md` 已删除“`include_links=true` 返回完整链接”的过期契约，明确说明该参数被忽略。
- 全部调用点检查确认生产代码没有继续调用已删除的 `public_media_payload(..., include_links=...)` 或 `public_source_payload(..., include_links=...)` 明文合同。

## 3. 验证结果

### 3.1 基础检查

```text
./.venv/bin/python -m compileall -q backend            PASS
./.venv/bin/python -m unittest discover -s tests -q    PASS — Ran 578 tests in 8.951s
cd frontend && npm run build                           PASS — vite build，1605 modules，708ms
cd .. && git diff --check                              PASS — 无输出
```

测试期间的 traceback 来自测试主动注入的 `RuntimeError`，用于验证 500 错误净化和安全头；测试结果为 `OK`，不是生产异常。

### 3.2 临时 SQLite + ASGI 黑盒敏感字段验证

验证脚本只使用临时数据库和 mock 外部服务，不访问生产数据库，也不调用真实外部写接口：

```text
GET /api/media/1：original_messages 原文访问码已脱敏       PASS
公共 Key + include_links=true：无 url/access_code/明文密码  PASS
GET /api/resources/1/access：无管理令牌 401                 PASS
GET /api/resources/1/access：正确管理令牌返回完整凭据       PASS
TmdbError 含 URL/路径/密码：响应已净化                       PASS
Share115Error 含 URL/路径/密码：响应已净化                   PASS
HTTPException 含 file://、路径、密码：响应已净化             PASS
```

### 3.3 现有黑盒和浏览器证据

上一轮报告中的权限矩阵、真实 Uvicorn 黑盒、七个一级路由浏览器加载、资源详情 reveal、CSP/安全响应头证据继续有效；本轮没有修改这些功能路径的授权语义。

## 4. 剩余风险与边界

以下内容不是第一阶段阻断项，按 `docs/OPTIMIZATION_PLAN.md` 留给后续阶段：

1. `GET /api/media/{id}` 仍可能触发频道头像网络副作用，第三阶段改为预取或惰性队列。
2. 反向代理层的请求体上限和 NAS 实机兼容性尚未替代应用层测试。
3. 管理令牌继续保存在浏览器 `localStorage`，尚未进行完整 XSS 渗透测试。
4. 分块请求的 slowloris 场景尚未专项验证。

这些边界不影响本阶段关于未鉴权旁路、公共明文凭据和内部错误信息泄露的通过结论。

## 5. 最终结论

第一阶段的鉴权边界、输入预算、响应白名单、敏感数据脱敏、错误净化和 legacy 入口安全测试均已具备代码与黑盒证据。当前阶段通过，允许按计划进入第二阶段；进入第二阶段后仍须继续执行全量测试、临时旧库迁移验证和真实查询计划检查。
