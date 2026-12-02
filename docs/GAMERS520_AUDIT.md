# gamers520 游戏资源索引库 · 正确性与可用性审计

- 审计对象：`data/gamers520/`（shards / gamers520.db / export / library）+ `scripts/gamers520_{rest,parse,index,report}.py` + `tests/test_gamers520_parse.py`
- 审计方式：只读（SQLite 用 `file:...?mode=ro`）、不联网、不改 `scripts/`、全部临时产物写在 `/tmp/audit520/`
- 审计快照：**2026-11-15 19:34:24**（export/library/DB 的全量重建时刻；shard `rest.jsonl` 自 19:28:04 起未变）
- 快照指纹：`shards/rest.jsonl` 22,632 行 / 17,130,888 B / md5 `c8c0d01c212b7d797567f22c5fe93737`；`export/{by_category,duplicates,posts,resources}.csv` md5 `322c0800… / a998a9e3… / 96c32ebd… / d1ccd738…`

> ⚠️ 审计期间（19:30–19:40）另有进程在持续重建产物并修改脚本（`scripts/gamers520_index.py` 于 19:34:23 从 33,277 B 增至 43,730 B，`export/` 于 19:34:24 全量重生成，library 由「一级分类目录」改为「一级分组/二级分类」两层结构）。本报告所有数字固定在上面的快照上；脚本后续再改动可能使结论漂移。
> 另：`scripts/gamers520_supervise.sh` 仍在跑（PID 85256），`supervise.log` 显示第 1 轮即 `probe: BLOCKED`，仍缺 17,554 篇。

---

## 一、结论摘要

**一句话结论：** 索引库的**一致性、可复现性、报告准确性都过关**（三套计数互相吻合、产物可按 shard 逐字节重建），但它现在只是「22,632 条标题目录 + 22.4% 的网盘链接」——**核心交付（网盘分享链接）因站点封 IP 停在 5,078/22,632，且链接层混入 135 条非资源链接、15.2% 的解压密码是脏值、查重表误报约 15%/漏报约 30%**，因此只能当"半成品目录"用，不能当"完整的网盘资源索引"用。

**阻断级问题数：1**（B1：网盘链接覆盖率 22.4%，抓取停滞，核心目标未达成）
**重要问题：7**　**次要问题：9**

---

## 二、逐项发现

### 1) 一致性（计数 / LEFT JOIN）—— ✅ 通过，0 问题

| 指标 | 实测 | 说明 |
| --- | --- | --- |
| `shards/rest.jsonl` | 22,632 行 | 坏行/非对象/id 无效均为 0；id 唯一 22,632；`pans` 合计 8,236 |
| SQLite `posts` | 22,632 | 与 shard 行数一致 |
| SQLite `pan_links` | 8,236 | 与 shard 内 `pans` 合计完全一致（`pans_dropped=0`） |
| SQLite `post_categories` | 31,852 | 多对多关系表（新产物） |
| `posts.csv` | 22,632 行（+表头） | 「网盘数」列纵向求和 = 8,236 |
| `resources.csv` | 25,790 行（+表头） | = 8,236（链接行）+ 17,554（无链接文章的占位行） |
| `resources.jsonl` | 25,790 行 | 与 `resources.csv` 同源同量 |

- **`resources.csv` 确为 `posts LEFT JOIN pan_links`**：行数正好等于「链接数 + 无链接文章数」，无链接文章也确实各占一行（例：#3724 火焰纹章 无双，网盘/分享链接/提取码三列为空、状态 `pending_resolve`）。
- **交叉验证（强证据）**：我用 shard 重建了一份 DB 并与已交付 DB 做内容哈希（posts+pan_links+post_categories 全表），sha256 完全相同 `b87d58b742386fbd59154d83767356ee6bfb9a2d0fa8d2ceda6991443222d27f`；用当前脚本重新生成的 `posts.csv / resources.csv / resources.jsonl / duplicates.csv / by_category.csv` 与已交付文件 **md5 逐字节相同**。即：产物与 shard、与当前脚本三者无漂移。

```
# 复现
python3 - <<'EOF'
import sqlite3
con = sqlite3.connect("file:data/gamers520/gamers520.db?mode=ro", uri=True)
print(con.execute("select (select count(*) from posts),(select count(*) from pan_links),(select count(*) from post_categories)").fetchone())
print(con.execute("select count(*) from (select distinct post_id from pan_links)").fetchone())   # 5078 篇有链接
EOF
```

### 2) 字段正确性（抽查 12 篇：2020/2021 老文 + 2025/2026 新文）—— ⚠️ 标题与密码字段有系统性问题

抽查样本：#3724、#3758、#6197（2020）｜#3760、#3764、#16270（2021）｜#4772、#4814、#91249（2025）｜#3731、#4121、#109203（2026），逐条与 `rest/vip/page-*.json` 原始 REST 记录比对。

| 字段 | 结论 |
| --- | --- |
| `published` | ✅ 22,632/22,632 均为 `YYYY-MM-DDTHH:MM:SS`（取自 WP `date`）；`updated_text` 为 `modified[:10]`，格式统一 |
| 分类 ↔ `library/` 目录 | ✅ 完全一致：18 个分类目录，逐目录条目数与 DB `primary_slug+primary_category` 计数逐一相等，合计 22,632，无重复、无遗漏 |
| `title` | ⚠️ **272 篇残留 HTML 实体**（如 #4808 `亚当冒险传奇:起源豪华版 Adam&#8217;s Venture: Origins 中文版 [NSZ]`、#5238 `…&#8230;&#8230;`、#5480 `Twist&amp;Bounce`）；**2,174 篇带站点后缀**（如 #16270 `轻松挂彩2/Easy Red 2- Switch520.com`） |
| `cover` | ⚠️ 22,616 有值，其中 **12 条非法**：4 条相对路径（#4731 等 `/upload/art_editor/…`）、8 条空 host（#33918 等 `https:///shared.cdn.queniuqe.com/…`） |
| `file_password` | ❌ **0/22,632 全空**（`links/` 目录为空，0 篇走两跳解析，字段从未被写入；已抓的 164 页/16,329 条落地站密码表完全没用上） |
| `unzip_password` | ⚠️ 14,803 有值，其中 **2,255 条（15.2%）是脏值**：`-记得把后面的中文也复制进去：xxxxx520.com勿信盗卖盗链`（206）、`iswitch.cf—`（48）、`switch520.com或者解压码:www.cmdw.top`（27）、`https://switch520.com]—`（16）等 |
| `tags` | ❌ **0/22,632 全空**（REST 请求了 tags，但没有 term 映射表，`load_meta` 直接写 `[]`） |
| `excerpt` | ⚠️ 94.6% 有值，但 3,785 条是站点占位 `[db:摘要]`、1,219 条空、16,569 条含 HTML 实体 |

**根因（代码级，仅报告不修）**：`scripts/gamers520_rest.py:128 clean()` 只做 `re.sub(RE_TAG)` + 压空白，**没有 `html.unescape`**；而 `scripts/gamers520_parse.py:148 clean()` 有 `unescape`。两个同名函数行为不同，rest 路径吃到全部实体残留（标题 272、摘要 16,569）。

```
# 复现（标题实体 / 站点后缀）
python3 -c "
import sqlite3; c=sqlite3.connect('file:data/gamers520/gamers520.db?mode=ro',uri=True)
print(c.execute(\"select count(*) from posts where title like '%&#%' or title like '%&amp;%'\").fetchone())
print(c.execute(\"select id,title from posts where title like '%&#%' limit 3\").fetchall())"
```

### 3) 网盘链接质量—— ⚠️ 广告链接 0，但混入另一类站点级非资源链接

- **provider 分布**（8,236 条）：百度网盘 5,855 ｜ 天翼云盘 2,357 ｜ 夸克网盘 10 ｜ 蓝奏云 6 ｜ 迅雷网盘 3 ｜ 阿里云盘 3 ｜ 123网盘 2。provider 与 URL 域名零矛盾。
- **站点广告链接 `pan.baidu.com/s/1Vrpjt1Gmb1Tgg8T4XBHzxQ`：0 条 ✅**（`AD_URLS` 白名单生效，单测 `test_ad_link_is_filtered / test_ad_card_is_filtered` 覆盖）。
- **但存在同类"站点级链接"混入**：`pan.baidu.com/s/14V3kGCEV8fqUX_Nqm1sdcQ` 出现 **134 次 / 134 篇**——原文语境是 `赠品https://pan.baidu.com/s/14V3…`（2021-05-26「白嫖资源 / 白嫖号码 / 激活码」系列，如 #14617 流浪者、#14785 爱丽丝：疯狂回归），是站点统一赠品链接，不是该文章的网盘资源，占全部链接 **1.6%**。另有 1 条 `pages.aliyundrive.com/mobile-page/web/beinvited.html?code=…`（#81103）是邀新推广页。**合计 135 条（1.6%）非资源链接未被过滤。**
- **提取码缺失率 2,662/8,236 = 32.3%**：天翼 2,336/2,357（99.1%，天翼多数本就免码）、百度 309/5,855（5.3%）、夸克 10/10、蓝奏 6/6。口径在 report.md 里已注明。
- **假提取码 3 条**：天翼 `web/share?code=<分享码>` 的分享码被当提取码写入（#13115 `i6VNJzi2qmUf`、#14833 `NRzAV3FNRnyq`），#81103 邀新码 `63069f4` 同类。根因 `parse.url_pwd()` 把 `code=` 计入提取码参数。
- **URL 污染**：含空格 0 ｜ 含汉字 0 ｜ 含中文标点 0 ｜ 末尾标点 0 ｜ `%` 异常编码 0；**截断 1 条**：#16558 `https://cloud.189.cn`（裸域名，无分享 id）。
- **同文章内重复 URL：0**（PK `(post_id,url)` 强制），且 `normalize_pans()` 已按 URL 去重。

```
# 复现（赠品链接 / 假提取码 / 截断）
sqlite3 -readonly data/gamers520/gamers520.db "
 select count(*) from pan_links where url like '%14V3kGCEV8fqUX_Nqm1sdcQ%';
 select post_id,url,pwd from pan_links where url like '%/web/share%' or url like '%beinvited%' or url='https://cloud.189.cn';"
```

### 4) Markdown 目录—— ✅ 结构可用、与 DB 一致；⚠️ 内容目前以"无链接条目"为主

- 39 个 `.md`（38 个分类文件 + `README.md`），条目 **22,632**、id 唯一、与 DB 一一对应（无多、无缺）。
- 抽查 4 个分类文件：
  - `01-PC游戏/pcplay-PC_PLAY/PC_PLAY-01..12.md`：12 批，头部「文章 11,993 / 有链接 2,331 / 链接 4,709 / 缺码 2,480」与 DB 完全一致；
  - `03-Switch/gameswitch-Switch游戏下载/…-01..09.md`：9 批，批次编号连续；
  - `03-Switch/jinshouzhi-加藤之指（金手指）/…-01..02.md`：2 批；
  - `01-PC游戏/pcsmall-PC小仓库[持续更新]/…md`：1 批 168 篇。
- **跨批次无错乱**：三组多批分类里，每批内部发布日期单调不增，批间衔接（上批最后日期 ≥ 下批首日期）成立，无重复/无跳号。
- **链接完整（带提取码）**：渲染形如 `百度网盘：https://pan.baidu.com/s/1NJ_BsBB9xKi1U7D_ttByrQ?pwd=0gjd（提取码 0gjd）`；无码显式写「（无提取码）」。
- ⚠️ 77.6%（17,554 篇）条目只有 `⚠️ 未抓到网盘链接（pending_resolve）`——目录现在更像"标题清单"，链接价值集中在 2020–2021 老文。
- ⚠️ 格式细节：URL 后紧跟全角括号（`…（无提取码）`），GFM 自动链接可能把括号文字并入链接；3 篇标题以 `#` 开头（#15536 `#欢乐时光/#Funtime…`、#78218/#78226 `#BLUD…`）。

### 5) 重复投稿检测—— ⚠️ 误报约 15%、漏报约 30%

`duplicates.csv`：1,265 组 / 2,635 篇（11.6%）。抽样 5 组人工判断（读原始标题）：

| 归一化标题 | 组内文章 | 人工判断 |
| --- | --- | --- |
| `亚当:机器人世界`（6） | 15876/15882/15900/15902/15906/15909，标题、日期(2021-05-26)、网盘全同 | ✅ 真重复 |
| `替身`（6） | 15869/15881/15889/15899/15910/15915，同上 | ✅ 真重复 |
| `游物语 Travel story`（2） | 14606 / 17131，标题日期全同 | ✅ 真重复 |
| `号-PC 5部作品`（7） | 23229=10.13号…、23289=10.14号…、24102=11.5号…（每日"N 部作品"汇总帖） | ❌ 误报（内容各不同） |
| `星球大战 零号连队TM`（2） | 120919=游戏本体、121849=「…（修改器）」 | ❌ 误报（不同资源） |

- **误报量化**：汇总帖类 **20 组 / 60 篇**（1.6% / 2.3%）＋「游戏本体 vs 修改器/金手指」二篇组 **173 组 / 346 篇** → 明确误报 **193 组（15.3%）/ 406 篇（15.4%）**；另有 **673 组（53%，1,404 篇）为跨平台同作品**（报告已标「跨平台」，但标题仍计入"重复投稿"总数）。误报主因：`_META_TOKEN_RE` 把「修改器/金手指」当版本元信息剥掉，导致本体帖与修改器帖撞 key。
- **漏报（客观判据）**：以「两篇文章共享同一网盘 URL ⇒ 确为同一资源」为判据，共 **222 个共享 URL 簇（304 篇）**，其中 **66 簇（29.7%）没有被归入同一组**。例：
  - #10497 `质量效应:仙女座/官方中文/豪华完美学习版` 与 #16834 `质量效应:仙女座/Mass Effect：Andromeda（v1.10豪华版）- Switch520.com` 共享天翼+百度两条链接，却分属不同组（"豪华 / 豪华版"不在词表）；
  - #16727 `神明在上/Zengeon- Switch520.com` 与 #10201/#21090 组共享链接，却未并入。
- **结论**：`duplicates.csv` 应作为"同作品线索表"，不能当精确去重清单直接删数据。

```
# 复现（误报主因：本体 vs 修改器）
python3 -c "
import csv;rows=list(csv.DictReader(open('data/gamers520/export/duplicates.csv',encoding='utf-8-sig')))
f=lambda r:[p.split('=',1)[1] for p in r['各文章原文标题'].split('; ') if '=' in p]
print(sum(1 for r in rows if len(f(r))==2 and sum(any(w in x for w in ('修改器','金手指')) for x in f(r))==1))"
```

### 6) 报告准确性—— ✅ 数字全部对得上，两处口径需说明

用 SQL + 独立重算核对 `export/report.md` 与 `library/README.md`：

| report.md 声明 | 独立重算 | 判定 |
| --- | --- | --- |
| 文章 22,632 / 有链接 5,078（22.4%）/ 链接 8,236 / 缺码 2,662（32.3%） | 22,632 / 5,078 / 8,236 / 2,662（32.3%） | ✅ |
| 重复投稿 1,265 组 / 2,635 篇（11.6%） | 1,265 / 2,635 | ✅ |
| 标题含失效信号 2 篇 | 2 篇（#26651、#47480） | ✅（其中 #26651 误报，见 M6） |
| 未抓到网盘链接 17,554 篇 | 17,554 | ✅ |
| 分类表 / 一级分组表 / 年份表 | 纵求和分别 = 22,632 / 22,632 / 22,632；链接列 = 8,236 | ✅ |
| 网盘覆盖文章数（百度 5,068、天翼 2,290…） | `count(distinct post_id)` 完全一致 | ✅ |

- **未发现算术错误**。两处口径提示：①「平均每篇链接 0.36 条」是 8,236/22,632；对有链接的 5,078 篇其实是 **1.62 条**，容易被读成"每篇文章都很少链接"。②「网盘链接总数 8,236（去重同帖重复 URL 后）」正确，但未扣掉 135 条非资源链接（见 3)。
- **唯一的口径自相矛盾**：正文称「归一化标题相同 = 同一作品的重复投稿」，同页又声明 673 组跨平台「未必是重复投稿」——同一批数据两个定性，对外引用时会被误读。

### 7) 可复现性—— ✅ 单测与重建均通过；⚠️ 但重建是破坏性的、且 `--stats` 会产生混批产物

- `python3 -m unittest tests.test_gamers520_parse -v` → **31 tests OK**（0.005s，31/31 全绿）。
- `python3 scripts/gamers520_index.py --stats`（在 `/tmp` 副本上连跑两次）：两次均成功；重建 DB 与已交付 DB 内容哈希相同；`report.md / duplicates.csv / by_category.csv` 除 `generated_at` 外逐字一致 → **可重复执行**。
- 全量重建（`--db/--export/--library` 指向 `/tmp`）：38 个分类 md + README 在规范化「时间戳 + db 路径」后与已交付文件 **100% 一致**；5 个 CSV/JSONL md5 完全一致 → 产物可复现。
- ⚠️ **破坏性**：`build_db()` 先 `unlink` 现有 db/-wal/-shm（`gamers520_index.py:427-433`）；`_reset_library()` 用 `shutil.rmtree` 删掉 `library/` 下**所有子目录**（`:618-629`）。进程中断 = 上一版库/所有手工放进 library 的子目录内容直接丢失。
- ⚠️ **混批**：`--stats` 分支只重写 DB + report.md + duplicates.csv + by_category.csv，**不**重写 `posts.csv / resources.csv / library/`（`main()` 内 `if not args.stats:`）。若 shard 更新后只跑 `--stats`，就会出现"新 DB/新报告 + 旧 CSV/旧目录"。本次快照未发生（report/README 同为 19:34:24），但早期快照里 `report.md` 写 19:30:25、`README.md` 写 19:31:28，说明混批已经真实出现过一次。
- ⚠️ **并发**：`gamers520_supervise.sh` 每轮结束都跑一次完整 index；此刻人再手工跑一次，两边会在无锁情况下互相删除/重建同一批文件（DB、export、library）。

---

## 三、按严重度排序的问题清单

> 复现命令均在仓库根目录执行；建议修法仅作参考，本次审计未改动任何脚本。

### 🔴 阻断（1）

**B1｜网盘链接覆盖率仅 22.4%，17,554 篇（77.6%）没有链接，抓取停滞在站点封禁**
- 证据：`status` 分布 `pending_resolve=17,554 / ok=5,078`；`data/gamers520/links/` 为空（0 篇走 `/go?post_id → 落地页` 两跳）；`supervise.log` 第 1 轮 `probe: BLOCKED`，已抓的 164 页落地站密码表（16,329 条）因此完全没用上；`file_password` 全空。
- 复现：`sqlite3 -readonly data/gamers520/gamers520.db "select status,count(*) from posts group by 1"` ＋ `ls data/gamers520/links | wc -l`（=0）＋抓取日志 `tail -20 data/gamers520/supervise.log`。
- 建议：等解封后继续让监督器低速跑（当前 3 workers/3 req/s 仍被拦，可再降到 1/1 并加长冷却）；对外交付时按"元数据 100% / 链接 22.4%"分层声明，别把 22,632 当"已入库资源数"。

### 🟠 重要（7）

**I1｜272 篇标题残留 HTML 实体、2,174 篇残留站点后缀**　`gamers520_rest.py:128 clean()` 缺 `html.unescape`（与 `gamers520_parse.py:148` 变体不一致）。
复现：`sqlite3 -readonly data/gamers520/gamers520.db "select count(*) from posts where title like '%&#%;%' or title like '%&amp;%' or title like '%&nbsp;%'"`（=272；只查 `&#` 会漏掉 18 条 `&amp;`/`&nbsp;`，得 254）
建议：rest 的 `clean()` 复用 parse 版本（含 unescape）；顺带统一剥 `- Switch520.com` 后缀（或保留原文另存 `raw_title`）。

**I2｜解压密码 2,255 条（15.2%）是脏值**（说明文字、尾部符号、复合值）。
复现：`sqlite3 -readonly data/gamers520/gamers520.db "select unzip_password,count(*) from posts where length(unzip_password)>18 group by 1 order by 2 desc limit 5"`。
建议：`_unzip_password()` 命中后做一次清洗（在第一个空白/中文提示串/"勿信"处截断，去尾部 `— ] ）`），保留原值到 `unzip_password_raw`。

**I3｜135 条非资源链接混入（占 1.6%）**：站点统一"赠品"链接 134 条 + 阿里云邀新页 1 条。
复现：`sqlite3 -readonly data/gamers520/gamers520.db "select count(*) from pan_links where url like '%14V3kGCEV8fqUX_Nqm1sdcQ%'"`。
建议：把该 URL 加入 `AD_URLS`，并过滤 `pages.aliyundrive.com/mobile-page` 路径；再加一条"同一 URL 跨 ≥N 篇文章出现即标为站点级链接"的兜底规则。

**I4｜三个已交付字段全程为空，但 schema/CSV 里像"可用"**：`file_password` 0/22,632、`tags` 0/22,632、`landing_url` 0/22,632。用户会误以为"这批资源没有文件密码/没有标签"。
复现：`sqlite3 -readonly data/gamers520/gamers520.db "select sum(coalesce(file_password,'')<>''),sum(coalesce(tags,'')<>''),sum(coalesce(landing_url,'')<>'') from posts"`。
建议：报告/README 顶部显式标注「这三列待两跳解析后才有值」，或加 `resolved_state` 列；tags 要么抓 term 表要么从 schema/CSV 里移除。

**I5｜查重表质量：误报 15.3%（193 组/406 篇）、漏报约 29.7%（66/222 个共享 URL 簇）**。
复现：见第 5 节两条命令。
建议：`_META_TOKEN_RE` 不再剥「修改器/金手指/存档/汉化补丁」（改为区分特征）；排除 `\d+号-.*部作品` 汇总帖；同平台才判"重复投稿"；用「共享同一组网盘 URL」做第二判据补漏。

**I6｜重建是破坏性的 + `--stats` 会造混批产物**（`gamers520_index.py:427` 先删 DB、`:618 _reset_library` rmtree library 全部子目录、`main()` 的 `--stats` 分支跳过 CSV/library）。
复现：`grep -n "unlink\|rmtree" scripts/gamers520_index.py`；`python3 scripts/gamers520_index.py --stats --db /tmp/x.db --export /tmp/x` 后 `ls /tmp/x`（无 posts.csv/library）。
建议：写临时文件 + 原子 rename；DB 用 `INSERT ... ON CONFLICT` 或先写 `x.db.new`；`--stats` 要么也刷新全部产物，要么改名 `--report-only` 并在 README 说明；library 里给生成物单独目录 + 文件锁，避免与 supervise.sh 并发。

**I7｜1,018 篇的分类名被改写**：DB/CSV 把站点分类「加藤之指」写成「加藤之指（金手指）」，与 shard 原文不一致（`posts.categories` 与 shard 不符 1,018 篇）。
复现：`python3 -c "import sqlite3,json;c=sqlite3.connect('file:data/gamers520/gamers520.db?mode=ro',uri=True);s={json.loads(l)['id']:' / '.join(json.loads(l)['categories']) for l in open('data/gamers520/shards/rest.jsonl',encoding='utf-8')};print(sum(1 for i,cat in c.execute('select id,categories from posts') if cat!=s[i]))"`
建议：`posts.categories`/`post_categories.name` 保留站点原名，展示名（含括注）只用于目录与报告标题。

### 🟡 次要（9）

| # | 问题 | 证据 / 复现 | 建议 |
| --- | --- | --- | --- |
| M1 | 12 条非法 cover | 4 条相对路径（#4731/5226/5239/5284）、8 条 `https:///…` 空 host（#33918 等）；复现 `sqlite3 -readonly data/gamers520/gamers520.db "select count(*) from posts where cover<>'' and (cover not like 'http://%' and cover not like 'https://%' or cover like 'https:///%')"`（=12） | `rest.first_image()` 加 scheme/host 校验（parse 里的 `parse_post_html` 已有同类守卫） |
| M2 | 1 条截断链接 | #16558 `https://cloud.189.cn`（无分享 id） | 落地/正文解析后按域名校验分享 id 长度，异常丢弃并记 `error` |
| M3 | 3 条假提取码 | #13115/#14833 天翼 `?code=` 分享码；#81103 邀新码 | `url_pwd()` 不再把 `code=` 当提取码（或仅对 123pan 等确证域名启用） |
| M4 | 1 篇无分类落 `uncategorized` | #11898 shard `category_slugs=[]`，DB 补 `('uncategorized','未分类')`；总行数 31,852 比 shard 多 1 | 这是合理的兜底，但应在报告"数据质量"里显式计数 |
| M5 | 「平均每篇链接 0.36」口径误导 | report.md 总览 | 同时给出「有链接文章平均 1.62 条」 |
| M6 | 失效信号误报 1/2 | #26651 标题已写「[现已修复]」仍命中「失效」 | `stale_keyword()` 排除「已修复/已恢复/现已修复」上下文 |
| M7 | Markdown 里 URL 与中文括号紧贴 | `- 天翼云盘：https://cloud.189.cn/t/…（无提取码）` | 用 `<>` 包裹 URL：`<https://…>（无提取码）` |
| M8 | 3 篇标题以 `#` 开头 | #15536 `#欢乐时光/#Funtime…`、#78218/#78226 `#BLUD…` → 渲染成 `## #BLUD…` | 标题转义（`\#`）或在标题前加统一前缀 |
| M9 | 80% 的解压密码是站点统一值 | `laoquzhang.com` 7,506、`switch520.com` 2,963、`xxxxx520.com` 1,437 | 报告里单列「站点统一解压密码」，别让用户逐条抄 |

---

## 四、这批索引现在能不能直接用？

| 用途 | 判断 | 理由 |
| --- | --- | --- |
| 当「22,632 条文章目录」（标题/分类/时间/原文链接） | ✅ **可以用** | 计数完全自洽、产物可逐字节重建、Markdown 结构可读且与 DB 一一对应；可容忍 272 条实体标题与分类名改写 |
| 当「网盘分享链接库」 | ❌ **不能用（现在）** | 覆盖 22.4%，77.6% 条目无链接，抓取停滞在 IP 封禁；且已抓部分混入 135 条非资源链接、3 条假提取码、1 条截断链接 |
| 当「去重 / 统计依据」 | ⚠️ **谨慎用** | `duplicates.csv` 误报 15.3%、漏报约 29.7%；统计类数字（总数/覆盖/网盘分布/年份）可信 |
| 当「自动化解压密码来源」 | ⚠️ **谨慎用** | 15.2% 是脏值，80% 是站点统一密码，需人工确认后再批量使用 |

**总评**：数据管线本身是**健康**的（shard → DB → CSV → Markdown 四层计数一致、单测全绿、重建幂等且逐字节可复现、报告数字零算术错误），瓶颈全在**抓取侧（封 IP）**和**清洗侧（标题实体、解压密码脏值、查重口径、非资源链接过滤）**。等落地站解锁把 17,554 篇补完、并修掉 I1/I2/I3/I5 之后，这批索引才谈得上"可直接使用的资源库"。
