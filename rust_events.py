"""
rust_events.py
────────────────────────────────────────────────────────────────────────────
Map marker / event helpers shared by commands and background notifications.

Marker type IDs (Rust+ protocol, AppMarkerType):
    1 Player            2 Explosion          3 Vending Machine
    4 CH47 Chinook      5 Cargo Ship         6 Locked Crate
    7 Generic Radius    8 Patrol Helicopter  9 Travelling Vendor
"""

import json
import logging
import time
from pathlib import Path
from typing import Dict, List, Optional

from rustplus import RustError

from grid_coordinates import describe_position, distance

log = logging.getLogger("RustEvents")

PLAYER = 1
EXPLOSION = 2
VENDING_MACHINE = 3
CH47 = 4
CARGO_SHIP = 5
LOCKED_CRATE = 6
GENERIC_RADIUS = 7
PATROL_HELI = 8
TRAVELLING_VENDOR = 9

EVENT_NAMES = {
    EXPLOSION: "Explosion",
    CH47: "Chinook CH-47",
    CARGO_SHIP: "Cargo Ship",
    LOCKED_CRATE: "Locked Crate",
    PATROL_HELI: "Patrol Helicopter",
    TRAVELLING_VENDOR: "Travelling Vendor",
}
TRACKED_TYPES = set(EVENT_NAMES)

HACKABLE_CRATE_UNLOCK_SECS = 15 * 60
OIL_RIG_CH47_MAX_SPAWN_DISTANCE = 550   # CH47 called by an oil rig spawns this close
OIL_RIG_CRATE_DISTANCE = 120
CARGO_CRATE_DISTANCE = 100
EXPLOSION_NEAR_HELI_DISTANCE = 300

LARGE_RIG = "large"
SMALL_RIG = "small"
RIG_NAMES = {LARGE_RIG: "Large Oil Rig", SMALL_RIG: "Small Oil Rig"}

STATE_FILE = Path("event_timestamps.json")


# ── Map / monument cache ──────────────────────────────────────────────────────

class MapCache:
    """Caches map size + monuments per server (refreshed on wipe)."""

    def __init__(self):
        self._cache: Dict[str, dict] = {}

    async def get(self, server_key: str, socket) -> dict:
        cached = self._cache.get(server_key)
        if cached and time.time() - cached["fetched"] < 6 * 3600:
            return cached
        info = await socket.get_info()
        if isinstance(info, RustError):
            if cached:
                return cached
            raise RuntimeError(info.reason)
        if cached and cached["wipe_time"] == info.wipe_time:
            cached["fetched"] = time.time()
            return cached
        monuments = []
        try:
            map_info = await socket.get_map_info()
            if not isinstance(map_info, RustError):
                monuments = [(m.token, m.x, m.y) for m in map_info.monuments]
        except Exception as e:
            log.debug("get_map_info failed: %s", e)
        rigs = {}
        for token, x, y in monuments:
            t = token.lower()
            if "oil_rig" in t or "oilrig" in t:
                rigs[LARGE_RIG if "large" in t else SMALL_RIG] = (x, y)
        entry = {
            "size": info.size, "seed": info.seed, "map": info.map,
            "wipe_time": info.wipe_time, "monuments": monuments, "rigs": rigs,
            "fetched": time.time(),
        }
        self._cache[server_key] = entry
        return entry

    def invalidate(self, server_key: str):
        self._cache.pop(server_key, None)


map_cache = MapCache()


def nearest_rig(x: float, y: float, rigs: dict, max_dist: float) -> Optional[str]:
    best, best_d = None, max_dist
    for rig, (rx, ry) in rigs.items():
        d = distance(x, y, rx, ry)
        if d <= best_d:
            best, best_d = rig, d
    return best


def rig_crates(markers, rigs: dict) -> Dict[str, list]:
    out = {LARGE_RIG: [], SMALL_RIG: []}
    for m in markers:
        if m.type == LOCKED_CRATE:
            rig = nearest_rig(m.x, m.y, rigs, OIL_RIG_CRATE_DISTANCE)
            if rig:
                out[rig].append(m)
    return out


# ── Event tracking (per server) ───────────────────────────────────────────────

class EventTracker:
    """
    Remembers which event markers exist on each server so we can announce
    spawns/despawns and say how long an event has been active.

    State persisted to event_timestamps.json:
    {"<server_key>": {"first_seen": {"<marker id>": ts}, "rig_triggered": {"large": ts}}}
    """

    def __init__(self):
        self._state: Dict[str, dict] = self._load()
        self._markers: Dict[str, Dict[int, tuple]] = {}   # server -> id -> (type, x, y)
        self._primed: set = set()

    def _load(self) -> dict:
        try:
            if STATE_FILE.exists():
                data = json.loads(STATE_FILE.read_text())
                if all(isinstance(v, dict) for v in data.values()):
                    return data
        except Exception:
            pass
        return {}

    def _save(self):
        try:
            STATE_FILE.write_text(json.dumps(self._state))
        except Exception:
            pass

    def _server_state(self, server_key: str) -> dict:
        st = self._state.setdefault(server_key, {})
        st.setdefault("first_seen", {})
        st.setdefault("rig_triggered", {})
        return st

    def observe(self, server_key: str, markers: list) -> None:
        """Record first-seen times without consuming spawn/despawn announcements."""
        seen = self._server_state(server_key)["first_seen"]
        now = time.time()
        for m in markers:
            if m.type in TRACKED_TYPES:
                seen.setdefault(str(m.id), now)

    def first_seen(self, server_key: str, marker_id: int) -> Optional[float]:
        return self._server_state(server_key)["first_seen"].get(str(marker_id))

    def rig_triggered_at(self, server_key: str, rig: str) -> Optional[float]:
        return self._server_state(server_key)["rig_triggered"].get(rig)

    def update(self, server_key: str, markers: list, map_data: dict) -> List[str]:
        """
        Feed the current markers; returns human-readable announcements for
        anything that spawned/despawned since the last update.
        """
        now = time.time()
        size = map_data["size"]
        rigs = map_data.get("rigs", {})
        st = self._server_state(server_key)
        seen = st["first_seen"]

        current = {m.id: (m.type, m.x, m.y) for m in markers if m.type in TRACKED_TYPES}
        previous = self._markers.get(server_key, {})
        primed = server_key in self._primed
        msgs: List[str] = []

        for mid, (mtype, x, y) in current.items():
            if str(mid) not in seen:
                seen[str(mid)] = now
            if not primed or mid in previous:
                continue
            where = describe_position(x, y, size)
            if mtype == CARGO_SHIP:
                msgs.append(f"Cargo Ship entered the map ({where}).")
            elif mtype == PATROL_HELI:
                msgs.append(f"Patrol Helicopter entered the map ({where}).")
            elif mtype == TRAVELLING_VENDOR:
                msgs.append(f"Travelling Vendor appeared at {where}.")
            elif mtype == CH47:
                rig = nearest_rig(x, y, rigs, OIL_RIG_CH47_MAX_SPAWN_DISTANCE)
                if rig:
                    st["rig_triggered"][rig] = now
                    msgs.append(f"**{RIG_NAMES[rig]} triggered!** Heavy scientists inbound - "
                                f"crate unlocks in ~15 min.")
                else:
                    msgs.append(f"Chinook CH-47 entered the map ({where}).")
            elif mtype == EXPLOSION:
                heli_gone = any(t == PATROL_HELI and mid2 not in current and
                                distance(x, y, px, py) <= EXPLOSION_NEAR_HELI_DISTANCE
                                for mid2, (t, px, py) in previous.items())
                if heli_gone:
                    msgs.append(f"**Patrol Helicopter was taken down** at {where}.")
                else:
                    # Rust+ only shows these for a destroyed Bradley / heli, never for raids
                    msgs.append(f"Explosion at {where} (Bradley or heli destroyed).")
            elif mtype == LOCKED_CRATE:
                rig = nearest_rig(x, y, rigs, OIL_RIG_CRATE_DISTANCE)
                if rig:
                    msgs.append(f"Locked crate respawned on the {RIG_NAMES[rig]}.")

        if primed:
            for mid, (mtype, x, y) in previous.items():
                if mid in current:
                    continue
                where = describe_position(x, y, size)
                if mtype == CARGO_SHIP:
                    msgs.append(f"Cargo Ship left the map ({where}).")
                elif mtype == PATROL_HELI:
                    exploded = any(t == EXPLOSION and distance(x, y, ex, ey) <= EXPLOSION_NEAR_HELI_DISTANCE
                                   for t, ex, ey in current.values())
                    if not exploded:
                        msgs.append("Patrol Helicopter left the map.")
                elif mtype == TRAVELLING_VENDOR:
                    msgs.append("Travelling Vendor left.")
                elif mtype == LOCKED_CRATE:
                    rig = nearest_rig(x, y, rigs, OIL_RIG_CRATE_DISTANCE)
                    if rig:
                        msgs.append(f"{RIG_NAMES[rig]} locked crate was looted.")

        # Forget ids that are gone
        for mid in list(seen):
            if int(mid) not in current:
                del seen[mid]
        for rig, ts in list(st["rig_triggered"].items()):
            if now - ts > 2 * 3600:
                del st["rig_triggered"][rig]

        self._markers[server_key] = current
        self._primed.add(server_key)
        self._save()
        return msgs


event_tracker = EventTracker()


# ── In-game time ──────────────────────────────────────────────────────────────

class TimeTracker:
    """
    Estimates real seconds per in-game hour from successive get_time() samples
    (day and night run at different speeds and servers can change them).
    """

    def __init__(self):
        self._samples: Dict[str, tuple] = {}            # server -> (real_ts, raw_time, is_day)
        self._rates: Dict[str, Dict[bool, float]] = {}  # server -> {is_day: real secs per ig hour}

    @staticmethod
    def _to_float(t) -> float:
        if isinstance(t, (int, float)):
            return float(t)
        h, _, m = str(t).partition(":")
        return int(h) + (int(m or 0) / 60.0)

    def update(self, server_key: str, t) -> None:
        raw = float(t.raw_time)
        sunrise, sunset = self._to_float(t.sunrise), self._to_float(t.sunset)
        is_day = sunrise <= raw < sunset
        now = time.time()
        prev = self._samples.get(server_key)
        self._samples[server_key] = (now, raw, is_day)
        if not prev or prev[2] != is_day:
            return
        dt_real = now - prev[0]
        dt_game = (raw - prev[1]) % 24
        if dt_real < 20 or dt_game <= 0.01 or dt_game > 6:
            return
        rate = dt_real / dt_game
        rates = self._rates.setdefault(server_key, {})
        rates[is_day] = rate if is_day not in rates else rates[is_day] * 0.7 + rate * 0.3

    def seconds_until_change(self, server_key: str, t) -> tuple[bool, float]:
        """Returns (is_day, real seconds until the next sunrise/sunset)."""
        raw = float(t.raw_time)
        sunrise, sunset = self._to_float(t.sunrise), self._to_float(t.sunset)
        is_day = sunrise <= raw < sunset
        target = sunset if is_day else sunrise
        hours_left = (target - raw) % 24

        rate = self._rates.get(server_key, {}).get(is_day)
        if rate is None:
            # Vanilla default: ~45 real min of day and ~15 real min of night
            day_len_min = float(getattr(t, "day_length", 60) or 60)
            day_hours = (sunset - sunrise) % 24 or 12
            night_hours = 24 - day_hours
            if is_day:
                rate = day_len_min * 0.75 * 60 / day_hours
            else:
                rate = day_len_min * 0.25 * 60 / night_hours
        return is_day, hours_left * rate


time_tracker = TimeTracker()


def fmt_secs(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m"


# ── Team activity (AFK detection) ─────────────────────────────────────────────

class TeamActivity:
    """Tracks when each online teammate last moved (fed by the background poller)."""

    MOVE_THRESHOLD = 2.0  # metres

    def __init__(self):
        self._pos: Dict[str, Dict[int, tuple]] = {}  # server -> steam_id -> (x, y, last_move_ts)

    def update(self, server_key: str, team) -> None:
        now = time.time()
        known = self._pos.setdefault(server_key, {})
        for m in team.members:
            sid = int(m.steam_id)
            prev = known.get(sid)
            if not m.is_online or not m.is_alive or prev is None or \
                    distance(prev[0], prev[1], m.x, m.y) > self.MOVE_THRESHOLD:
                known[sid] = (m.x, m.y, now)

    def idle_seconds(self, server_key: str, steam_id: int) -> Optional[float]:
        rec = self._pos.get(server_key, {}).get(int(steam_id))
        return time.time() - rec[2] if rec else None

    def has_data(self, server_key: str) -> bool:
        return bool(self._pos.get(server_key))


team_activity = TeamActivity()
