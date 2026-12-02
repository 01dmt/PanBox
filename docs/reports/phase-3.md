# 第三阶段实施报告：后台任务、外部请求与可观测性

| 项目 | 结果 |
| --- | --- |
| 状态 | 已通过最终验收 |
| 范围 | 有界入库队列、生命周期、重试恢复、GET 只读边界、健康检查 |

## 已完成

- 新增固定 worker 数和有界 pending 容量的 `IngestionTaskQueue`；webhook、重试、重处理不再为每条任务创建新线程。
- 队列满时抛出可识别 `QueueFullError`，事件已持久化且不会静默丢弃；worker 捕获并记录异常。
- 队列提供 `stats()`，健康检查返回进程、数据库和队列状态。
- FastAPI lifespan shutdown 停止接收任务并在有限时间内等待；未完成事件/链接仍留在 SQLite，可由启动后的重试扫描恢复。
- 删除媒体详情 GET 中的 `ensure_tmdb_seasons()` 外部联网和写库行为；季集缓存只由匹配流程或显式业务动作负责。
- 新增 `POST /api/media/{media_id}/seasons/refresh` 作为唯一显式季集刷新入口；只有已匹配剧集允许调用。
- 启动时恢复 `queued` 事件和到期 `pending_validation` 链接；scheduler 在主任务队列之前关闭，避免 shutdown 竞态；`task_key` 对同一事件去重，任务完成后释放 key。

## 外部请求边界

现有 TMDB/115/123/光鸭/Telegram/IMDb 客户端仍使用各自已有 timeout 和业务错误分类；本轮不调用真实外部写接口，沿用 mock 测试边界。

## 验证证据

- `tests/test_ingestion_queue.py` 覆盖：队列满抛 `QueueFullError`、shutdown 后拒绝新任务、worker 异常后仍可执行健康任务、同一 `task_key` 的并发去重、完成后允许再次提交。
- 队列压力测试使用独立临时运行环境：

  ```bash
  ./.venv/bin/python scripts/stress_ingestion_queue.py \
    --tasks 1000 --workers 4 --capacity 64
  ```

  结果为 `requested=1000`、`admitted=1000`、`completed=1000`、`lost_admitted=0`；最终 `pending=0`、`running=0`，`accepted=1000`、`completed=1000`、`failed=0`，固定 `workers=4`、`capacity=64`。`rejected` 计数为 7315，说明有界队列在高并发提交下确实施加了背压，同时所有已接纳任务均完成，没有静默丢失。
- 队列单元测试还覆盖 accepted/completed/failed/rejected/deduplicated 指标、`wait_idle()` 和 shutdown 后状态；健康检查新增测试验证 `database_detail.quick_check="ok"`、`database_detail.writable=true`、队列饱和字段以及 TMDB 状态字段。
- 全量 `unittest discover` 通过（584 项），其中包含 ingestion validation、API security、ASGI live-server、服务器 shim、队列指标和健康检查回归；测试主动注入的异常只用于验证日志/错误净化，不是失败。
- 临时服务 `GET /api/health` 返回 `ok=true`、`process=ok`、`database=ok`，队列报告固定 4 workers、capacity 64、pending 0、accepting true。
- `GET /api/media/{id}` 在测试中 patch `ensure_tmdb_seasons` 为异常仍正常返回，且 `seasons_json` 和 `updated_at` 不变，证明 GET 不联网、不写库；季集刷新保留为显式 POST。
- FastAPI lifespan 在服务退出时先停止 scheduler，再有界等待任务；未完成记录留在 SQLite，可由下次启动恢复。本轮未调用真实 TMDB、115、123、Telegram 或其他外部写接口。

## 边界与后续观察

- 本轮未模拟真实生产网络抖动或外部服务写入；外部客户端仍依赖现有 timeout、限流和业务错误分类。
- shutdown 等待是有界的；超过 grace period 的任务不会被强制回滚，必须依靠持久化状态和下一次启动恢复。
- 队列压力测试只验证进程内 worker 和 SQLite 持久化边界，不等同于真实 NAS 网络带宽或第三方服务限流容量测试。
