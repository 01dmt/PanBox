"""生成给人看的归档摘要 `export/SUMMARY.md`（每次重建自动刷新）。"""
from __future__ import annotations

import datetime
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "gamers520" / "gamers520.db"
OUT = ROOT / "data" / "gamers520" / "export" / "SUMMARY.md"


def main() -> int:
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    tot = c.execute("select count(*) from posts").fetchone()[0]
    cov = c.execute("select count(distinct post_id) from pan_links").fetchone()[0]
    links = c.execute("select count(*) from pan_links").fetchone()[0]
    prov = c.execute("select provider_name, count(*) from pan_links group by 1 order by 2 desc").fetchall()
    years = c.execute(
        "select substr(published,1,4) y, count(distinct p.id), count(distinct l.post_id) "
        "from posts p left join pan_links l on l.post_id=p.id group by y order by y").fetchall()
    cat = c.execute("select count(distinct name) from post_categories").fetchone()[0]

    yrows = ["| 年份 | 文章 | 有链接 | 覆盖率 |", "| --- | --- | --- | --- |"]
    for y, a, b in years:
        yrows.append(f"| {y} | {a:,} | {b:,} | {b / max(a, 1) * 100:.1f}% |")
    prows = ["| 网盘 | 链接数 |", "| --- | --- |"]
    for n, k in prov:
        prows.append(f"| {n} | {k:,} |")

    doc = f"""# gamers520 归档摘要（{datetime.datetime.now():%Y-%m-%d %H:%M}）

## 总览

| 指标 | 数值 |
| --- | --- |
| 文章（元数据全量） | **{tot:,}** |
| 已解析到网盘链接 | **{cov:,}（{cov / tot * 100:.1f}%）** |
| 网盘链接条数 | **{links:,}** |
| 分类 | {cat} 个 |

## 按年份

{chr(10).join(yrows)}

2020–2021 的链接写在正文里，覆盖率 90%+；2022 年站点改版后链接移到独立的「落地页」，
必须先拿到「文章 → 落地页」映射才能取到，**这就是 2022 之后覆盖率低的根本原因**。

## 按网盘

{chr(10).join(prows)}

## 文件

- `gamers520.db` — SQLite 主库（posts / pan_links / post_categories）
- `export/posts.csv`、`resources.csv`、`by_category.csv`、`missing.csv`、`duplicates.csv`、`SUMMARY.md`
- `library/index.html` — 离线浏览页（搜索 / 按网盘 / 按年份 / 只看有链接）
- `library/01-PC游戏` … `08-未分类` — 按站点导航分类的 Markdown 目录
- `shards/rest.jsonl` — 每篇一行的 JSONL（元数据 + 链接 + 解压密码）

## 怎么继续补

```bash
bash scripts/gamers520_pipeline.sh start   # 常驻流水线
bash scripts/gamers520_pipeline.sh status
```

详见 `docs/GAMERS520_ARCHIVE.md`。
"""
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(doc, encoding="utf-8")
    print(f"摘要：{OUT}（覆盖 {cov}/{tot}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
