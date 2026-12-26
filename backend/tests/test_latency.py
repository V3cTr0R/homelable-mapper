"""Tests for the fork's latency job."""
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.database import Base
from app.db.models import InventoryDevice, Node
from app.services import latency as lt
from app.services.latency import Sample

OK = Sample(0.0, 0.309, 0.412, 0.06)
OUTPUT = """5 packets transmitted, 4 received, 20% packet loss, time 830ms
rtt min/avg/max/mdev = 0.257/0.309/0.412/0.060 ms"""


@pytest.fixture
async def session_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        for name, ip, live in (
            ("zabbix", "10.0.0.2, fe80::1", "online"), ("twin", "10.0.0.2", "online"),
            ("glpi", "10.0.0.3", "offline"), ("self", "127.0.0.1", "online"),
            ("noip", None, "online"), ("bad", "-O", "online"),
        ):
            db.add(InventoryDevice(id=f"d-{name}", ip=ip, status_live=live))
            db.add(Node(id=name, type="vm", label=name, device_id=f"d-{name}"))
        await db.commit()
    lt._samples.clear()
    lt._report.clear()
    yield factory
    await engine.dispose()


async def _run(factory, sample):
    ping = AsyncMock(return_value=sample)
    with patch.object(lt, "AsyncSessionLocal", factory), patch.object(lt, "ping", ping):
        await lt.run_latency()
    return lt.report(), ping


async def test_measures_each_address_once_and_skips_the_rest(session_factory):
    report, ping = await _run(session_factory, OK)
    ping.assert_awaited_once_with("10.0.0.2")
    assert set(report) == {"zabbix", "twin", "self"}
    assert report["self"]["quality"] == "local"
    assert report["zabbix"]["avg_ms"] == 0.309
    assert report["zabbix"]["quality"] == "boa"


async def test_loss_is_averaged_over_the_window(session_factory):
    await _run(session_factory, OK)
    report, _ = await _run(session_factory, OK._replace(loss_pct=20.0))
    assert report["zabbix"]["loss_pct"] == 10.0
    assert report["zabbix"]["quality"] == "regular"
    for _ in range(lt.WINDOW):
        report, _ = await _run(session_factory, OK)
    assert report["zabbix"]["loss_pct"] == 0.0


def test_parse_ping():
    assert lt.parse_ping(OUTPUT) == Sample(20.0, 0.309, 0.412, 0.06)
    assert lt.parse_ping("5 packets transmitted, 0 received, 100% packet loss") == Sample(100.0, None, None, None)
    assert lt.parse_ping("") == Sample(100.0, None, None, None)


@pytest.mark.parametrize(
    ("sample", "loss", "expected"),
    [
        (OK, 0, "boa"), (OK, 2, "boa"), (OK, 4, "regular"), (OK, 12, "ruim"),
        (OK._replace(avg_ms=35.0), 0, "regular"), (OK._replace(jitter_ms=15.0), 0, "regular"),
        (OK._replace(avg_ms=150.0), 0, "ruim"), (Sample(100.0, None, None, None), 10, "sem_resposta"),
    ],
)
def test_quality(sample, loss, expected):
    assert lt.quality(sample, loss) == expected


async def test_route_requires_login_and_returns_the_report(client, headers):
    lt._report.clear()
    lt._report["n1"] = {"quality": "boa", "avg_ms": 0.3}
    assert (await client.get("/api/v1/metrics/latency")).status_code == 401
    res = await client.get("/api/v1/metrics/latency", headers=headers)
    assert res.json() == {"nodes": {"n1": {"quality": "boa", "avg_ms": 0.3}}}
    lt._report.clear()
