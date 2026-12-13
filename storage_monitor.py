"""
storage_monitor.py
────────────────────────────────────────────────────────────────────────────
Storage Monitor helpers (devices are stored in devices.py).

- Read container contents with real item names
- Detect changes between polls (someone took / added items)
- Tool Cupboard upkeep: a Storage Monitor attached to a TC reports when the
  base starts decaying (protection_expiry)
"""

import logging
import os
import time
from typing import Dict, List, Optional, Tuple

import discord
from rustplus import RustError
from rustplus.utils.grab_items import translate_id_to_stack

log = logging.getLogger("StorageMonitor")


def _parse_warn_hours(raw: str) -> List[float]:
    """'24,6,1' -> thresholds in seconds, largest first."""
    out = []
    for part in raw.replace(";", ",").split(","):
        try:
            hours = float(part)
        except ValueError:
            continue
        if hours > 0:
            out.append(hours * 3600)
    return sorted(set(out), reverse=True) or [6 * 3600]


# Warn when upkeep drops below each of these (and once more when the base starts decaying)
UPKEEP_WARN_STAGES = _parse_warn_hours(os.getenv("UPKEEP_WARN_HOURS", "24,6,1"))


def upkeep_level(secs: Optional[float], stages: List[float] = None) -> int:
    """0 = fine, 1.. = number of warning thresholds passed, len(stages)+1 = decaying."""
    stages = UPKEEP_WARN_STAGES if stages is None else stages
    if secs is None:
        return 0
    if secs <= 0:
        return len(stages) + 1
    return sum(1 for t in stages if secs < t)


REARM_MARGIN_SECS = 15 * 60


def next_upkeep_level(previous: int, secs: Optional[float], stages: List[float] = None) -> tuple:
    """
    -> (level to store, warn now?). Warns once per threshold crossed. Topping the TC up
    re-arms the warnings, but only once upkeep is clearly (15 min) above a threshold, so a
    timer jittering around it doesn't warn every poll.
    """
    stages = UPKEEP_WARN_STAGES if stages is None else stages
    level = upkeep_level(secs, stages)
    if level > previous:
        return level, True
    if level < previous:
        rearmed = upkeep_level((secs or 0) - REARM_MARGIN_SECS, stages) if secs and secs > 0 else level
        return max(level, min(previous, rearmed)), False
    return level, False


def item_name(item_id: int) -> str:
    name = translate_id_to_stack(item_id)
    return name if name and name != "Not Found" else f"Item {item_id}"


async def read_storage(socket, entity_id: int) -> dict:
    """
    Returns {"items": {name: qty}, "capacity": int, "used_slots": int,
             "is_tc": bool, "upkeep_secs": float | None}
    Raises RuntimeError on Rust+ errors.
    """
    result = await socket.get_entity_info(int(entity_id))
    if isinstance(result, RustError):
        raise RuntimeError(result.reason)
    if result.type not in (3, 0):  # 3 = StorageMonitor
        raise RuntimeError("that entity is not a Storage Monitor")

    items: Dict[str, int] = {}
    by_id: Dict[int, int] = {}
    for it in result.items:
        name = item_name(it.item_id) + (" (BP)" if it.item_is_blueprint else "")
        items[name] = items.get(name, 0) + int(it.quantity)
        if not it.item_is_blueprint:
            by_id[int(it.item_id)] = by_id.get(int(it.item_id), 0) + int(it.quantity)

    upkeep = None
    if result.has_protection or result.protection_expiry:
        upkeep = max(0.0, result.protection_expiry - time.time()) if result.protection_expiry else 0.0

    return {
        "items": items,
        "by_id": by_id,
        "capacity": result.capacity,
        "used_slots": len(result.items),
        "is_tc": bool(result.has_protection or result.protection_expiry),
        "upkeep_secs": upkeep,
    }


def check_stock_alerts(alerts: Dict[str, dict], by_id: Dict[int, int]) -> List[Tuple[str, int, int]]:
    """
    alerts: {"<item id>": {"name": "Sulfur", "below": 5000, "low": bool}} (updated in place).
    Returns (name, quantity, threshold) for items that just dropped below their threshold.
    Warns once; going back to the threshold or above re-arms.
    """
    fired = []
    for iid, a in alerts.items():
        qty = by_id.get(int(iid), 0)
        if qty < a["below"]:
            if not a.get("low"):
                a["low"] = True
                fired.append((a["name"], qty, a["below"]))
        elif a.get("low"):
            a["low"] = False
    return fired


def diff_items(old: Dict[str, int], new: Dict[str, int]) -> List[str]:
    changes = []
    for name in sorted(set(old) | set(new)):
        delta = new.get(name, 0) - old.get(name, 0)
        if delta:
            changes.append(f"{'+' if delta > 0 else ''}{delta} {name}")
    return changes


def fmt_upkeep(secs: Optional[float]) -> str:
    if secs is None:
        return "n/a"
    if secs <= 0:
        return "**DECAYING** (no upkeep)"
    h, m = int(secs // 3600), int((secs % 3600) // 60)
    return f"{h // 24}d {h % 24}h {m}m" if h >= 24 else f"{h}h {m}m"


def format_storage_embed(name: str, entity_id: int, data: dict,
                         server_name: str = "") -> discord.Embed:
    title = f"{'Tool Cupboard' if data['is_tc'] else 'Storage'}: {name}"
    embed = discord.Embed(title=title, color=0xCE422B, timestamp=discord.utils.utcnow())
    items = data["items"]
    if not items:
        embed.description = "Empty"
    else:
        lines = [f"**{qty:,}x** {item}" for item, qty in sorted(items.items(), key=lambda kv: -kv[1])]
        text = "\n".join(lines)
        embed.description = text if len(text) <= 4000 else text[:3990] + "\n..."
    if data["is_tc"]:
        embed.add_field(name="Upkeep", value=fmt_upkeep(data["upkeep_secs"]), inline=True)
    embed.add_field(name="Slots", value=f"{data['used_slots']}/{data['capacity'] or '?'}", inline=True)
    embed.add_field(name="Entity", value=f"`{entity_id}`", inline=True)
    if server_name:
        embed.set_footer(text=server_name)
    return embed
