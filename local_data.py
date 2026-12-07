"""
local_data.py
────────────────────────────────────────────────────────────────────────────
Hand-editable game data in data/ (TOML files). These ALWAYS win over the
downloaded data in game_data.py, so when a Rust update changes a recipe or
price, edit the matching file and run `!reloaddata` (or restart the bot).

data/
  crafting/<category>.toml   recipes, research cost, recycle output per item
  prices/<category>.toml     vendor prices (vehicles, ...)
  info/blueprint_fragments.toml
  info/questions.toml

Crafting entry:
    ["Assault Rifle"]
    aliases = ["ak", "ak47"]
    workbench = 3                 # 0 = no workbench
    craft_time = "45 sec"
    craft = { "High Quality Metal" = 50, "Wood" = 200 }   # {} = not craftable
    research = 500                # Research Table scrap (omit = can't research)
    tech_tree = 500               # workbench tech tree scrap
    recycle = { "Wood" = 120, "Rifle Body" = "1 (60%)" } # numbers or text
    note = "free text shown under the item"

Price entry:
    ["Minicopter"]
    aliases = ["mini"]
    price = 750
    currency = "Scrap"
    vendor = "Air Wolf - Bandit Camp"
"""

import logging
import re
from pathlib import Path
from typing import Optional

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

log = logging.getLogger("LocalData")

# data/ next to where the bot runs (also works for the .exe build), else next to this file
DATA_DIR = Path("data").resolve() if Path("data").is_dir() else Path(__file__).resolve().parent / "data"

CRAFT_KEYS = {"aliases", "workbench", "craft_time", "craft", "research", "tech_tree", "recycle", "note"}
PRICE_KEYS = {"aliases", "price", "currency", "vendor", "note"}

crafting: dict = {}        # item name -> entry (+ "category")
prices: dict = {}          # item name -> entry (+ "category")
fragments: dict = {}
questions: dict = {}
errors: list = []
_alias_index: dict = {}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s).lower()).strip()


def _check_entry(path: Path, name: str, entry, allowed: set):
    if not isinstance(entry, dict):
        errors.append(f"{path.name}: `{name}` is not a table")
        return False
    unknown = set(entry) - allowed
    if unknown:
        errors.append(f"{path.name}: `{name}` has unknown key(s) {sorted(unknown)}")
    for key in ("craft", "recycle"):
        if key in entry and not isinstance(entry[key], dict):
            errors.append(f"{path.name}: `{name}`.{key} must be a table like {{ \"Wood\" = 100 }}")
            return False
    for key in ("workbench", "research", "tech_tree", "price"):
        if key in entry and not isinstance(entry[key], int):
            errors.append(f"{path.name}: `{name}`.{key} must be a whole number")
            return False
    if "aliases" in entry and not isinstance(entry["aliases"], list):
        errors.append(f"{path.name}: `{name}`.aliases must be a list")
        return False
    return True


def _load_dir(sub: str, allowed: set) -> dict:
    out = {}
    folder = DATA_DIR / sub
    for path in sorted(folder.glob("*.toml")) if folder.exists() else []:
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            errors.append(f"{sub}/{path.name}: {e}")
            continue
        for name, entry in data.items():
            if _check_entry(path, name, entry, allowed):
                if name in out:
                    errors.append(f"{sub}/{path.name}: `{name}` is also defined in {out[name]['category']}.toml")
                out[name] = {**entry, "category": path.stem}
    return out


def _load_file(rel: str) -> dict:
    path = DATA_DIR / rel
    if not path.exists():
        return {}
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        errors.append(f"{rel}: {e}")
        return {}


def reload() -> list:
    """(Re)load all files. Returns a list of problems found (empty = all good)."""
    global crafting, prices, fragments, questions, _alias_index
    errors.clear()
    crafting = _load_dir("crafting", CRAFT_KEYS)
    prices = _load_dir("prices", PRICE_KEYS)
    fragments = _load_file("info/blueprint_fragments.toml")
    questions = _load_file("info/questions.toml")

    idx = {}
    for table in (crafting, prices):
        for name, entry in table.items():
            idx.setdefault(_norm(name), name)
            for alias in entry.get("aliases", []):
                idx.setdefault(_norm(alias), name)
    _alias_index = idx
    for e in errors:
        log.warning("data/ problem: %s", e)
    log.info("Local data: %d crafting entries, %d prices", len(crafting), len(prices))
    return list(errors)


def resolve_name(query: str) -> Optional[str]:
    """Item name for an exact name/alias match in any local file."""
    return _alias_index.get(_norm(query))


def _find(table: dict, query: str) -> Optional[str]:
    q = _norm(query)
    if not q:
        return None
    name = _alias_index.get(q)
    if name in table:
        return name
    starts = [n for n in table if _norm(n).startswith(q)]
    if not starts:
        starts = [n for n in table if all(w in _norm(n) for w in q.split())]
    return min(starts, key=len) if starts else None


def find_crafting(query: str):
    name = _find(crafting, query)
    return (name, crafting[name]) if name else (None, None)


def find_price(query: str):
    name = _find(prices, query)
    return (name, prices[name]) if name else (None, None)


def items_in_category(category: str) -> list:
    return [(n, e) for n, e in crafting.items() if e["category"] == category]


# ── Formatting ────────────────────────────────────────────────────────────────

def _fmt_amounts(d: dict, bold=True) -> str:
    b = "**" if bold else ""
    return ", ".join(f"{b}{f'{v}x' if isinstance(v, int) else v} {k}{b}" for k, v in d.items())


def _workbench(entry) -> str:
    wb = entry.get("workbench", 0)
    return f"Workbench Level {wb}" if wb else "no workbench"


def fmt_craft(name: str, e: dict) -> str:
    if not e.get("craft"):
        return f"**{name}** can't be crafted." + (f"\n> {e['note']}" if e.get("note") else "")
    extra = [f"needs {_workbench(e)}"] if e.get("workbench") else []
    if e.get("craft_time"):
        extra.append(f"time {e['craft_time']}")
    out = [f"**Craft: {name}**", f"> {_fmt_amounts(e['craft'])}"]
    if extra:
        out.append("> " + " | ".join(extra))
    if e.get("note"):
        out.append(f"> _{e['note']}_")
    return "\n".join(out)


def fmt_research(name: str, e: dict) -> str:
    if "research" not in e and "tech_tree" not in e:
        return f"**{name}** can't be researched."
    out = [f"**Research: {name}**"]
    if "research" in e:
        out.append(f"> Research Table: **{e['research']} scrap**")
    if "tech_tree" in e:
        out.append(f"> Tech tree ({_workbench(e)}): **{e['tech_tree']} scrap**")
    return "\n".join(out)


def fmt_recycle(name: str, e: dict) -> str:
    if not e.get("recycle"):
        return f"**{name}** can't be recycled."
    return f"**Recycle: {name}**\n> Recycler: {_fmt_amounts(e['recycle'], bold=False)}"


def fmt_item(name: str, e: dict) -> str:
    out = [f"**{name}** _({e['category']})_"]
    if e.get("craft"):
        out.append(f"> Craft: {_fmt_amounts(e['craft'], bold=False)} ({_workbench(e)})")
    if "research" in e:
        out.append(f"> Research: {e['research']} scrap")
    if e.get("recycle"):
        out.append(f"> Recycle: {_fmt_amounts(e['recycle'], bold=False)}")
    if e.get("note"):
        out.append(f"> _{e['note']}_")
    return "\n".join(out)


def fmt_price(name: str, e: dict) -> str:
    out = [f"**{name}**", f"> Cost: **{e.get('price', '?')} {e.get('currency', 'Scrap')}**"]
    if e.get("vendor"):
        out.append(f"> Where: {e['vendor']}")
    if e.get("note"):
        out.append(f"> Note: {e['note']}")
    return "\n".join(out)


def fmt_price_list(category: Optional[str] = None) -> str:
    groups: dict = {}
    for name, e in prices.items():
        if category and e["category"] != category:
            continue
        groups.setdefault(e["category"], []).append(
            f"**{name}**: {e.get('price', '?')} {e.get('currency', 'Scrap')}"
            + (f" - {e['vendor']}" if e.get("vendor") else ""))
    if not groups:
        return "No prices in data/prices/."
    return "\n\n".join(f"**{cat.replace('_', ' ').title()}**\n" + "\n".join(lines)
                       for cat, lines in groups.items())


def fmt_fragments(kind: Optional[str] = None) -> str:
    kinds = [kind] if kind else list(fragments)
    out = []
    for k in kinds:
        data = fragments.get(k)
        if not data:
            continue
        lines = [f"**{data.get('name', k)}**"]
        for category, entries in data.get("sources", {}).items():
            lines.append(f"__{category.replace('_', ' ').title()}:__")
            lines += [f"- {x}" for x in entries]
        if data.get("notes"):
            lines.append("__Notes:__")
            lines += [f"- {x}" for x in data["notes"]]
        out.append("\n".join(lines))
    return "\n\n".join(out) if out else "No fragment info in data/info/blueprint_fragments.toml."


def answer_question(query: str) -> Optional[str]:
    q = _norm(query)
    for entry in questions.values():
        keywords = [_norm(k) for k in entry.get("keywords", [])]
        if keywords and all(k in q for k in keywords):
            return entry.get("answer")
    return None


reload()
