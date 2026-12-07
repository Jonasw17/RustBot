"""
tools/export_game_data.py
────────────────────────────────────────────────────────────────────────────
Generate / extend the editable data/crafting/*.toml files from the
downloaded game data (rustlabs via rustplusplus).

    python tools/export_game_data.py                       # create missing category files
    python tools/export_game_data.py --add "Spas-12 Shotgun" --to weapons
    python tools/export_game_data.py --force                # regenerate ALL files (overwrites edits!)

Run from the project root. Edited files are never overwritten without --force.
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import game_data  # noqa: E402

CRAFTING_DIR = ROOT / "data" / "crafting"

CATEGORIES = {
    "weapons": [
        "Assault Rifle", "LR-300 Assault Rifle", "MP5A4", "Thompson", "Custom SMG", "Semi-Automatic Rifle",
        "Bolt Action Rifle", "L96 Rifle", "M39 Rifle", "M249", "HMLMG", "Pump Shotgun", "Spas-12 Shotgun",
        "Double Barrel Shotgun", "Waterpipe Shotgun", "Revolver", "Python Revolver", "Semi-Automatic Pistol",
        "Prototype 17", "Eoka Pistol", "Nailgun", "Crossbow", "Compound Bow", "Hunting Bow",
        "Rocket Launcher", "Multiple Grenade Launcher", "Minigun",
    ],
    "ammo": [
        "5.56 Rifle Ammo", "Explosive 5.56 Rifle Ammo", "HV 5.56 Rifle Ammo", "Incendiary 5.56 Rifle Ammo",
        "Pistol Bullet", "HV Pistol Ammo", "Incendiary Pistol Bullet", "12 Gauge Buckshot", "12 Gauge Slug",
        "Handmade Shell", "Wooden Arrow", "High Velocity Arrow", "Rocket", "High Velocity Rocket",
        "Incendiary Rocket", "40mm HE Grenade",
    ],
    "explosives": [
        "Timed Explosive Charge", "Satchel Charge", "Beancan Grenade", "F1 Grenade", "Explosives",
        "Gun Powder", "Low Grade Fuel",
    ],
    "building": [
        "Wooden Door", "Sheet Metal Door", "Armored Door", "Garage Door", "Sheet Metal Double Door",
        "Armored Double Door", "Ladder Hatch", "High External Stone Wall", "High External Wooden Wall",
        "High External Stone Gate", "Metal Window Bars", "Reinforced Glass Window",
        "Metal horizontal embrasure", "Tool Cupboard", "Code Lock", "Key Lock",
    ],
    "deployables": [
        "Workbench Level 1", "Workbench Level 2", "Workbench Level 3", "Research Table", "Repair Bench",
        "Mixing Table", "Furnace", "Large Furnace", "Small Oil Refinery", "Auto Turret", "SAM Site",
        "Flame Turret", "Shotgun Trap", "Wood Storage Box", "Large Wood Box", "Sleeping Bag", "Bed",
    ],
    "electrical": [
        "Smart Switch", "Smart Alarm", "Storage Monitor", "RF Broadcaster", "RF Receiver", "HBHF Sensor",
        "Large Solar Panel", "Wind Turbine", "Small Rechargeable Battery", "Medium Rechargeable Battery",
        "Large Rechargeable Battery", "Test Generator", "Switch", "Electrical Branch", "Splitter",
        "Root Combiner",
    ],
    "armor": [
        "Metal Facemask", "Metal Chest Plate", "Road Sign Jacket", "Road Sign Kilt", "Coffee Can Helmet",
        "Heavy Plate Helmet", "Heavy Plate Jacket", "Heavy Plate Pants", "Riot Helmet", "Hazmat Suit",
        "Wood Armor Helmet", "Wood Armor Pants",
    ],
    "tools": [
        "Salvaged Icepick", "Pickaxe", "Hatchet", "Salvaged Axe", "Jackhammer", "Chainsaw", "Hammer",
        "Binoculars", "Medical Syringe", "Large Medkit",
    ],
    "vehicles": [
        "Cockpit Vehicle Module", "Cockpit With Engine Vehicle Module", "Armored Cockpit Vehicle Module",
        "Engine Vehicle Module", "Storage Vehicle Module", "Fuel Tank Vehicle Module",
        "Passenger Vehicle Module", "Armored Passenger Vehicle Module", "Rear Seats Vehicle Module",
        "Flatbed Vehicle Module", "Large Flatbed Vehicle Module", "Camper Vehicle Module", "Taxi Vehicle Module",
    ],
}

HEADERS = {
    "weapons": "Weapons",
    "ammo": "Ammunition and rockets",
    "explosives": "Explosives and raw crafting resources",
    "building": "Doors, walls, windows, locks",
    "deployables": "Workbenches, furnaces, turrets, storage",
    "electrical": "Electrical and smart devices",
    "armor": "Armor and clothing",
    "tools": "Tools and medical",
    "vehicles": "Car modules (vehicle vendor prices are in data/prices/)",
}


def _q(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)  # JSON strings are valid TOML basic strings


def _inline(d: dict) -> str:
    return "{ " + ", ".join(f"{_q(k)} = {v if isinstance(v, int) else _q(v)}" for k, v in d.items()) + " }"


def build_entry(name: str) -> str:
    iid = game_data.find_item(name)
    if not iid or game_data.item_name(iid) != name:
        raise KeyError(f"'{name}' not found in game data (check spelling, e.g. !item {name})")
    data = game_data._data
    aliases = sorted({a for a, target in game_data.ALIASES.items() if target == name})

    lines = [f"[{_q(name)}]"]
    if aliases:
        lines.append(f"aliases = [{', '.join(_q(a) for a in aliases)}]")

    craft = data["craft"].get(iid)
    if craft:
        wb = craft.get("workbench")
        level = 0
        if wb:
            wb_name = game_data.item_name(wb)
            level = int(wb_name[-1]) if wb_name.startswith("Workbench Level") else 0
        lines.append(f"workbench = {level}")
        if craft.get("timeString"):
            lines.append(f"craft_time = {_q(craft['timeString'].strip())}")
        lines.append("craft = " + _inline({game_data.item_name(i["id"]): int(i["quantity"])
                                           for i in craft["ingredients"]}))
    else:
        lines.append("craft = {}   # not craftable")

    research = data["research"].get(iid)
    if research:
        lines.append(f"research = {int(research['researchTable'])}")
        if research.get("workbench"):
            lines.append(f"tech_tree = {int(research['workbench']['scrap'])}")

    rec = (data["recycle"].get(iid) or {}).get("recycler", {}).get("yield") or []
    if rec:
        out = {}
        for y in rec:
            label = game_data.item_name(y["id"])
            p = y.get("probability", 1)
            out[label] = int(y["quantity"]) if p >= 1 else f"{y['quantity']} ({int(round(p * 100))}%)"
        lines.append("recycle = " + _inline(out))
    return "\n".join(lines) + "\n"


def write_category(cat: str, force: bool) -> None:
    path = CRAFTING_DIR / f"{cat}.toml"
    if path.exists() and not force:
        print(f"skip {path.relative_to(ROOT)} (exists; use --force to regenerate)")
        return
    parts = [
        f"# {HEADERS.get(cat, cat.title())}\n"
        "# Edit these values when a Rust update changes them, then run !reloaddata.\n"
        "# Keys: aliases, workbench (0-3), craft_time, craft, research, tech_tree, recycle, note\n"
        "# Initial values exported from rustlabs data (via rustplusplus).\n"
    ]
    for name in CATEGORIES[cat]:
        try:
            parts.append(build_entry(name))
        except KeyError as e:
            print("  warning:", e)
    path.write_text("\n".join(parts), encoding="utf-8")
    print(f"wrote {path.relative_to(ROOT)} ({len(parts) - 1} items)")


def add_item(name: str, cat: str) -> None:
    path = CRAFTING_DIR / f"{cat}.toml"
    existing = path.read_text(encoding="utf-8") if path.exists() else f"# {cat.title()}\n"
    if f"[{_q(name)}]" in existing:
        print(f"'{name}' is already in {path.name}")
        return
    path.write_text(existing.rstrip("\n") + "\n\n" + build_entry(name), encoding="utf-8")
    print(f"added '{name}' to {path.relative_to(ROOT)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--force", action="store_true", help="overwrite existing category files")
    ap.add_argument("--add", metavar="ITEM", help="append one item (exact in-game name)")
    ap.add_argument("--to", metavar="CATEGORY", help="category file for --add (e.g. weapons)")
    args = ap.parse_args()

    import os
    os.chdir(ROOT)  # game_data caches in ./game_data
    if not asyncio.run(game_data.ensure_loaded()):
        sys.exit("Could not load game data (no internet and no cache).")
    CRAFTING_DIR.mkdir(parents=True, exist_ok=True)

    if args.add:
        if not args.to:
            sys.exit("--add needs --to <category>")
        add_item(args.add, args.to)
        return
    for cat in CATEGORIES:
        write_category(cat, args.force)


if __name__ == "__main__":
    main()
