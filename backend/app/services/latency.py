"""Latency from the Homelable host to every device on a canvas (fork-specific).

The upstream ``response_time_ms`` is an integer, so a LAN always reads 0 ms.
Here each cycle sends a few pings per device and keeps the decimals, the
variation and the packet loss. Kept in memory: it is live data, not inventory.
"""
import asyncio
import ipaddress
import re
import socket
from collections import deque
from datetime import datetime, timezone
from typing import Any, NamedTuple

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select

from app.db.database import AsyncSessionLocal
from app.db.models import InventoryDevice, Node

INTERVAL_SECONDS = 10
PROBES = 5
WINDOW = 30  # cycles in the loss average: about 5 minutes
MAX_PARALLEL = 10

_LOSS_RE = re.compile(r"([\d.]+)% packet loss")
_RTT_RE = re.compile(r"= ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+) ms")


class Sample(NamedTuple):
    loss_pct: float
    avg_ms: float | None
    max_ms: float | None
    jitter_ms: float | None


_samples: dict[str, deque[Sample]] = {}  # keyed by IP
_report: dict[str, dict[str, Any]] = {}  # keyed by canvas node id


def first_ip(value: str | None) -> str | None:
    """First valid address of an inventory ``ip`` field, which is free text."""
    try:
        return str(ipaddress.ip_address((value or "").split(",")[0].strip()))
    except ValueError:
        return None


def is_local(ip: str) -> bool:
    """True for this host's own addresses: only those can be bound to."""
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        try:
            sock.bind((ip, 0))
            return True
        except OSError:
            return False


def parse_ping(output: str) -> Sample:
    loss = _LOSS_RE.search(output)
    rtt = _RTT_RE.search(output)
    if not loss or not rtt:
        return Sample(100.0, None, None, None)
    return Sample(float(loss[1]), float(rtt[2]), float(rtt[3]), float(rtt[4]))


async def ping(ip: str, probes: int = PROBES) -> Sample:
    proc = await asyncio.create_subprocess_exec(
        "ping", "-n", "-q", "-c", str(probes), "-i", "0.2", "-W", "1", ip,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _ = await proc.communicate()
    return parse_ping(stdout.decode(errors="replace"))


def quality(last: Sample, loss_pct: float) -> str:
    """Link quality on LAN terms: a healthy path here answers in under 1 ms."""
    if last.avg_ms is None:
        return "sem_resposta"
    if loss_pct > 10 or last.avg_ms > 100:
        return "ruim"
    # A lost probe or three in the window (2%) is noise, not a degraded link.
    if loss_pct > 2 or last.avg_ms > 20 or (last.jitter_ms or 0) > 10:
        return "regular"
    return "boa"


async def run_latency() -> None:
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(Node.id, InventoryDevice.ip, InventoryDevice.status_live).join(
                    InventoryDevice, Node.device_id == InventoryDevice.id
                )
            )
        ).all()
    # A device known to be off is not a bad link, so it is not measured at all.
    targets = {node_id: ip for node_id, raw, live in rows if live != "offline" and (ip := first_ip(raw))}
    limit = asyncio.Semaphore(MAX_PARALLEL)

    async def measure(ip: str) -> tuple[str, Sample | None]:
        if is_local(ip):
            return ip, None
        async with limit:
            return ip, await ping(ip)

    # One measurement per address, however many canvases draw it.
    measured = dict(await asyncio.gather(*[measure(ip) for ip in set(targets.values())]))
    now = datetime.now(timezone.utc).isoformat()
    for gone in set(_samples) - set(measured):
        del _samples[gone]
    by_ip: dict[str, dict[str, Any]] = {}
    for ip, sample in measured.items():
        if sample is None:
            by_ip[ip] = {"quality": "local", "checked_at": now}
            continue
        window = _samples.setdefault(ip, deque(maxlen=WINDOW))
        window.append(sample)
        loss = round(sum(s.loss_pct for s in window) / len(window), 1)
        by_ip[ip] = {
            "quality": quality(sample, loss),
            "avg_ms": sample.avg_ms,
            "max_ms": sample.max_ms,
            "jitter_ms": sample.jitter_ms,
            "loss_pct": loss,
            "checked_at": now,
        }
    _report.clear()
    _report.update({node_id: by_ip[ip] for node_id, ip in targets.items()})


def report() -> dict[str, dict[str, Any]]:
    """Latest reading per canvas node id."""
    return dict(_report)


def register(scheduler: AsyncIOScheduler) -> None:
    scheduler.add_job(
        run_latency,
        "interval",
        seconds=INTERVAL_SECONDS,
        next_run_time=datetime.now(timezone.utc),
        id="latency",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
