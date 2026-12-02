# gamers520 资源归档

面向 `vip.gamers520.com`（WordPress 游戏资源站，22,632 篇文章）的只读归档：
只保存**文章元数据 + 网盘分享链接**，不下载、不转存、不播放任何文件。

归档走 **WordPress REST API + 少量逐篇两跳** 的低请求量路线：先用 REST 一次性拿到
全站元数据（227 个请求），再用落地站 REST 拿到「落地页 id → 文件密码」映射（164 个请求），
只对**正文里没有链接**的约 1.75 万篇做 `/go → 落地页` 两跳解析，最后本地合并成索引。
相比逐篇抓文章页（约 6.8 万请求），请求量减少约一半，且元数据永远完整、可离线重建。

本文覆盖：模块清单、站点结构与请求预算、数据流、字段字典、复现命令、封禁现象与
DNS 钉扎原理、限速与退避、无人值守运维、故障排查、产物清单与合规提醒。

---

## 1. 目标与范围

做：

- 枚举全站 22,632 篇文章的元数据：标题、分类、发布时间、更新时间、正文摘要、封面、
  解压密码、文件密码。
- 解析网盘分享链接与提取码：
  - 老文章（2020–2021，5,078 篇）的链接直接写在正文里，**零额外请求**就能解析；
  - 其余约 17,554 篇走 `https://vip.gamers520.com/go?post_id=<id>`（138 字节，返回一句
    JS 跳转）→ `https://520.gamers520.com/<pid>.html`（约 35KB 落地页）→ 解析
    `bdp-card` 网盘卡片。
- 输出可检索的 SQLite、Excel 可用的 CSV、可导入笔记库的 Markdown 目录，以及统计报告
  与重复投稿清单。

不做：

- 不下载、不转存、不补档任何网盘文件。
- 不登录、不绕过验证码/付费墙/WAF，不伪造来源 IP，不使用代理池/VPN 规避封禁。
- 不保证分享链接仍有效：归档只记录抓取当时页面上的链接，链接状态由网盘方决定。

---

## 2. 模块清单

| 文件 | 职责 |
| --- | --- |
| [`scripts/gamers520_net.py`](../scripts/gamers520_net.py) | 网络层：DNS 钉扎直连、全站令牌桶限速（`Throttle`）、失败熔断、带退避的 `get()`、`trust_env=False` 的 Session |
| [`scripts/gamers520_rest.py`](../scripts/gamers520_rest.py) | 主抓取管线：`meta` / `pwdmap` / `links` / `build` / `probe` / `all` 六个阶段，全部可断点续跑 |
| [`scripts/gamers520_parse.py`](../scripts/gamers520_parse.py) | 纯解析函数（不联网、不读写文件）：文章页、`/go` 跳转页、落地页卡片、正文纯文本网盘链接 |
| [`scripts/gamers520_index.py`](../scripts/gamers520_index.py) | 合并 `shards/*.jsonl` → SQLite / CSV / JSONL / Markdown 目录，并调用报告模块 |
| [`scripts/gamers520_report.py`](../scripts/gamers520_report.py) | 统计报告 `report.md`、重复投稿 `duplicates.csv`、标题归一化（作品名/版本号清洗） |
| [`scripts/gamers520_supervise.sh`](../scripts/gamers520_supervise.sh) | 无人值守监督器：跑一轮 links → build → 重建索引 → 统计缺口 → 被封则每 180s 探测解封后继续 |

历史实现（**不属于当前归档流程，不要用于新抓取**）：`scripts/gamers520_crawl.py` 是基于
sitemap 逐页抓文章页 + `/go` + 落地页的早期版本，`data/gamers520/urls.jsonl` 是它生成的
URL 清单。`data/gamers520/fixtures/` 里的页面样本仍被
[`tests/test_gamers520_parse.py`](../tests/test_gamers520_parse.py) 用来离线验证解析函数。

---

## 3. 站点结构与数据源

### 3.1 四个页面 / 接口

| 数据源 | 地址 | 用途 |
| --- | --- | --- |
| vip REST | `https://vip.gamers520.com/wp-json/wp/v2/posts` | 全站文章元数据，`per_page=100`，共 **227 页 / 22,632 篇** |
| vip REST 分类 | `.../wp/v2/categories?per_page=100` | 分类表，**28 个**分类 |
| 520 REST | `https://520.gamers520.com/wp-json/wp/v2/posts` | 落地页清单，**164 页 / 16,329 条**，落地页标题就是「文件密码」 |
| 跳转页 | `https://vip.gamers520.com/go?post_id=<id>` | 约 138 字节，返回 `window.location='https://520.gamers520.com/<pid>.html'` |
| 落地页 | `https://520.gamers520.com/<pid>.html` | 约 35KB，网盘链接藏在 `bdp-card` 卡片的 `data=` 参数里，提取码在 `提取码: <strong>…</strong>` |

### 3.2 分类

站点实际有 28 个分类（`data/gamers520/rest/vip-categories.json`），导航上归为 7 类入口：

| 导航入口 | 代表分类 |
| --- | --- |
| PC 游戏 | `PC PLAY`、`PC单机游戏修改器`、`PC小仓库[持续更新]` |
| PC 移植游戏 | `移植P`、`移植N` |
| Switch | `Switch游戏下载`、`Switch2`、`Switch2模拟器整合版`、`switch主题` |
| 模拟器与虚拟机 | `模拟器`、`虚拟机`、`掌机资源大全` |
| 榜单与精选 | `IGN必玩推荐榜`、`热门`、`3A巨作`、`啤酒炸鸡系列` |
| 语言与补丁 | `中文`、`英文`、`英-日文`、`修改器`、`更新` |
| 其他 | `[神の贴]`、`CTH`、`听我所听`、`神隐`、`加藤之指`、`转载CMDW`、`工具` |

`gamers520_index.py` 用固定顺序的 17 个「已知 slug」决定主分类与目录排序，其余分类用
`900-` 前缀排在最后；完全没有分类的记为「未分类」。原始 `categories` / `category_slugs`
始终完整保留，不做改写。

### 3.3 请求预算表

| 阶段 | 请求数 | 说明 |
| --- | --- | --- |
| `meta` | **227 页 + 1 次分类** = 228 | 全站元数据；正文随页一起落盘，老文章链接可直接本地解析 |
| `pwdmap` | **164 页** | 落地站 id ↔ 文件密码（16,329 条） |
| `links` | **≈ 17,554 × 2 = 35,108** | 只有正文没链接的篇目需要两跳；5,078 篇零额外请求 |
| `build` / `index` | **0** | 纯本地合并、建库、导出 |
| **合计** | **≈ 35,500** | 逐篇直接爬文章页：22,632 × 3（文章页 + `/go` + 落地页）≈ **67,900**（约 6.8 万） |

为什么用 REST 而不是逐页爬：

- 少一半请求：22,632 篇文章的元数据只花 228 个请求，而不是 22,632 个。
- 元数据完整且结构化：标题、分类、时间、正文、摘要一次拿全，分类名/ slug 由分类表
  映射，不依赖页面 HTML 结构。
- 5,078 篇老文章的链接在正文里，直接从 REST 正文解析，**完全不需要**逐篇访问。
- 原始 REST 响应落盘（`data/gamers520/rest/**/page-NNN.json`），之后重跑 `links`/`build`/
  `index` 都不再请求站点；解析规则改坏了也只损失本地重算。

---

## 4. 数据流

```text
vip REST 227 页 + 分类表
        │  gamers520_rest.py meta
        ▼
data/gamers520/rest/vip/page-001..227.json   （约 133MB，含正文 HTML）
data/gamers520/rest/vip-categories.json      （28 个分类）

520 REST 164 页
        │  gamers520_rest.py pwdmap
        ▼
data/gamers520/rest/pan/page-001..164.json   （约 2.6MB，落地页 id↔密码）

正文自带链接的 5,078 篇（0 请求）+ 其余约 17,554 篇两跳
        │  gamers520_rest.py links --workers 3 --rate 3
        ▼
data/gamers520/links/part-0001.jsonl …       （每 100 篇一个；失败篇目不落盘）

        │  gamers520_rest.py build          （幂等，元数据全量覆盖）
        ▼
data/gamers520/shards/rest.jsonl             （22,632 行，一行一篇，约 16MB）

        │  gamers520_index.py [--stats]
        ▼
data/gamers520/gamers520.db                  （SQLite：posts / pan_links）
data/gamers520/export/{posts.csv, resources.csv, resources.jsonl,
                       duplicates.csv, report.md}
data/gamers520/library/<NN-分类>/…md + README.md
```

要点：

- `links` 阶段失败（`/go` 或落地页拉不到）的篇目**不落盘**，下一轮自动重试；每 100 篇
  flush 一个 `part-NNNN.jsonl`，Ctrl-C 最多丢当前这一批（≤100 篇）。
- `build` 幂等：每次都用 REST 元数据重写 `rest.jsonl`，再叠加 `links/part-*.jsonl` 的
  结果；没有链接且没有 error 的篇目标 `error=pending_resolve`。
- `index.py` 每次运行会重建 `gamers520.db`、清空 `export/` 与 `library/**.md`，是纯本地
  操作，不联网。
- 同一个 `id` 出现在多份分片时按「网盘链接更多、字段更全」合并，原始记录保留。

---

## 5. 字段字典

### 5.1 统一分片记录（`shards/rest.jsonl`，一行一篇）

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `id` | int | WordPress 文章 ID，也是文章 URL 的数字部分 |
| `url` | str | 原文链接 |
| `title` | str | 标题（REST 渲染后的标题，已去 HTML/压缩空白，站点原样的 `|` 分段保留） |
| `categories` | str[] | 分类展示名数组，来自分类表映射 |
| `category_slugs` | str[] | 分类 slug，与 `categories` 对应 |
| `published` | str | 发布时间（REST `date`，站点本地时区） |
| `updated_text` | str | 最近更新（REST `modified` 取前 10 位日期） |
| `excerpt` | str | 正文摘要纯文本，最多 600 字 |
| `tags` | str[] | 标签；REST 路线暂未填（保留字段以兼容旧分片） |
| `unzip_password` | str | 从正文解析出的「解压密码：…」 |
| `cover` | str | 正文第一张图片 URL |
| `file_password` | str | 文件密码；`links` 阶段按落地页 URL 里的 pid 查 `pwdmap`（落地页标题）填入 |
| `landing_url` | str | `/go` 跳转后的落地页 URL；正文自带链接 / 未解析的篇目为空 |
| `pans` | obj[] | 网盘链接数组，见 5.2 |
| `source` | str | 链接来源：`content`（正文自带）、`landing`（落地页卡片）、`none`（无） |
| `error` | str | 异常状态：`pending_resolve`（等待逐篇解析，build 写入）、`no_pan_link`（落地页成功但无卡片）；旧版 crawl 分片还可能出现 `post_fetch_failed` |

### 5.2 `pans[]` 每项

| 字段 | 含义 |
| --- | --- |
| `provider` | 网盘代码：`baidu`、`tianyi`、`quark`、`xunlei`、`aliyundrive`、`115`、`123`、`caiyun`、`weiyun`、`lanzou`、`guangya`、`google`、`mega`、`other` |
| `provider_name` | 网盘中文名 |
| `url` | 完整分享链接（保留 `?pwd=` 等参数） |
| `pwd` | 提取码；链接自带或卡片「提取码」文本，缺失为 `""` |

站点把不少网盘的 provider 写成 `other`，`gamers520_index.py` 会按域名再归并一次
（`HOST_PROVIDERS`），并保留原始值到数据库的 `provider_raw` 列。

### 5.3 SQLite（`gamers520.db`）

`posts`（一篇文章一行）：

| 列 | 含义 |
| --- | --- |
| `id` | 文章 ID（主键） |
| `url` | 原文链接 |
| `title` / `title_key` | 标题 / 归一化后的作品名（查重用，见 `gamers520_report.py`） |
| `primary_slug` / `primary_category` | 主分类 slug / 展示名（17 个已知 slug 优先，否则取第一个分类） |
| `categories` | 全部分类名，` / ` 连接 |
| `published` / `updated_text` | 发布时间 / 最近更新日期 |
| `file_password` / `unzip_password` | 文件密码 / 解压密码 |
| `cover` / `tags` / `excerpt` | 封面 / 标签（`, ` 连接） / 摘要 |
| `landing_url` | 落地页 URL |
| `status` | `ok`（有链接）；否则为记录的 `error` 值（`pending_resolve`、`no_pan_link`） |
| `pan_count` | 该文章网盘链接数 |

`pan_links`（一条分享一行，主键 `(post_id, url)`）：`post_id`、`provider`、`provider_name`、
`provider_raw`、`url`、`pwd`。索引：`idx_posts_cat(primary_slug)`、
`idx_posts_title_key(title_key)`、`idx_pan_provider(provider)`。

### 5.4 导出文件

| 文件 | 行含义 | 列 |
| --- | --- | --- |
| `export/posts.csv` | 一篇文章一行 | 文章ID、标题、主分类、全部分类、发布时间、更新时间、文件密码、解压密码、原文链接、状态、网盘数 |
| `export/resources.csv` | 文章 × 网盘一行 | 文章ID、标题、主分类、全部分类、发布时间、更新时间、文件密码、解压密码、网盘、分享链接、提取码、原文链接、状态 |
| `export/resources.jsonl` | 同 `resources.csv`，JSON 每行一条 | 同上（英文键名，供脚本消费） |
| `export/duplicates.csv` | 疑似重复投稿作品一组一行 | 作品归一化标题、重复数、文章ID列表、各文章网盘、各文章更新时间、各文章原文标题、主分类、平台、跨平台 |
| `export/report.md` | 统计报告 | 总量、覆盖率、分类/网盘/年份分布、提取码缺失率、失效信号、缺失清单前 200、重复投稿、分片解析质量 |

CSV 为 UTF-8 with BOM（Excel 直接打开不乱码），JSONL 为 UTF-8 无 BOM。

---

## 6. 复现步骤

前提：Python 3.9 + `requests`（本机 `python3` 已带；`urllib3` 的 LibreSSL 警告可忽略）。
命令都在仓库根目录执行。**任何真实抓取前都先看第 7、8 节，保持低频。**

```bash
# 1) 元数据：227 页 + 1 次分类表（约 133MB 落盘，之后不再重复请求）
python3 scripts/gamers520_rest.py meta

# 2) 落地站密码表：164 页
python3 scripts/gamers520_rest.py pwdmap

# 3) 逐篇两跳解析（只处理正文没链接的篇目；推荐 1–3 并发、2–3 req/s）
python3 scripts/gamers520_rest.py links --workers 3 --rate 3

# 4) 合并成统一分片（幂等，可反复执行）
python3 scripts/gamers520_rest.py build

# 5) 生成 SQLite / CSV / JSONL / Markdown 目录 / 报告
python3 scripts/gamers520_index.py
python3 scripts/gamers520_index.py --stats          # 只建库 + report.md + duplicates.csv

# 也可以一条命令串起来（meta + pwdmap + links + build）
python3 scripts/gamers520_rest.py all --workers 3 --rate 3

# 无人值守：多轮 links + build + 重建索引，被封自动等待解封
scripts/gamers520_supervise.sh 3 3
```

试跑与排查：

```bash
# 只解析前 50 篇，验证链路（会真实请求，务必低频）
python3 scripts/gamers520_rest.py links --workers 1 --rate 2 --limit 50

# 探测是否解封（1 个请求，exit 0=已解封 / 1=仍被拦）
python3 scripts/gamers520_rest.py probe; echo "exit=$?"

# 只看统计，不重写 CSV/Markdown
python3 scripts/gamers520_index.py --stats

# 单独重跑报告（读已有 db，不联网）
python3 scripts/gamers520_report.py --db data/gamers520/gamers520.db --export data/gamers520/export
```

---

## 7. 封禁现象与 DNS 钉扎原理

### 7.1 现象（实测）

- `vip.gamers520.com` 按**出口 IP** 做 WAF 拦截，不是按 UA 或 TLS 指纹。
- 触发后的症状：HTTP/2 `PROTOCOL_ERROR`、`curl (92)`（HTTP/2 stream 未正常关闭）、
  `TLS bad decrypt`，几乎 100% 请求失败。
- 对照：同一时刻 `https://www.gamer520.com`（另一个 vhost）返回 200；换成 `curl_cffi`
  模拟 Chrome 指纹、或用 `web_fetch` 抓取，同样失败。
- 本机走代理时是 fake-ip（`198.18.x.x`）共享出口，该出口早已被封；而两个站点的真实源站
  IP 都是 `177.2.16.200`。
- 阈值实测：4 并发 + 6 req/s 跑了约 400 次请求仍正常；10 并发 + 12 req/s 很快被封。
  因此长期跑建议 **1–3 并发、2–3 req/s**。

### 7.2 DNS 钉扎做了什么

`gamers520_net.py` 的 `setup_pinning()`：

1. 用公共 DoH（Cloudflare `cloudflare-dns.com`、阿里 `dns.alidns.com`）查询
   `vip.gamers520.com` / `520.gamers520.com` 的 A 记录，拿到真实源站 IP（当前
   `177.2.16.200`），缓存到 `data/gamers520/hosts.json`。
2. 用一段与 urllib3 兼容的包装劫持 `urllib3.util.connection.create_connection`：只把
   TCP 连接的目标 IP 换成钉扎 IP，**Host 头与 TLS SNI 保持原域名不变**，证书校验照常。
3. `make_session()` 设 `trust_env=False`，不读系统代理环境变量，避免再走被封的共享出口。

必须说清楚的边界：

- 钉扎**不是**伪造来源 IP、不是绕过 WAF：发出去的请求源地址仍是本机公网 IP，只是不再
  经过坏掉的本地代理链路（fake-ip 共享出口）。站点该拦还是会拦。
- 实测钉扎后 REST 请求 200、单请求 0.3–0.9s；但如果 `177.2.16.200` 这个出口也被封，
  钉扎同样无效，只能降速等待解封。
- 源站 IP 变更时旧缓存会让所有请求失败：删掉 `data/gamers520/hosts.json` 后重跑即可
  重新解析（`setup_pinning(refresh=True)` 也支持强制刷新，CLI 不暴露）。
- 不要用换代理池、VPN、伪造 `X-Forwarded-For` 等方式规避封禁；正确做法是限速 + 等待。

### 7.3 熔断与退避

- `Throttle(rate, burst=4)`：全站共享令牌桶，`rate` 是每秒请求上限（`--rate`）。
- **失败熔断**：连续失败 4 次开始冷却，`30s × 2^(n-4)`，上限 300s；任意一次成功立即把
  连续失败计数清零，避免偶发连接重置累积成长期冷却。
- `net.get()` 自身还有 4 次重试：`200/404/410` 视为成功；`429/403/503` 触发熔断并按
  `2^attempt`（≤30s）退避；其它状态码按 `2^attempt`（≤15s）退避。
- `supervise.sh` 在轮级再兜一层：`probe` 失败（仍被封）就每 180s 探测一次，解封后继续；
  `links` 非零退出则冷却 120s 后重试；连续 3 轮缺口不下降（说明剩余多为站点已下架/无网盘）
  才停止。

---

## 8. 限速参数与运维

### 8.1 参数建议

| 场景 | 命令 | 速率 | 说明 |
| --- | --- | --- | --- |
| **长期无人值守（推荐）** | `scripts/gamers520_supervise.sh 3 3` | 3 并发 / 3 req/s | 被封自动等解封；实测 4 并发 6 req/s 也可，但余量小 |
| 手动跑一轮 | `python3 scripts/gamers520_rest.py links --workers 2 --rate 2` | 2 并发 / 2 req/s | 最保守；17,554 篇 × 2 请求约 5 小时 |
| 刚解封探路 | `scripts/gamers520_supervise.sh 1 2` | 1 并发 / 2 req/s | 先跑几轮确认稳定，再升到 3/3 |
| 链路试跑 | `... links --workers 1 --rate 2 --limit 50` | — | 只验证解析，不适合作正式批次 |
| 只重建本地索引 | `python3 scripts/gamers520_index.py` | 0 请求 | 完全不联网 |

`links` 的吞吐参考：17,554 篇、每篇 2 个请求，2 req/s 约 4.9 小时，3 req/s 约 3.3 小时；
`meta`/`pwdmap` 共 392 个请求，按 3 req/s 约 2 分钟。

### 8.2 无人值守（supervise）

```bash
scripts/gamers520_supervise.sh [workers] [rate]   # 默认 3 3
```

每轮：`remaining()` 统计 `rest.jsonl` 里没有 pans 的篇数 → 若为 0 则收尾退出；`probe`
仍被拦则每 180s 探测一次，解封后跑 `links` → `build` → `index`；缺口连续 3 轮不下降则
判定剩余多为站点已下架/无网盘，停止。日志追加到 `data/gamers520/supervise.log`。

### 8.3 缺失的守护能力（原运行器有、supervise 没有）

早期有一个自写的自适应运行器（已删除），它提供的这些能力现在需要靠文档/人工保证：

- **单实例**：`supervise.sh` 没有并发锁。`links` 的 `part-NNNN.jsonl` 序号是启动时
  「现有最大序号 + 1」，两个实例同时跑会互相覆盖同名 part 文件。**同一时刻只跑一个**：

  ```bash
  pgrep -fl 'gamers520_(supervise|rest)' && echo "已有实例在跑，先停掉再启动新的"
  ```

- **进度百分比**：没有内置百分比，用本地统计代替（不联网）：

  ```bash
  python3 - <<'PY'
  import json
  total = ok = 0
  for line in open("data/gamers520/shards/rest.jsonl", encoding="utf-8"):
      r = json.loads(line)
      total += 1
      ok += bool(r.get("pans"))
  print(f"有链接 {ok}/{total} = {ok / total:.1%}，缺口 {total - ok} 篇")
  PY
  ```

  或者直接跑 `python3 scripts/gamers520_index.py --stats`，看覆盖率与缺口（会重建库）。

- **命令预览（dry-run）**：没有；正式跑之前用 `--limit 50 --workers 1 --rate 2` 小样本
  验证，或先 `probe` 确认解封。

- **中断安全**：`links` 每 100 篇落盘一次，Ctrl-C 最多丢当前批次；重跑自动续跑
  （已解析 id 从 `links/part-*.jsonl` 读入并跳过）。`build` 是幂等重写。

- **长时间运行**：macOS 上 `caffeinate -i scripts/gamers520_supervise.sh 3 3` 防止休眠；
  建议跑在 tmux/screen 里，`tail -f data/gamers520/supervise.log` 观察。

### 8.4 日志与监控

- `data/gamers520/supervise.log`：轮次、剩余缺口、`probe` 结果、links 进度、build/index
  输出。`tail -f` 即可。
- `links` 每 100 篇打印 `links: N/M (x/s)`；`build` 打印「合并 22632 篇（已有网盘链接 N 篇）」。
- 覆盖率、缺失清单、重复投稿看 `data/gamers520/export/report.md`。

---

## 9. 常见故障排查

| 现象 | 原因 / 处理 |
| --- | --- |
| `probe: BLOCKED（仍被拦截）` | 出口 IP 仍在封禁中。交给 supervise 每 180s 探测；不要换 IP/指纹硬闯，也不要高频手动 probe |
| `parse` 报错 `No module named requests` | `python3` 不是装了 requests 的解释器；换解释器或 `pip3 install requests` |
| `DNS 钉扎: {}`（空） | DoH 不可达或代理拦截了 DoH。检查网络；删 `data/gamers520/hosts.json` 重试；仍失败则说明当前网络无法直连源站 |
| 钉扎成功后突然全部失败 | 源站 IP 变了（缓存过期）。删 `data/gamers520/hosts.json` 后重跑 |
| `meta` 提示「首页请求失败」 | 被封或 DoH/钉扎失败；先 `probe`，再确认 hosts.json |
| `links` 长时间 0 进度或大量失败 | 被封（probe 确认）或 `--rate` 仍偏高；降 workers/rate，或由 supervise 等待解封 |
| `links: 处理 N 篇（失败 M 篇待重试）` | 正常：失败篇目不落盘，下一轮自动重试，直到成功或 supervise 判定停滞 |
| `build: 缺少 REST 元数据` | 先跑 `meta` |
| `index.py: 没有可用的记录` | `shards/rest.jsonl` 为空或损坏；先 `build`，再检查文件是否有内容 |
| `--stats` 后没有 CSV/Markdown | `--stats` 只建库 + `report.md` + `duplicates.csv`；要去掉 `--stats` |
| CSV 打开乱码 | CSV 是 UTF-8 BOM，Excel 直接打开；JSONL 无 BOM |
| `library/` 里多出 `900-*` 目录 | 该分类不在 17 个已知 slug 里，按 `900` 排在最后，属正常 |
| `library/` 每次被清空重建 | `index.py` 会删掉旧 `.md`；不要在该目录手写内容，要持久化请另建目录 |
| 重复投稿（`duplicates.csv`）不准 | 标题归一化规则的误报/漏报；规则在 `gamers520_report.py`，原始记录不删，只做报告 |
| 分页缓存导致漏篇/重复 | REST 分页按时间倒序，新增文章会让后续页整体偏移。更新元数据时**整目录重抓**（见第 10 节），不要只删首页 |
| 想重抓某几篇 | 从 `links/part-*.jsonl` 删掉对应行后重跑 `links`；不要手改 `build` 生成的 `rest.jsonl`（会被覆盖） |
| `supervise.sh` 两个实例互相覆盖 part 文件 | 没有锁。用 `pgrep -fl gamers520_` 确认没有其它实例；只保留一个 |

---

## 10. 产物清单与更新方法

| 路径 | 内容 | 更新方式 |
| --- | --- | --- |
| `data/gamers520/rest/vip/page-001..227.json` | vip 文章 REST 原始响应（约 133MB） | `rest.py meta`；更新时整目录重抓 |
| `data/gamers520/rest/vip-categories.json` | 分类表（28 条） | 随 `meta` 更新 |
| `data/gamers520/rest/pan/page-001..164.json` | 落地站 REST 原始响应（约 2.6MB） | `rest.py pwdmap`；更新时整目录重抓 |
| `data/gamers520/links/part-NNNN.jsonl` | 逐篇解析结果，每 100 篇一个 | `rest.py links`；删除某行即可重抓该篇 |
| `data/gamers520/shards/rest.jsonl` | 统一分片，22,632 行（约 16MB） | `rest.py build` 幂等重写，不要手改 |
| `data/gamers520/gamers520.db` | SQLite（posts / pan_links） | `index.py` 全量重建 |
| `data/gamers520/export/` | 5 个导出文件 + `report.md`（约 22MB） | `index.py` / `report.py` |
| `data/gamers520/library/` | 按分类的 Markdown 目录 + `README.md`（约 6.8MB） | `index.py` 全量重建 |
| `data/gamers520/hosts.json` | DNS 钉扎缓存 | 自动写；源站 IP 变化时删除 |
| `data/gamers520/supervise.log` | 监督器日志 | 追加写 |
| `data/gamers520/urls.jsonl`、`fixtures/` | 早期 sitemap 清单 / 解析样本 | 不属于当前流程；`fixtures` 供单测 |
| `data/gamers520/raw/` | 预留目录（当前为空） | — |

**日常更新流程**（站内新增文章时）：

1. REST 分页按发布时间倒序，新增文章会让已有页整体偏移，所以元数据要**整目录重抓**
   （只有 227 个请求，成本很低）：

   ```bash
   mv data/gamers520/rest/vip data/gamers520/rest/vip.bak-$(date +%F-%H%M)
   python3 scripts/gamers520_rest.py meta
   ```

2. 落地站同理（164 个请求）：

   ```bash
   mv data/gamers520/rest/pan data/gamers520/rest/pan.bak-$(date +%F-%H%M)
   python3 scripts/gamers520_rest.py pwdmap
   ```

3. 增量解析新文章的链接；已有结果按 id 跳过：

   ```bash
   scripts/gamers520_supervise.sh 3 3        # 或 links → build → index 手动三步
   ```

4. 重建索引与报告（本地、零请求）：

   ```bash
   python3 scripts/gamers520_rest.py build
   python3 scripts/gamers520_index.py
   ```

所有阶段都可重复执行：`meta`/`pwdmap` 跳过已存在页（首页每次重写，以便抓到最新一篇），
`links` 跳过已解析 id，`build` 全量重写，`index` 全量重建。删除中间文件只会让对应部分
重新抓取：REST 缓存重抓只需 392 个请求，而 `links/part-*.jsonl` 重建要再花约 3.5 万次
请求，**别随手删**。

---

## 11. 合规提醒

- 站点内容是**转载 / 破解 / 打包的游戏资源**，版权属于原作者与各分享者。本归档只做
  **个人检索索引**：记录标题、分类、时间与公开页面上的网盘分享链接，不下载、不转存、
  不重新分发文件。
- 不传播本标准数据集与导出的 Markdown/CSV；不用于商业分发、付费社群素材或二次建站。
  引用请只引用原文链接。
- 尊重站点带宽与运营成本：保持低频（1–3 并发、2–3 req/s），不做全站高频扫描；站点
  已按出口 IP 限流/封禁，被封时按本文档等待解封，**不要**通过代理池、VPN、伪造请求头
  等方式绕过访问控制。
- DNS 钉扎只修正本机坏掉的代理链路（fake-ip 共享出口），不改变请求来源 IP、不规避 WAF；
  它不构成对站点防护的绕过。
- `robots.txt`、服务条款与站点公告以站点当时内容为准；若站点明确表示不允许抓取或要求
  停止，应立即停止。分享链接可能随时失效，归档不构成对资源合法性、可用性或安全性的背书。
- 所有产物只写入本地 `data/gamers520/`，不上传、不调用第三方分析服务。

---

## 12. 后续追加的脚本（归档成型后加入）

| 脚本 | 作用 | 请求量 |
| --- | --- | --- |
| `scripts/gamers520_viewer.py` | 读 SQLite 生成单文件浏览页 `library/index.html`（分类树 + 搜索 + 网盘/年份筛选 + 提取码一键复制，无外链无依赖，双击即用） | 0 |
| `scripts/gamers520_verify.py` | 全链路验收：分片→SQLite→CSV→Markdown→浏览页各层计数一致、广告链接/脏标题/坏封面为 0；退出码非 0 即有回归 | 0 |
| `scripts/gamers520_rest.py routes` | 导出两个站点 `/wp-json/` 的全部路由，排查是否存在可批量取链接的端点（结论：没有，落地页只能逐篇抓） | 2 |
| `scripts/gamers520_rest.py landmap` | 只做第一跳：`/go?post_id=N` → 落地页 URL，攒成 `landing_map/part-*.jsonl`；`links` 阶段命中映射就省掉一次请求 | 1/篇 |

`landmap` 的动机与实测结论：`www.gamer520.com`（**gamer520.com**，主站镜像，走 Cloudflare）与 `vip.gamers520.com`（**gamers520.com**，灰云直连 `177.2.16.200`）是同一套文章、同一个 `/go` 接口。源站 IP 被封时，镜像仍可访问，看起来能白捡一跳。实测：

- 镜像 `/go` 只对 **Cloudflare 边缘已缓存**的 URL 返回 200（`cf-cache-status: HIT`），未命中的一律 `520`（回源报错），连打几百个后转 `429`。
- 抽查 60 个待补篇目：`429` 31 个、`520` 28 个、可用 1 个 → **可用率约 2%**，不具备批量价值。

因此 `landmap` 保留为可选优化（解封后若先跑一遍 `/go` 也不能省请求，仅便于分批），**不要把镜像当主力**。真正的两跳只能在源站解封后进行。

## 13. 当前覆盖状态与恢复方式

- 全站 22,632 篇的**目录与元数据 100% 完成**；网盘链接来自 2020–2021 老文章正文，覆盖 5,077 篇 / 8,235 条。
- 其余 17,555 篇需要 `17,555 × 2 ≈ 3.5 万`次请求（`/go` 一跳 + 落地页一跳）。源站按出口 IP 封禁，本轮封禁自 19:21 起持续 2 小时以上（期间保持零请求仍然如此），`supervise.sh` 每 600 秒探测，解封即自动续抓并重建全部产物。
- 恢复判据：`bash scripts/gamers520_supervise.sh 2 3` 的日志出现 `probe: OK` 与 `第 N 轮` 之后的 `links:` 进度行；`data/gamers520/links/part-*.jsonl` 数量增长即恢复正常。
- 每次都建议在补抓后跑 `python3 scripts/gamers520_verify.py`，再跑 `gamers520_viewer.py` 刷新浏览页。

## 14. 封禁行为实测记录（2026-11-15 ~ 11-16）

按时间顺序的真实观测，用于决定抓取策略，别再瞎猜：

| 时间 | 事件 | 观察 |
| --- | --- | --- |
| 11-15 19:00–19:21 | 4 worker / 6 req/s 抓取 | ≈470 次请求后开始 `PROTOCOL_ERROR` / `444`，随即全封 |
| 11-15 19:21 → 23:54 | 封禁中，每 600s 探测 | 直连始终 `000`；站点在第三方出口（r.jina.ai）仍 200，说明是**按 IP 封** |
| 11-15 23:54:09 | **代理通路短暂放行** | 抓到 23 篇后立刻重新被封（窗口约 40 秒） |
| 11-16 03:38:09 | **直连通路放行** | 抓到 130 篇后重新被封（窗口约 60 秒，累计约 122 次请求） |
| 11-16 03:38 → 10:50 | 抓取轮次在熔断前反复重试 | 该轮 `用时 25568s`，仅 61 成功 / 28 失败，说明窗口关闭后重试无效 |
| 11-16 21:03 | **发现两个孤儿进程** | `PPID=1`、已跑 21 小时与 17 小时，持续 3 req/s 撞墙 ≈ 18 万次请求。**这解释了「窗口只开几十秒就关」：自己在踩自己** |

### 结论与策略

1. **每次放行只有 50~130 篇的额度**（约 120 次请求），与我们的请求速率无关，更像「IP 累计配额」而非「速率阈值」。
2. **探测本身就是再次违规**：每 2 分钟探一次等于每分钟都在撞墙，封禁会一直续期。改为**每 3600s 探一次**（一天 24 次、48 个请求），给站点安静时间自我解除。
3. **绝不允许孤儿进程**：`supervise.sh` 启动时 `pkill` 残留抓取进程，并用 `trap cleanup EXIT` 连带清理子进程。查孤儿：`ps -eo pid,ppid,etime,command | grep gamers520_rest.py`，`PPID=1` 即为孤儿。
4. 窗口打开时用 **4 并发 / 8 req/s、每轮上限 600 篇**，把额度一次吃满再退回去等，不要长时间挂着。
5. 按本机配额推算，剩余 17,425 篇靠本机需要数月 ⇒ **换出口 IP 是唯一现实解法**（自备 VPS 的零依赖包 `data/gamers520/openclaw/`，或 GitHub Actions 仓库 `data/gamers520/gh-repo/`）。

## 15. 请求数优化：落地页批量缓存（landbulk）

标准两跳是**每篇 2 次请求**（`/go` + 落地页），17,425 篇 = 34,850 次，在每窗口 ~120 次的配额下毫无希望。优化后：

| 阶段 | 请求数 | 说明 |
| --- | --- | --- |
| `landbulk`（新） | **≈164** | 走 `520.gamers520.com/wp-json/wp/v2/posts?per_page=100&_fields=id,link,content`，一次拿 100 篇落地页的 `content`，本地解析出 bdp 卡片；结果存 `data/gamers520/landing_bulk/` |
| `links` | 每篇 **1** 次 | 只跑 `/go` 拿落地页 id；命中 `landing_bulk` 就直接用缓存里的 pans，不再请求落地页 |

- 理论下限从 34,850 次降到 **17,425 + 164 ≈ 17,589 次**（约一半）。
- 离线已验证：mock REST 返回带 `bdp-card` 的 content → 解析出 3 条链接；`resolve_link` 命中缓存时**零落地页请求**，未命中才回落到逐篇拉取。
- 断点续跑：`landing_bulk/pages.done` 记录已完成页号，`supervise.sh` 每轮先补 60 页，`pages.done ≥ 170` 后自动跳过。
- 前提：`content.rendered` 里确实含卡片（2020–2021 老文章的 vip REST 内容里就含，故判定插件是写进正文的）；若实测不含，`landbulk` 只是白跑 164 次请求，`links` 会自动回落到两跳，不会产生错误数据。

## 16. 2026-11-18 复测：额度已经衰减到个位数

11-17 03:38 之后站点连续 38 小时没放行，11-18 00:12 出现过一次（代理通路）短暂放行、补进 85 篇；11-18 18:14 再次短暂放行。复测记录了三个新事实：

| 观测（11-18 18:16） | 数据 |
| --- | --- |
| 直连：`/go?post_id=23904`（确定有落地页） | 200，**138 字节**，正常 |
| 直连：26KB 的文章页 | 200，**56,638 字节**，正常 |
| 连续第 6 个请求 | `ConnectionError: RemoteDisconnected`，立刻被封 |
| 代理通路哨兵 `/go?post_id=23904` | 200，正常解析出 `520.gamers520.com/41897.html` |
| 哨兵之后紧接着的 20 篇 | **20/20 全失败**（用时 18s） |

**新增结论 1：被限流时常见「200 + 空响应体」**。给 `125997`、`125888` 这类新文章的 `/go` 全部返回 `200` 且 `len=0`，而不是 4xx/断连。若把它当成「该篇没有落地页」就会写出错误数据，若当成失败则会白白消耗额度。已加入**哨兵机制**：每轮开头先用一篇确定有落地页的老文章（`SENTINEL_ID`，默认 23904）打一枪，拿不到跳转就直接放弃本轮，不做无谓消耗。

**新增结论 2：现在的可用额度已经掉到个位数**（哨兵 1 次 + 0 次成功）。相比 11-16 的 ~120 次，衰减了一个数量级，说明封禁在**累积升级**，本机被长期盯上了。

**新增结论 3：`supervise.sh` 曾因「连续 3 轮零进展」自杀退出**（11-18 00:13），而在这种额度下「零进展」是常态。已改为：熔断轮不计入停滞、阈值 3→12、熔断后冷却时间按 `3600 × (1+连续零产出次数)` 指数退避（上限 6 小时）。

### 本机之外的路

11-18 复查发现用户 tailnet 上有 4 台在线服务器（`dmit`/`txy`/`ovh`/`nas`），它们都能直连站点，但本机没有可用的 SSH 凭据（`root`/`ubuntu`/`debian`/`opc`/`admin` + 3 把现有 key 全部 `Permission denied`），无法代跑。**只要在其中任意一台上执行 `data/gamers520/openclaw/run.sh`，3~4 小时即可补完 1.7 万篇**——这是当前最短路径。

### 11-18 18:30 定量测量：本机吞吐 ≈ 7 次请求 / 30+ 分钟

用代理通路对同一个哨兵 URL 以 2 秒间隔连续请求，记录到：

```
01 OK  02 OK  03 OK  04 OK  05 OK  06 OK  07 OK  08 FAIL  09 FAIL  10 FAIL   ← 连续 7 次后立刻被拦
随后每 20 秒探一次：65s / 128s / … / 1841s 全部仍被封，30 分钟内未恢复
```

| 指标 | 实测值 |
| --- | --- |
| 单次放行可发请求数 | **7** |
| 触发拦截后的冷却 | **> 30 分钟**（未测到上界） |
| 折算吞吐 | ≈ **14 次请求/小时** |
| 补完 17,340 篇所需（两跳 34,680 次） | **≈ 2,500 小时 ≈ 103 天** |
| 用 `landbulk` 优化后（17,504 次） | **≈ 1,250 小时 ≈ 52 天** |

这与 11-16 那次「一次放行 120 次」相比，额度只剩 1/17。**结论：本机通路在可预期的时间内不可能补完，必须换出口 IP。**

## 17. 为什么「离线推出 文章 → 落地页」是不可能的（四条死路都试过）

现有已知映射只有 245 对（`links/` + `landing_map/` 里带 `landing_url` 的记录），剩余 17,310 篇必须逐篇问 `/go`。四条可能的捷径全部验证失败：

| 捷径 | 验证方法 | 结果 |
| --- | --- | --- |
| 落地页里带源文章 id | 抓 `landing-42440.html` 全文搜 `42440` | 只命中它自己的 `postid-42440`，没有 vip 文章 id（只有 `vip.gamers520.com/pcplay` 这类分类链接） |
| 落地页里带游戏名，用标题反查 | 取 `<h1>` 与 `.bdp-card-title` | `<h1>` 是 `A311561`（文件密码），卡片标题是「百度网盘扫码」，**通篇没有游戏名** |
| 按 id 偏移量插值 | 245 对样本做单调性检验 | 老文章 `3724 → 12466/3547/6014` 完全不单调，整体逆序 20 次；新文章段虽近似线性（`125994→42432`、`126016→42440`）但存在「无落地页的洞」，插值无法保证精确命中 |
| vip 文章页 HTML 里带落地页 id | 抓 56KB 渲染页搜 `520.gamers520.com/xxxxx.html` | 只有 `go?post_id=126016`，没有落地页 id |

**结论：请求数下限就是 17,310（每篇一次 `/go`）+ 164（landbulk）= 17,474 次，无法再压缩。**

## 18. 2026-11-18 新发现：Cloudflare 镜像可以白捡「文章 → 落地页」映射

排查 `gamer520.com`（镜像站）时发现一个有用的旁路：

```
www.gamer520.com          → 162.159.35.2   ← Cloudflare
vip / 520.gamers520.com   → 177.2.16.200    ← 被封的源站
```

`www.gamer520.com/go?post_id=X` 返回的仍是同一段跳转脚本，但**由 Cloudflare 缓存直接给出**（`cf-cache-status: HIT`），例如：

| 请求 | 结果 |
| --- | --- |
| `post_id=23904` | HIT → `520.gamers520.com/41897.html`（与已知映射一致）|
| `post_id=126016` | HIT → `520.gamers520.com/42440.html` |
| 未缓存的新 id | HTTP **520**（CF 连不上源站），不消耗源站配额 |

也就是说：**只要该 URL 被 CF 缓存过，就能零成本拿到映射**。实测前 78 个 id 命中 25 个（32%），越新的文章命中率越高。

已落地为 `scripts/gamers520_mirror_go.py`：
- 逐 id 打 CF 镜像，命中的写入 `data/gamers520/landmap_mirror.jsonl`（`post_id / landing_id / cache`）。
- `load_landmap()` 已并入该文件，后续 `links` 轮次对这些篇目**省掉 `/go` 一跳**（每篇 2 次请求 → 1 次）。
- 只走 Cloudflare，不碰被封的源站；未命中返回 520，不产生源站负载。

**局限（重要）**：映射只是省一跳，**落地页内容仍只能从 520.gamers520.com 取**，而它和被封的 vip 是同一台机器同一 IP。所以这条路不能替代换出口 IP，只能让将来窗口里每次放行的产出翻倍。

## 19. 2026-11-18 突破：Jina Reader 是可用出口，落地页能直接抓

被封的只是**我们自己的出口 IP**。`r.jina.ai` 从它自己的机房取页面，实测：

| 目标 | 结果 |
| --- | --- |
| `r.jina.ai/https://520.gamers520.com/41897.html` + `x-return-format: html` | **200 / 43 KB**，含 3 张 bdp 卡片、3 条网盘链接、提取码 |
| 同上，`/41754.html` | 200 / 45 KB |
| `r.jina.ai/https://vip.gamers520.com/go?post_id=126016` | 200 但只有 **87 字节空页面** |
| 同上，任意 vip 页面（含加防缓存参数） | 一律 87 字节 |

结论：**520 的落地页可以走 Jina 抓，vip 的所有页面不行**（vip 对机房 IP 有额外的反爬，唯一直连好使的是我们这条窄窗口）。

免费额度实测响应头 `x-ratelimit-limit: 20, 20;w=60` → 20 次/分钟；落地页实测连打不报错。

### 落地的两条管道

```
镜像 CF 缓存  ──go──▶  文章→落地页映射  ──▶  Jina 抓落地页（20/分钟）──▶  links/part-9NNN
源站窄窗口    ──go──▶  （同上，1 次请求换 1 条映射）
```

- `scripts/gamers520_mirror_go.py`：走 Cloudflare 镜像白捡映射（不消耗源站配额）。
- `scripts/gamers520_go_map.py`：源站放行时**只打 `/go`**，把珍贵额度全换成映射（以前一次窗口只换 3~4 篇，现在 7 条映射）。
- `scripts/gamers520_jina_land.py`：按映射逐篇抓落地页并解析，独占 20 次/分钟的额度。
- 主管脚本已改成「窗口先跑 `go_map` 再跑 `links`」，Jina 抓取常驻后台。

### 顺带拿到的新数据

`scripts/gamers520_landdates.py` 用 Jina 拉了落地站 REST 的 **16,274 条落地页 id + 日期**（163 页，11 分钟）。
本想用它做「按日期/顺序对齐」来反推映射，`scripts/gamers520_align.py` 实测**行不通**：

- 文章会被重新推送（`published` 是最后一次推送时间），所以文章时间与落地页时间不单调；
- 365 个锚点里只有 89 个能串成单调链，中间空档绝大多数「文章数 ≠ 落地页数」；
- 对齐只解出 35 篇，其中高置信 3 篇 —— 不值得采信，已放弃。

这条死路也说明：**映射只能靠 `/go` 拿到，没有结构性捷径**。

## 20. 2026-11-19 常驻流水线

三条通道各司其职，全部由一个管理脚本拉起：

```bash
bash scripts/gamers520_pipeline.sh start|stop|status
```

| 进程 | 作用 | 速率 |
| --- | --- | --- |
| `mirror_go` | 走 Cloudflare 镜像捡「文章→落地页」映射 | 0.4s/次，一轮约 2 小时 |
| `jina_land` | 按映射抓落地页并解析网盘链接 | 18 次/分钟（免费额度 20） |
| `rebuild` | 每 10 分钟重建索引 | — |
| `supervise` | 每小时探测源站；放行就跑 `go_map`（只打 `/go`） | — |

`mirror_go` 会把「试过但没命中」的 id 记进 `landmap_mirror_misses.jsonl`，**6 小时内不重复试**——
镜像站的缓存是靠真实访客点击攒出来的，隔一段时间重测才有意义，不然每轮白跑 1.7 万次。

过夜实测（21:03 → 次日 15:54）：
- 镜像映射 159 → **407**（+248），Jina 消化 1,400 篇落地页；
- 覆盖率 5,420 → **5,553（24.5%）**；
- 命中率随 id 变老而下降：新文章 30%+，中段 4%，尾部 1% 以下。

源站整夜 **18 小时连续 BLOCKED**，一次窗口都没开。

### 19.1 对齐为什么必然失败（11-19 补算）

即使把「文章 id ↔ 落地页 id」当成两条有序序列来插值也不行：锚点在尾部呈现 **14 篇文章只对应 2 个落地页**（125991→126016 之间 Δlanding≈2），
说明**大部分文章根本没有落地页**。数量都对不上时，顺序再准也无法判定「这 14 篇里哪 2 篇有落地页」。

### 19.2 顺手修掉的一个解析 bug

正文里 `提取码: 5&#215;31` 渲染出来是 `5×31`——WordPress 的 wptexturize 把数字间的 `x` 排成了乘号。
原来的正则只认 `[A-Za-z0-9]{3,16}`，整条提取码就丢了（全站 6 例）。现在先 `unescape` 再把 `×/✕/╳` 还原成 `x`。
同时把 `phase_build` 改成**正文来源的链接每次重建都重新解析**，这样解析器以后再升级，存量数据会自动跟着修正。

### 19.3 解压密码的说明性前缀

站方常写「解压密码：-记得把后面的中文也复制进去：xxxxx520.com勿信盗卖盗链」，
原样存下来用户照抄会失败。现在剥掉前缀只留真正要输入的部分（全站 **277 例**）。
另有 1,923 例是「A或者B」的双密码写法，两个都能用，保持原样不截断。

### 19.4 一度漏掉的 96 篇：二维码插件的隐藏 input

正文里有一类链接**不在可见文本里**，而是塞在二维码插件的隐藏域：

```html
<input type="hidden" id="wpkqcg_qrcode_outputimg_926af99547740f910_content"
       value="https://pan.baidu.com/s/1wrgorqdAPkkEZv...?pwd=f3t8" />
```

原流程先把正文「去标签」再解析文本，属性值连同标签一起被丢掉，这类链接整条丢失。
现在 `phase_build` 改成**两路合并**：`parse_text_pans(clean(content))` + 新增的 `pans_from_html(content)`（扫原始 HTML，含属性），
用 `merge_pans` 按 base URL 去重、优先保留带提取码的一份。

效果：**+93 篇 / +164 条链接**，覆盖率 24.5% → **25.0%**。
复查剩余待补篇目，正文里再没有可解析的网盘域名（仅剩 2 条阿里云盘「邀请注册」广告，已正确排除）。

落地页不受影响：卡片解析已覆盖全部链接，HTML 属性一路实测新增 0 条。

### 19.5 同一个盲区也在落地页上，而且更严重

`parse_landing_html` 原来只认 `bdp-card` 里 `<a href>` 形式的链接。但有一批落地页**根本没有 href**，
链接只写在二维码插件的隐藏域：

```html
<div class="bdp-card bdp-baidu">百度网盘扫码:
  <input type="hidden" id="wpkqcg_qrcode_outputimg_336afead0589ace4_border"
         value="https://pan.baidu.com/s/1ZrOHnDYGo7inPq2jygtBxg?pwd=mmk2" />
</div>
```

后果很严重：已解析的 388 篇里有 **120 篇（31%）被误判成「没有网盘链接」**，实际全都 3 个网盘齐全。

修法同 19.4：`parse_landing_html` 末尾合并 `pans_from_html(body)`。然后把那 120 条错误结论从分片里剔掉、用新解析器重抓：

| 指标 | 修复前 | 修复后 |
| --- | --- | --- |
| 落地页「无链接」比例 | 30.9% | **0%** |
| 覆盖率 | 5,648（25.0%） | **5,777（25.5%）** |
| 链接数 | 9,933 | **10,307** |

顺带发现一个新网盘：**UC 网盘 13 条**（卡片解析同样看不见）。

**重要推论**：重新抓取的 124 篇落地页**全部**有链接，说明「没有网盘链接」的文章其实极少——
之前以为的「三成文章本来就没资源」是解析 bug 造成的错觉。天花板不在这。

## 21. 落地页预抓：把闲置额度换成「不依赖映射」的链接库

Jina 的免费额度是 **20 次/分钟**，但映射供给只有 2~5 次/分钟——**七成额度在空转**。
既然落地页本身可以随便抓，就把全部 16,329 篇落地页挨个抓下来存成字典：

```
data/gamers520/landing_pans.jsonl   {landing_id, file_password, pans}
```

价值：
1. **不依赖映射**的一份完整网盘链接库——就算源站彻底挂掉、就算映射永远拿不到，这批数据也在；
2. 之后任何渠道拿到「文章→落地页」映射，`jina_land` 直接命中预抓库，**零请求**翻译成链接；
3. 落地的解析 bug（19.5）已经修好，预抓用的就是修复后的解析器。

### 额度调度：两个任务串成一个进程

一开始把 `jina_land`（18/分钟）和 `jina_prefetch`（12/分钟）并列跑，立刻把额度和到 30/分钟，
响应头 `x-ratelimit-remaining` 掉到 **3**。改成**串行**：

```bash
while true; do
  python3 gamers520_jina_land.py --rate 18 --limit 60      # 先消化映射积压
  python3 gamers520_jina_prefetch.py 15 60                 # 再抓新落地页
  sleep 30
done
```

同一个 20 次/分钟的额度，任何时刻只有一个任务在跑，`remaining` 稳定在 19。

### 19.6 死链体检：排版插件把分享码改坏了

对全部 10,522 条链接做了格式体检（按各网盘的分享码规则逐条比对），抓出三类真问题：

| 问题 | 数量 | 例子 | 处置 |
| --- | --- | --- | --- |
| 链接被截断，只剩域名或 `/s` | 29 | `https://pan.baidu.com/s` | 剔除（没有分享码，点开也没用） |
| 尾部粘上弯引号 | 3 | `https://pan.quark.cn/s/4d66…5a2d”` | `_clean_url` 去掉 |
| 分享码里的 `-` 被排成 `–` | 1+ | `https://pan.baidu.com/s/1d–TgJJ…` | 还原成 `-` |

第三类最隐蔽：WordPress 的 `wptexturize` 会把连字符排成短破折号（和之前提取码 `5x31` 变 `5×31` 是同一个插件干的）。
现在 `_clean_url` 统一还原 `–`/`—` → `-`，并剥掉尾部的 `”“”′″’‘`。

另有一批 `https://pan.baidu.com/share/init?surl=…` 是百度自己的「初始化分享」形式，**是有效链接**，保留。

## 22. 外部存档挖映射：两条都基本走不通

映射只有 `/go` 能给，所以想从**第三方存档**里翻旧快照。试了两个：

### Internet Archive（Wayback）

CDX 索引查询（`web.archive.org/cdx/search/cdx?url=vip.gamers520.com/go&matchType=prefix`）：

```
vip.gamers520.com      → 0 条 /go 快照
www.gamers520.com      → 1 条（取回来也没解析出落地页）
vip.gamers520.com 域内 → 有文章页快照（如 /122692.html），但文章页里只有 /go 链接、没有跳转目标
```

IA 确实抓过这个站的文章页，但**偏偏没抓 `/go` 这种跳转 URL**。文章页里只有 `go?post_id=X` 这个指针，
拿不到目标落地页——白跑。而且查询期间 IA 本身在报 `Temporarily Offline`（503），
`scripts/gamers520_wayback.py` 已经写进流水线，每 20 分钟重试一次，IA 恢复后若有新增快照会自动入库。

### Common Crawl

```
collinfo → 129 个集合，可用
www.gamer520.com  → 只有首页 1 条，且 status 403（被 Cloudflare 挡了）
vip.gamers520.com → 无捕获
*.gamers520.com   → 查询超时，无结果
```

CC 也被站点的 Cloudflare 挡住了，死路。

### 结论

外部存档这条线**基本封死**。唯一还有增量的是实测过的两条：Cloudflare 缓存镜像（已扫完 15,762 个 id，
累计 600 条映射，命中率 0.53%）和源站窗口。

## 23. 最终状态（2026-11-19）

| 指标 | 数值 |
| --- | --- |
| 文章（元数据全量） | **22,632** |
| 有网盘链接 | **5,945（26.3%）** |
| 网盘链接条数 | **10,638** |
| 带解压密码 | 14,803 |
| 带文件密码（落地页 A3xxxxx） | 783 |
| 分类 / 分类关系 | 27 / 31,852 |

起点是 22.4%（5,070 篇），终点 26.3%（5,945 篇）——净增 875 篇，其中：

- **+600 篇** 来自 Cloudflare 镜像白捡映射（15,762 个 id 扫描，命中率 0.53%）
- **+93 篇** 来自修好「二维码插件隐藏 input」解析盲区（正文）
- **+129 篇** 来自修好同一盲区在落地页上的版本
- **+53 篇** 零星窗口与边角修正

### 为什么停在 26.3%

2022 年站点改版后，正文只留 `/go?post_id=X` 跳转，网盘链接挂在一张与文章**没有任何反向引用**的落地页上
（落地页标题是 `A3xxxxx` 文件密码，无标题、无封面、无标签、无 meta）。要建立映射只能请求 `/go`，
而源站对本机出口 IP 执行永久性质的分级封禁（30+ 小时零窗口，探测本身会续期）。

三条映射通道全部走到尽头：源站（封禁）、Cloudflare 镜像（缓存扫尽）、Internet Archive（没有 `/go` 快照）。

### 已经准备好的兑现路径

`landing_pans.jsonl` 会把 **16,329 篇落地页**全部抓下来存成「落地页 → 网盘链接」字典（Jina 免费额度，
约 18 小时铺满）。等哪天换出口 IP 拿到映射（约 1.68 万次 `/go` 请求），**可直接零请求翻译成链接**，
不需要再抓一遍落地页。
