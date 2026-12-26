"""Tests for the fork's Proxmox-driven status job."""
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.database import Base
from app.db.models import InventoryDevice, Node
from app.services import proxmox_status as ps


@pytest.fixture
async def session_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        for vmid in (102, 103, 106):
            db.add(InventoryDevice(
                id=f"d{vmid}", ieee_address=f"pve-lab-{vmid}", ip="10.0.0.2", status_live="online",
            ))
        db.add(InventoryDevice(id="phone", ip="10.0.0.9", status_live="online"))
        db.add(Node(id="pve-lab-103", type="lxc", label="glpi", device_id="d103"))
        await db.commit()
    ps._failures = 0
    yield factory
    await engine.dispose()


async def _run(factory, fetch):
    broadcast = AsyncMock()
    ping = AsyncMock(return_value={"status": "online", "response_time_ms": 1})
    with (
        patch.object(ps, "AsyncSessionLocal", factory),
        patch.object(ps, "proxmox_sync_endpoints", return_value=[object()]),
        patch.object(ps, "fetch_states", fetch),
        patch.object(ps, "check_node", ping),
        patch("app.services.status_broadcast.broadcast_status", broadcast),
    ):
        await ps.run_proxmox_status()
    async with factory() as db:
        rows = (await db.execute(select(InventoryDevice))).scalars().all()
    return {d.id: d for d in rows}, broadcast


async def test_proxmox_decides_status(session_factory):
    devices, broadcast = await _run(
        session_factory, AsyncMock(return_value={"pve-lab-102": "running", "pve-lab-103": "stopped"})
    )
    assert devices["d102"].status_live == "online"
    assert devices["d102"].response_time_ms == 1
    assert devices["d103"].status_live == "offline"
    assert devices["d106"].status_live == "offline"  # removed from Proxmox
    assert devices["phone"].status_live == "online"  # not a guest: untouched
    sent = {c.kwargs["device_id"]: c.kwargs for c in broadcast.await_args_list}
    assert sent["d103"]["node_ids"] == ["pve-lab-103"]
    assert "phone" not in sent


async def test_unknown_only_after_repeated_failures(session_factory):
    fetch = AsyncMock(side_effect=httpx.ConnectError("down"))
    for _ in range(ps.FAILURES_BEFORE_UNKNOWN - 1):
        devices, broadcast = await _run(session_factory, fetch)
    assert devices["d102"].status_live == "online"
    broadcast.assert_not_awaited()
    devices, _ = await _run(session_factory, fetch)
    assert devices["d102"].status_live == "unknown"
    assert devices["phone"].status_live == "online"


@pytest.mark.parametrize(
    ("state", "expected"),
    [("running", "online"), ("online", "online"), ("stopped", "offline"), (None, "offline"), ("paused", "unknown")],
)
def test_to_status(state, expected):
    assert ps.to_status(state) == expected
