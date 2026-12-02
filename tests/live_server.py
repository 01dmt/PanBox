"""Run the FastAPI app on a real loopback socket inside a test.

A few regression tests need genuine HTTP behaviour (status codes, JSON bodies,
headers) rather than the in-process ASGI harness. They used to spin up the
removed standard-library handler; this helper starts uvicorn on an ephemeral
port and tears it down afterwards.
"""

from __future__ import annotations

import contextlib
import threading
import time
from typing import Iterator

import uvicorn


@contextlib.contextmanager
def live_server(app, host: str = "127.0.0.1", timeout: float = 15.0) -> Iterator[str]:
    config = uvicorn.Config(app, host=host, port=0, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="panbox-test-server", daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + timeout
        while not getattr(server, "started", False):
            if not thread.is_alive():
                raise RuntimeError("uvicorn 测试服务启动失败")
            if time.monotonic() > deadline:
                raise RuntimeError("uvicorn 测试服务启动超时")
            time.sleep(0.01)
        port = 0
        for bound in getattr(server, "servers", []) or []:
            for sock in bound.sockets:
                port = sock.getsockname()[1]
                break
        if not port:
            raise RuntimeError("无法取得测试服务端口")
        yield f"http://{host}:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=timeout)
        if thread.is_alive():  # pragma: no cover - defensive
            server.force_exit = True
            thread.join(timeout=5)
