"""The dashboard's own logic (web/static/app.js), run in Node where there is one: how events become episodes."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

APP = Path(__file__).parents[1] / "src" / "wattwatch" / "web" / "static" / "app.js"
# The script keeps everything to itself and waits for the page: just enough of a browser to load it, and a way in.
RUN = """
const fs = require('fs'), noop = () => {}, el = {dataset: {}};
globalThis.document = {documentElement: el, addEventListener: noop,
  querySelector: () => null, readyState: 'loading'};
globalThis.localStorage = {getItem: () => null, setItem: noop, removeItem: noop};
globalThis.matchMedia = () => ({matches: false, addEventListener: noop});
globalThis.location = {href: 'http://localhost/', hash: ''}; globalThis.addEventListener = noop;
const src = fs.readFileSync(process.argv[1], 'utf8'), end = src.lastIndexOf('})();');
(0, eval)(src.slice(0, end)
  + 'globalThis.episodesOf = episodesOf; globalThis.withCharges = withCharges;' + src.slice(end));
const {rows, points} = JSON.parse(fs.readFileSync(0, 'utf8'));
let eps = episodesOf(rows);
if (points) eps = withCharges(eps, points, 'd');
console.log(JSON.stringify(eps.map((x) => ({...x, events: x.events.map((e) => e.id)}))));
"""
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")


def run(rows: list[dict[str, Any]], points: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    out = subprocess.run(
        ["node", "-e", RUN, str(APP)],
        input=json.dumps({"rows": rows[::-1], "points": points}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        env={**os.environ, "TZ": "UTC"},
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def as_rows(events: tuple[tuple[float, str, str, dict[str, Any]], ...]) -> list[dict[str, Any]]:
    """events: (seconds, kind, message, data)."""
    return [
        {
            "id": i,
            "ts": 1_700_006_400 + t,
            "kind": kind,
            "message": message,
            "data": data,
            "severity": "info",
            "device_id": "wattwatch" if kind == "app" else "d",
        }
        for i, (t, kind, message, data) in enumerate(events)
    ]


def episodes(*events: tuple[float, str, str, dict[str, Any]]) -> list[dict[str, Any]]:
    eps = run(as_rows(events))
    assert sorted(i for ep in eps for i in ep["events"]) == list(range(len(events)))  # none lost, none twice
    return eps


def charges(points: list[dict[str, Any]], *events: tuple[float, str, str, dict[str, Any]]) -> list[dict[str, Any]]:
    """points: buckets of the history."""
    return run(as_rows(events), points)


def state(t: float, old: str, new: str) -> tuple[float, str, str, dict[str, Any]]:
    return t, "state", f"Inverter state: {old} → {new}", {"old": old, "new": new}


def setting(t: float, old: str, new: str) -> tuple[float, str, str, dict[str, Any]]:
    change = f"Maximum charging current: {old} → {new}"
    return t, "settings", f"Inverter settings changed: {change}", {"changes": [change]}


def test_grid_cut_is_one_episode():
    eps = episodes(
        (0, "grid", "Grid lost: running on battery", {"at": {"battery_soc": 99, "load_power": 160}}),
        state(30, "grid_mode", "battery_mode"),
        (7200, "grid", "Grid back after 2 h", {"outage_s": 7200, "at": {"battery_soc": 84}}),
        state(7230, "battery_mode", "grid_mode"),
        (
            7230,
            "charge",
            "Charge stage: not charging → constant voltage",
            {"old": "not_charging", "new": "constant_voltage"},
        ),
        (
            10000,
            "charge",
            "Charge stage: constant voltage → not charging",
            {"old": "constant_voltage", "new": "not_charging"},
        ),
    )
    assert [(e["title"], e["secs"], len(e["events"])) for e in eps] == [
        ("Grid cut", 7200, 4),
        ("Battery charged", 2770, 2),
    ]
    assert eps[0]["note"].startswith("Battery 99 → 84 %")
    (now,) = episodes((0, "grid", "Grid lost: running on battery", {}))
    assert now["open"]
    lost, _ = episodes(
        (0, "grid", "Grid lost: running on battery", {}), (90000, "grid", "Grid lost: running on battery", {})
    )
    assert not lost["open"] and "not recorded" in lost["note"]


def test_settings_that_go_back_and_forth_are_routine():
    day = 86400
    eps = episodes(
        setting(0, "2A", "100A"),
        setting(9000, "100A", "2A"),
        setting(day, "2A", "100A"),
        setting(day + 9000, "100A", "2A"),
        (2 * day, "settings", "Inverter settings changed: Battery type: a → b", {"changes": ["Battery type: a → b"]}),
    )
    assert [e["routine"] for e in eps] == [True] * 4 + [False]
    assert eps[4]["title"] == "Battery type: a → b"


def test_cloud_goes_with_the_stick():
    (ep,) = episodes(
        (0, "cloud", "Cloud relay down (stopped)", {}),
        (0, "link", "Stick disconnected", {}),
        (6000, "link", "Stick connected", {}),
        (6000, "cloud", "Cloud relay connected", {}),
    )
    assert ep["title"] == "The Wi-Fi stick was down" and ep["secs"] == 6000 and not ep["routine"]
    (short,) = episodes(
        (0, "cloud", "Cloud relay down (disconnected)", {}),
        (30, "cloud", "Cloud relay connected", {}),
        (
            50,
            "cloud",
            "registered the inverter with the cloud again: a new cloud session while the stick stayed connected",
            {},
        ),
    )
    assert short["routine"] and short["secs"] == 30


def test_new_version_is_a_highlight():
    day = 86400
    eps = episodes(
        (0, "app", "wattwatch 1.0.0 started", {}),
        (day, "app", "wattwatch 1.0.0 started", {}),
        (2 * day, "app", "wattwatch 1.2.0 started", {}),
        (2 * day + 9000, "app", "wattwatch 1.1.0 started", {}),
        (2 * day + 20000, "app", "wattwatch 1.2.0 started", {}),
        (2 * day + 20010, "cloud", "Cloud relay connected", {}),
    )
    assert [(e["title"], e["note"], e["routine"]) for e in eps] == [
        ("wattwatch restarted", None, True),
        ("wattwatch restarted", None, True),
        ("wattwatch updated to 1.2.0", "before: 1.0.0 · restarted 3 times", False),
    ]


def test_charges_without_events_come_from_the_power():
    t = 1_700_006_400
    points = [
        {
            "from": t + i * 300,
            "to": t + (i + 1) * 300,
            "battery_power": -900 if 4 <= i < 12 else 200,
            "battery_soc": 80 + i,
        }
        for i in range(20)
    ]
    (charge,) = charges(points)
    assert (charge["type"], charge["start"], charge["end"], charge["note"]) == (
        "charge",
        t + 1200,
        t + 3600,
        "84 → 91 %",
    )
    (known,) = charges(
        points,
        (1230, "charge", "Charge stage: a → b", {"old": "not_charging", "new": "constant_voltage"}),
        (3500, "charge", "Charge stage: b → a", {"old": "constant_voltage", "new": "not_charging"}),
    )
    assert known["start"] == t + 1230  # the inverter's own word comes first
