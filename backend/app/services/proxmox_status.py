"""Live status of Proxmox-backed devices, read from Proxmox itself.

Fork-specific module: kept separate from upstream files so upgrades stay clean.

The upstream checker answers "does this address reply?", which is the wrong
question for a guest: a stopped VM without a check keeps its imported status
forever, and an address reused by another machine keeps a removed guest green.
Here Proxmox decides the status, and ping only contributes the latency.
Read-only on the Proxmox side: a single GET /cluster/resources per cycle.
"""
import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select

from app.core.config import proxmox_sync_endpoints, settings
from app.db.database import AsyncSessionLocal
from app.db.models import InventoryDevice, Node
from app.services.status_checker import check_node

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 10
# One slow answer from the API must not grey out the whole map.
FAILURES_BEFORE_UNKNOWN = 3

_failures = 0


async def fetch_states() -> dict[str, str]:
    """Raw Proxmox state keyed by the device's synthetic ieee (``pve-lab-103``)."""
    ep = proxmox_sync_endpoints(settings)[0]
    async with httpx.AsyncClient(
        base_url=f"https://{ep.host}:{ep.port}/api2/json",
        headers={"Authorization": f"PVEAPIToken={ep.token_id}={ep.token_secret}"},
        verify=ep.verify_tls,
        timeout=httpx.Timeout(8.0, connect=3.0),
    ) as client:
        resp = await client.get("/cluster/resources")
        resp.raise_for_status()
        resources = resp.json().get("data") or []
    states: dict[str, str] = {}
    for r in resources:
        if r.get("type") == "node":
            states[f"pve-node-{r.get('node')}"] = str(r.get("status"))
        elif r.get("type") in ("qemu", "lxc"):
            states[f"pve-{r.get('node')}-{r.get('vmid')}"] = str(r.get("status"))
    if not states:
        # A token without permissions gets an empty list, not an error. Reading
        # that as "every guest was removed" would turn the whole map red.
        raise ValueError("Proxmox returned no nodes or guests")
    return states


def to_status(state: str | None) -> str:
    """Homelable status for a Proxmox state. None means the guest is gone."""
    if state in ("running", "online"):
        return "online"
    if state in ("stopped", "offline", None):
        return "offline"
    return "unknown"


async def _latency_ms(ip: str | None) -> int | None:
    if not ip:
        return None
    result = await check_node("ping", None, ip)
    return result["response_time_ms"] if result["status"] == "online" else None


async def run_proxmox_status() -> None:
    """Refresh every Proxmox-backed device and broadcast to open canvases."""
    from app.services.status_broadcast import broadcast_status

    global _failures
    if not proxmox_sync_endpoints(settings):
        return
    states: dict[str, str] | None
    try:
        states = await fetch_states()
        _failures = 0
    except (httpx.HTTPError, ValueError) as exc:
        _failures += 1
        logger.warning("Proxmox status read failed (%d): %s", _failures, type(exc).__name__)
        if _failures < FAILURES_BEFORE_UNKNOWN:
            return
        states = None

    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(InventoryDevice.id, InventoryDevice.ieee_address, InventoryDevice.ip).where(
                    InventoryDevice.ieee_address.startswith("pve-")
                )
            )
        ).all()
        drawn: dict[str, list[str]] = {}
        for node_id, device_id in (await db.execute(select(Node.id, Node.device_id))).all():
            if device_id:
                drawn.setdefault(device_id, []).append(node_id)

    async def resolve(device_id: str, ieee: str, ip: str | None) -> tuple[str, str, int | None]:
        status = to_status(states.get(ieee)) if states is not None else "unknown"
        return device_id, status, await _latency_ms(ip) if status == "online" else None

    # Pings run with no session open, so they never hold SQLite's write lock.
    results = await asyncio.gather(*[resolve(*row) for row in rows])
    now = datetime.now(timezone.utc)
    async with AsyncSessionLocal() as db:
        for device_id, status, latency in results:
            device: Any = await db.get(InventoryDevice, device_id)
            if device is None:
                continue
            device.status_live = status
            device.response_time_ms = latency
            if status == "online":
                device.last_seen = now
        await db.commit()
    for device_id, status, latency in results:
        await broadcast_status(
            device_id=device_id,
            node_ids=drawn.get(device_id, []),
            status=status,
            checked_at=now.isoformat(),
            response_time_ms=latency,
        )


def register(scheduler: AsyncIOScheduler) -> None:
    """Add the job to the running scheduler; first run right after startup."""
    scheduler.add_job(
        run_proxmox_status,
        "interval",
        seconds=INTERVAL_SECONDS,
        next_run_time=datetime.now(timezone.utc),
        id="proxmox_status",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
