"""Tests for the fork's backup and disk watch."""
from unittest.mock import patch

import httpx
import pytest

from app.api.routes import metrics as mt
from app.services import alerts, telegram
from app.services import storage_health as sh


@pytest.fixture
def lab(tmp_path):
    raw = {"197": "4", "5": "0"}
    data = {
        "/cluster/resources": [
            {"type": "node", "node": "lab", "status": "online"},
            {"type": "lxc", "node": "lab", "vmid": 101, "name": "app"},
            {"type": "qemu", "node": "lab", "vmid": 104, "name": "fw <x>"},
        ],
        "/nodes/lab/disks/list": [{"devpath": "/dev/sda", "serial": "S1", "model": "SSD_240G", "health": "PASSED"}],
        "/nodes/lab/tasks": [{"id": "101", "status": "OK", "endtime": 1000, "upid": "U1"}],
        "/cluster/backup": [],
    }

    def proxmox(request):
        path = request.url.path.removeprefix("/api2/json")
        if path.endswith("/smart"):
            attrs = [{"id": f" {k}", "raw": v} for k, v in raw.items()] + [{"id": "194", "raw": "40 (Min/Max 18/57)"}]
            return httpx.Response(200, json={"data": {"attributes": attrs}})
        return httpx.Response(200, json={"data": data[path]}) if path in data else httpx.Response(500)

    sent = []
    with (
        patch.object(mt, "_client", lambda: httpx.AsyncClient(
            base_url="https://pve/api2/json", transport=httpx.MockTransport(proxmox))),
        patch.object(sh.settings, "sqlite_path", str(tmp_path / "homelab.db")),
        patch.object(sh.telegram, "send", lambda config, text: sent.append(text)),
        patch.dict(sh.current, {"disks": {}, "guests": {}, "backups": {}, "scheduled": None}),
    ):
        telegram.save_private(alerts.config_path(), {"token": "t", "chat_id": 9})
        yield data, raw, sent


async def test_first_reading_is_the_baseline(lab):
    text = await sh.text()
    assert lab[2] == []
    assert "🟡 <b>SSD 240G (sda)</b>\n      SMART ok, 4 setores pendentes, 40 °C" in text
    assert "🟢 <b>app</b>: " in text
    assert "🔴 <b>fw &lt;x&gt;</b>: nunca" in text
    assert "Nenhum backup automático" in text


async def test_worse_disk_is_announced_once(lab):
    _, raw, sent = lab
    await sh.run()
    raw["197"] = "6"
    await sh.run()
    await sh.run()
    assert len(sent) == 1 and "Setores pendentes: de 4 para 6" in sent[0]
    raw["197"] = "0"
    await sh.run()
    assert len(sent) == 1


async def test_failed_health_and_missing_disk(lab):
    data, _, sent = lab
    await sh.run()
    data["/nodes/lab/disks/list"][0]["health"] = "FAILED"
    await sh.run()
    assert "FAILED" in sent[-1]
    data["/nodes/lab/disks/list"] = []
    await sh.run()
    assert "Disco sumiu" in sent[-1] and len(sent) == 2


async def test_scheduled_job_log_and_failure(lab):
    data, _, sent = lab
    await sh.run()
    data["/nodes/lab/tasks"].append({"id": "", "status": "job errors", "endtime": 2000, "upid": "U2"})
    data["/nodes/lab/tasks/U2/log"] = [
        {"n": 1, "t": "INFO: Finished Backup of VM 101 (00:01:43)"},
        {"n": 2, "t": "ERROR: Backup of VM 104 failed - no space left"},
    ]
    await sh.run()
    await sh.run()
    assert len(sent) == 1 and "Backup falhou</b>\nfw &lt;x&gt;\nÚltimo bom: nunca" in sent[0]
    assert sh.load_state()["backups"]["101"]["ok"] == 2000
    assert sh.for_panel("pve-lab-101")["backup"]["ok"] is True
    assert sh.for_panel("pve-lab-104")["backup"] == {"text": "nunca", "ok": False}
    assert sh.for_panel("pve-node-lab")["disks"][0]["ok"] is False


async def test_unreadable_proxmox_changes_nothing(lab):
    data, _, sent = lab
    await sh.run()
    before = sh.load_state()
    del data["/nodes/lab/disks/list"]
    await sh.run()
    assert (sh.load_state(), sent) == (before, [])


async def test_message_not_sent_is_tried_again(lab):
    _, raw, sent = lab
    await sh.run()
    raw["197"] = "5"
    with patch.object(sh.telegram, "send", side_effect=telegram.TelegramError("x")):
        await sh.run()
    await sh.run()
    assert len(sent) == 1
