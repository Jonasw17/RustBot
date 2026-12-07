"""
death_tracker.py
────────────────────────────────────────────────────────────────────────────
Team death tracker - announces when a teammate dies and where.

Uses the team member `death_time` field from Rust+, so deaths are detected
even if the teammate respawned between two polls. Deaths are de-duplicated per
server, so registered teammates on the same server don't cause double posts.
"""

import json
import logging
import time
from pathlib import Path
from typing import Dict, List, Optional

import discord

from grid_coordinates import describe_position

log = logging.getLogger("DeathTracker")

DEATHS_FILE = Path("death_history.json")
KEEP_DAYS = 7
MAX_PER_SERVER = 200


class DeathTracker:
    """
    History format:
    {"<server_key>": [{"player_name", "steam_id", "timestamp", "x", "y", "grid", "map_size"}]}
    """

    def __init__(self):
        self._history: Dict[str, list] = self._load()
        self._last_death_time: Dict[str, Dict[int, int]] = {}  # server -> steam_id -> death_time

    def _load(self) -> dict:
        try:
            if DEATHS_FILE.exists():
                data = json.loads(DEATHS_FILE.read_text())
                cutoff = time.time() - KEEP_DAYS * 86400
                out = {}
                for key, deaths in data.items():
                    # old format keys were "<discord_id>_<server_key>"
                    skey = key.split("_", 1)[1] if "_" in key and key.split("_", 1)[0].isdigit() else key
                    out.setdefault(skey, []).extend(d for d in deaths if d.get("timestamp", 0) >= cutoff)
                return out
        except Exception as e:
            log.warning("Could not load death history: %s", e)
        return {}

    def _save(self):
        try:
            DEATHS_FILE.write_text(json.dumps(self._history, indent=2))
        except Exception as e:
            log.error("Could not save death history: %s", e)

    def process_team(self, server_key: str, team, map_size: int) -> List[dict]:
        """Feed fresh team info; returns new death records."""
        known = self._last_death_time.setdefault(server_key, {})
        first_run = not known
        new_deaths = []
        for m in team.members:
            sid = int(m.steam_id)
            death_time = int(m.death_time or 0)
            previous = known.get(sid)
            known[sid] = death_time
            if first_run or previous is None:
                continue  # baseline - don't announce old deaths on startup
            if death_time and death_time != previous:
                # x/y keep the death position until the player respawns
                record = {
                    "player_name": m.name,
                    "steam_id": sid,
                    "timestamp": death_time,
                    "x": round(m.x, 1),
                    "y": round(m.y, 1),
                    "grid": describe_position(m.x, m.y, map_size),
                    "map_size": map_size,
                }
                new_deaths.append(record)
                log.info("Death recorded: %s at %s", m.name, record["grid"])

        if new_deaths:
            hist = self._history.setdefault(server_key, [])
            hist.extend(new_deaths)
            del hist[:-MAX_PER_SERVER]
            self._save()
        return new_deaths

    def get_recent_deaths(self, server_key: str, count: int = 10,
                          player: Optional[str] = None) -> List[dict]:
        deaths = self._history.get(server_key, [])
        if player:
            deaths = [d for d in deaths if player.lower() in d["player_name"].lower()]
        return sorted(deaths, key=lambda d: d["timestamp"], reverse=True)[:count]

    def clear_history(self, server_key: str) -> tuple[bool, str]:
        if not self._history.get(server_key):
            return False, "No death history found."
        count = len(self._history.pop(server_key))
        self._save()
        return True, f"Cleared {count} death record(s)."

    def move_server(self, old_key: str, new_key: str):
        if old_key in self._history:
            self._history.setdefault(new_key, []).extend(self._history.pop(old_key))
            self._save()


death_tracker = DeathTracker()


def _ago(ts: float) -> str:
    s = int(time.time() - ts)
    if s < 60:
        return f"{s}s ago"
    if s < 3600:
        return f"{s // 60}m ago"
    if s < 86400:
        return f"{s // 3600}h {(s % 3600) // 60}m ago"
    return f"{s // 86400}d ago"


def format_death_embed(death_record: dict, server_name: str = None) -> discord.Embed:
    embed = discord.Embed(
        title=f"[X] {death_record['player_name']} died",
        description=f"**Location:** Grid **{death_record['grid']}**",
        color=0xFF0000,
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Coordinates",
                    value=f"X: `{death_record['x']}`  Y: `{death_record['y']}`", inline=True)
    if server_name:
        embed.set_footer(text=f"Server: {server_name}")
    return embed


def format_death_history_embed(deaths: List[dict], server_name: str = None) -> discord.Embed:
    if not deaths:
        return discord.Embed(title="Death History", description="No deaths recorded yet.",
                             color=0xCE422B)
    embed = discord.Embed(title=f"Recent Deaths ({len(deaths)})", color=0xCE422B,
                          timestamp=discord.utils.utcnow())
    embed.description = "\n".join(
        f"**{d['player_name']}** died at **{d['grid']}** - {_ago(d['timestamp'])}" for d in deaths[:10]
    )
    if server_name:
        embed.set_footer(text=f"Server: {server_name}")
    return embed
