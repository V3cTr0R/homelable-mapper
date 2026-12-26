"""Tests for the fork's live reading of one node."""
import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.api.routes import metrics as mt
from app.db.models import InventoryDevice, Node
from app.services import latency
from app.services.latency import Sample

RESOURCES = [
    {"type": "node", "node": "lab", "status": "online", "maxcpu": 16},
    {"type": "qemu", "node": "lab", "vmid": 108, "name": "WIN", "status": "running", "cpu": 0.5, "maxcpu": 8},
    {"type": "qemu", "node": "lab", "vmid": 104, "name": "FIREWALL", "status": "running"},
]
NOW = {
    "/nodes/lab/status": {"cpu": 0.1, "uptime": 9, "memory": {"used": 1, "total": 4}},
    "/nodes/lab/qemu/108/status/current":
        {"status": "running", "cpu": 0.0123, "mem": 3, "maxmem": 12, "freemem": 9, "uptime": 77},
    "/nodes/lab/qemu/104/status/current": {"status": "running", "cpu": 0, "mem": 8, "maxmem": 8, "uptime": 5},
}


@pytest.fixture
async def live(client, headers, db_session):
    for name, ip in (("pve-node-lab", "10.0.0.1"), ("pve-lab-108", "10.0.0.2"), ("pve-lab-104", None), ("pc", "10.0.0.4")):
        db_session.add(InventoryDevice(id=f"d-{name}", ip=ip))
        db_session.add(Node(id=name, type="vm", label=name, device_id=f"d-{name}"))
    await db_session.commit()
    mt._CACHE.update(at=0.0, data=None)
    mt._LIVE.clear()
    mt._LIVE_LOCKS.clear()
    calls: list[str] = []
    down: list[bool] = []

    def proxmox(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api2/json")
        calls.append(path)
        if down:
            raise httpx.ConnectError("down")
        if path == "/cluster/resources":
            return httpx.Response(200, json={"data": RESOURCES})
        return httpx.Response(200, json={"data": NOW.get(path, {})})

    def make_client():
        return httpx.AsyncClient(base_url="https://pve/api2/json", transport=httpx.MockTransport(proxmox))

    ping = AsyncMock(return_value=Sample(0.0, 0.42, 0.42, 0.0))
    with patch.object(mt, "_client", make_client), patch.object(latency, "ping", ping):
        async def get(node_id):
            return await client.get(f"/api/v1/metrics/live/{node_id}", headers=headers)

        yield get, calls, ping, down
    mt._CACHE.update(at=0.0, data=None)
    mt._LIVE.clear()


async def test_guest_reading_is_the_current_one(live):
    get, _, _, _ = live
    body = (await get("pve-lab-108")).json()
    assert body["ping"] == {"ms": 0.42}
    m = body["metrics"]
    assert (m["cpu_pct"], m["mem_pct"], m["uptime_s"], m["cpu_cores"]) == (1.2, 25.0, 77, 8)
    assert m["mem_reserved"] is False


async def test_vm_disk_comes_from_the_alerts_reading(live):
    with patch.dict(mt.alerts.guest_disks, {"qemu/108": (30, 40)}):
        m = (await live[0]("pve-lab-108")).json()["metrics"]
    assert (m["disk_used"], m["disk_total"], m["disk_pct"]) == (30, 40, 75.0)


async def test_host_reserved_memory_and_other_devices(live):
    get, calls, _, _ = live
    host = (await get("pve-node-lab")).json()["metrics"]
    assert (host["status"], host["cpu_pct"], host["mem_pct"]) == ("online", 10.0, 25.0)
    firewall = (await get("pve-lab-104")).json()
    assert firewall["metrics"]["mem_reserved"] is True
    assert firewall["ping"] is None  # no address
    calls.clear()
    assert (await get("pc")).json() == {"metrics": None, "ping": {"ms": 0.42}}
    assert calls == []  # not a Proxmox guest


async def test_simultaneous_tabs_share_one_reading(live):
    get, calls, ping, _ = live
    await asyncio.gather(*[get("pve-lab-108") for _ in range(4)])
    assert calls.count("/nodes/lab/qemu/108/status/current") == 1
    assert ping.await_count == 1


async def test_errors(live, client):
    get, _, _, down = live
    assert (await client.get("/api/v1/metrics/live/pve-lab-108")).status_code == 401
    assert (await get("nope")).status_code == 404
    down.append(True)
    assert (await get("pve-lab-108")).status_code == 502
