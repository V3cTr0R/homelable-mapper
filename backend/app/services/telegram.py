"""Minimal Telegram Bot API client (fork-specific, standard library only).

urllib on purpose: the bot token is part of the URL, and httpx logs every URL.
Errors carry only the reason, never the URL, for the same reason.
"""
import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

API = "https://api.telegram.org"
TIMEOUT_SECONDS = 10


class TelegramError(Exception):
    pass


def call(token: str, method: str, payload: dict[str, Any] | None = None) -> Any:
    try:
        request = urllib.request.Request(  # noqa: S310 - fixed https host
            f"{API}/bot{token}/{method}",
            data=json.dumps(payload or {}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as resp:  # noqa: S310
            body = json.load(resp)
    except urllib.error.HTTPError as exc:
        raise TelegramError(f"Telegram respondeu HTTP {exc.code}") from None
    except (OSError, ValueError) as exc:
        raise TelegramError(f"Telegram inacessivel: {type(exc).__name__}") from None
    if not body.get("ok"):
        raise TelegramError("Telegram recusou o pedido")
    return body["result"]


def send(config: dict[str, Any], text: str) -> None:
    """Send ``text``, written in Telegram's HTML."""
    call(config["token"], "sendMessage", {"chat_id": config["chat_id"], "text": text, "parse_mode": "HTML"})


def load_config(path: Path) -> dict[str, Any] | None:
    """Bot token and chat id, or None while alerts are not set up."""
    try:
        config = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if isinstance(config, dict) and config.get("token") and config.get("chat_id"):
        return config
    return None


def save_private(path: Path, data: Any) -> None:
    """Atomic write, readable only by the owner from the first byte."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, path)
