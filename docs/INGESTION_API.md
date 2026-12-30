# PanBox 原始消息接收接口接入文档

本文描述当前 FastAPI 实现，供其他项目转发原始影视资源消息使用。外部项目不需要提前解析标题、网盘链接或 TMDB ID。

> 重要：当前版本完成原始消息保存、115/123/光鸭/ED2K 文本提取、115/123/光鸭分享校验、资源导入及后台 TMDB 匹配。`imported` 表示至少一条已校验来源已写入；`pending_validation` 表示暂时无法确认的来源已进入持久重试队列。请同时阅读文末“当前实现边界”。

## 1. 地址与端口

前端与 API 共用同一服务端口，默认 `8088`，不需要单独启动 Webhook 端口。

| 项目 | 地址 |
| --- | --- |
| 本机基础地址 | `http://127.0.0.1:8088` |
| 接收消息 | `POST /api/v1/ingestion/messages` |
| 查询接收结果 | `GET /api/v1/ingestion/messages/{id}` |
| 健康检查 | `GET /api/health` |
| OpenAPI 文档 | `/api/openapi.json`（默认关闭；需 `MEDIA_ENABLE_API_DOCS=1` 且携带管理令牌） |

使用项目默认的 FastAPI 服务：

```bash
./scripts/start.sh
```

更新后端代码后需重启服务；`--legacy` 已废弃，现在只是同一个受保护 FastAPI 服务的兼容入口。

### 跨设备调用

`127.0.0.1` 只代表调用者自己。如果发送方运行在另一台服务器或 Docker 容器中，应使用能访问到 PanBox 的主机地址或 HTTPS 域名，而不是照抄本机地址。

推荐部署为：

```text
外部项目 → HTTPS 反向代理 → 127.0.0.1:8088 → PanBox
```

公网入口只放行两个消息接口，不要代理整个应用：

- `POST /api/v1/ingestion/messages`
- `GET /api/v1/ingestion/messages/{id}`

**不要公开 `/api/v1/settings/ingestion` 或其他管理 API。** 管理接口现在需要 `X-Admin-Token` 请求头（令牌来自服务器 `data/admin-token` 或 `MEDIA_ADMIN_TOKEN`），并同时校验客户端地址与请求来源；反向代理仍应明确拒绝这些路径，并配置 HTTPS、请求体大小限制和限流。完整权限矩阵见 [`API_SECURITY.md`](API_SECURITY.md)。

## 2. API Key 许可

在本机页面进入：**设置 → 外部消息接入**。

1. 输入新 Key，或点击“随机生成”。
2. 点击“保存 Key”。仅生成、未保存的 Key 不会生效。
3. 将 Key 安全保存到发送方的环境变量或密钥管理系统。

所有接收及结果查询请求都必须携带：

```http
Authorization: Bearer YOUR_INGESTION_API_KEY
```

注意 `Bearer` 后有一个空格。不要将 Key 放入 URL、消息正文或 Git 仓库。

后端读取优先级：

1. `data/ingestion-config.json` 中有效的 `api_key`。
2. 仅当配置文件不存在时读取环境变量 `INGESTION_API_KEY`。

配置文件损坏、不可读或 Key 无效时，接入接口返回 `503`，管理设置页显示未配置。重新保存至少 16 个可打印 ASCII 字符的独立随机 Key 后恢复。旧模板示例值不可用。

设置页保存的 Key 会在后续请求中生效，不需要为此重启服务；修改 `.env` 则需要重启。替换 Key 后旧 Key 失效（不会同时接受文件 Key 和环境变量 Key）。当前没有多项目独立授权、过期时间、分角色权限或单独的启停功能。

**不要与资源查询 Key 混用：** `MEDIA_API_KEY` / `X-API-Key` 用于另一套只读资源查询接口，不用于消息推送。

## 3. 推送完整消息

```http
POST /api/v1/ingestion/messages
Authorization: Bearer YOUR_INGESTION_API_KEY
Content-Type: application/json
```

### 最小请求

```json
{
  "event_id": "telegram:-1001234567890:456",
  "message": {
    "text": "沙丘2 (2024) https://115.com/s/example?password=abcd"
  }
}
```

这是格式示例，分享链接不是真实资源。

### 推荐请求

```json
{
  "event_id": "telegram:-1001234567890:456",
  "source": {
    "service": "telegram",
    "channel_id": "-1001234567890",
    "channel_name": "示例影视频道",
    "channel_username": "example_channel",
    "message_id": "456",
    "message_url": "https://t.me/example_channel/456",
    "published_at": "2026-09-30T10:14:02Z"
  },
  "message": {
    "text": "沙丘2 (2024) https://115.com/s/example?password=abcd\n4K UHD，内封中字",
    "raw": {
      "message_id": 456,
      "sender_type": "channel"
    }
  }
}
```

### 字段说明

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `event_id` | string | 是 | 去除首尾空白后 1～200 字符；发送方生成，重试时保持不变 |
| `source` | object | 否 | 来源溯源信息 |
| `source.service` | string | 否 | 稳定的发送服务标识，默认 `unknown`；参与消息去重 |
| `source.channel_id` | string | 否 | 频道或群组 ID |
| `source.channel_name` | string | 否 | 展示名称 |
| `source.channel_username` | string | 否 | 公开频道用户名，可带或不带 `@`；用于尝试获取公开频道头像 |
| `source.message_id` | string | 否 | 原消息 ID，建议转成字符串 |
| `source.message_url` | string | 否 | 原消息链接 |
| `source.published_at` | string | 否 | 建议 ISO 8601 时间；当前只保存，不严格验证格式 |
| `message.text` | string | 与其他文本形式任选一种 | 完整消息正文 |
| `message.caption` | string | 否 | 图片/视频附带的文本，正文为空时使用 |
| `message.raw` | JSON | 否 | 额外原始消息数据，仅保存，不参与链接提取 |

也兼容 `message` 直接为字符串，或顶层 `text` / `caption`。建议新项目统一使用 `message.text`。

如果提供 `source.channel_username`，PanBox 会尝试从 Telegram 公开频道预览页获取头像 CDN 地址并按用户名复用缓存。私有频道、没有公开头像或 Telegram 预览页不可访问时，记录仍会正常入库，只是不显示头像。

文本选取顺序为：非空的 `message` 字符串 → `message.text` → `message.caption` → 顶层 `text` → 顶层 `caption`。只处理首个可用文本，不会拼接正文与 caption；如两者都有重要内容，请发送方合为一个 `message.text`。

文本长度使用 `len(text) <= 512 * 1024`，实际是字符数限制，不是 UTF-8 字节数；错误提示写作 512 KB。

整个请求 JSON 另有硬上限，超限时返回 `413`：

| 限制 | 默认值 | 配置 |
| --- | --- | --- |
| 整个请求 JSON（解码后重新序列化的字节数） | 256 KB | `MEDIA_MAX_WEBHOOK_BYTES` |
| JSON 嵌套深度 | 8 层 | 固定 |
| JSON 节点总数 | 4000 | 固定 |
| 单个数组长度 | 500 | 固定 |
| 单个字段名长度 | 200 字符 | 固定 |
| 单个数字字面量长度 | 4300 位（超出直接 `400`，不进入 JSON 解析） | 固定 |

未知顶层字段仍然允许（便于发送方先行扩展），但它们同样计入深度/节点/字节预算。字节数是按解码后的 JSON 重新序列化计算的，`\uXXXX` 转义因此不会让载荷"变小"；反向代理的请求体限制是另一道独立的边界（默认 8 MB）。发送方建议单条正文不超过 32 KiB，避免附带无关的大体积 raw JSON。

`service`、`status`、`links[].provider` 会被截断到 40 字符并遮盖疑似链接或凭据的内容，避免发送方把分享链接塞进这些字段。

### 原始链接的保留

请完整保留消息换行、文件名、访问码和链接：

- 图片本身、视频文件、OCR、附件下载不在接收范围内。
- 如果 Telegram 使用隐藏超链接（text-link entity），必须把实际 URL 展开到 `message.text`；仅存放在 `message.raw` 中的 URL 不会被提取。
- 不要发送机器人 Token、Telegram 登录会话、Cookie 等无关凭据；整个请求 JSON 会被持久化。

## 4. 接收响应与消息去重

新事件返回 `202 Accepted`：

```json
{
  "accepted": true,
  "id": "ing_0123456789abcdef0123456789abcdef",
  "event_id": "telegram:-1001234567890:456",
  "status": "queued",
  "duplicate": false
}
```

- `accepted: true` 表示 PanBox 已接收并持久化原始消息；发送方无需等待后续识别或入库结果。
- `id` 是 PanBox 的接收记录 ID，管理端可用它查询处理详情。
- `202` 表示原文已保存并已启动后台处理，不表示处理已完成。
- 消息去重键为 **`source.service + event_id`**，不是单独的 `source.message_id`。
- 同一个 Telegram 频道的消息 ID 可能与其他频道重复，建议 `event_id` 包含频道 ID。

重复推送也返回 `202`，`id` 不变，`status` 是既有记录的当前状态：

```json
{
  "accepted": true,
  "id": "ing_0123456789abcdef0123456789abcdef",
  "event_id": "telegram:-1001234567890:456",
  "status": "imported",
  "duplicate": true
}
```

同一去重键的新正文不会覆盖原记录，也不会重新处理。需要处理消息编辑版本时，发送方可使用版本化 ID，例如 `telegram:channel:456:edit:2`。这会创建新的接收记录，已有资源仍按来源规则去重。

注意：`duplicate: true` 表示**接收事件已存在**；事件的 `status: duplicate` 表示**此次导入没有新增来源**，两者不是一回事。

## 5. 查询处理结果

```http
GET /api/v1/ingestion/messages/{id}
Authorization: Bearer YOUR_INGESTION_API_KEY
```

成功返回 `200 OK`。这条接口只返回**处理状态**，不返回原文、原始 JSON、频道身份、错误文本或分享链接：

```json
{
  "id": "ing_0123456789abcdef0123456789abcdef",
  "event_id": "telegram:-1001234567890:456",
  "service": "telegram",
  "status": "imported",
  "received_at": "2026-09-30T10:14:03+00:00",
  "processed_at": "2026-09-30T10:14:04+00:00",
  "media_ids": [123],
  "links": [
    { "provider": "115", "source_type": "115", "status": "inserted", "media_id": 123 }
  ]
}
```

`media_ids` 是 PanBox 本地作品 ID，不是 TMDB ID。字段是白名单：后续新增的数据库列不会自动出现在这里。

需要排查具体消息（原文、原始 JSON、频道、逐条来源的错误与链接）时，使用管理端接口 `GET /api/ingestion/records/{id}`，它需要 `X-Admin-Token`。接入 Key 通常交给外部转发程序，因此不能读取这些内容。

### 事件状态

| `status` | 含义 | 建议 |
| --- | --- | --- |
| `queued` | 接收记录已建立，后台尚未写入终态；处理过程中仍可能保持此值 | 低频轮询 |
| `imported` | 至少新增了一条资源来源 | 来源已写入；随后会自动执行 TMDB 匹配 |
| `duplicate` | 没有新增来源，通常为已有资源 | 接收处理结束 |
| `pending_validation` | 分享暂时无法确认或资源页暂时无法读取，已按退避时间进入持久重试队列 | 等待后台重试；验证码/风控需人工解除 |
| `ignored` | 未提取到支持的链接 | 保留原文，核查格式/网盘支持情况 |
| `failed` | 后台处理出现异常 | 记录接收 ID，由管理端排查 |

当前不存在 `extracting`、`matching`、`matched` 等接收事件状态。

### 自动 TMDB 匹配

来源写入后，后台会为本次消息涉及的媒体记录调用 TMDB 搜索。满足高置信度、标题和年份一致且没有资源冲突的候选会自动关联；候选存在歧义时会保存为 `review`，没有结果时为 `not_found`，临时请求失败时为 `error`。这些状态属于媒体记录，不会改变接收事件的 `imported` / `duplicate` 状态。未自动关联的条目可在媒体详情中重新搜索候选并手动确认。

结果中的 `links[].status` 是单条来源状态：`inserted` 表示本次事件新增，`duplicate` 表示来源此前已由**其他**事件入库，`invalid` 表示链接失效或访问码错误，`pending_validation` 表示等待重试，`error` 表示该条来源导入异常或连续多次校验未通过后停止自动重试。事件为 `imported` 时至少有一条来源为 `inserted`；事件为 `failed` 时仍可能有已成功入库的来源，未完成的资源页或其他来源错误不会回滚已入库的数据；同一事件被重复处理时不会把自己的来源改判为 `duplicate`。

## 6. 错误响应

所有错误都是 JSON，并且一定带 `error` 字段（校验失败时附 `fields`）。

| HTTP | 场景 | 响应示例 |
| --- | --- | --- |
| 400 | 消息文本为空；JSON 内含超长数字字面量 | `{"error":"消息必须包含 message.text 或 message.caption。"}` |
| 401 | 缺失或错误的 Bearer Key | `{"error":"需要有效的接入凭据。"}` |
| 404 | 查询的接收记录不存在 | `{"error":"接收记录不存在。"}` |
| 413 | 整个请求 JSON 超过 `MEDIA_MAX_WEBHOOK_BYTES` | `{"error":"请求体不能超过 256 KB。"}` |
| 422 | JSON 格式错误、缺少 `event_id`、消息文本超长、嵌套过深/节点过多/数组过大 | `{"error":"请求参数无效。","fields":[{"field":"body.event_id","message":"Field required"}]}` |
| 503 | 没有有效的接入 Key 配置 | `{"error":"接收接口尚未配置 INGESTION_API_KEY。"}` |
| 500 | 未处理的服务端异常 | `{"error":"服务器处理请求时发生错误。"}` |

反向代理还可能返回 `413`（请求过大）或 `429`（限流）。

## 7. cURL 快速接入

在发送方准备两个环境变量（密钥值由你自己的部署提供）：

```bash
export PANBOX_BASE_URL='http://127.0.0.1:8088'
# 公网部署时改为 https://panbox.example.com
read -r -s -p 'PanBox 接入 Key: ' PANBOX_INGESTION_KEY
export PANBOX_INGESTION_KEY
printf '\n'
```

推送测试消息（不包含真实分享，预期最终 ignored）：

```bash
curl --fail-with-body --max-time 15 \
  -X POST "$PANBOX_BASE_URL/api/v1/ingestion/messages" \
  -H "Authorization: Bearer $PANBOX_INGESTION_KEY" \
  -H 'Content-Type: application/json' \
  --data-binary '{"event_id":"integration-smoke-001","source":{"service":"my-project"},"message":{"text":"接入连通性测试，无影视链接"}}'
```

用响应中的真实 `id` 查询：

```bash
curl --fail-with-body --max-time 15 \
  -H "Authorization: Bearer $PANBOX_INGESTION_KEY" \
  "$PANBOX_BASE_URL/api/v1/ingestion/messages/ing_REPLACE_WITH_RESPONSE_ID"
```

正式消息只需替换 `event_id` 和 `message.text`。再次发送完全相同的测试请求，应返回相同 `id` 且 `duplicate: true`。

## 8. Python 调用示例（标准库，无额外依赖）

```python
import json
import os
from urllib.error import HTTPError
from urllib.request import Request, urlopen

BASE = os.environ["PANBOX_BASE_URL"].rstrip("/")
KEY = os.environ["PANBOX_INGESTION_KEY"]


def call(path, payload=None):
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = Request(
        BASE + path,
        data=data,
        method="GET" if payload is None else "POST",
        headers={
            "Authorization": "Bearer " + KEY,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urlopen(req, timeout=15) as response:
            return json.load(response)
    except HTTPError as exc:
        # 不记录原始消息、完整请求头或 Key。
        raise RuntimeError("PanBox HTTP 错误：%s" % exc.code) from None


def forward_message(channel_id, message_id, text, channel_name=""):
    return call("/api/v1/ingestion/messages", {
        "event_id": "telegram:%s:%s" % (channel_id, message_id),
        "source": {
            "service": "telegram",
            "channel_id": str(channel_id),
            "channel_name": channel_name,
            "message_id": str(message_id),
        },
        "message": {"text": text},
    })


receipt = forward_message("example-channel", "smoke-001", "连通性测试，无影视链接")
if not receipt.get("accepted"):
    raise RuntimeError("PanBox 未确认接收")
print("已接收：", receipt["id"])
```

## 9. 发送方的可靠性建议

- 维护自己的待发送队列，只有收到合法的 202 JSON 和 `id` 后才记为已送达。
- 超时、连接断开或临时 5xx 时，使用**同一 event_id**指数退避重试，例如 2/5/15/30 秒，设定最大次数。
- 400/422 修正请求后再发；401/503 修复密钥或配置，不要快速循环重试。
- 同一个 event_id 可以安全并发重试：服务端使用唯一约束原子去重，只有首次写入会启动后台处理，其余请求返回同一个接收 ID。
- 收到 202 且 `accepted: true` 后即可标记消息已送达；处理详情仅供管理端按需查询。
- 同一个 event_id 即便已经 failed，也不会重新执行。失败重放目前没有专用接口；排查原因后可用带版本的新 ID，但这不提供跨整个处理流程的 exactly-once 保证。

### 发送方只需判断三类结果

1. **接收成功**：HTTP `202`，响应中 `accepted: true`；保存 `id`，即可标记消息已送达。
2. **API Key 错误**：HTTP `401`；停止重试并修正接入 Key。
3. **没有收到接收成功回执**：连接超时、断开或可重试的 `5xx`；使用相同 `event_id` 重试，服务端会按幂等键去重。

请求格式错误、请求体过大或服务端未配置接入 Key 时，接口仍可能返回 `400`、`413`、`422` 或 `503` 以便排查；这些都不表示消息已接收，发送方不应将其标记为成功。

## 10. 当前实现边界（接入前必读）

1. **TMDB 匹配**在来源写入后执行。配置可用时，Webhook 默认尝试匹配，识别失败不回滚来源。
2. **消息解析**支持同一行多个网盘分享链接，同一消息的重复来源只校验一次。同一行的链接共用标题前缀，建议不同作品分行填写，提取码紧跟各自的链接。独立行中的“访问码/提取码/密码”会在可识别时拼入 115/123/光鸭 URL；其他隐藏实体或非标准写法仍需发送方展开。多季资源可用 `S1-S3`、`全4季`、`共4季` 或 `第2-5季` 表示；`全N季` 等价于 `S01-S0N`。集数区间可用 `E01-E25`、`1-25集`、`第3-18集` 或 `全25集` 表示，区间起点记为集号、完整区间保存在元数据中。ED2K 支持一行多个链接。无需发送方替 PanBox 识别作品，但必须接受当前版本的解析限制。建议在消息中保留 TMDB 官方链接（`https://www.themoviedb.org/movie|tv/<ID>`）或 `{tmdb-<ID>}` 简写，PanBox 会把它当作确定的 TMDB 身份直接取详情，识别准确率高于仅凭片名与年份搜索。
3. **后台处理**使用有界线程池。重启后按已保存的进度恢复，已校验链接直接继续入库，未到重试时间的链接保持等待。
4. **链接状态按来源导入结果记录**：`ingestion_links.status` 会区分校验中的 `pending_validation`、确认无效的 `invalid`、本次新插入的 `inserted`、已存在的 `duplicate` 和导入异常或放弃自动重试的 `error`；事件级 `imported` 仍表示至少有一条来源成功新增。
5. **网盘支持范围**：目前支持 115.com/115cdn.com、123865.com/123pan.com、guangyapan.com 和 ED2K。Webhook 入库前会对 115/123/光鸭分享调用只读公开接口，校验分享存在且访问码可用；光鸭支持 URL query 的 `pwd`/`password`，也支持相邻文本中的“访问码/提取码/密码”；ED2K 保持原有导入路径。收到其他消息通常为 ignored。
6. **资源页恢复**。HTTPS 资源页仅支持 `telegra.ph` 和 `files.catbox.moe`。每条消息最多展开 12 页，最多嵌套两层。单页最多 512 KiB，单轮请求预算为 2 MiB 和 20 秒，单次读取超时最长 8 秒。临时失败从 30 秒起退避，尝试 8 次后停止自动重试。管理端可对失败页面发起后台重试，复用已完成页面的提取结果，不重复探测已入库链接。
7. **校验失败与重试**：确认失效或密码错误的来源标记为 `invalid`，不会写入资源库但会保留在入库记录中；115 除业务码外，明确的“密码/提取码/失效/过期/不存在/已取消”类业务消息同样按终态处理（即使措辞含“验证”）。网络超时、限流或验证码等暂时性失败标记为 `pending_validation`，按退避时间持久重试（30 秒起、封顶 1 小时），连续约 7 天（168 次）真实尝试仍未通过则转 `error` 停止自动重试，保留记录供人工复核。本地请求闸门（风控暂停）的拒绝不消耗重试次数；风控暂停需要人工解除本地请求闸门后才会继续。
8. **原文不等于永久有效资源**：入库前校验只代表当次探测成功，115 链接仍由独立的低频巡检负责后续状态确认，不进行转存、离线下载或 TG 抓取。
9. **当前共用一个接入 Key**：持有该 Key 的客户端可查询其已知 ID 对应的任何接收记录，没有按调用方隔离；只分发给可信项目。

本文不包含真实 API Key 或本地影视缓存。依据：`backend/fastapi_app.py`、`backend/ingestion.py`、`backend/importers.py`。
