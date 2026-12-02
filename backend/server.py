"""Compatibility entry point for the former standard-library HTTP server.

The old handler re-implemented every route in parallel with FastAPI, which left
a second, unprotected copy of the admin API reachable through ``--legacy``.
It was removed: this module now only starts the FastAPI application, so the
documented and the legacy start paths share exactly one security boundary
(``X-Admin-Token`` + admin network + origin check for every admin route).
"""

from __future__ import annotations

from pathlib import Path

from .fastapi_app import create_app
from .schema import resolve_db_path


def serve(
    host: str = "127.0.0.1",
    port: int = 8088,
    db_path: str | Path | None = None,
    static_dir: str | Path | None = None,
) -> None:
    import uvicorn

    resolved_db = resolve_db_path(db_path)
    app = create_app(resolved_db, static_dir)
    print(f"影库正在运行: http://{host}:{port}")
    print(f"数据库: {resolved_db}")
    try:
        uvicorn.run(app, host=host, port=port, log_level="info")
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        pass
