"""Live Proxmox metrics per node (CPU, RAM, disk, uptime, VLAN). Read-only.

Fork-specific module: kept separate from upstream files so upgrades stay clean.
Uses the PVEAuditor token already configured in the server env.
"""
import asyncio
import re
import time
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.config import proxmox_sync_endpoints, settings
from app.db.database import get_db
from app.db.models import InventoryDevice, Node
from app.services import alerts, latency, storage_health

router = APIRouter()

_CACHE: dict[str, Any] = {"at": 0.0, "data": None}
_TTL_SECONDS = 5.0
# Proxmox itself refreshes /cluster/resources only every ~10 s; the per-guest
# status is current on every call, so the open panel reads that one instead.
_LIVE_TTL_SECONDS = 0.8  # one reading serves every tab watching the same node
_LIVE_BASE_TTL_SECONDS = 30.0  # name, VLAN and disk hardly change
_LIVE: dict[str, tuple[float, dict[str, Any]]] = {}
_LIVE_LOCKS: dict[str, asyncio.Lock] = {}

_VLAN_NAMES = {
    "10": "Gerencia",
    "20": "Desenvolvimento",
    "30": "Servidores",
    "40": "VLAN 40",
    "50": "VLAN 50",
}

_TAG_RE = re.compile(r"(?:^|,)tag=(\d+)")
_NET_KEYS = re.compile(r"^net\d+$")


def _vlan_from_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Extract VLAN tag(s) from a guest config. No tag means the native/management LAN."""
    tags: list[str] = []
    trunk = False
    for key, value in cfg.items():
        if not _NET_KEYS.match(key) or not isinstance(value, str):
            continue
        m = _TAG_RE.search(value)
        if m:
            tags.append(m.group(1))
        if "trunks=" in value:
            trunk = True
    if trunk:
        return {"vlan": None, "vlan_name": "Trunk 20/30/40/50", "trunk": True}
    tag = tags[0] if tags else "10"
    return {"vlan": int(tag), "vlan_name": _VLAN_NAMES.get(tag, f"VLAN {tag}"), "trunk": False}


def _pct(used: Any, total: Any) -> float | None:
    try:
        if not total:
            return None
        return round(float(used) / float(total) * 100, 1)
    except (TypeError, ValueError):
        return None


def _client() -> httpx.AsyncClient:
    endpoints = proxmox_sync_endpoints(settings)
    if not endpoints:
        raise HTTPException(status_code=400, detail="Proxmox host/token not configured")
    ep = endpoints[0]
    return httpx.AsyncClient(
        base_url=f"https://{ep.host}:{ep.port}/api2/json",
        headers={"Authorization": f"PVEAPIToken={ep.token_id}={ep.token_secret}"},
        verify=ep.verify_tls,
        timeout=httpx.Timeout(8.0, connect=3.0),
    )


async def _fetch() -> dict[str, Any]:
    out: dict[str, Any] = {}
    async with _client() as client:
        resp = await client.get("/cluster/resources")
        resp.raise_for_status()
        resources = resp.json().get("data") or []
        for r in resources:
            kind = r.get("type")
            if kind not in ("qemu", "lxc", "node"):
                continue
            if kind == "node":
                key = f"pve-node-{r.get('node')}"
            else:
                key = f"pve-{r.get('node')}-{r.get('vmid')}"
            entry = {
                "kind": kind,
                "path": f"/nodes/{r.get('node')}" + ("" if kind == "node" else f"/{kind}/{r.get('vmid')}"),
                "name": r.get("name") or r.get("node"),
                "status": r.get("status"),
                "uptime_s": r.get("uptime"),
                "cpu_pct": round(float(r.get("cpu", 0)) * 100, 1),
                "cpu_cores": r.get("maxcpu"),
                "mem_used": r.get("mem"),
                "mem_total": r.get("maxmem"),
                "mem_pct": _pct(r.get("mem"), r.get("maxmem")),
                "disk_used": r.get("disk"),
                "disk_total": r.get("maxdisk"),
                "disk_pct": _pct(r.get("disk"), r.get("maxdisk")),
                "net_in": r.get("netin"),
                "net_out": r.get("netout"),
            }
            if kind in ("qemu", "lxc"):
                try:
                    cfg_resp = await client.get(f"/nodes/{r.get('node')}/{kind}/{r.get('vmid')}/config")
                    cfg_resp.raise_for_status()
                    entry.update(_vlan_from_config(cfg_resp.json().get("data") or {}))
                except httpx.HTTPError:
                    entry.update({"vlan": None, "vlan_name": "desconhecida", "trunk": False})
            else:
                entry.update({"vlan": None, "vlan_name": "Rede fisica", "trunk": False})
            out[key] = entry
    return out


async def _cached(ttl: float) -> tuple[bool, dict[str, Any]]:
    now = time.monotonic()
    if _CACHE["data"] is not None and now - _CACHE["at"] < ttl:
        return True, _CACHE["data"]
    try:
        data = await _fetch()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Proxmox unreachable: {type(exc).__name__}") from exc
    _CACHE.update(at=now, data=data)
    return False, data


async def _live_metrics(node_id: str) -> dict[str, Any] | None:
    """What Proxmox reports for one node or guest at this very moment."""
    entry = (await _cached(_LIVE_BASE_TTL_SECONDS))[1].get(node_id)
    if entry is None:
        return None
    kind = entry["kind"]
    try:
        async with _client() as client:
            resp = await client.get(entry["path"] + ("/status" if kind == "node" else "/status/current"))
            resp.raise_for_status()
            now = resp.json().get("data") or {}
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Proxmox unreachable: {type(exc).__name__}") from exc
    memory = now.get("memory") or {}
    used, total = (memory.get("used"), memory.get("total")) if kind == "node" else (now.get("mem"), now.get("maxmem"))
    # The agent takes seconds to answer when it is missing: use the alerts' reading.
    disk = alerts.guest_disks.get(entry["path"].split("/", 3)[-1])
    if disk:
        entry = {**entry, "disk_used": disk[0], "disk_total": disk[1], "disk_pct": _pct(*disk)}
    return {
        **entry,
        **storage_health.for_panel(node_id),
        "status": "online" if kind == "node" else now.get("status"),
        "uptime_s": now.get("uptime"),
        "cpu_pct": round(float(now.get("cpu") or 0) * 100, 1),
        "mem_used": used,
        "mem_total": total,
        "mem_pct": _pct(used, total),
        # Without the balloon driver this is the memory reserved on the host,
        # about 100% for a healthy VM, not what the guest uses.
        "mem_reserved": kind == "qemu" and now.get("freemem") is None,
    }


async def _live(node_id: str, ip: str | None) -> dict[str, Any]:
    async def ping() -> dict[str, Any] | None:
        if not ip or latency.is_local(ip):
            return None
        return {"ms": (await latency.ping(ip, probes=1)).avg_ms}

    async def metrics() -> dict[str, Any] | None:
        return await _live_metrics(node_id) if node_id.startswith("pve-") else None

    measured, now = await asyncio.gather(metrics(), ping())
    return {"metrics": measured, "ping": now}


@router.get("/live/{node_id}")
async def node_live(
    node_id: str, _: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    """Current reading of the one node open in the panel, polled every second."""
    raw = (
        await db.execute(
            select(InventoryDevice.ip).join(Node, Node.device_id == InventoryDevice.id).where(Node.id == node_id)
        )
    ).first()
    if raw is None:
        raise HTTPException(status_code=404, detail="Node has no device")
    async with _LIVE_LOCKS.setdefault(node_id, asyncio.Lock()):
        cached = _LIVE.get(node_id)
        if cached and time.monotonic() - cached[0] < _LIVE_TTL_SECONDS:
            return cached[1]
        data = await _live(node_id, latency.first_ip(raw[0]))
        _LIVE[node_id] = (time.monotonic(), data)
        return data


@router.get("/latency")
async def node_latency(_: str = Depends(get_current_user)) -> dict[str, Any]:
    """Latest latency from the Homelable host to each canvas node."""
    return {"nodes": latency.report()}


@router.get("/nodes")
async def node_metrics(_: str = Depends(get_current_user)) -> dict[str, Any]:
    """Metrics keyed by Homelable node id (e.g. pve-lab-108). Cached for a few seconds."""
    cached, data = await _cached(_TTL_SECONDS)
    return {"cached": cached, "nodes": data}
