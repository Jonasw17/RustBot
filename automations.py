"""
automations.py
────────────────────────────────────────────────────────────────────────────
Smart Switch automations triggered by your Smart Alarms (raid defence):
turn turrets / SAM sites / lights on the moment an alarm goes off.

  !auto <switch> on|off [alarm <in-game alarm name>] [for 30m]
  !auto <switch> clear
  !auto                list your rules
  !auto test           run your rules now (ignores the alarm filter)

Rules live on the switch in devices.json: "on_alarm": {"state": true,
"alarm": "front" | null, "revert": 1800 | null}.

The alarm push carries the alarm's in-game name (not its entity id), so an
alarm filter matches when that name contains the given text.

Door state can't be read through Rust+ (only switches, alarms and storage
monitors can be paired), so doors are not handled here.
"""

import asyncio
import logging
from typing import Awaitable, Callable, Dict, List, Optional

from rustplus import RustError

from devices import device_store
from timers import parse_duration, fmt_duration

log = logging.getLogger("Automations")

CONFIRM_DELAY = 0.7   # seconds before reading the switch back


class AutomationRunner:
    def __init__(self):
        self._get_socket: Optional[Callable[[str, str], Awaitable]] = None
        self._report: Optional[Callable[[str, str], Awaitable]] = None
        self._reverts: Dict[tuple, asyncio.Task] = {}

    def configure(self, get_socket, report):
        """get_socket(uid, server_key) -> socket or None; report(uid, text) sends a message."""
        self._get_socket, self._report = get_socket, report

    @staticmethod
    def rules(uid: str, skey: str) -> List[dict]:
        return [d for d in device_store.list(uid, skey, "switch") if d.get("on_alarm")]

    async def _apply(self, socket, changes: List[tuple]) -> List[tuple]:
        """changes: [(device, state)]. Switches everything first, then reads each back.
        -> [(confirmed, text)] in the same order."""
        errors: Dict[int, str] = {}
        for i, (dev, state) in enumerate(changes):
            try:
                await socket.set_entity_value(int(dev["entity_id"]), state)
            except Exception as e:
                errors[i] = f"**{dev['name']}**: failed ({e})"
        await asyncio.sleep(CONFIRM_DELAY)
        out = []
        for i, (dev, state) in enumerate(changes):
            if i in errors:
                out.append((False, errors[i]))
                continue
            word = "ON" if state else "OFF"
            try:
                info = await socket.get_entity_info(int(dev["entity_id"]))
            except Exception as e:
                out.append((False, f"**{dev['name']}**: sent {word}, couldn't check ({e})"))
                continue
            if isinstance(info, RustError):
                out.append((False, f"**{dev['name']}**: unreachable (`{info.reason}`) - destroyed or not paired?"))
            elif bool(info.value) != state:
                out.append((False, f"**{dev['name']}**: sent {word}, but it still reads "
                                   f"{'ON' if info.value else 'OFF'}"))
            else:
                out.append((True, f"**{dev['name']}** {word}"))
        return out

    async def on_alarm(self, uid: str, skey: Optional[str], title: str, test: bool = False) -> Optional[str]:
        """Run the user's rules for an alarm on server `skey`. Returns a summary (None = no rules)."""
        if not skey:
            return None
        title_l = (title or "").lower()
        matching = [d for d in self.rules(uid, skey)
                    if test or not d["on_alarm"].get("alarm") or d["on_alarm"]["alarm"].lower() in title_l]
        if not matching:
            return None
        socket = await self._get_socket(uid, skey) if self._get_socket else None
        if socket is None:
            return ("[Auto] Alarm went off, but I'm not connected to that server, so your switch rules "
                    f"({', '.join(d['name'] for d in matching)}) didn't run.")
        results = []
        applied = await self._apply(socket, [(d, bool(d["on_alarm"]["state"])) for d in matching])
        for dev, (ok, text) in zip(matching, applied):
            rule = dev["on_alarm"]
            if rule.get("revert") and ok:
                self._schedule_revert(uid, skey, dev, not rule["state"], int(rule["revert"]))
                text += f" (back {'ON' if not rule['state'] else 'OFF'} in {fmt_duration(int(rule['revert']))})"
            results.append(text)
        head = "[Auto] Test run" if test else f"[Auto] Alarm **{title or 'Smart Alarm'}**"
        return f"{head}: " + ", ".join(results)

    def _schedule_revert(self, uid: str, skey: str, dev: dict, state: bool, delay: int):
        key = (uid, skey, dev["name"].lower())
        old = self._reverts.pop(key, None)
        if old:
            old.cancel()   # alarm went off again: restart the countdown
        self._reverts[key] = asyncio.create_task(self._revert(key, uid, skey, dev, state, delay))

    async def _revert(self, key, uid, skey, dev, state, delay):
        try:
            await asyncio.sleep(delay)
            socket = await self._get_socket(uid, skey) if self._get_socket else None
            text = (await self._apply(socket, [(dev, state)]))[0][1] if socket else \
                f"**{dev['name']}**: not connected"
            if self._report:
                await self._report(uid, f"[Auto] Timer done: {text}")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.warning("Revert of %s failed: %s", dev["name"], e)
        finally:
            if self._reverts.get(key) is asyncio.current_task():
                del self._reverts[key]


runner = AutomationRunner()


USAGE = ("Usage: `!auto <switch> on|off [alarm <alarm name>] [for 30m]` - `!auto <switch> clear` - "
         "`!auto` (list) - `!auto test`\n"
         "Example: `!auto turrets on` turns the switch `turrets` on whenever one of your Smart Alarms goes off.")


def _describe(rule: dict) -> str:
    text = f"{'ON' if rule['state'] else 'OFF'} when " + (
        f"alarm \"{rule['alarm']}\"" if rule.get("alarm") else "any of your Smart Alarms") + " goes off"
    if rule.get("revert"):
        text += f", back {'OFF' if rule['state'] else 'ON'} after {fmt_duration(int(rule['revert']))}"
    return text


def parse_rule(words: List[str]) -> tuple:
    """['on', 'alarm', 'front', 'door', 'for', '30m'] -> (rule dict, None) or (None, error)."""
    if not words or words[0].lower() not in ("on", "off"):
        return None, USAGE
    state = words[0].lower() == "on"
    rest = words[1:]
    revert = None
    if len(rest) >= 2 and rest[-2].lower() == "for":
        revert = parse_duration(rest[-1])
        if not revert:
            return None, f"`{rest[-1]}` isn't a duration. Use e.g. `30m` or `1h`."
        rest = rest[:-2]
    if rest and rest[0].lower() == "alarm":
        rest = rest[1:]
    alarm = " ".join(rest).strip() or None
    return {"state": state, "alarm": alarm, "revert": revert}, None


async def cmd_auto(args: str, uid: str, active: dict, server_name: str) -> str:
    skey = active["key"]
    words = args.split()
    if not words or words[0].lower() == "list":
        rules = runner.rules(uid, skey)
        if not rules:
            return f"No automations on **{server_name}**.\n{USAGE}"
        return f"**Automations - {server_name}**\n" + "\n".join(
            f"> **{d['name']}**: {_describe(d['on_alarm'])}" for d in rules)
    if words[0].lower() == "test":
        result = await runner.on_alarm(uid, skey, "", test=True)
        return result or f"No automations on **{server_name}** to test."

    dev = device_store.get(uid, skey, words[0], "switch")
    if not dev:
        names = ", ".join(f"`{d['name']}`" for d in device_store.list(uid, skey, "switch"))
        return f"No Smart Switch called `{words[0]}`." + (f" Known: {names}" if names else "")
    if len(words) > 1 and words[1].lower() in ("clear", "remove", "delete", "none"):
        if not dev.get("on_alarm"):
            return f"**{dev['name']}** has no automation."
        device_store.update(uid, skey, dev["name"], on_alarm=None)
        return f"Automation on **{dev['name']}** removed."
    rule, err = parse_rule(words[1:])
    if err:
        return err
    device_store.update(uid, skey, dev["name"], on_alarm=rule)
    return (f"**{dev['name']}**: {_describe(rule)}.\nTry it with `!auto test`. "
            "Note: it only runs while the bot is connected to this server.")
