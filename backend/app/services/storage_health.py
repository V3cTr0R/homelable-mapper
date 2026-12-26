"""Last backup of each guest and SMART health of the host's disks.

Fork-specific module, read-only on Proxmox. Sends one Telegram message when a
disk gets worse or a backup fails. What the first reading finds is the starting
point: a disk that already had bad sectors is only announced if it gets more.
"""
import asyncio
import html
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.core.config import settings
from app.services import alerts, telegram

logger = logging.getLogger(__name__)

INTERVAL_MINUTES = 15
# SMART counters that only grow when a disk is losing sectors or data.
COUNTERS = {5: "setores realocados", 187: "erros não corrigidos", 197: "setores pendentes", 198: "setores ilegíveis"}
TEMPERATURE_IDS = (194, 190)
_BACKUP_LINE = re.compile(r"(Finished Backup of VM (\d+)|ERROR: Backup of VM (\d+) failed)")

# For the panel and the bot. ``guests``: vmid -> name.
current: dict[str, Any] = {"disks": {}, "guests": {}, "backups": {}, "scheduled": None}


def state_path() -> Path:
    return Path(settings.sqlite_path).parent / "saude-estado.json"


def load_state() -> dict[str, Any] | None:
    try:
        state = json.loads(state_path().read_text())
        return {"disks": dict(state["disks"]), "backups": dict(state["backups"]), "seen": int(state["seen"])}
    except (OSError, ValueError, KeyError, TypeError):
        return None


async def _get(client: httpx.AsyncClient, path: str, **params: Any) -> Any:
    resp = await client.get(path, params=params)
    resp.raise_for_status()
    return resp.json().get("data") or []


def _raw(value: Any) -> int | None:
    """SMART raw values come as text such as ``42 (Min/Max 18/57)``."""
    m = re.match(r"\s*(\d+)", str(value))
    return int(m.group(1)) if m else None


async def read_disks(client: httpx.AsyncClient, node: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for d in await _get(client, f"/nodes/{node}/disks/list"):
        smart = await _get(client, f"/nodes/{node}/disks/smart", disk=d["devpath"])
        raw = {int(a["id"]): _raw(a.get("raw")) for a in (smart or {}).get("attributes") or []}
        out[str(d.get("serial") or d["devpath"])] = {
            "node": node,
            "name": f"{str(d.get('model') or d['devpath']).replace('_', ' ')} ({d['devpath'].rsplit('/', 1)[-1]})",
            "health": str(d.get("health") or "UNKNOWN"),
            "counters": {str(i): raw[i] for i in COUNTERS if raw.get(i) is not None},
            "temp_c": next((raw[i] for i in TEMPERATURE_IDS if raw.get(i)), None),
        }
    return out


async def read_backups(client: httpx.AsyncClient, node: str, since: int) -> list[tuple[str, bool, int]]:
    """(vmid, ok, end) of each backup finished after ``since``, oldest first."""
    out: list[tuple[str, bool, int]] = []
    for t in await _get(client, f"/nodes/{node}/tasks", typefilter="vzdump", limit=200, source="archive"):
        end = int(t.get("endtime") or 0)
        if end <= since:
            continue
        if t.get("id"):
            out.append((str(t["id"]), str(t.get("status")) == "OK" or str(t.get("status")).startswith("WARNINGS"), end))
            continue
        # A scheduled job is one task for many guests: only its log tells them apart.
        for line in await _get(client, f"/nodes/{node}/tasks/{t['upid']}/log", limit=100000):
            if m := _BACKUP_LINE.search(str(line.get("t"))):
                out.append((m.group(2) or m.group(3), bool(m.group(2)), end))
    return sorted(out, key=lambda b: b[2])


def disk_problems(disk: dict[str, Any], before: dict[str, Any]) -> list[str]:
    lines = []
    if disk["health"] != before["health"] and disk["health"] not in ("PASSED", "OK", "UNKNOWN"):
        lines.append(f"O teste do próprio disco (SMART) deu {disk['health']}")
    for key, value in disk["counters"].items():
        old = before["counters"].get(key)
        if old is not None and value > old:
            lines.append(f"{COUNTERS[int(key)].capitalize()}: de {old} para {value}")
    return lines


def evaluate(
    disks: dict[str, dict[str, Any]], backups: list[tuple[str, bool, int]], guests: dict[str, str],
    state: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[str]]:
    """New state and the messages to send; ``state`` None means first reading."""
    first = state is None
    old = state or {"disks": {}, "backups": {}, "seen": 0}
    done = {k: dict(v) for k, v in old["backups"].items()}
    blocks: list[str] = []
    for serial, disk in disks.items():
        problems = disk_problems(disk, old["disks"][serial]) if serial in old["disks"] else []
        if problems:
            text = html.escape("\n".join([disk["name"], *problems]))
            blocks.append(f"🔴 <b>Disco piorou</b>\n{text}\nConfira se há cópia do que está nele")
    for serial, disk in old["disks"].items():
        if serial not in disks:
            blocks.append(f"🔴 <b>Disco sumiu do servidor</b>\n{html.escape(disk['name'])}")
    for vmid, ok, end in backups:
        done[vmid] = {**done.get(vmid, {}), "failed": not ok, **({"ok": end} if ok else {})}
        if not ok and not first:
            name = html.escape(guests.get(vmid, f"VM {vmid}"))
            blocks.append(f"🔴 <b>Backup falhou</b>\n{name}\nÚltimo bom: {when(done[vmid].get('ok'))}")
    seen = max([old["seen"], *(b[2] for b in backups)])
    return {"disks": disks, "backups": done, "seen": seen}, blocks


def when(timestamp: int | None) -> str:
    if not timestamp:
        return "nunca"
    days = int((time.time() - timestamp) // 86400)
    ago = "" if days < 1 else " (há 1 dia)" if days == 1 else f" (há {days} dias)"
    return f"{datetime.fromtimestamp(timestamp).astimezone():%d/%m %H:%M}{ago}"


async def run() -> None:
    from app.api.routes.metrics import _client  # avoid circular import

    before = load_state()
    try:
        async with _client() as client:
            resources = await _get(client, "/cluster/resources")
            nodes = [str(r["node"]) for r in resources if r.get("type") == "node" and r.get("status") == "online"]
            guests = {
                str(r["vmid"]): str(r.get("name") or r["vmid"])
                for r in resources if r.get("type") in ("qemu", "lxc") and not r.get("template")
            }
            disks: dict[str, dict[str, Any]] = {}
            backups: list[tuple[str, bool, int]] = []
            for node in nodes:
                disks |= await read_disks(client, node)
                backups += await read_backups(client, node, before["seen"] if before else 0)
            jobs = await _get(client, "/cluster/backup")
    except Exception as exc:  # a partial reading would look like a missing disk
        logger.warning("Backup and disk reading failed: %s", type(exc).__name__)
        return
    if before:  # a node that is off keeps its disks
        disks |= {s: d for s, d in before["disks"].items() if d["node"] not in nodes}
    after, blocks = evaluate(disks, sorted(backups, key=lambda b: b[2]), guests, before)
    current.update(
        disks=disks, guests=guests, backups=after["backups"], scheduled=any(j.get("enabled", 1) for j in jobs)
    )
    config = telegram.load_config(alerts.config_path())
    if blocks and config:
        try:
            await asyncio.to_thread(telegram.send, config, "\n\n".join(blocks[: alerts.MAX_BLOCKS]))
        except telegram.TelegramError as exc:
            logger.warning("Alert not sent: %s", exc)
            return  # state not saved: sent again on the next cycle
    telegram.save_private(state_path(), after)


def for_panel(node_id: str) -> dict[str, Any]:
    """Extra lines of the side panel for ``pve-node-<node>`` or ``pve-<node>-<vmid>``."""
    if node_id.startswith("pve-node-"):
        node = node_id.removeprefix("pve-node-")
        return {"disks": [
            {"name": d["name"], "ok": _is_clean(d), "detail": disk_detail(d)}
            for d in current["disks"].values() if d["node"] == node
        ]}
    vmid = node_id.rsplit("-", 1)[-1]
    if vmid not in current["guests"]:
        return {}
    backup = current["backups"].get(vmid, {})
    return {"backup": {"text": when(backup.get("ok")), "ok": bool(backup.get("ok")) and not backup["failed"]}}


def _is_clean(disk: dict[str, Any]) -> bool:
    return disk["health"] in ("PASSED", "OK") and not any(disk["counters"].values())


def disk_detail(disk: dict[str, Any]) -> str:
    parts = ["SMART ok" if disk["health"] in ("PASSED", "OK") else f"SMART {disk['health']}"]
    parts += [f"{n} {COUNTERS[int(k)]}" for k, n in disk["counters"].items() if n]
    if disk["temp_c"]:
        parts.append(f"{disk['temp_c']} °C")
    return ", ".join(parts)


async def text() -> str:
    """Answer to the bot's /saude."""
    if not current["disks"]:
        await run()
    if not current["disks"]:
        return "Não consegui ler o Proxmox agora. Tente de novo em um minuto."
    lines = ["💽 <b>Saúde dos discos</b>", ""]
    for d in current["disks"].values():
        icon = "🔴" if d["health"] not in ("PASSED", "OK") else "🟢" if _is_clean(d) else "🟡"
        lines += [f"{icon} <b>{html.escape(d['name'])}</b>", f"      {html.escape(disk_detail(d))}"]
    lines += ["", "🗄 <b>Último backup</b>", ""]
    for vmid, name in sorted(current["guests"].items(), key=lambda g: g[1].lower()):
        b = current["backups"].get(vmid, {})
        icon = "🔴" if not b.get("ok") or b["failed"] else "🟢"
        failed = ", o último falhou" if b.get("failed") else ""
        lines.append(f"{icon} <b>{html.escape(name)}</b>: {when(b.get('ok'))}{failed}")
    if current["scheduled"] is False:
        lines += ["", "⚠️ Nenhum backup automático agendado no Proxmox"]
    return "\n".join(lines)


def register(scheduler: AsyncIOScheduler) -> None:
    scheduler.add_job(
        run, "interval", minutes=INTERVAL_MINUTES,
        next_run_time=datetime.now(timezone.utc) + timedelta(seconds=20),
        id="storage_health", max_instances=1, coalesce=True, replace_existing=True,
    )
