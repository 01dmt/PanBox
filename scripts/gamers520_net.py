#!/usr/bin/env python3
"""gamers520 抓取的网络层：DNS 钉扎直连 + 全局限速 + 失败冷却。

背景：站点会按**出口 IP** 做 WAF 封禁（表现为 HTTP/2 PROTOCOL_ERROR / TLS bad decrypt）。
本机走代理时出口 IP 是共享的，已被封；直连真实源站 IP（177.2.16.200）正常。
因此这里把 vip.gamers520.com / 520.gamers520.com 的 TCP 目标钉到源站 IP，
保留正确的 Host 与 TLS SNI，同时对整体请求速率做令牌桶限速。
"""
from __future__ import annotations

import json
import random
import threading
import time
from pathlib import Path

import requests
import urllib3
from urllib3.util import connection

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "gamers520"
HOST_CACHE = DATA / "hosts.json"

PIN_HOSTS = ("vip.gamers520.com", "520.gamers520.com")
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_pin: dict[str, str] = {}
_pin_lock = threading.Lock()


def resolve_via_doh(host: str) -> str | None:
    """绕过本机 fake-ip 代理，直接问公共 DoH 拿真实 A 记录。"""
    for url in (
        f"https://cloudflare-dns.com/dns-query?name={host}&type=A",
        f"https://dns.alidns.com/resolve?name={host}&type=A",
    ):
        try:
            if "dns-query" in url:
                r = requests.get(url, headers={"accept": "application/dns-json"}, timeout=10)
                answer = r.json().get("Answer") or []
            else:
                r = requests.get(url, timeout=10)
                answer = r.json().get("Answer") or []
            for a in answer:
                if a.get("type") == 1 and a.get("data"):
                    return a["data"]
        except Exception:
            continue
    return None


def setup_pinning(hosts: tuple[str, ...] = PIN_HOSTS, refresh: bool = False) -> dict[str, str]:
    """解析真实 IP 并劫持 urllib3 的建连目标（Host/SNI 不变）。"""
    global _pin
    cached: dict[str, str] = {}
    if HOST_CACHE.exists() and not refresh:
        try:
            cached = json.loads(HOST_CACHE.read_text(encoding="utf-8"))
        except Exception:
            cached = {}
    for h in hosts:
        ip = cached.get(h) if not refresh else None
        if not ip:
            ip = resolve_via_doh(h)
        if ip:
            _pin[h] = ip
    if _pin:
        DATA.mkdir(parents=True, exist_ok=True)
        HOST_CACHE.write_text(json.dumps(_pin, ensure_ascii=False, indent=1), encoding="utf-8")

    orig = connection.create_connection
    if not getattr(orig, "_gamers_pinned", False):

        def create_connection(address, *args, **kwargs):
            host, port = address
            with _pin_lock:
                target = _pin.get(host, host)
            return orig((target, port), *args, **kwargs)

        create_connection._gamers_pinned = True  # type: ignore[attr-defined]
        connection.create_connection = create_connection
    return dict(_pin)


class Throttle:
    """全局令牌桶 + 熔断：连续失败时整体冷却，避免再次触发 WAF。"""

    def __init__(self, rate: float = 6.0, burst: int = 4) -> None:
        self.rate = max(rate, 0.2)
        self.capacity = max(burst, 1)
        self.tokens = float(self.capacity)
        self.updated = time.monotonic()
        self.lock = threading.Lock()
        self.fails = 0
        self.cooldown_until = 0.0

    def acquire(self) -> None:
        while True:
            with self.lock:
                now = time.monotonic()
                if now < self.cooldown_until:
                    wait = self.cooldown_until - now
                else:
                    self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                    self.updated = now
                    if self.tokens >= 1:
                        self.tokens -= 1
                        return
                    wait = (1 - self.tokens) / self.rate
            time.sleep(min(wait, 5.0) + random.uniform(0, 0.05))

    def on_success(self) -> None:
        with self.lock:
            self.fails = 0  # 任意成功即清零，避免偶发连接重置累积成长期冷却

    def on_failure(self) -> float:
        """返回本次冷却秒数。"""
        with self.lock:
            self.fails += 1
            if self.fails < 4:
                return 0.0
            cool = min(30 * 2 ** (self.fails - 4), 300)
            self.cooldown_until = max(self.cooldown_until, time.monotonic() + cool)
            return float(cool)


def make_session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False  # 不读系统代理环境变量，避免再走被封的共享出口
    s.headers.update(
        {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
    )
    return s


def get(session: requests.Session, url: str, throttle: Throttle, *, timeout: int = 30,
        log=print, retries: int = 4) -> requests.Response | None:
    """全局限速 + 指数退避的 GET。4xx（除 429）直接返回响应交给调用方判断。"""
    for attempt in range(retries):
        throttle.acquire()
        try:
            r = session.get(url, timeout=timeout)
            if r.status_code in (200, 404, 410):
                throttle.on_success()
                return r
            if r.status_code in (429, 403, 503):
                cool = throttle.on_failure()
                if cool:
                    log(f"[cooling] {cool:.0f}s after HTTP {r.status_code}")
                time.sleep(min(2 ** attempt, 30))
            else:
                time.sleep(min(2 ** attempt, 15))
        except (requests.RequestException, OSError) as exc:
            cool = throttle.on_failure()
            if cool:
                log(f"[cooling] {cool:.0f}s after {type(exc).__name__}")
            time.sleep(min(2 ** attempt, 15))
    return None
