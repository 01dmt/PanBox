"""一次性探测：落地站（520）的单篇 REST 是否暴露「源文章 id」等反向引用。

如果暴露，就能用 164 次请求（landbulk）换到全部 1.6 万个落地页与文章的映射，
把「每篇一次 /go」的硬下限 17,310 次直接省掉。只花 1 次请求，值得一试。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import gamers520_net as net

DATA = ROOT / "data" / "gamers520"
OUT = DATA / "meta_probe.json"

# 已知映射：vip 文章 23904 → 落地页 41897
PAIR = (23904, 41897)


def main() -> int:
    no_pin = "--no-pin" in sys.argv
    net.setup_pinning([] if no_pin else None)
    s = net.make_session()
    result: dict = {"pair": PAIR, "checks": []}
    hit_any = False
    # 两发：vip 文章里有没有落地页 id；落地页里有没有源文章 id
    for url, needle, label in (
        (f"https://vip.gamers520.com/wp-json/wp/v2/posts/{PAIR[0]}", str(PAIR[1]), "vip→landing"),
        (f"https://520.gamers520.com/wp-json/wp/v2/posts/{PAIR[1]}", str(PAIR[0]), "landing→vip"),
    ):
        item = {"url": url, "label": label, "needle": needle}
        try:
            r = s.get(url, timeout=15, allow_redirects=False)
        except Exception as exc:  # noqa: BLE001
            item["error"] = type(exc).__name__
            result["checks"].append(item)
            continue
        item["http"] = r.status_code
        item["bytes"] = len(r.text or "")
        text = r.text or ""
        try:
            obj = r.json()
            item["fields"] = sorted(obj.keys()) if isinstance(obj, dict) else []
            item["meta_sample"] = {k: str(obj.get(k))[:200] for k in ("meta", "acf", "yoast_head_json")
                                   if isinstance(obj, dict) and k in obj}
        except Exception:  # noqa: BLE001
            item["fields"] = []
        item["contains_needle"] = needle in text
        try:
            raw_dir = DATA / "meta_raw"
            raw_dir.mkdir(exist_ok=True)
            (raw_dir / f"{label.replace('→','_')}.json").write_text(text[:200_000], encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        hit_any = hit_any or item["contains_needle"]
        result["checks"].append(item)
        print(f"meta_probe[{label}]: http={item['http']} bytes={item['bytes']} "
              f"fields={item.get('fields')} 含{needle}={item['contains_needle']}")
    result["hit"] = hit_any
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"meta_probe: 命中={hit_any} ｜ 已写 {OUT.name}")
    return 0 if hit_any else 1


if __name__ == "__main__":
    raise SystemExit(main())
