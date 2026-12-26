"""Tests for the fork's Telegram commands."""
import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.database import Base
from app.db.models import InventoryDevice, Node
from app.services import alerts, telegram
from app.services import telegram_bot as bot
from app.services.alerts import Reading

CONFIG = {"token": "t", "chat_id": 9}
READINGS = {
    "disk:storage:lab:ISOs": Reading("Armazenamento ISOs (lab)", 94.3, "441,6 GB de 468,4 GB em uso"),
    "disk:lxc/102": Reading("ZABBIX", 16.0, "1,0 GB de 8,0 GB em uso"),
    "ram:lxc/102": Reading("ZABBIX", 6.0),
    "device:d2": Reading("glpi <x>", True),
}


def _message(text="/status", chat=9, sender=9, kind="private", age=0):
    return {"update_id": 1, "message": {
        "text": text, "date": time.time() - age, "chat": {"id": chat, "type": kind}, "from": {"id": sender}}}


@pytest.fixture
async def lab(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        db.add(InventoryDevice(id="d1", label="ZABBIX", type="lxc", ieee_address="pve-lab-102", status_live="online"))
        db.add(InventoryDevice(id="d2", label="glpi <x>", type="lxc", ieee_address="pve-lab-103", status_live="offline"))
        db.add(Node(id="n1", type="lxc", label="ZABBIX", device_id="d1"))
        db.add(Node(id="n2", type="lxc", label="glpi", device_id="d2"))
        await db.commit()
    alerts.last_readings.update(READINGS)
    with (
        patch.object(bot, "AsyncSessionLocal", factory),
        patch.object(bot.settings, "sqlite_path", str(tmp_path / "homelab.db")),
        patch.object(bot.latency, "report", return_value={"n1": {"avg_ms": 0.42}}),
        patch.object(bot, "_iso_files", AsyncMock(return_value={"disk:storage:lab:ISOs": [("win.iso", 8 * 1024**3)]})),
        patch("app.api.routes.metrics._cached", AsyncMock(return_value=(True, {"pve-lab-102": {"cpu_pct": 3.0}}))),
    ):
        yield
    alerts.last_readings.clear()
    await engine.dispose()


async def test_status(lab):
    text = await bot.answer("/status")
    assert text.startswith("📡 <b>Status: 1 de 2 no ar</b>\n\n🔴 <b>glpi &lt;x&gt;</b>\n      fora do ar")
    assert "🟢 <b>ZABBIX</b>\n      CPU 3% · RAM 6% · 0,42 ms" in text


async def test_disk_fullest_first_with_isos(lab):
    text = await bot.answer("/disco@lab_bot agora")
    assert text.index("🔴 <b>Armazenamento ISOs") < text.index("🟢 <b>ZABBIX")
    assert "ISOs de instalação: 1, somando 8,0 GB" in text


async def test_alerts(lab):
    assert (await bot.answer("/alertas")) == "✅ <b>Nenhum alerta aberto</b>"
    telegram.save_private(alerts.state_path(), {
        "active": {"disk:storage:lab:ISOs": "2026-12-25T21:57:51+00:00"}, "muted": ["device:d2"]})
    text = await bot.answer("/alertas")
    assert text.startswith("🚨 <b>Alertas abertos: 1</b>\n\n🔴 <b>Disco quase cheio</b>")
    assert "Aberto há " in text
    assert text.endswith("glpi &lt;x&gt;")


async def test_anything_else_gets_the_help():
    for text in ("oi", "", "/start"):
        assert "/disco" in await bot.answer(text)


@pytest.mark.parametrize("update", [
    _message(chat=8, sender=8), _message(sender=8), _message(kind="group"), _message(age=600), {"update_id": 1},
])
async def test_ignores_strangers_groups_and_old_messages(update):
    with patch.object(bot.telegram, "send") as send:
        await bot.handle(CONFIG, update)
    send.assert_not_called()


async def test_a_failure_is_answered():
    with patch.object(bot, "answer", AsyncMock(side_effect=RuntimeError)), patch.object(bot.telegram, "send") as send:
        await bot.handle(CONFIG, _message())
    assert "Não consegui" in send.call_args.args[1]


async def test_loop_advances_offset_follows_new_token_and_pauses(tmp_path):
    calls = []

    def call(token, method, payload=None):
        calls.append((token, method, (payload or {}).get("offset")))
        time.sleep(0.01)
        return [_message() | {"update_id": 41}] if method == "getUpdates" and payload["offset"] == 0 else []

    with (
        patch.object(bot.settings, "sqlite_path", str(tmp_path / "homelab.db")),
        patch.object(bot, "POLL_SECONDS", 0.01),
        patch.object(bot.telegram, "call", call),
        patch.object(bot, "handle", AsyncMock()) as handle,
    ):
        telegram.save_private(alerts.config_path(), CONFIG)
        task = asyncio.create_task(bot.run_bot())
        await asyncio.sleep(0.2)
        assert calls[:3] == [("t", "setMyCommands", None), ("t", "getUpdates", 0), ("t", "getUpdates", 42)]
        assert handle.await_count == 1
        telegram.save_private(alerts.config_path(), {"token": "novo", "chat_id": 9})
        await asyncio.sleep(0.2)
        assert ("novo", "setMyCommands", None) in calls
        bot.pause_path().touch()
        await asyncio.sleep(0.1)
        before = len(calls)
        await asyncio.sleep(0.2)
        assert len(calls) == before
        task.cancel()
