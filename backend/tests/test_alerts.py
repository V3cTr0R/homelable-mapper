"""Tests for the fork's Telegram alerts."""
import io
import json
import stat
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.database import Base
from app.db.models import InventoryDevice, Node
from app.services import alerts, telegram
from app.services.alerts import Reading

EMPTY = {"active": {}, "muted": []}
NOW = datetime(2026, 12, 25, 21, 38, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _reset():
    alerts._streak.clear()


def _cycles(key, values, state):
    """Feed one value per cycle; return the final state and all lines sent."""
    sent = []
    for value in values:
        state, lines = alerts.evaluate({key: Reading("X", value)}, state, NOW)
        sent += [" | ".join(line.split("\n")) for line in lines]
    return state, sent


def test_alerts_once_after_confirmation_and_once_on_recovery():
    state, sent = _cycles("device:a", [True, True], EMPTY)
    assert sent == []
    state, sent = _cycles("device:a", [True, True, True], state)
    assert sent == ["🔴 <b>Fora do ar</b> | X"]
    state, sent = _cycles("device:a", [False] * 5, state)
    assert sent == ["🟢 <b>Voltou ao ar</b> | X | Durou 1 min"]
    assert state == EMPTY


def test_short_blip_is_not_an_alert():
    assert _cycles("device:a", [True, True, False, True, True], EMPTY) == (EMPTY, [])


def test_percentage_limit_and_hysteresis():
    assert _cycles("ram:a", [90.0] * 5, EMPTY)[1] == []
    state, sent = _cycles("ram:a", [94.2] * 3, EMPTY)
    assert sent == ["🔴 <b>RAM quase cheia</b> | X | <code>█████████░</code> <b>94%</b>"]
    state, sent = _cycles("ram:a", [88.0, 91.0] * 4, state)
    assert sent == []
    _, sent = _cycles("ram:a", [80.0] * 3, state)
    assert sent == ["🟢 <b>RAM normalizada</b> | X | <code>████████░░</code> <b>80%</b> | Durou 1 min"]


def test_down_on_first_cycle_is_muted_until_it_comes_up():
    state, sent = _cycles("device:glpi", [True] * 5, None)
    assert (state["muted"], sent) == (["device:glpi"], [])
    state, sent = _cycles("device:glpi", [False] * 3, state)
    assert (state, sent) == (EMPTY, [])
    assert _cycles("device:glpi", [True] * 3, state)[1] == ["🔴 <b>Fora do ar</b> | X"]


def test_high_disk_on_first_cycle_still_alerts():
    assert _cycles("disk:a", [94.0] * 4, None)[1] == ["🔴 <b>Disco quase cheio</b> | X | <code>█████████░</code> <b>94%</b>"]


def test_unreadable_keeps_state_and_removed_device_is_forgotten():
    state, _ = _cycles("device:a", [True] * 3, EMPTY)
    assert _cycles("device:a", [None] * 5, state) == (state, [])
    assert alerts.evaluate({}, state, NOW) == (EMPTY, [])
    ram = {"active": {"ram:a": "X"}, "muted": []}
    assert alerts.evaluate({}, ram, NOW) == (ram, [])


def test_message_text():
    isos = Reading("Armazenamento ISOs (lab)", 94.2, "441,3 GB de 468,4 GB em uso, só 3,3 GB livres")
    text = alerts._message([alerts.block("disk:a", isos, True)], NOW)
    assert text.startswith("🔴 <b>Disco quase cheio</b>\nArmazenamento ISOs (lab)\n")
    assert "só 3,3 GB livres\n\n<i>Homelable, " in text
    assert "&lt;b&gt;" in alerts.block("device:a", Reading("<b>", True), True)
    many = alerts._message([alerts.block("disk:a", isos, True)] * 40, NOW)
    assert len(many) < 4096 and "mais 25 avisos" in many


@pytest.mark.parametrize(("minutes", "expected"), [(0, "1 min"), (75, "1 h 15 min"), (1500, "1 d 1 h")])
def test_duration(minutes, expected):
    assert alerts.duration((NOW - timedelta(minutes=minutes)).isoformat(), NOW) == f"Durou {expected}"


def test_state_saved_by_the_first_version_still_recovers():
    old = {"active": {"disk:a": "Armazenamento ISOs"}, "muted": []}
    assert _cycles("disk:a", [50.0] * 3, old)[1] == [
        "🟢 <b>Disco normalizado</b> | X | <code>█████░░░░░</code> <b>50%</b>"
    ]


# --- Proxmox -----------------------------------------------------------------

RESOURCES = [
    {"type": "node", "id": "node/lab", "node": "lab", "status": "online", "mem": 5, "maxmem": 10, "disk": 1, "maxdisk": 3},
    {"type": "lxc", "id": "lxc/102", "node": "lab", "vmid": 102, "name": "ZABBIX", "status": "running",
     "mem": 1, "maxmem": 10, "disk": 95, "maxdisk": 100},
    {"type": "lxc", "id": "lxc/103", "node": "lab", "vmid": 103, "name": "glpi", "status": "stopped", "maxmem": 10},
    {"type": "qemu", "id": "qemu/100", "node": "lab", "vmid": 100, "name": "CLOUD", "status": "running"},
    {"type": "qemu", "id": "qemu/104", "node": "lab", "vmid": 104, "name": "FIREWALL", "status": "running",
     "mem": 100, "maxmem": 100},
    {"type": "storage", "id": "storage/lab/ISOs", "node": "lab", "storage": "ISOs", "status": "available",
     "disk": 94, "maxdisk": 100},
]
FS = [
    {"mountpoint": "/", "type": "ext4", "used-bytes": 20, "total-bytes": 100},
    {"mountpoint": "/snap/x", "type": "squashfs", "used-bytes": 100, "total-bytes": 100},
]


def _proxmox(request: httpx.Request) -> httpx.Response:
    path = request.url.path.removeprefix("/api2/json")
    data = {
        "/cluster/resources": RESOURCES,
        "/nodes/lab/storage": [{"storage": "ISOs", "avail": 2 * 1024**3}],
        "/nodes/lab/qemu/100/status/current": {"mem": 40, "maxmem": 100, "freemem": 60},
        "/nodes/lab/qemu/100/agent/get-fsinfo": {"result": FS},
        "/nodes/lab/qemu/104/status/current": {"mem": 100, "maxmem": 100},
    }.get(path)
    return httpx.Response(200, json={"data": data}) if data is not None else httpx.Response(500)


async def _proxmox_readings(handler):
    class Endpoint:
        host, port, token_id, token_secret, verify_tls = "pve", 8006, "t", "s", False

    client = httpx.AsyncClient
    with (
        patch.object(alerts, "proxmox_sync_endpoints", return_value=[Endpoint]),
        patch.object(alerts.httpx, "AsyncClient",
                     lambda **kw: client(base_url=kw["base_url"], transport=httpx.MockTransport(handler))),
    ):
        return await alerts.proxmox_readings()


async def test_proxmox_readings():
    readings = await _proxmox_readings(_proxmox)
    assert readings["disk:storage:lab:ISOs"].detail == "0,0 GB de 0,0 GB em uso, só 2,0 GB livres"
    got = {f"{k.split(':')[0]} {r.name}": r.value for k, r in readings.items()}
    assert got == {
        "proxmox API do Proxmox": False,
        "ram lab": 50.0, "disk lab": 33.3,
        "ram ZABBIX": 10.0, "disk ZABBIX": 95.0,
        "ram CLOUD": 40.0, "disk CLOUD, em /": 20.0,
        "disk Armazenamento ISOs (lab)": 94.0,
    }  # FIREWALL has no reading from inside, so its 100% is not trusted


async def test_fullest_disk_is_kept_for_the_panel():
    alerts.guest_disks["qemu/104"] = (1, 2)
    await _proxmox_readings(_proxmox)
    assert alerts.guest_disks == {"qemu/100": (20, 100)}
    alerts.guest_disks.clear()


async def test_proxmox_unreachable():
    def down(request):
        raise httpx.ConnectError("down")

    assert await _proxmox_readings(down) == {"proxmox": Reading("API do Proxmox", True)}


# --- Devices and full cycle --------------------------------------------------

@pytest.fixture
async def session_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    web = [{"port": 80, "protocol": "tcp", "service_name": "HTTP"}]
    async with factory() as db:
        for id_, type_, status in [
            ("on", "vm", "online"), ("off", "lxc", "offline"), ("pc", "computer", "offline"), ("undrawn", "vm", "offline"),
        ]:
            db.add(InventoryDevice(id=id_, label=id_, type=type_, ip="10.0.0.1", status_live=status, services=web))
            if id_ != "undrawn":
                db.add(Node(id=f"n-{id_}", type=type_, label=id_, device_id=id_))
        await db.commit()
    with patch.object(alerts, "AsyncSessionLocal", factory):
        yield factory
    await engine.dispose()


async def test_device_readings(session_factory):
    with patch.object(alerts, "check_service", AsyncMock(return_value="offline")) as check:
        got = await alerts.device_readings()
    assert got == {
        "device:on": Reading("on", False, "10.0.0.1"),
        "service:on::80/tcp": Reading("HTTP (80) em on", True, "10.0.0.1"),
        "device:off": Reading("off", True, "10.0.0.1"),
        "service:off::80/tcp": Reading("HTTP (80) em off", None),
        "device:pc": Reading("pc", None, "10.0.0.1"),
    }
    assert check.await_count == 1


async def test_non_web_service_uses_the_port():
    rdp = {"port": 3389, "protocol": "tcp", "service_name": "RDP", "category": "remote"}
    with patch.object(alerts, "check_service", AsyncMock(return_value="offline")) as http:
        with patch.object(alerts.asyncio, "open_connection", AsyncMock(side_effect=ConnectionRefusedError)):
            assert await alerts._service_down(rdp, "10.0.0.1") is True
        with patch.object(alerts.asyncio, "open_connection", AsyncMock(return_value=(None, MagicMock()))):
            assert await alerts._service_down(rdp, "10.0.0.1") is False
    http.assert_not_awaited()
    assert await alerts._service_down({"port": 53, "protocol": "udp"}, "10.0.0.1") is None


async def test_failed_send_is_retried(tmp_path):
    readings = {"disk:a": Reading("Disco", 95.0)}
    with (
        patch.object(alerts.settings, "sqlite_path", str(tmp_path / "homelab.db")),
        patch.object(alerts, "proxmox_readings", AsyncMock(return_value=readings)),
        patch.object(alerts, "device_readings", AsyncMock(return_value={})),
        patch.object(alerts.telegram, "send") as send,
    ):
        await alerts.run_alerts()
        assert not alerts.state_path().exists()  # not configured: nothing runs
        telegram.save_private(alerts.config_path(), {"token": "t", "chat_id": 1})
        assert stat.S_IMODE(alerts.config_path().stat().st_mode) == 0o600
        for _ in range(3):
            await alerts.run_alerts()
        send.assert_not_called()
        send.side_effect = telegram.TelegramError("fora")
        await alerts.run_alerts()
        send.side_effect = None
        for _ in range(3):
            await alerts.run_alerts()
    assert send.call_count == 2
    assert all("Disco quase cheio" in c.args[1] for c in send.call_args_list)
    assert list(json.loads((tmp_path / "alertas-estado.json").read_text())["active"]) == ["disk:a"]


@pytest.mark.parametrize("error", [
    urllib.error.HTTPError("https://api.telegram.org/botSEGREDO/x", 401, "no", {}, io.BytesIO()),
    urllib.error.URLError("botSEGREDO"),
])
def test_errors_never_show_the_token(error):
    with patch("urllib.request.urlopen", side_effect=error), pytest.raises(telegram.TelegramError) as exc:
        telegram.call("SEGREDO", "getMe")
    assert "SEGREDO" not in str(exc.value)
