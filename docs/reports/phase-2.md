# 第二阶段实施报告：数据库迁移、完整性与查询性能

| 项目 | 结果 |
| --- | --- |
| 状态 | 已通过最终验收 |
| 范围 | 旧 SQLite 兼容迁移、完整性检查、统计/仪表盘缓存、资源字段读取优化 |

## 已完成

- `source_records` 旧约束重建改为显式完整字段清单，保留分类、标签、备注、可用状态、检查记录和 `search_text`；重建后重建索引，FTS 映射/触发器由统一入口恢复。
- 新增 `source_records_rebuild_v2` migration marker；步骤失败时不会写 marker，可安全重试。
- `schema.py` 新增 `validate_database_integrity()`；`app.py check-db` 输出完整性、外键、迁移、表/索引/触发器、WAL 和外键状态。
- 统计查询用 `source_facts` CTE 一次聚合来源事实后 JOIN 媒体，移除 `/api/stats` 逐行 `EXISTS/NOT EXISTS`。
- stats/dashboard 增加基于 SQLite/WAL mtime 的版本化只读缓存；写库或其他进程写入后自动失效。
- dashboard 今日/昨日和来源今日计数改为 `received_at`/`created_at` 范围查询，保留时间语义并允许时间索引参与。
- 资源列表和分组查询不再使用 `s.*` 读取大字段；详情通过独立字段集按需读取原文。

## 验证证据

- 使用临时 SQLite 数据库执行：

  ```bash
  ./.venv/bin/python app.py --db <临时库> check-db
  ```

  实际结果为 `ok=true`、`integrity_check=["ok"]`、`foreign_key_check=[]`、`journal_mode="wal"`、`foreign_keys=true`；`missing.tables`、`missing.indexes`、`missing.triggers` 和 `missing.source_columns` 均为空。迁移 marker 包含 `source_records_rebuild_v2`。本项验证没有读取或修改生产数据库 `data/media.db`。
- 构造缺少 provider/新增业务字段且带真实来源行的旧库，初始化后行和主键保留，分类/标签/备注/状态字段存在，完整性检查通过。
- `tests.test_resources` 31 项通过，覆盖原文搜索、元数据搜索和资源列表语义。
- `EXPLAIN QUERY PLAN` 复核覆盖 `/api/stats`、dashboard overview、resources 普通/搜索/分类列表、media 列表/筛选/详情：stats 来源聚合使用 `idx_sources_stats`，dashboard 时间范围使用 `idx_ingestion_received`，availability 使用 `idx_sources_availability`，资源搜索使用 FTS 与映射索引；媒体列表和 media detail 仍有相关子查询，部分路径出现临时 B-tree，但未发现资源大字段驱动的统计全表扫描。
- 趋势查询按 `date(received_at, 'localtime')` 分组会产生临时 B-tree；时间范围本身走 `idx_ingestion_received`，属于已知且可接受的聚合成本，后续若数据量继续增长再考虑按日物化。
- 查询基准使用独立临时数据库，规模为 1,000 条 media、3,000 条 source、每行 raw 文本 30KB，重复执行 10 次：

  | 查询 | 首次 cold（ms） | hot p95（ms） |
  | --- | ---: | ---: |
  | stats | 11.110 | 0.038 |
  | dashboard overview | 1.169 | 0.164 |
  | resources empty | 15.132 | 2.664 |
  | resources keyword | 11.269 | 10.814 |
  | resources provider | 3.360 | 3.105 |

  关键计划证据包括：`SCAN source_records USING COVERING INDEX idx_sources_stats`、`SEARCH ingestion_events USING COVERING INDEX idx_ingestion_received (received_at>?)`、`SEARCH source_records USING COVERING INDEX idx_sources_availability (availability_status=?)`。基准只验证临时数据上的查询行为，不代表生产 NAS 的最终延迟承诺。
- 最终回归：后端 `Ran 584 tests ... OK`；前端 `npm test` 为 6/6 通过；`npm run build` 成功（1607 modules transformed）；`git diff --check` 通过。

## 边界与后续观察

- 本轮只使用临时/脱敏数据库，未触碰生产数据库；基准数据由脚本生成，测试完成后不作为运行时数据保留。
- media 列表与详情查询仍包含候选/来源相关子查询；当前索引计划可接受，但应在真实生产规模上继续观测慢查询和临时结构占用。
