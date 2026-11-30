# 2026-11-30 架构逻辑缺陷修复（12 项）

## What was done

按架构审查结论修复全部 12 项（对应 ISSUES.md 的 ISSUE-001 ～ ISSUE-012）。三处会改变对外行为的取舍由用户确认：门禁用管理网段白名单、对外查询撞号时报错、分享检查备份保留最近 3 份。

高危

1. **接口门禁**：`/api/` 下除健康检查、消息推送、对外资源查询外的全部接口，只对 `MEDIA_ADMIN_NETWORKS` 开放，并拒绝浏览器跨站请求。规则集中在 `backend/admin_access.py`，FastAPI（中间件）与旧版 `server.py` 共用。两类 Key 校验改为常量时间比对。
2. **排队消息接管**：停在 `queued` 超过 10 分钟、且本进程没有线程在处理的事件由后台线程自动接管；同一 `event_id` 重投也会触发接管。批量导入不再删除 `queued` 记录，改为就地续跑。已校验未入库（`validated`）的链接被打断后同样会接着处理。
3. **115 闸门恢复**：`ShareRequestGate.status()/resume()`，接口 `GET /api/share-gate`、`POST /api/share-gate/resume`，命令 `app.py resume-115`，入库记录页在暂停时显示「115 访问已暂停 · 恢复访问」。

中

4. **命令行副作用**：`backend.fastapi_app.app` 改为首次访问才创建；后台重试线程改由 FastAPI lifespan 启动。导入 `app.py` 不再建库、不再起线程。
5. **重试卡死**：待校验链接这一轮无法从原文重新解析时计一次尝试并退避，到上限转 `error`；挑选到期事件时先排除处理中的再截取名额。
6. **入库性能**：新增 `schema.ensure_db`（每进程每库只完整初始化一次），入库与导入热路径改用它；`season_end` 回填改为一次性迁移；头像回写只更新缺头像的记录，并新增 `idx_ingestion_channel` 索引。
7. **匹配写回保护**：`save_candidates` 不再降级已确认的关联；自动关联用 `link_tmdb(..., only_if_unmatched=True)`，不覆盖搜索期间发生的人工关联。
8. **对外查询类型**：`/api/media/tmdb/{id}/resources` 新增可选 `type=movie/tv`；电影与剧集同号且未带 `type` 时返回 409。

低

9. **状态判定**：事件状态按全部链接的最新状态判定（部分成功不再显示失败）；写入失败的原因落到链接上；「重新识别」按最久没处理的优先，不再探测已判死或已入库的链接。
10. **资源页**：识别规则复用解析器的 `SHARE_URL_RE`，补上 123/光鸭；抓取失败时事件写明「资源页暂时无法访问」。
11. **补跑匹配**：同一状态档内按 `updated_at` 轮转；意外异常记为作品的 `error`；网页触发改为后台执行 + 前端轮询 `GET /api/tmdb/sync`。
12. **备份与旧版服务**：分享检查备份只保留最近 3 份；旧版 `server.py` 补上同一套门禁和 `type` 参数（未删除旧版服务）。

## Testing

- `./.venv/bin/python -m compileall -q backend app.py`：通过。
- `./.venv/bin/python -m unittest discover -s tests -q`：改动前基线 479 项通过；改动后 518 项通过（新增 `tests/test_access_control.py`、`tests/test_ingestion_recovery.py`、`tests/test_match_guards.py`，并在 `test_resource_pages.py`、`test_share_audit.py` 追加用例）。
- `cd frontend && npm run build`：通过。
- `git diff --check`：通过。
- 界面实测（本地预览，临时造一个已暂停的闸门文件）：入库记录页出现「115 访问已暂停 · 恢复访问」，点击后提示消失并提示「已恢复 115 访问」，控制台无报错；测完已删除临时闸门文件。
- 复跑审查时的实验：导入 `app.py` 后只有主线程、未创建数据库；非管理网段设备访问内部接口返回 403。

未验证：

- 没有在 NAS/Docker 上部署验证。容器内看到的客户端地址取决于 Docker 网络方式，部署后需确认白名单里的设备能正常读到数据。
- 没有用真实 115 / TMDB / Telegram 凭证联调；外部调用在测试里全部打桩。
- 性能改善只有合成数据的对比（改动前 10 万条来源时每次初始化约 0.35 秒、每条消息两次），未在生产库上测。

## Notes

行为变化（部署前须知）

- **白名单外的设备将读不到数据**：升级后，`.env` 的 `MEDIA_ADMIN_NETWORKS` 没包含的局域网设备打开页面会看到接口 403。`scripts/deploy-nas.sh` 首次部署默认写入 `10.10.10.0/24`；网段不同须先改 `.env`。
- 对外查询在电影/剧集同号且未带 `type` 时由「返回第一条」变为 409。
- `POST /api/tmdb/sync` 由「跑完再返回结果」变为「立即返回进度」；直接调用它的外部脚本需改为轮询 `GET /api/tmdb/sync`。旧版服务（`--legacy`）仍是同步返回。
- 新开分享检查时会自动删除更早的检查备份，只留最近 3 份。
- 新增数据库对象：迁移标记 `season_end_backfill_v1`、索引 `idx_ingestion_channel`，均为幂等初始化，无需手工执行。

Changed files

- 后端：`app.py`、`backend/admin_access.py`、`backend/fastapi_app.py`、`backend/server.py`、`backend/ingestion.py`、`backend/repository.py`、`backend/schema.py`、`backend/tmdb.py`、`backend/tg_import.py`、`backend/resource_pages.py`、`backend/share115.py`、`backend/share_audit.py`
- 前端：`frontend/src/api.js`、`frontend/src/App.jsx`、`frontend/src/components/ImportView.jsx`、`frontend/src/styles.css`
- 测试：`tests/test_access_control.py`、`tests/test_ingestion_recovery.py`、`tests/test_match_guards.py`、`tests/test_resource_pages.py`、`tests/test_share_audit.py`
- 文档与配置说明：`PROJECT.md`、`README.md`、`docs/DEPLOY_NAS.md`、`docs/INGESTION_API.md`、`docs/TELEGRAM_EXPORT_IMPORT.md`、`.env.example`

Rollback

- 本次改动尚未提交时：对上述已跟踪文件执行 `git checkout -- <文件>`，并删除三个新增测试文件与本日志即可恢复。
- 提交后：`git revert <本次提交>`。新增的迁移标记和索引对旧代码无害，可保留；如需彻底移除：`DROP INDEX idx_ingestion_channel; DELETE FROM schema_migrations WHERE name='season_end_backfill_v1';`（旧代码每次初始化都会重跑该回填）。
- 已被自动清理的旧检查备份无法恢复。
