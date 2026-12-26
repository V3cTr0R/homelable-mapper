"""Telegram alerts: RAM or disk above 90%, device down, service down.

Fork-specific module: kept separate from upstream files so upgrades stay clean.
Read-only on Proxmox. Does nothing until scripts/configurar_telegram.py has
saved the bot; the file is read every cycle, so no restart is needed.

One message when a problem starts and one when it ends, both only after
CONFIRM_CYCLES equal readings in a row. What was already down on the very first
cycle (a guest kept off on purpose) stays muted until it comes up once.
"""
import asyncio
import html
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select

from app.core.config import proxmox_sync_endpoints, settings
from app.db.database import AsyncSessionLocal
from app.db.models import InventoryDevice, Node
from app.services import telegram
from app.services.latency import first_ip
from app.services.status_checker import check_service

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 60
CONFIRM_CYCLES = 3
LIMIT_PCT = 90.0
CLEAR_PCT = 85.0  # below the limit, so a value hovering at 90% is one alert
MAX_PARALLEL = 10
MAX_BLOCKS = 15  # per message: Telegram refuses more than 4096 characters
# People turn these off every day: that is not an outage.
PERSONAL_TYPES = {"computer", "laptop", "mobile"}
# Read-only images are always 100% full.
IGNORED_FILESYSTEMS = {"squashfs", "iso9660", "udf", "cdfs", "tmpfs", "overlay"}


# Title of the message by the first part of the reading's key: (problem, recovery).
TITLES = {
    "ram": ("RAM quase cheia", "RAM normalizada"),
    "disk": ("Disco quase cheio", "Disco normalizado"),
    "device": ("Fora do ar", "Voltou ao ar"),
    "service": ("Serviço sem resposta", "Serviço voltou"),
    "proxmox": ("Sem contato com o Proxmox", "Contato com o Proxmox de volta"),
}


class Reading(NamedTuple):
    """One condition now. ``value`` is a percentage, or True for down / False
    for up. None means it could not be read, which changes nothing."""

    name: str
    value: float | bool | None
    detail: str = ""


_streak: dict[str, int] = {}
# Fullest filesystem of each VM with a guest agent, for the panel: (used, total).
guest_disks: dict[str, tuple[int, int]] = {}
last_readings: dict[str, Reading] = {}  # for the bot's commands


def config_path() -> Path:
    return Path(settings.sqlite_path).parent / "alertas-telegram.json"


def state_path() -> Path:
    return Path(settings.sqlite_path).parent / "alertas-estado.json"


def load_state() -> dict[str, Any] | None:
    try:
        state = json.loads(state_path().read_text())
        return {"active": dict(state["active"]), "muted": list(state["muted"])}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _pct(used: Any, total: Any) -> float | None:
    return round(used / total * 100, 1) if used is not None and total else None


def gb(size: float) -> str:
    return f"{size / 1024**3:.1f} GB".replace(".", ",")


def _usage(name: str, used: Any, total: Any, free: Any = None) -> Reading:
    """``free`` only where it is measured: a filesystem keeps a reserve, so
    total minus used can promise space that nothing can write to."""
    pct = _pct(used, total)
    if pct is None:
        return Reading(name, None)
    detail = f"{gb(used)} de {gb(total)} em uso"
    if free is not None:
        detail += f", só {gb(free)} livres" if pct > LIMIT_PCT else f", {gb(free)} livres"
    return Reading(name, pct, detail)


async def _storage_free(client: httpx.AsyncClient, node: str) -> dict[str, Any]:
    try:
        resp = await client.get(f"/nodes/{node}/storage")
        resp.raise_for_status()
        return {str(s.get("storage")): s.get("avail") for s in resp.json().get("data") or []}
    except (httpx.HTTPError, ValueError):
        return {}


async def _guest_readings(client: httpx.AsyncClient, r: dict[str, Any], name: str, key: str) -> dict[str, Reading]:
    """RAM and disks of a running VM, as seen from inside it.

    Without the balloon driver Proxmox reports the memory the host reserved,
    about 100% for a healthy VM, and never the disk usage: such a VM yields no
    reading instead of a false alert.
    """
    out: dict[str, Reading] = {}
    base = f"/nodes/{r['node']}/qemu/{r['vmid']}"
    disks: list[tuple[int, int]] = []
    try:
        resp = await client.get(f"{base}/status/current")
        resp.raise_for_status()
        current = resp.json().get("data") or {}
        if current.get("freemem") is not None:
            out[f"ram:{key}"] = _usage(name, current.get("mem"), current.get("maxmem"))
        resp = await client.get(f"{base}/agent/get-fsinfo")
        resp.raise_for_status()
        for fs in (resp.json().get("data") or {}).get("result") or []:
            if str(fs.get("type", "")).lower() in IGNORED_FILESYSTEMS:
                continue
            mount = fs.get("mountpoint")
            reading = _usage(f"{name}, em {mount}", fs.get("used-bytes"), fs.get("total-bytes"))
            if reading.value is not None:
                out[f"disk:{key}:{mount}"] = reading
                disks.append((fs["used-bytes"], fs["total-bytes"]))
    except (httpx.HTTPError, ValueError):
        pass  # no guest agent: Proxmox answers 500
    if disks:
        guest_disks[key] = max(disks, key=lambda d: d[0] / d[1])
    else:
        guest_disks.pop(key, None)
    return out


async def proxmox_readings() -> dict[str, Reading]:
    endpoints = proxmox_sync_endpoints(settings)
    if not endpoints:
        return {}
    ep = endpoints[0]
    out: dict[str, Reading] = {}
    async with httpx.AsyncClient(
        base_url=f"https://{ep.host}:{ep.port}/api2/json",
        headers={"Authorization": f"PVEAPIToken={ep.token_id}={ep.token_secret}"},
        verify=ep.verify_tls,
        timeout=httpx.Timeout(8.0, connect=3.0),
    ) as client:
        try:
            resp = await client.get("/cluster/resources")
            resp.raise_for_status()
            resources = resp.json().get("data") or []
        except (httpx.HTTPError, ValueError):
            return {"proxmox": Reading("API do Proxmox", True)}
        out["proxmox"] = Reading("API do Proxmox", False)
        nodes = {str(r.get("node")) for r in resources if r.get("type") == "storage"}
        free = {node: await _storage_free(client, node) for node in nodes}
        for r in resources:
            kind, status = r.get("type"), r.get("status")
            if kind == "storage" and status == "available":
                name = str(r.get("storage"))
                node = str(r.get("node"))
                out[f"disk:storage:{node}:{name}"] = _usage(
                    f"Armazenamento {name} ({node})", r.get("disk"), r.get("maxdisk"), free[node].get(name)
                )
            elif (kind == "node" and status == "online") or (kind == "lxc" and status == "running"):
                name = str(r.get("name") or r.get("node"))
                key = str(r.get("id"))
                out[f"ram:{key}"] = _usage(name, r.get("mem"), r.get("maxmem"))
                out[f"disk:{key}"] = _usage(name, r.get("disk"), r.get("maxdisk"))
            elif kind == "qemu" and status == "running":
                out.update(await _guest_readings(client, r, str(r.get("name")), str(r.get("id"))))
    return out


async def _service_down(service: dict[str, Any], ip: str) -> bool | None:
    """HTTP answer for web services, open port for the other TCP ones.

    check_service tries HTTP on any port it does not know, such as RDP's, and
    would call those down forever.
    """
    if service.get("category") == "web" or "http" in str(service.get("service_name", "")).lower():
        status = await check_service(service, ip)
        if status != "unknown":
            return status == "offline"
    port = service.get("port")
    if not port or str(service.get("protocol", "tcp")).lower() != "tcp":
        return None
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(ip, int(port)), 3)
        writer.close()
        return False
    except (OSError, ValueError, asyncio.TimeoutError):
        return True


async def device_readings() -> dict[str, Reading]:
    async with AsyncSessionLocal() as db:
        devices = (
            await db.execute(
                select(InventoryDevice).where(InventoryDevice.id.in_(select(Node.device_id)))
            )
        ).scalars().all()
    limit = asyncio.Semaphore(MAX_PARALLEL)
    out: dict[str, Reading] = {}

    async def probe(key: str, name: str, service: dict[str, Any], ip: str) -> None:
        async with limit:
            out[key] = Reading(name, await _service_down(service, ip), ip)

    probes = []
    for d in devices:
        name = str(d.label or d.hostname or d.ip or d.id)
        personal = d.type in PERSONAL_TYPES
        down = {"online": False, "offline": True}.get(str(d.status_live))
        out[f"device:{d.id}"] = Reading(name, None if personal else down, d.ip or "")
        ip = first_ip(d.ip)
        for s in [] if personal else d.services or []:
            key = f"service:{d.id}:{s.get('host') or ''}:{s.get('port')}/{s.get('protocol')}"
            label = f"{s.get('service_name') or 'Serviço'} ({s.get('port')}) em {name}"
            out[key] = Reading(label, None)
            # A device that is off is one alert, not one per service.
            if down is False and ip:
                probes.append(probe(key, label, s, ip))
    await asyncio.gather(*probes)
    return out


def _is_bad(value: float | bool | None, active: bool) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    return value >= CLEAR_PCT if active else value > LIMIT_PCT


def duration(since: str, now: datetime, prefix: str = "Durou") -> str:
    """How long the problem lasted, or "" when its start is not known."""
    try:
        minutes = int((now - datetime.fromisoformat(since)).total_seconds() // 60)
    except (TypeError, ValueError):
        return ""
    days, rest = divmod(max(minutes, 1), 1440)
    hours, minutes = divmod(rest, 60)
    parts = [f"{n} {unit}" for n, unit in ((days, "d"), (hours, "h"), (minutes, "min")) if n]
    return f"{prefix} {' '.join(parts[:2])}"


def bar(pct: float) -> str:
    filled = min(10, round(pct / 10))
    return f"<code>{'█' * filled}{'░' * (10 - filled)}</code> <b>{pct:.0f}%</b>"


def block(key: str, reading: Reading, bad: bool, lasted: str = "") -> str:
    """One alert in Telegram's HTML. Names come from the network: escape them."""
    title = TITLES[key.split(":")[0]][0 if bad else 1]
    lines = [f"{'🔴' if bad else '🟢'} <b>{title}</b>", html.escape(reading.name)]
    if not isinstance(reading.value, bool) and reading.value is not None:
        lines.append(bar(reading.value))
    lines += [html.escape(text) for text in (reading.detail, lasted) if text]
    return "\n".join(lines)


def _message(blocks: list[str], now: datetime) -> str:
    shown = blocks[:MAX_BLOCKS]
    if len(blocks) > MAX_BLOCKS:
        shown.append(f"… e mais {len(blocks) - MAX_BLOCKS} avisos. Veja no mapa.")
    return "\n\n".join([*shown, f"<i>Homelable, {now.astimezone():%d/%m às %H:%M}</i>"])


def evaluate(
    readings: dict[str, Reading], state: dict[str, Any] | None, now: datetime
) -> tuple[dict[str, Any], list[str]]:
    """New state and the alerts to send. ``state`` None means first cycle ever.
    ``active`` maps each open problem to when it was announced."""
    if state is None:
        muted = [k for k, r in readings.items() if r.value is True and k != "proxmox"]
        return {"active": {}, "muted": muted}, []
    # Removed from the map: forget it, or it would stay "down" forever.
    gone = {
        k for k in [*state["active"], *state["muted"]]
        if k.startswith(("device:", "service:")) and k not in readings
    }
    active = {k: v for k, v in state["active"].items() if k not in gone}
    muted = [k for k in state["muted"] if k not in gone]
    blocks: list[str] = []
    for key, reading in readings.items():
        known_bad = key in active or key in muted
        bad = _is_bad(reading.value, known_bad)
        if bad is None or bad == known_bad:
            _streak.pop(key, None)
            continue
        _streak[key] = _streak.get(key, 0) + 1
        if _streak[key] < CONFIRM_CYCLES:
            continue
        lasted = ""
        if bad:
            active[key] = now.isoformat()
        elif key in muted:
            muted.remove(key)
            continue
        else:
            lasted = duration(active.pop(key), now)
        blocks.append(block(key, reading, bad, lasted))
    return {"active": active, "muted": muted}, blocks


async def run_alerts() -> None:
    config = telegram.load_config(config_path())
    if config is None:
        return
    readings = {**await proxmox_readings(), **await device_readings()}
    last_readings.clear()
    last_readings.update(readings)
    before = load_state()
    now = datetime.now(timezone.utc)
    after, blocks = evaluate(readings, before, now)
    if blocks:
        try:
            await asyncio.to_thread(telegram.send, config, _message(blocks, now))
        except telegram.TelegramError as exc:
            # State is not saved, so the same alerts are sent on the next cycle.
            logger.warning("Alert not sent: %s", exc)
            return
    if after != before:
        telegram.save_private(state_path(), after)


def register(scheduler: AsyncIOScheduler) -> None:
    """First run after a minute: the status job must have refreshed the map."""
    scheduler.add_job(
        run_alerts,
        "interval",
        seconds=INTERVAL_SECONDS,
        next_run_time=datetime.now(timezone.utc) + timedelta(seconds=INTERVAL_SECONDS),
        id="alerts",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
