"""Read and persist the local webhook ingestion credential."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from .schema import ROOT_DIR


INGESTION_CONFIG_PATH = ROOT_DIR / "data" / "ingestion-config.json"
MIN_KEY_LENGTH = 16


# Previously shipped .env.example values are public and must never authenticate.
_EXAMPLE_KEYS = {"change-this-to-a-long-random-key", "change-this-to-another-long-random-key"}


def usable_api_key(value: object) -> bool:
    return (isinstance(value, str) and bool(value.strip()) and value.isascii()
            and value.isprintable() and value.strip() not in _EXAMPLE_KEYS)


def read_ingestion_key(path: Path = INGESTION_CONFIG_PATH) -> tuple[str, str]:
    """Only an absent managed file permits the environment fallback."""
    try:
        path.lstat()
    except FileNotFoundError:
        key = os.getenv("INGESTION_API_KEY", "").strip()
        return (key, "env") if usable_api_key(key) else ("", "none")
    except OSError:
        pass
    else:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            key = payload.get("api_key") if isinstance(payload, dict) else None
            if usable_api_key(key) and len(key.strip()) >= MIN_KEY_LENGTH:
                return key.strip(), "file"
        except (OSError, ValueError, RecursionError):
            pass
    logging.getLogger(__name__).error("接入配置不可用，已停用 Webhook，请在设置页重新保存接入 Key。")
    return "", "invalid"


def save_ingestion_key(value: str, path: Path = INGESTION_CONFIG_PATH) -> str:
    """Atomically save a validated key and return the normalized value."""
    key = value.strip() if isinstance(value, str) else ""
    if len(key) < MIN_KEY_LENGTH:
        raise ValueError(f"API Key 至少需要 {MIN_KEY_LENGTH} 个字符。")

    if not usable_api_key(key):
        raise ValueError("请使用独立生成的可打印 ASCII Key，不能使用示例值。")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps({"api_key": key}, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    temporary.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return key
