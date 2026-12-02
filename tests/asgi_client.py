"""Minimal in-repo ASGI test client.

``fastapi.testclient`` needs ``httpx``, which is not a PanBox dependency and
cannot be added without approval. This helper drives the ASGI app directly
(the same interface uvicorn uses): it builds a scope, feeds one request body,
and collects the response, so middleware, dependencies, validation and error
handlers are all exercised exactly as in production.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlencode, urlsplit

DEFAULT_CLIENT = ("127.0.0.1", 51234)


class Response:
    def __init__(self, status_code: int, headers: Dict[str, str], body: bytes) -> None:
        self.status_code = status_code
        self.headers = headers
        self.body = body

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self) -> Any:
        return json.loads(self.text) if self.text else None

    def header(self, name: str) -> str:
        return self.headers.get(name.lower(), "")

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Response {self.status_code} {self.text[:120]!r}>"


def _scope(
    method: str,
    path: str,
    headers: Iterable[Tuple[str, str]],
    body: bytes,
    client: Tuple[str, int],
    *,
    declare_length: bool = True,
) -> Dict[str, Any]:
    parsed = urlsplit(path)
    header_list: List[Tuple[bytes, bytes]] = [(key.lower().encode(), value.encode()) for key, value in headers]
    if declare_length and body and not any(key == b"content-length" for key, _ in header_list):
        header_list.append((b"content-length", str(len(body)).encode()))
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": parsed.path,
        "raw_path": parsed.path.encode(),
        "query_string": parsed.query.encode(),
        "root_path": "",
        "headers": header_list,
        "client": client,
        "server": ("testserver", 80),
    }


def request(
    app: Any,
    method: str,
    path: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    json_body: Any = None,
    raw_body: Optional[bytes] = None,
    query: Optional[Dict[str, Any]] = None,
    client: Tuple[str, int] = DEFAULT_CLIENT,
    host: str = "testserver",
    chunks: Optional[List[bytes]] = None,
    raise_exceptions: bool = True,
) -> Response:
    """Drive one request.

    ``chunks`` simulates a streaming upload: the body arrives as several
    ``http.request`` messages with ``more_body`` set and **no**
    ``content-length`` header, which is what a proxy or ``curl -T`` produces.
    """
    if query:
        separator = "&" if "?" in path else "?"
        path = f"{path}{separator}{urlencode(query)}"
    pairs = [("content-type", "application/json"), ("host", host)]
    pairs.extend((key, value) for key, value in (headers or {}).items())
    if chunks is not None:
        body = b"".join(chunks)
    elif json_body is not None:
        body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
    else:
        body = raw_body or b""
    scope = _scope(method, path, pairs, body, client, declare_length=chunks is None)
    request_chunks = list(chunks) if chunks is not None else [body]

    async def run() -> Response:
        sent = False
        status = 0
        response_headers: Dict[str, str] = {}
        chunks: List[bytes] = []

        pending = list(request_chunks)

        async def receive() -> Dict[str, Any]:
            nonlocal sent
            if pending:
                chunk = pending.pop(0)
                sent = True
                return {"type": "http.request", "body": chunk, "more_body": bool(pending)}
            return {"type": "http.disconnect"}

        async def send(message: Dict[str, Any]) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                response_headers.clear()
                response_headers.update(
                    (key.decode("latin-1").lower(), value.decode("latin-1"))
                    for key, value in message.get("headers") or []
                )
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        try:
            await app(scope, receive, send)
        except Exception:
            # Starlette's ServerErrorMiddleware re-raises after the 500 response
            # has been sent; tests that assert on that response opt out here.
            if raise_exceptions:
                raise
        return Response(status, response_headers, b"".join(chunks))

    return asyncio.run(run())


def admin_headers(token: str, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    headers = {"X-Admin-Token": token}
    headers.update(extra or {})
    return headers
