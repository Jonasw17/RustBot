"""
vending.py
────────────────────────────────────────────────────────────────────────────
Vending machine search and price alerts, from the sell orders on the
vending machine map markers.

  !vend <item>                      who sells it (cheapest first) and who buys it
  !vend watch <item> [max scrap]    DM me when a shop starts selling it
                                    (optionally only at <= max scrap per item)
  !vend unwatch <item|all>
  !vend watches

Rust+ sell order fields: `quantity` items are sold per trade for `cost_per_item`
of the currency (despite the name, that is the price of one trade), and
`amount_in_stock` trades are left.

vend_watches.json schema:
{"<discord_id>": {"<server_key>": {"<item id>": {"name": "Assault Rifle", "max": 300 | null}}}}
"""

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

import game_data
from grid_coordinates import describe_position
from rust_events import VENDING_MACHINE
from storage_monitor import item_name as _rustplus_item_name

log = logging.getLogger("Vending")

STORE_FILE = Path("vend_watches.json")
SCRAP_ID = -932201673
MAX_WATCHES = 20
SHOW_SELLERS = 8
SHOW_BUYERS = 4
REALERT_SECS = 3600   # same offer disappearing and coming back (restock) alerts at most once an hour


def item_label(item_id: int, blueprint: bool = False) -> str:
    name = game_data.item_name(item_id)
    if name.startswith("item "):  # not in the downloaded data
        name = _rustplus_item_name(item_id)
    return name + (" (BP)" if blueprint else "")


@dataclass(frozen=True)
class Offer:
    shop_id: int
    shop: str
    x: float
    y: float
    item_id: int
    item_bp: bool
    quantity: int
    currency_id: int
    currency_bp: bool
    cost: int
    stock: int

    @property
    def unit_price(self) -> float:
        return self.cost / max(1, self.quantity)

    @property
    def key(self) -> tuple:
        """Identifies the offer; stock is left out so a sale doesn't make it 'new'."""
        return (self.shop_id, self.item_id, self.item_bp, self.quantity,
                self.currency_id, self.currency_bp, self.cost)

    def price_text(self) -> str:
        text = f"{self.quantity}x for {self.cost} {item_label(self.currency_id, self.currency_bp)}"
        if self.quantity > 1:
            text += f" ({self.unit_price:.3g} each)"
        return text

    def where(self, map_size: int) -> str:
        return f"{describe_position(self.x, self.y, map_size)} \"{self.shop}\""


def offers(markers) -> List[Offer]:
    """All in-stock sell orders on the map."""
    out = []
    for m in markers or []:
        if m.type != VENDING_MACHINE:
            continue
        shop = (getattr(m, "name", "") or "").strip() or "Shop"
        for o in getattr(m, "sell_orders", None) or []:
            if o.amount_in_stock <= 0:
                continue
            out.append(Offer(int(m.id), shop, float(m.x), float(m.y), int(o.item_id),
                             bool(o.item_is_blueprint), int(o.quantity), int(o.currency_id),
                             bool(o.currency_is_blueprint), int(o.cost_per_item), int(o.amount_in_stock)))
    return out


def resolve_item(query: str, prefer: Optional[set] = None) -> Optional[int]:
    """Item id for a name or nickname. Partial names prefer items in `prefer` (e.g. on sale now)."""
    iid = game_data.exact_item(query)
    if iid is None and prefer:
        iid = game_data.find_item(query, within={str(i): True for i in prefer})
    if iid is None:
        iid = game_data.find_item(query)
    return int(iid) if iid is not None else None


def watch_matches(offer: Offer, item_id: int, max_price: Optional[float]) -> bool:
    if offer.item_id != item_id or offer.item_bp:
        return False
    if max_price is None:
        return True
    return offer.currency_id == SCRAP_ID and not offer.currency_bp and offer.unit_price <= max_price


# ── Watch store ───────────────────────────────────────────────────────────────

class VendWatchStore:
    def __init__(self, path: Path = STORE_FILE):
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
            tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception as e:
            log.error("Could not save vending watches: %s", e)

    def list(self, uid: str, skey: str) -> Dict[str, dict]:
        return self._data.get(str(uid), {}).get(skey, {})

    def add(self, uid: str, skey: str, item_id: int, name: str, max_price: Optional[int]) -> Tuple[bool, str]:
        watches = self._data.setdefault(str(uid), {}).setdefault(skey, {})
        if str(item_id) not in watches and len(watches) >= MAX_WATCHES:
            return False, f"You already watch {MAX_WATCHES} items on this server. `!vend unwatch <item>` first."
        watches[str(item_id)] = {"name": name, "max": max_price}
        self._save()
        return True, ""

    def remove(self, uid: str, skey: str, item_id: Optional[int] = None) -> List[str]:
        """Remove one watch (or all with item_id=None). Returns the removed names."""
        watches = self._data.get(str(uid), {}).get(skey, {})
        keys = list(watches) if item_id is None else [k for k in watches if k == str(item_id)]
        removed = [watches.pop(k)["name"] for k in keys]
        if removed:
            self._save()
        return removed

    def watches_on(self, skey: str) -> Iterator[Tuple[str, int, dict]]:
        for uid, servers in self._data.items():
            for iid, watch in servers.get(skey, {}).items():
                yield uid, int(iid), watch

    def move_server(self, uid: str, old_key: str, new_key: str):
        servers = self._data.get(str(uid), {})
        if old_key in servers:
            servers.setdefault(new_key, {}).update(servers.pop(old_key))
            self._save()


# ── Alerts ────────────────────────────────────────────────────────────────────

class VendTracker:
    """Remembers which matching offers each watch has seen, to announce new ones."""

    def __init__(self):
        self._seen: Dict[tuple, set] = {}       # (uid, skey, item id) -> offer keys
        self._alerted: Dict[tuple, float] = {}  # (uid, offer key) -> time

    def update(self, skey: str, markers, map_size: int, store: VendWatchStore,
               server_name: str = "") -> List[Tuple[str, str]]:
        """Returns (discord_id, message) for offers that appeared since the last poll."""
        current = offers(markers)
        now = time.time()
        alerts = []
        for uid, iid, watch in list(store.watches_on(skey)):
            found = [o for o in current if watch_matches(o, iid, watch.get("max"))]
            key = (uid, skey, iid)
            previous = self._seen.get(key)
            self._seen[key] = {o.key for o in found}
            if previous is None:
                continue  # first look after start-up / adding the watch: nothing is "new"
            new = []
            for o in found:
                if o.key in previous or now - self._alerted.get((uid, o.key), 0) < REALERT_SECS:
                    continue
                self._alerted[(uid, o.key)] = now
                new.append(o)
            if new:
                new.sort(key=lambda o: o.unit_price)
                lines = [f"> {o.price_text()} at {o.where(map_size)} ({o.stock} in stock)" for o in new[:5]]
                if len(new) > 5:
                    lines.append(f"> ...and {len(new) - 5} more (`!vend {watch['name']}`)")
                suffix = f" _({server_name})_" if server_name else ""
                alerts.append((uid, f"[Vending] **{watch['name']}** is for sale:{suffix}\n" + "\n".join(lines)))
        for k, ts in list(self._alerted.items()):
            if now - ts > REALERT_SECS:
                del self._alerted[k]
        return alerts


vend_store = VendWatchStore()
vend_tracker = VendTracker()


# ── Command ───────────────────────────────────────────────────────────────────

WRITE_SUBCOMMANDS = {"watch", "alert", "add", "unwatch", "remove", "rm"}
USAGE = ("Usage: `!vend <item>` - `!vend watch <item> [max scrap each]` - "
         "`!vend unwatch <item|all>` - `!vend watches`")


def _split_max(text: str) -> Tuple[str, Optional[int]]:
    """'hqm 10' -> ('hqm', 10). A trailing number that is part of the name is kept."""
    if game_data.exact_item(text) is not None:
        return text, None
    m = re.fullmatch(r"(.+?)\s+(?:<=?\s*)?(\d+)\s*(?:scrap)?", text.strip(), re.IGNORECASE)
    if m and resolve_item(m.group(1)) is not None:
        return m.group(1), int(m.group(2))
    return text, None


def cmd_vend(args: str, markers, map_size: int, skey: str, server_name: str, discord_id: str) -> str:
    args = args.strip()
    if not args:
        return USAGE
    sub, _, rest = args.partition(" ")
    sub, rest = sub.lower(), rest.strip()

    if not game_data.is_loaded():
        return "Item data isn't loaded yet - try again in a minute."

    if sub in ("watches", "list"):
        return _list_watches(discord_id, skey, server_name)

    if sub in ("unwatch", "remove", "rm"):
        if not rest:
            return "Usage: `!vend unwatch <item|all>`"
        if rest.lower() == "all":
            removed = vend_store.remove(discord_id, skey)
            return f"Removed {len(removed)} vending watch(es)." if removed else "You have no vending watches here."
        watches = vend_store.list(discord_id, skey)
        iid = next((int(k) for k, w in watches.items() if w["name"].lower() == rest.lower()), None)
        if iid is None:
            iid = resolve_item(rest, prefer={int(k) for k in watches})
        removed = vend_store.remove(discord_id, skey, iid) if iid is not None else []
        return f"Stopped watching **{removed[0]}**." if removed else f"You don't watch `{rest}`. See `!vend watches`."

    current = offers(markers)

    if sub in ("watch", "alert", "add"):
        if not rest:
            return "Usage: `!vend watch <item> [max scrap each]` e.g. `!vend watch hqm 10`"
        query, max_price = _split_max(rest)
        iid = resolve_item(query, prefer={o.item_id for o in current})
        if iid is None:
            return f"No item called `{query}`."
        name = item_label(iid)
        ok, err = vend_store.add(discord_id, skey, iid, name, max_price)
        if not ok:
            return err
        cond = f" at **{max_price} scrap** each or less" if max_price is not None else ""
        now = sorted((o for o in current if watch_matches(o, iid, max_price)), key=lambda o: o.unit_price)
        text = f"Watching **{name}**{cond} on **{server_name}** - I'll DM you when a shop starts selling it."
        if now:
            text += "\nFor sale right now:\n" + "\n".join(
                f"> {o.price_text()} at {o.where(map_size)}" for o in now[:5])
        return text

    return _search(args, current, map_size, server_name)


def _search(query: str, current: List[Offer], map_size: int, server_name: str) -> str:
    iid = resolve_item(query, prefer={o.item_id for o in current} | {o.currency_id for o in current})
    if iid is None:
        return f"No item called `{query}`. {USAGE}"
    name = item_label(iid)
    sellers = sorted((o for o in current if o.item_id == iid),
                     key=lambda o: (o.item_bp, o.currency_id != SCRAP_ID, o.currency_id, o.unit_price))
    buyers = [o for o in current if o.currency_id == iid and not o.currency_bp]
    if not sellers and not buyers:
        return f"No vending machine sells or buys **{name}** on **{server_name}** right now."
    out = [f"**Vending: {name}** - {server_name}"]
    if sellers:
        out.append(f"__Selling ({len(sellers)}):__")
        out += [f"> {('BP ' if o.item_bp else '')}{o.price_text()} - {o.where(map_size)} ({o.stock} left)"
                for o in sellers[:SHOW_SELLERS]]
        if len(sellers) > SHOW_SELLERS:
            out.append(f"> ...and {len(sellers) - SHOW_SELLERS} more")
    if buyers:
        out.append(f"__Buying - pays for {name} ({len(buyers)}):__")
        out += [f"> {o.quantity}x {item_label(o.item_id, o.item_bp)} for {o.cost} {name} - {o.where(map_size)}"
                for o in buyers[:SHOW_BUYERS]]
        if len(buyers) > SHOW_BUYERS:
            out.append(f"> ...and {len(buyers) - SHOW_BUYERS} more")
    return "\n".join(out)


def _list_watches(discord_id: str, skey: str, server_name: str) -> str:
    watches = vend_store.list(discord_id, skey)
    if not watches:
        return f"No vending watches on **{server_name}**. Add one with `!vend watch <item> [max scrap each]`."
    lines = [f"> **{w['name']}**" + (f" (<= {w['max']} scrap each)" if w.get("max") is not None else "")
             for w in watches.values()]
    return f"**Vending watches - {server_name}**\n" + "\n".join(lines)
