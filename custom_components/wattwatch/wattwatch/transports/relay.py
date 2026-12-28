"""Bluetooth relay: a small board next to the inverter (ESP32, github.com/SamadiPour/wattwatch-relay)
reads its registers over Bluetooth and posts them here over Wi-Fi.

The relay knows nothing about the registers. Every answer tells it what to read and how often (`plan`), and it
posts back exactly the words the inverter answered, so the register map stays in one place (protocol/registers.py)
and a new register needs no new firmware. It can only read: its firmware has no write request, and the plan passes
the same read-only guard as wattwatch's own reads.

Nothing is lost while wattwatch or the network is down. The relay keeps every reading in its flash until a post
is answered, and post() answers only once the readings are in the database. A reading carries its age instead of
a time, so the relay needs no clock, and a sequence number, so one that is posted twice (its answer got lost) is
stored once.

Between its readings a relay keeps one request open (wait()), which is answered when someone wants a reading now
(read_now()). When it takes that one is up to the relay: never sooner than 10 s after the one before.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import itertools
import json
import logging
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..aio import wait_for
from ..protocol import modbus, registers, safety

if TYPE_CHECKING:
    from ..config import Relay as RelayConfig
    from ..core.app import App

log = logging.getLogger(__name__)

VERSION = 1  # of the message format
LIVE_AGE = 120.0  # an older reading is history: stored at its own time, never shown as the current state
MAX_AGE = 90 * 86400.0
IDENTITY_EVERY = 3600.0  # serial number and versions
OFFLINE_AFTER = 90.0  # seconds without a post, at least (three missed readings at longer intervals)
MAX_READINGS = 64  # per post
WAIT = 50.0  # seconds an open request is held; a reverse proxy gives up after 60
WAIT_PAUSE = 15.0  # without an open request for this long a relay cannot be asked (it pauses up to 10 s between two)
READ_TIMEOUT = 45.0  # for a reading that was asked for

# An ESP32 application image: esp_app_desc_t follows the 24-byte image header and the first segment's 8-byte one.
_DESC = struct.Struct("<I4x8x32s32s")
_DESC_OFFSET, _DESC_MAGIC = 32, 0xABCD5432
FIRMWARE_PROJECT = "wattwatch-relay"


class RelayError(ValueError):
    """A post this version cannot read."""


@dataclass(slots=True)
class RelayReading:
    seq: int
    age: float  # seconds
    words: dict[int, int]


@dataclass(slots=True)
class RelayState:
    last_seq: int = 0
    seen: float | None = None  # monotonic
    info: dict[str, Any] = field(default_factory=dict)  # what the relay says about itself
    readings: int = 0
    late: int = 0  # readings that had waited in the relay's queue for longer than LIVE_AGE
    repeated: int = 0


def parse_readings(message: dict[str, Any]) -> list[RelayReading]:
    """The readings of a post, oldest first. `blocks` is [[start address, "words as hex"], ...]."""
    raw = message.get("readings", [])
    if not isinstance(raw, list) or len(raw) > MAX_READINGS:
        raise RelayError("readings: expected a list")
    out: list[RelayReading] = []
    for item in raw:
        try:
            seq, age = int(item["seq"]), float(item["age"])
            words: dict[int, int] = {}
            for start, text in item["blocks"]:
                data = bytes.fromhex(text)
                if len(data) % 2 or not 0 <= start <= 0x10000 - len(data) // 2:
                    raise ValueError(f"bad block at {start}")
                words.update({start + i // 2: int.from_bytes(data[i:i + 2], "big") for i in range(0, len(data), 2)})
        except (KeyError, TypeError, ValueError) as e:
            raise RelayError(f"bad reading: {e!r}") from e
        if not 0 <= age <= MAX_AGE:
            raise RelayError(f"reading {seq}: age {age} s")
        out.append(RelayReading(seq, age, words))
    if any(b.seq <= a.seq for a, b in itertools.pairwise(out)):
        raise RelayError("readings out of order")
    return out


def read_plan(interval: float, settings_every: float) -> list[list[int]]:
    """[[start, count, every n-th reading], ...], each checked by the read-only guard."""
    every = {"live": 1, "settings": max(1, round(settings_every / interval)),
             "identity": max(1, round(IDENTITY_EVERY / interval))}
    plan = []
    for tier, spans in registers.RELAY_PLAN.items():
        for start, count in spans:
            safety.check_local_frame(modbus.build_read(start, count))
            plan.append([start, count, every[tier]])
    return plan


def firmware_version(image: bytes) -> str | None:
    """The version in an ESP32 application image, or None if it is not the relay's firmware."""
    if len(image) < _DESC_OFFSET + _DESC.size or image[0] != 0xE9:
        return None
    magic, version, project = _DESC.unpack_from(image, _DESC_OFFSET)
    if magic != _DESC_MAGIC or project.split(b"\0")[0].decode("ascii", "replace") != FIRMWARE_PROJECT:
        return None
    return version.split(b"\0")[0].decode("ascii", "replace")


class RelayReceiver:
    def __init__(self, app: App, cfg: RelayConfig) -> None:
        self.app, self.cfg = app, cfg
        self.plan = read_plan(cfg.interval, cfg.settings_every)
        self.plan_id = hashlib.sha256(repr((cfg.interval, self.plan)).encode()).hexdigest()[:8]
        self.relays: dict[str, RelayState] = {}
        self.current: str | None = None  # the relay that posted last
        self._lock = asyncio.Lock()
        self._firmware: tuple[float, str] | None = None  # (file's mtime, version)
        self._waiter: asyncio.Future[int] | None = None  # the relay's open request
        self._waited: float | None = None  # when the last one ended (monotonic)
        self._asked = 0  # what was asked for and the relay was not told yet, see read_now
        self._wanted: list[tuple[list[str], asyncio.Future[None]]] = []  # who waits for a reading, and of which tiers

    def authorized(self, token: str) -> bool:
        return bool(self.cfg.token) and hmac.compare_digest(token.encode(), self.cfg.token.encode())

    async def _state(self, relay_id: str) -> RelayState:
        if relay_id not in self.relays:
            saved = await self.app.db.get_kv(f"relay:{relay_id}", {}) if self.app.db else {}
            self.relays[relay_id] = RelayState(last_seq=int(saved.get("seq", 0)))
            log.info("relay %s connected", relay_id)
        return self.relays[relay_id]

    async def post(self, message: dict[str, Any]) -> dict[str, Any]:
        """One post: store its readings, then answer with what the relay needs to go on."""
        if message.get("v") != VERSION:
            raise RelayError(f"message version {message.get('v')!r}, expected {VERSION}")
        info = message.get("relay")
        if not isinstance(info, dict) or not isinstance(info.get("id"), str) or not 0 < len(info["id"]) <= 32:
            raise RelayError("relay.id missing")
        readings = parse_readings(message)
        now = time.time()
        async with self._lock:
            st = await self._state(info["id"])
            was = self.describe()
            st.seen, st.info, self.current = time.monotonic(), info, info["id"]
            runner = self.app.relay_runner()
            fresh = [r for r in readings if r.seq > st.last_seq]
            st.repeated += len(readings) - len(fresh)
            for r in fresh:
                live = r.age <= LIVE_AGE
                st.late += not live
                (runner.on_relay if live else runner.on_relay_history)(r.words, now - r.age)
            if fresh:
                if self.app.db:
                    if self.app.cfg.storage.raw_own and self.app.cfg.storage.raw_retention_days > 0:
                        self.app.db.add_raw(runner.id, now, "relay", "readings", f"relay/{info['id']}",
                                            json.dumps(message, separators=(",", ":")).encode())
                    await self.app.db.flush()
                    await self.app.db.set_kv(f"relay:{info['id']}", {"seq": fresh[-1].seq})
                st.last_seq = fresh[-1].seq
                st.readings += len(fresh)
                for r in fresh:
                    if r.age <= LIVE_AGE:
                        self._arrived(r.words)
            is_ = self.describe()
            if (was["online"], was["inverter"]) != (is_["online"], is_["inverter"]):
                self.app.status_changed(runner)
        answer: dict[str, Any] = {"seq": st.last_seq, "time": round(time.time(), 3)}
        if message.get("plan") != self.plan_id:
            answer |= {"plan": self.plan_id, "interval": self.cfg.interval, "reads": self.plan}
        if (version := await asyncio.to_thread(self.firmware)) and version != info.get("fw"):
            answer["firmware"] = version
        return answer

    # ----- a reading now -----

    async def wait(self) -> dict[str, int]:
        """The relay's open request. `read` in the answer: take a reading now, with every block the plan reads at least
        every `read`-th time (1: the live values); 0 after WAIT seconds without a wish."""
        self.release()  # an older one: its connection is gone
        waiter = self._waiter = asyncio.get_running_loop().create_future()
        if self._asked:
            waiter.set_result(self._asked)
        try:
            read = await wait_for(waiter, WAIT)
        except TimeoutError:
            read = 0
        finally:
            if self._waiter is waiter:
                self._waiter, self._waited = None, time.monotonic()
        if read:
            self._asked = 0
        return {"read": read}

    def release(self) -> None:
        if self._waiter and not self._waiter.done():
            self._waiter.set_result(0)

    @property
    def on_request(self) -> bool:
        """The relay can be asked for a reading (older firmware cannot)."""
        return self._waiter is not None or (self._waited is not None and time.monotonic() - self._waited < WAIT_PAUSE)

    async def read_now(self, tiers: list[str]) -> None:
        """Have the relay take a reading with these groups of RELAY_PLAN, and return once it is stored. TimeoutError if
        none comes. Wishes that arrive together get one reading."""
        every = {(start, count): n for start, count, n in self.plan}
        self._asked = max(self._asked, *(every[span] for t in tiers for span in registers.RELAY_PLAN[t]))
        if self._waiter and not self._waiter.done():
            self._waiter.set_result(self._asked)
        wanted = (tiers, asyncio.get_running_loop().create_future())
        self._wanted.append(wanted)
        try:
            await wait_for(wanted[1], READ_TIMEOUT)
        finally:
            self._wanted.remove(wanted)
            if not self._wanted:
                self._asked = 0  # a wish the relay was not told yet: nobody waits for it any more

    def _arrived(self, words: dict[int, int]) -> None:
        # One block of a group is enough: the inverter may refuse another one, which the relay then leaves out.
        for tiers, done in self._wanted:
            if not done.done() and all(any(start in words for start, _ in registers.RELAY_PLAN[t]) for t in tiers):
                done.set_result(None)

    # ----- firmware updates -----

    def firmware(self) -> str | None:
        """The version of the firmware file to offer, None without one."""
        if not self.cfg.firmware:
            return None
        try:
            mtime = Path(self.cfg.firmware).stat().st_mtime
            if self._firmware is None or self._firmware[0] != mtime:
                with Path(self.cfg.firmware).open("rb") as f:
                    version = firmware_version(f.read(_DESC_OFFSET + _DESC.size))
                if version is None:
                    log.warning("%s is not a %s image; not offered", self.cfg.firmware, FIRMWARE_PROJECT)
                self._firmware = (mtime, version or "")
        except OSError as e:
            log.debug("relay firmware: %s", e)
            return None
        return self._firmware[1] or None

    def firmware_image(self) -> bytes | None:
        return Path(self.cfg.firmware).read_bytes() if self.firmware() else None

    # ----- status -----

    def describe(self) -> dict[str, Any]:
        """The relay's part of a device's status."""
        st = self.relays.get(self.current or "")
        if st is None or st.seen is None:
            return {"id": None, "online": False, "inverter": False, "on_request": False}
        age = time.monotonic() - st.seen
        online = age < max(3 * self.cfg.interval, OFFLINE_AFTER)
        info = st.info
        return {
            "id": self.current, "online": online, "inverter": online and bool(info.get("ble")),
            "on_request": online and bool(info.get("ble")) and self.on_request,
            "seen_age": round(age, 1), "interval": self.cfg.interval, "readings": st.readings, "late": st.late,
            "repeated": st.repeated,
            **{k: info.get(k) for k in ("fw", "uptime", "reset", "heap", "wifi_rssi", "ble", "ble_rssi", "ble_links",
                                        "ble_name", "queued", "lost", "missed", "cycle_ms")},
        }
