"""Fixed Telegram commands: /status, /disco and /alertas (fork-specific).

Read-only, and only for the chat saved by scripts/configurar_telegram.py: any
other sender is ignored. Answers come from readings the other jobs already have.
"""
import asyncio
import html
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select

from app.core.config import settings
from app.db.database import AsyncSessionLocal
from app.db.models import InventoryDevice, Node
from app.services import alerts, latency, storage_health, telegram

logger = logging.getLogger(__name__)

POLL_SECONDS = 5  # also the longest a service restart waits for this job
RETRY_SECONDS = 15
MAX_AGE_SECONDS = 120  # a command sent while the service was off is not answered late
PAUSE_SECONDS = 600
MAX_CHARS = 4000  # Telegram refuses more than 4096
COMMANDS = {
    "status": "O que está no ar, com CPU, RAM e latência",
    "disco": "Espaço em cada disco e armazenamento",
    "alertas": "Problemas abertos agora",
    "saude": "Último backup de cada máquina e saúde dos discos",
    "ajuda": "Lista de comandos",
}
ICONS = {"online": "🟢", "offline": "🔴"}


def pause_path() -> Path:
    """Present while configurar_telegram.py reads the same bot's messages."""
    return Path(settings.sqlite_path).parent / "alertas-telegram.pausa"


def _paused() -> bool:
    try:
        return time.time() - pause_path().stat().st_mtime < PAUSE_SECONDS
    except OSError:
        return False


async def _readings() -> dict[str, alerts.Reading]:
    """The last alert cycle, at most a minute old; measured now after a restart."""
    if not alerts.last_readings:
        alerts.last_readings.update({**await alerts.proxmox_readings(), **await alerts.device_readings()})
    return alerts.last_readings


def _guest_key(ieee: str | None, kind: str | None) -> str:
    """Inventory id (``pve-lab-108``) to the id the readings use (``qemu/108``)."""
    if not ieee or not ieee.startswith("pve-"):
        return ""
    last = ieee.rsplit("-", 1)[-1]
    return f"node/{last}" if ieee.startswith("pve-node-") else f"{'lxc' if kind == 'lxc' else 'qemu'}/{last}"


async def status_text() -> str:
    from app.api.routes.metrics import _cached  # avoid circular import

    readings = await _readings()
    try:
        cpu = (await _cached(10))[1]
    except Exception:  # Proxmox away: the rest of the answer still helps
        cpu = {}
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(Node.id, InventoryDevice).join(InventoryDevice, Node.device_id == InventoryDevice.id)
            )
        ).all()
    links = latency.report()
    devices: dict[str, tuple[str, str]] = {}
    for node_id, d in rows:
        status = str(d.status_live)
        name = html.escape(str(d.label or d.hostname or d.ip or d.id))
        facts = []
        if status == "online":
            if d.ieee_address in cpu:
                facts.append(f"CPU {cpu[d.ieee_address]['cpu_pct']:.0f}%")
            ram = readings.get(f"ram:{_guest_key(d.ieee_address, d.type)}")
            if ram and ram.value is not None:
                facts.append(f"RAM {ram.value:.0f}%")
            ms = links.get(node_id, {}).get("avg_ms")
            if ms is not None:
                facts.append(f"{ms:.2f} ms".replace(".", ","))
        elif status == "offline":
            facts.append("fora do ar")
        else:
            facts.append("sem leitura")
        detail = f"\n      {' · '.join(facts)}" if facts else ""
        devices[d.id] = (status, f"{ICONS.get(status, '⚪')} <b>{name}</b>{detail}")
    up = sum(status == "online" for status, _ in devices.values())
    order = {"offline": 0, "unknown": 1, "online": 2}
    lines = [line for _, line in sorted(devices.values(), key=lambda v: (order.get(v[0], 1), v[1].lower()))]
    return "\n".join([f"📡 <b>Status: {up} de {len(devices)} no ar</b>", "", *lines])


async def _iso_files() -> dict[str, list[tuple[str, int]]]:
    """Installation images by storage. Guest disks are not visible to the
    read-only token, so they can only be shown as the remainder."""
    from app.api.routes.metrics import _client  # avoid circular import

    out: dict[str, list[tuple[str, int]]] = {}
    try:
        async with _client() as client:
            for key in alerts.last_readings:
                if not key.startswith("disk:storage:"):
                    continue
                _, _, node, storage = key.split(":", 3)
                resp = await client.get(f"/nodes/{node}/storage/{storage}/content", params={"content": "iso"})
                if resp.status_code == 200:
                    found = resp.json().get("data") or []
                    files = [(str(f["volid"]).rsplit("/", 1)[-1], int(f["size"])) for f in found]
                    out[key] = sorted(files, key=lambda f: -f[1])
    except (httpx.HTTPError, ValueError):
        pass
    return out


async def disk_text() -> str:
    readings = await _readings()
    isos = await _iso_files()
    disks = [(k, r) for k, r in readings.items() if k.startswith("disk:") and r.value is not None]
    blocks = ["💾 <b>Discos</b>"]
    for key, r in sorted(disks, key=lambda item: -float(item[1].value or 0)):
        icon = "🔴" if float(r.value or 0) > alerts.LIMIT_PCT else "🟡" if float(r.value or 0) > 75 else "🟢"
        lines = [f"{icon} <b>{html.escape(r.name)}</b>", alerts.bar(float(r.value or 0)), html.escape(r.detail)]
        if files := isos.get(key):
            name, size = files[0]
            lines.append(f"ISOs de instalação: {len(files)}, somando {alerts.gb(sum(s for _, s in files))}")
            lines.append(f"Maior ISO: {html.escape(name)} ({alerts.gb(size)})")
            lines.append("O resto são discos de VMs e outros arquivos")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


async def alerts_text() -> str:
    readings = await _readings()
    state = alerts.load_state() or {"active": {}, "muted": []}
    now = datetime.now(timezone.utc)
    blocks = []
    for key, since in state["active"].items():
        reading = readings.get(key)
        if reading is None or reading.value is None:
            continue
        blocks.append(alerts.block(key, reading, True, alerts.duration(since, now, "Aberto há")))
    head = f"🚨 <b>Alertas abertos: {len(blocks)}</b>" if blocks else "✅ <b>Nenhum alerta aberto</b>"
    muted = [html.escape(readings[k].name) for k in state["muted"] if k in readings]
    if muted:
        blocks.append("🔕 <b>Em silêncio</b>, já estavam fora antes dos alertas\n" + "\n".join(muted))
    return "\n\n".join([head, *blocks])


async def help_text() -> str:
    return "\n".join(["🤖 <b>Comandos do Homelable</b>", "", *[f"/{name} – {text}" for name, text in COMMANDS.items()]])


ANSWERS = {"status": status_text, "disco": disk_text, "alertas": alerts_text, "saude": storage_health.text}


async def answer(text: str) -> str:
    name = (text.split() or [""])[0].lstrip("/").split("@")[0].lower()
    body = await ANSWERS.get(name, help_text)()
    if len(body) > MAX_CHARS:  # cut between blocks, never inside a tag
        body = body[:MAX_CHARS].rsplit("\n\n", 1)[0] + "\n\n…"
    return body


def is_owner(message: dict[str, Any], chat_id: int) -> bool:
    chat, sender = message.get("chat") or {}, message.get("from") or {}
    return chat.get("type") == "private" and chat.get("id") == chat_id and sender.get("id") == chat_id


async def handle(config: dict[str, Any], update: dict[str, Any]) -> None:
    message = update.get("message") or {}
    if not is_owner(message, config["chat_id"]) or time.time() - message.get("date", 0) > MAX_AGE_SECONDS:
        return
    try:
        body = await answer(str(message.get("text") or ""))
    except Exception as exc:
        logger.warning("Telegram command failed: %s", type(exc).__name__)
        body = "Não consegui ler os dados agora. Tente de novo em um minuto."
    await asyncio.to_thread(telegram.send, config, body)


async def run_bot() -> None:
    """Runs until the service stops. The token may be changed at any time."""
    token, offset = None, 0
    while True:
        config = telegram.load_config(alerts.config_path())
        if config is None or _paused():
            await asyncio.sleep(POLL_SECONDS)
            continue
        try:
            if config["token"] != token:
                menu = [{"command": name, "description": text} for name, text in COMMANDS.items()]
                await asyncio.to_thread(telegram.call, config["token"], "setMyCommands", {"commands": menu})
                token, offset = config["token"], 0
            updates = await asyncio.to_thread(
                telegram.call, token, "getUpdates",
                {"offset": offset, "timeout": POLL_SECONDS, "allowed_updates": ["message"]},
            )
            for update in updates:
                offset = update["update_id"] + 1
                await handle(config, update)
        except telegram.TelegramError as exc:
            logger.warning("Telegram bot: %s", exc)
            await asyncio.sleep(RETRY_SECONDS)


def register(scheduler: AsyncIOScheduler) -> None:
    scheduler.add_job(run_bot, id="telegram_bot", max_instances=1, misfire_grace_time=None, replace_existing=True)
