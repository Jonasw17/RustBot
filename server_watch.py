"""
server_watch.py
────────────────────────────────────────────────────────────────────────────
Per-server things the poll loop keeps an eye on:

- WipeWatch     remembers each server's wipe time, so a wipe is noticed even
                across bot restarts (wipes.json)
- PopHistory    peak players / queue / average per day (pop_history.json)
                -> !peak [days]
- QueueAlerts   DM a user when the queue drops below their number
                (queue_alerts.json) -> !queuealert <n|off>

Days follow TIMEZONE from .env (e.g. TIMEZONE=Europe/Brussels), else the
bot's local clock.
"""

import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

log = logging.getLogger("ServerWatch")

WIPES_FILE = Path("wipes.json")
POP_FILE = Path("pop_history.json")
QUEUE_FILE = Path("queue_alerts.json")
KEEP_DAYS = 90
MAX_SAMPLE_GAP = 120          # seconds; longer gaps (bot offline) don't count as coverage
POP_SAVE_INTERVAL = 600
QUEUE_DM_COOLDOWN = 30 * 60   # queue bouncing around the number: at most one DM per 30 min


def _load_tz():
    name = os.getenv("TIMEZONE", "").strip()
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception as e:
        log.warning("TIMEZONE=%s not usable (%s) - using the local clock", name, e)
        return None


TZ = _load_tz()


def local_dt(ts: Optional[float] = None) -> datetime:
    return datetime.fromtimestamp(time.time() if ts is None else ts, TZ)


def day_key(ts: Optional[float] = None) -> str:
    return local_dt(ts).strftime("%Y-%m-%d")


class _JsonStore:
    def __init__(self, path: Path):
        self.path = path
        self._data: Dict = {}
        try:
            if path.exists():
                self._data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning("Could not load %s: %s", path, e)

    def _save(self):
        try:
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._data, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception as e:
            log.error("Could not save %s: %s", self.path, e)


# ── Wipes ─────────────────────────────────────────────────────────────────────

class WipeWatch(_JsonStore):
    """{"<server_key>": wipe_time}"""

    def __init__(self, path: Path = WIPES_FILE):
        super().__init__(path)

    def check(self, skey: str, wipe_time: int) -> bool:
        """True when the server wiped since we last looked (the first look only records)."""
        if not wipe_time:
            return False
        known = self._data.get(skey)
        if known == wipe_time:
            return False
        self._data[skey] = wipe_time
        self._save()
        return known is not None and wipe_time > known

    def move_server(self, old_key: str, new_key: str):
        if old_key in self._data:
            self._data.setdefault(new_key, self._data.pop(old_key))
            self._save()


# ── Population ────────────────────────────────────────────────────────────────

class PopHistory(_JsonStore):
    """
    {"<server_key>": {"YYYY-MM-DD": {"peak": 180, "peak_at": ts, "queue": 30, "cap": 200,
                                    "sum": n, "samples": n, "covered": secs, "wipe": true}}}
    """

    def __init__(self, path: Path = POP_FILE):
        super().__init__(path)
        self._last_sample: Dict[str, float] = {}
        self._last_save = 0.0
        self.latest: Dict[str, Tuple[int, int, int]] = {}   # skey -> (players, cap, queue)

    def record(self, skey: str, players: int, cap: int, queue: int,
               wipe_time: int = 0, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        self.latest[skey] = (players, cap, queue)
        days = self._data.setdefault(skey, {})
        d = days.setdefault(day_key(now), {"peak": 0, "peak_at": now, "queue": 0, "cap": cap,
                                           "sum": 0, "samples": 0, "covered": 0})
        changed = False
        if players > d["peak"]:
            d["peak"], d["peak_at"], changed = players, now, True
        if queue > d["queue"]:
            d["queue"], changed = queue, True
        d["cap"] = cap
        d["sum"] += players
        d["samples"] += 1
        last = self._last_sample.get(skey)
        if last is not None and now - last <= MAX_SAMPLE_GAP:
            d["covered"] += now - last
        self._last_sample[skey] = now
        if wipe_time and day_key(wipe_time) in days and not days[day_key(wipe_time)].get("wipe"):
            days[day_key(wipe_time)]["wipe"] = changed = True
        if changed or now - self._last_save > POP_SAVE_INTERVAL:
            cutoff = day_key(now - KEEP_DAYS * 86400)
            for k in [k for k in days if k < cutoff]:
                del days[k]
            self._last_save = now
            self._save()

    def days(self, skey: str, count: int) -> List[Tuple[str, dict]]:
        return sorted(self._data.get(skey, {}).items(), reverse=True)[:count]

    def move_server(self, old_key: str, new_key: str):
        if old_key in self._data:
            self._data.setdefault(new_key, {}).update(self._data.pop(old_key))
            self._save()


def _avg_peak(days: List[Tuple[str, dict]]) -> Optional[float]:
    full = [d["peak"] for _, d in days if d.get("covered", 0) >= 12 * 3600]
    return sum(full) / len(full) if full else None


def format_peak(history: PopHistory, skey: str, server_name: str, count: int = 14) -> str:
    days = history.days(skey, count)
    if not days:
        return (f"No population data for **{server_name}** yet. The bot records it every 30s "
                "while it is connected.")
    lines = []
    for key, d in days:
        date = datetime.strptime(key, "%Y-%m-%d").strftime("%a %d %b")
        avg = d["sum"] / d["samples"] if d["samples"] else 0
        hours = d.get("covered", 0) / 3600
        notes = []
        if hours < 20:
            notes.append(f"{hours:.0f}h data")
        if d.get("wipe"):
            notes.append("WIPE")
        lines.append(f"{date}  {d['peak']:>3}/{d['cap']:<3} at {local_dt(d['peak_at']):%H:%M}  "
                     f"queue {d['queue']:>3}  avg {avg:>3.0f}" + (f"  ({', '.join(notes)})" if notes else ""))
    out = [f"**Population - {server_name}** (peak per day)", "```", *lines, "```"]
    week = _avg_peak(history.days(skey, 7))
    prev = _avg_peak(history.days(skey, 14)[7:])
    if week is not None and prev:
        change = (week - prev) / prev * 100
        out.append(f"Average daily peak: **{week:.0f}** this week vs **{prev:.0f}** the week before "
                   f"({change:+.0f}%).")
    elif week is not None:
        out.append(f"Average daily peak this week: **{week:.0f}**.")
    return "\n".join(out)


# ── Queue alerts ──────────────────────────────────────────────────────────────

class QueueAlerts(_JsonStore):
    """{"<discord_id>": {"<server_key>": {"below": 20, "armed": true, "last_dm": ts}}}"""

    def __init__(self, path: Path = QUEUE_FILE):
        super().__init__(path)

    def get(self, uid: str, skey: str) -> Optional[dict]:
        return self._data.get(str(uid), {}).get(skey)

    def set(self, uid: str, skey: str, below: Optional[int], current_queue: Optional[int] = None):
        servers = self._data.setdefault(str(uid), {})
        if below is None:
            servers.pop(skey, None)
        else:
            # Already below the number: wait until the queue has been above it before DMing
            servers[skey] = {"below": below, "armed": current_queue is not None and current_queue >= below,
                             "last_dm": 0}
        self._save()

    def update(self, skey: str, queue: int, now: Optional[float] = None) -> List[Tuple[str, int]]:
        """Returns (discord_id, threshold) for users to DM."""
        now = time.time() if now is None else now
        out, changed = [], False
        for uid, servers in self._data.items():
            a = servers.get(skey)
            if not a:
                continue
            if queue >= a["below"]:
                if not a["armed"]:
                    a["armed"] = changed = True
            elif a["armed"] and now - a.get("last_dm", 0) >= QUEUE_DM_COOLDOWN:
                a["armed"], a["last_dm"], changed = False, now, True
                out.append((uid, a["below"]))
        if changed:
            self._save()
        return out

    def move_server(self, uid: str, old_key: str, new_key: str):
        servers = self._data.get(str(uid), {})
        if old_key in servers:
            servers.setdefault(new_key, servers.pop(old_key))
            self._save()


def cmd_queuealert(args: str, uid: str, skey: str, server_name: str) -> str:
    arg = args.strip().lower()
    current = pop_history.latest.get(skey)
    now_text = f" Queue right now: **{current[2]}**." if current else ""
    if not arg:
        a = queue_alerts.get(uid, skey)
        if not a:
            return f"No queue alert on **{server_name}**. `!queuealert 20` DMs you when the queue drops below 20.{now_text}"
        return f"Queue alert on **{server_name}**: DM when the queue drops below **{a['below']}**.{now_text}"
    if arg in ("off", "stop", "remove"):
        queue_alerts.set(uid, skey, None)
        return f"Queue alert for **{server_name}** turned off."
    if not arg.isdigit() or not 1 <= int(arg) <= 1000:
        return "Usage: `!queuealert <number>` (e.g. `!queuealert 20`) or `!queuealert off`"
    below = int(arg)
    queue_alerts.set(uid, skey, below, current[2] if current else None)
    text = f"I'll DM you when the queue on **{server_name}** drops below **{below}**.{now_text}"
    if current and current[2] < below:
        text += " (It's already below that - I'll DM you the next time it drops below after being above.)"
    return text


wipe_watch = WipeWatch()
pop_history = PopHistory()
queue_alerts = QueueAlerts()
