"""
devices.py
────────────────────────────────────────────────────────────────────────────
Paired smart devices (Smart Switch, Smart Alarm, Storage Monitor) per user
and per server.

Devices are added automatically when you pair them in-game (look at the
device with a wire tool / hold E -> Pair), or manually with !addswitch,
!addalarm and !addsm.

devices.json schema:
{
  "<discord_id>": {
    "<server_key>": {
      "<name lower>": {"name": "Main Gate", "entity_id": 123, "type": "switch",
                       "added": 1767225600, "last_items": [...]}
    }
  }
}

Old switches.json / storage_monitors.json / alarms.json files are migrated
on first start.
"""

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Dict, List, Optional

log = logging.getLogger("Devices")

DEVICES_FILE = Path("devices.json")
DEVICE_TYPES = ("switch", "alarm", "storage")
TYPE_LABELS = {"switch": "Smart Switch", "alarm": "Smart Alarm", "storage": "Storage Monitor",
               "unknown": "Device"}


def _clean_name(name: str) -> str:
    name = re.sub(r"\s+", "_", (name or "").strip())
    return re.sub(r"[^\w\-]", "", name)[:32]


class DeviceStore:
    def __init__(self, path: Path = DEVICES_FILE):
        self.path = path
        self._data: Dict = self._load()

    # ── persistence ───────────────────────────────────────────────────────────
    def _load(self) -> dict:
        if self.path.exists():
            try:
                return json.loads(self.path.read_text(encoding="utf-8"))
            except Exception as e:
                log.warning("Could not load %s: %s", self.path, e)
                return {}
        data: dict = {}
        self._migrate_legacy(data)
        return data

    def _save(self):
        try:
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception as e:
            log.error("Could not save devices: %s", e)

    def _migrate_legacy(self, data: dict):
        """Import devices from the old per-feature JSON files."""
        migrated = 0

        def put(uid, server_key, name, entity_id, dtype, extra=None):
            nonlocal migrated
            rec = {"name": name, "entity_id": int(entity_id), "type": dtype, "added": int(time.time())}
            rec.update(extra or {})
            data.setdefault(str(uid), {}).setdefault(server_key, {})[name.lower()] = rec
            migrated += 1

        # switches.json: {"<uid>_<ip:port>_<name>": entity_id}
        try:
            p = Path("switches.json")
            if p.exists():
                for k, v in json.loads(p.read_text()).items():
                    parts = k.split("_", 2)
                    if len(parts) == 3:
                        put(parts[0], parts[1], parts[2], v, "switch")
        except Exception as e:
            log.warning("switches.json migration failed: %s", e)

        # storage_monitors.json: {"<uid>_<ip:port>_<name>": {...}}
        try:
            p = Path("storage_monitors.json")
            if p.exists():
                for v in json.loads(p.read_text()).values():
                    put(v["discord_id"], v["server_key"], v["name"], v["entity_id"], "storage")
        except Exception as e:
            log.warning("storage_monitors.json migration failed: %s", e)

        # alarms.json: {"<name>": {"entity_id", "server", "owner"}}
        try:
            p = Path("alarms.json")
            if p.exists():
                for v in json.loads(p.read_text()).values():
                    skey = v["server"]
                    existing = data.get(str(v["owner"]), {}).get(skey, {})
                    name = "alarm" if "alarm" not in existing else f"alarm{len(existing) + 1}"
                    put(v["owner"], skey, name, v["entity_id"], "alarm")
        except Exception as e:
            log.warning("alarms.json migration failed: %s", e)

        if migrated:
            log.info("Migrated %d device(s) from legacy files into %s", migrated, self.path)
            self._data = data
            self._save()

    # ── queries ───────────────────────────────────────────────────────────────
    def _server(self, discord_id: str, server_key: str, create=False) -> dict:
        if create:
            return self._data.setdefault(str(discord_id), {}).setdefault(server_key, {})
        return self._data.get(str(discord_id), {}).get(server_key, {})

    def list(self, discord_id: str, server_key: Optional[str] = None,
             dtype: Optional[str] = None) -> List[dict]:
        out = []
        for skey, devices in self._data.get(str(discord_id), {}).items():
            if server_key and skey != server_key:
                continue
            for rec in devices.values():
                if dtype and rec["type"] != dtype:
                    continue
                out.append({**rec, "server_key": skey})
        return sorted(out, key=lambda r: (r["type"], r["name"].lower()))

    def get(self, discord_id: str, server_key: str, name: str,
            dtype: Optional[str] = None) -> Optional[dict]:
        """Find by exact name, entity id, or unique name prefix."""
        devices = self._server(discord_id, server_key)
        name_l = (name or "").strip().lower()
        candidates = [d for d in devices.values() if not dtype or d["type"] == dtype]
        for d in candidates:
            if d["name"].lower() == name_l or str(d["entity_id"]) == name_l:
                return d
        prefix = [d for d in candidates if d["name"].lower().startswith(name_l)]
        return prefix[0] if len(prefix) == 1 else None

    def find_by_entity(self, discord_id: str, server_key: str, entity_id: int) -> Optional[dict]:
        for d in self._server(discord_id, server_key).values():
            if int(d["entity_id"]) == int(entity_id):
                return d
        return None

    def all_of_type(self, dtype: str):
        """Yield (discord_id, server_key, record) for every device of a type."""
        for uid, servers in self._data.items():
            for skey, devices in servers.items():
                for rec in devices.values():
                    if rec["type"] == dtype:
                        yield uid, skey, rec

    # ── mutations ─────────────────────────────────────────────────────────────
    def add(self, discord_id: str, server_key: str, name: str, entity_id: int,
            dtype: str) -> tuple[bool, str, Optional[dict]]:
        name = _clean_name(name)
        if not name:
            return False, "Device name can only contain letters, numbers, `_` and `-`.", None
        devices = self._server(discord_id, server_key, create=True)

        existing = self.find_by_entity(discord_id, server_key, entity_id)
        if existing and existing["name"].lower() != name.lower():
            del devices[existing["name"].lower()]
        if name.lower() in devices and int(devices[name.lower()]["entity_id"]) != int(entity_id):
            return False, f"A device called `{name}` already exists on this server.", None

        rec = {"name": name, "entity_id": int(entity_id), "type": dtype, "added": int(time.time())}
        if existing:
            rec = {**existing, **rec, "added": existing.get("added", rec["added"])}
        devices[name.lower()] = rec
        self._save()
        return True, f"{TYPE_LABELS.get(dtype, 'Device')} **{name}** saved (entity `{entity_id}`).", rec

    def auto_name(self, discord_id: str, server_key: str, dtype: str, hint: str = "") -> str:
        """Pick a free name for an auto-paired device."""
        base = _clean_name(hint) or dtype
        devices = self._server(discord_id, server_key)
        if base.lower() not in devices:
            return base
        i = 2
        while f"{base}{i}".lower() in devices:
            i += 1
        return f"{base}{i}"

    def remove(self, discord_id: str, server_key: str, name: str,
               dtype: Optional[str] = None) -> tuple[bool, str]:
        dev = self.get(discord_id, server_key, name, dtype)
        if not dev:
            return False, f"No {TYPE_LABELS.get(dtype, 'device').lower()} called `{name}` on this server."
        del self._server(discord_id, server_key)[dev["name"].lower()]
        self._save()
        return True, f"Removed {TYPE_LABELS.get(dev['type'], 'device').lower()} **{dev['name']}**."

    def rename(self, discord_id: str, server_key: str, old: str, new: str) -> tuple[bool, str]:
        dev = self.get(discord_id, server_key, old)
        if not dev:
            return False, f"No device called `{old}` on this server."
        new_clean = _clean_name(new)
        devices = self._server(discord_id, server_key)
        if not new_clean:
            return False, "Invalid name."
        if new_clean.lower() in devices and new_clean.lower() != dev["name"].lower():
            return False, f"`{new_clean}` is already used."
        del devices[dev["name"].lower()]
        dev["name"] = new_clean
        devices[new_clean.lower()] = dev
        self._save()
        return True, f"Renamed to **{new_clean}**."

    def update(self, discord_id: str, server_key: str, name: str, **fields):
        dev = self._server(discord_id, server_key).get(name.lower())
        if dev:
            dev.update(fields)
            self._save()

    def clear_server(self, server_key: str) -> Dict[str, List[str]]:
        """Forget every user's devices on a server (after a wipe). Returns {discord_id: [names]}."""
        removed = {}
        for uid, servers in self._data.items():
            devices = servers.pop(server_key, None)
            if devices:
                removed[uid] = sorted(d["name"] for d in devices.values())
        if removed:
            self._save()
        return removed

    def move_server(self, discord_id: str, old_key: str, new_key: str):
        """Called when a legacy ip:port server is upgraded to a relay key."""
        servers = self._data.get(str(discord_id), {})
        if old_key in servers:
            servers.setdefault(new_key, {}).update(servers.pop(old_key))
            self._save()


device_store = DeviceStore()
