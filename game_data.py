"""
game_data.py
────────────────────────────────────────────────────────────────────────────
Item / crafting / research / recycle / decay / upkeep / CCTV data.

Lookup order: the hand-editable files in data/ (local_data.py) first, then
the downloaded data below for everything not listed there.

Instead of a hand-written table (which goes stale every monthly Rust update),
the data is downloaded from the community-maintained rustplusplus project
(GPL-3, data originally from rustlabs.com) and cached in game_data/.
It is refreshed every GAME_DATA_MAX_AGE_DAYS.

Point GAME_DATA_URL at another copy (e.g. your own fork) if you want to
maintain the data yourself.
"""

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Optional

import aiohttp

import local_data

log = logging.getLogger("GameData")

BASE_URL = os.getenv(
    "GAME_DATA_URL",
    "https://raw.githubusercontent.com/alexemanuelol/rustplusplus/master/src/staticFiles",
).rstrip("/")
CACHE_DIR = Path("game_data")
MAX_AGE = float(os.getenv("GAME_DATA_MAX_AGE_DAYS", "7")) * 86400
FILES = {
    "items": "items.json",
    "craft": "rustlabsCraftData.json",
    "research": "rustlabsResearchData.json",
    "recycle": "rustlabsRecycleData.json",
    "decay": "rustlabsDecayData.json",
    "upkeep": "rustlabsUpkeepData.json",
    "cctv": "cctv.json",
}
SOURCE_NOTE = "data: rustlabs via rustplusplus"

# Common nicknames -> official item names
ALIASES = {
    "ak": "Assault Rifle", "ak47": "Assault Rifle", "ak-47": "Assault Rifle",
    "lr": "LR-300 Assault Rifle", "lr300": "LR-300 Assault Rifle", "lr-300": "LR-300 Assault Rifle",
    "mp5": "MP5A4", "tommy": "Thompson", "sar": "Semi-Automatic Rifle", "semi": "Semi-Automatic Rifle",
    "bolt": "Bolt Action Rifle", "l96": "L96 Rifle", "m2": "M249", "m249": "M249", "m39": "M39 Rifle",
    "pump": "Pump Shotgun", "spas": "Spas-12 Shotgun", "dbs": "Double Barrel Shotgun",
    "db": "Double Barrel Shotgun", "eoka": "Eoka Pistol", "p2": "Semi-Automatic Pistol",
    "p250": "Semi-Automatic Pistol", "python": "Python Revolver", "rl": "Rocket Launcher",
    "c4": "Timed Explosive Charge", "satchel": "Satchel Charge", "beancan": "Beancan Grenade",
    "f1": "F1 Grenade", "rocket": "Rocket", "hv": "High Velocity Rocket", "incen": "Incendiary Rocket",
    "explo": "Explosive 5.56 Rifle Ammo", "hqm": "High Quality Metal", "frags": "Metal Fragments",
    "lowgrade": "Low Grade Fuel", "lgf": "Low Grade Fuel", "gp": "Gun Powder",
    "tc": "Tool Cupboard", "garage": "Garage Door", "sheet door": "Sheet Metal Door",
    "metal door": "Sheet Metal Door", "armored door": "Armored Door", "ladder hatch": "Ladder Hatch",
    "wb1": "Workbench Level 1", "wb2": "Workbench Level 2", "wb3": "Workbench Level 3",
    "t1": "Workbench Level 1", "t2": "Workbench Level 2", "t3": "Workbench Level 3",
    "mini": "Minicopter", "scrappy": "Scrap Transport Helicopter", "turret": "Auto Turret",
    "sam": "SAM Site", "hazzy": "Hazmat Suit", "metal facemask": "Metal Facemask",
    "mask": "Metal Facemask", "chestplate": "Metal Chest Plate", "roadsign": "Road Sign Jacket",
}

_data: dict = {}
_name_to_id: dict = {}
_loaded_at: float = 0.0


def is_loaded() -> bool:
    return bool(_data.get("items"))


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _index():
    global _name_to_id
    idx = {}
    for iid, item in _data.get("items", {}).items():
        idx.setdefault(_norm(item["name"]), iid)
        idx.setdefault(_norm(item["shortname"]), iid)
    _name_to_id = idx


def _load_from_cache() -> bool:
    global _loaded_at
    loaded = {}
    for key, fname in FILES.items():
        p = CACHE_DIR / fname
        if not p.exists():
            return False
        try:
            loaded[key] = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return False
    _data.clear()
    _data.update(loaded)
    _loaded_at = min((CACHE_DIR / f).stat().st_mtime for f in FILES.values())
    _index()
    return True


async def ensure_loaded(force: bool = False) -> bool:
    """Load from cache, downloading if missing or older than MAX_AGE."""
    cached = _load_from_cache()
    if cached and not force and time.time() - _loaded_at < MAX_AGE:
        log.info("Game data loaded from cache (%d items)", len(_data["items"]))
        return True
    try:
        CACHE_DIR.mkdir(exist_ok=True)
        timeout = aiohttp.ClientTimeout(total=60)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for fname in FILES.values():
                async with session.get(f"{BASE_URL}/{fname}") as resp:
                    resp.raise_for_status()
                    body = await resp.read()
                json.loads(body)  # validate before replacing the cache
                tmp = CACHE_DIR / (fname + ".tmp")
                tmp.write_bytes(body)
                os.replace(tmp, CACHE_DIR / fname)
        _load_from_cache()
        log.info("Game data downloaded (%d items)", len(_data["items"]))
        return True
    except Exception as e:
        log.warning("Game data download failed: %s%s", e, " - using cached copy" if cached else "")
        return cached


async def refresh_loop():
    while True:
        await asyncio.sleep(MAX_AGE)
        await ensure_loaded(force=True)


# ── Lookups ───────────────────────────────────────────────────────────────────

def exact_item(query: str) -> Optional[str]:
    """Item id for an exact name, shortname or nickname match (no prefix guessing)."""
    if not is_loaded() or not query:
        return None
    return _name_to_id.get(_norm(ALIASES.get(query.lower().strip(), query)))


def find_item(query: str, within: Optional[dict] = None) -> Optional[str]:
    """Resolve a user query to an item id. `within` restricts to ids in that dict."""
    if not is_loaded() or not query:
        return None
    q = _norm(ALIASES.get(query.lower().strip(), query))
    items = _data["items"]

    def ok(iid):
        return within is None or iid in within

    iid = _name_to_id.get(q)
    if iid and ok(iid):
        return iid
    candidates = [(iid, it["name"]) for iid, it in items.items()
                  if ok(iid) and (_norm(it["name"]).startswith(q) or _norm(it["shortname"]).startswith(q))]
    if not candidates:
        words = q.split()
        candidates = [(iid, it["name"]) for iid, it in items.items()
                      if ok(iid) and all(w in _norm(it["name"]) for w in words)]
    if not candidates:
        return None
    return min(candidates, key=lambda c: len(c[1]))[0]


def item_name(iid) -> str:
    item = _data.get("items", {}).get(str(iid))
    return item["name"] if item else f"item {iid}"


def _fmt_list(entries, qty_key="quantity") -> str:
    return ", ".join(f"**{e[qty_key]}x {item_name(e['id'])}**" for e in entries)


_CANNOT = {"craft": "can't be crafted (loot only?)", "research": "can't be researched",
           "recycle": "can't be recycled"}


def _not_found(kind: str, query: str) -> str:
    if not is_loaded():
        return "Game data isn't available right now (download failed). Try again later."
    if kind in _CANNOT and query:
        iid = find_item(query)
        if iid:
            return f"**{item_name(iid)}** {_CANNOT[kind]}."
    return f"No {kind} data for `{query}`."


def _local_entry(query: str):
    """Local data/ entry for this query, if the item is listed there."""
    name = local_data.resolve_name(query)
    if name and name in local_data.crafting:
        return name, local_data.crafting[name]
    if is_loaded():
        iid = find_item(query)
        if iid and item_name(iid) in local_data.crafting:
            return item_name(iid), local_data.crafting[item_name(iid)]
        return None, None
    return local_data.find_crafting(query)  # offline: fuzzy match local files


def craft(query: str) -> str:
    name, entry = _local_entry(query)
    if entry:
        return local_data.fmt_craft(name, entry)
    iid = find_item(query, _data.get("craft"))
    if not iid:
        return _not_found("craft", query)
    c = _data["craft"][iid]
    lines = [f"**Craft: {item_name(iid)}**", f"> {_fmt_list(c['ingredients'])}"]
    extra = []
    if c.get("workbench"):
        extra.append(f"needs {item_name(c['workbench'])}")
    if c.get("timeString"):
        extra.append(f"time {c['timeString']}")
    if extra:
        lines.append("> " + " | ".join(extra))
    return "\n".join(lines)


def research(query: str) -> str:
    name, entry = _local_entry(query)
    if entry:
        return local_data.fmt_research(name, entry)
    iid = find_item(query, _data.get("research"))
    if not iid:
        return _not_found("research", query)
    r = _data["research"][iid]
    lines = [f"**Research: {item_name(iid)}**",
             f"> Research Table: **{r['researchTable']} scrap**"]
    wb = r.get("workbench")
    if wb:
        lines.append(f"> Tech tree ({item_name(wb['type'])}): **{wb['scrap']} scrap** "
                     f"({wb['totalScrap']} total incl. path)")
    return "\n".join(lines)


def recycle(query: str) -> str:
    name, entry = _local_entry(query)
    if entry:
        return local_data.fmt_recycle(name, entry)
    iid = find_item(query, _data.get("recycle"))
    if not iid:
        return _not_found("recycle", query)
    r = _data["recycle"][iid]
    lines = [f"**Recycle: {item_name(iid)}**"]
    for method, label in (("recycler", "Recycler"), ("safe-zone-recycler", "Safe-zone recycler"),
                          ("shredder", "Shredder")):
        y = r.get(method, {}).get("yield") or []
        if not y:
            continue
        parts = []
        for e in y:
            chance = f" ({int(e['probability'] * 100)}%)" if e.get("probability", 1) < 1 else ""
            parts.append(f"{e['quantity']}x {item_name(e['id'])}{chance}")
        lines.append(f"> {label}: " + ", ".join(parts))
    return "\n".join(lines) if len(lines) > 1 else f"{item_name(iid)} can't be recycled."


def _named_lookup(section: dict, query: str):
    """Look up by display name in a {name: data} dict (building blocks, vehicles)."""
    q = _norm(ALIASES.get(query.lower().strip(), query))
    for name, v in section.items():
        if _norm(name) == q:
            return name, v
    matches = [(n, v) for n, v in section.items() if all(w in _norm(n) for w in q.split())]
    return min(matches, key=lambda m: len(m[0])) if matches else (None, None)


def decay(query: str) -> str:
    d = _data.get("decay", {})
    name, v = _named_lookup({**d.get("buildingBlocks", {}), **d.get("other", {})}, query)
    if not v:
        iid = find_item(query, d.get("items"))
        if iid:
            name, v = item_name(iid), d["items"][iid]
    if not v:
        return _not_found("decay", query)
    parts = []
    for key, label in (("decayString", "Decay"), ("decayOutsideString", "Outside"),
                       ("decayInsideString", "Inside"), ("decayUnderwaterString", "Underwater")):
        if v.get(key):
            parts.append(f"{label}: **{v[key]}**")
    if v.get("hpString"):
        parts.append(f"HP: {v['hpString']}")
    return f"**Decay: {name}**\n> " + " | ".join(parts)


def upkeep(query: str) -> str:
    u = _data.get("upkeep", {})
    name, v = _named_lookup(u.get("buildingBlocks", {}), query)
    if not v:
        iid = find_item(query, u.get("items"))
        if iid:
            name, v = item_name(iid), u["items"][iid]
    if not v:
        return _not_found("upkeep", query)
    return f"**Upkeep: {name}** (per day, depends on base size)\n> {_fmt_list(v)}"


def cctv(query: str) -> str:
    c = _data.get("cctv", {})
    if not query:
        return "Usage: `!cctv <monument>`\nAvailable: " + ", ".join(f"`{k}`" for k in sorted(c))
    name, v = _named_lookup(c, query)
    if not v:
        return _not_found("CCTV", query)
    codes = "\n".join(f"> `{code.replace(chr(92), '')}`" for code in v["codes"])
    dyn = "\n_Codes contain a random part (`*`) that changes every wipe._" if v.get("dynamic") else ""
    return f"**CCTV - {name}**\n{codes}{dyn}"


def item_summary(query: str) -> str:
    name, entry = _local_entry(query)
    if entry:
        return local_data.fmt_item(name, entry)
    iid = find_item(query)
    if not iid:
        return _not_found("item", query)
    out = [f"**{item_name(iid)}** (`{_data['items'][iid]['shortname']}`)"]
    desc = _data["items"][iid].get("description")
    if desc:
        out.append(f"_{desc}_")
    if iid in _data.get("craft", {}):
        out.append("> Craft: " + _fmt_list(_data["craft"][iid]["ingredients"]).replace("**", ""))
    if iid in _data.get("research", {}):
        out.append(f"> Research: {_data['research'][iid]['researchTable']} scrap")
    if iid in _data.get("recycle", {}):
        y = _data["recycle"][iid]["recycler"].get("yield") or []
        if y:
            out.append("> Recycle: " + ", ".join(f"{e['quantity']}x {item_name(e['id'])}" for e in y))
    return "\n".join(out)


def car_modules() -> str:
    local = local_data.items_in_category("vehicles")
    if local:
        lines = [f"**{n}**: " + ", ".join(f"{v}x {k}" for k, v in e.get("craft", {}).items())
                 + (f" (Workbench Level {e['workbench']})" if e.get("workbench") else "")
                 for n, e in local if e.get("craft")]
        return "**Car Modules (craft cost)**\n" + "\n".join(lines)
    if not is_loaded():
        return _not_found("car module", "")
    lines = []
    for iid, item in sorted(_data["items"].items(), key=lambda kv: kv[1]["name"]):
        if item["shortname"].startswith(("vehicle.1mod", "vehicle.2mod")) and iid in _data["craft"]:
            cost = ", ".join(f"{e['quantity']}x {item_name(e['id'])}" for e in _data["craft"][iid]["ingredients"])
            wb = _data["craft"][iid].get("workbench")
            lines.append(f"**{item['name']}**: {cost}" + (f" ({item_name(wb)})" if wb else ""))
    return "**Car Modules (craft cost)**\n" + "\n".join(lines)


def vehicle_decay() -> str:
    other = _data.get("decay", {}).get("other", {})
    if not other:
        return ""
    lines = []
    for name, v in sorted(other.items()):
        parts = [f"{lbl} {v[k]}" for k, lbl in (("decayOutsideString", "outside"),
                                                 ("decayInsideString", "inside"),
                                                 ("decayUnderwaterString", "underwater")) if v.get(k)]
        if parts:
            lines.append(f"> {name}: " + ", ".join(parts))
    return "**Vehicle decay**\n" + "\n".join(lines)
