"""
commands.py
────────────────────────────────────────────────────────────────────────────
Command router for Discord (and in-game team chat).

Every command uses the caller's own Rust+ credentials and active server.
"""

import asyncio
import io
import logging
import time as _time_module
from datetime import datetime, timezone
from typing import Optional

import discord
from rustplus import RustError

from devices import device_store, TYPE_LABELS
from auto_renew import cmd_steamlogin, cmd_steamlogout
from twitch_drops import cmd_drops
from death_tracker import death_tracker, format_death_history_embed
from grid_coordinates import describe_position, distance
from multi_user_auth import (
    UserManager, cmd_register, cmd_settoken, cmd_whoami, cmd_users, cmd_unregister,
    server_display_name,
)
from raid_alarm import cmd_raidalarm
from rust_events import (
    map_cache, event_tracker, time_tracker, team_activity, rig_crates, fmt_secs,
    EXPLOSION, CH47, CARGO_SHIP, LOCKED_CRATE, PATROL_HELI, TRAVELLING_VENDOR, EVENT_NAMES,
    LARGE_RIG, SMALL_RIG, RIG_NAMES, HACKABLE_CRATE_UNLOCK_SECS, CARGO_CRATE_DISTANCE,
)
from server_manager_multiuser import MultiUserServerManager
from status_embed import build_server_status_embed, _fmt_time_val
from storage_monitor import read_storage, format_storage_embed, fmt_upkeep
from timers import timer_manager
from vending import cmd_vend, WRITE_SUBCOMMANDS as VEND_WRITE_SUBCOMMANDS
from server_watch import pop_history, format_peak, cmd_queuealert
from automations import cmd_auto
import game_data
import local_data

log = logging.getLogger("Commands")

_BOT_START_TIME = _time_module.time()

# Commands that work from in-game team chat (read-only, no Discord context needed)
INGAME_COMMANDS = {
    "pop", "players", "time", "wipe", "events", "heli", "cargo", "chinook", "large", "small",
    "vendor", "online", "offline", "afk", "alive", "deaths", "sson", "ssoff", "ss", "tc",
    "timer", "timers", "craft", "recycle", "research", "decay", "upkeep", "cctv", "help",
    "uptime", "leader", "vend", "peak",
}

# Commands that need a live Rust+ connection
LIVE_COMMANDS = {
    "status", "info", "players", "pop", "online", "offline", "afk", "alive", "leader",
    "team", "time", "map", "events", "wipe", "uptime", "heli", "cargo", "chinook",
    "large", "small", "vendor", "say",
    "sson", "ssoff", "sstoggle", "ss", "viewsm", "storage", "sm", "tc",
    "deaths", "cleardeaths", "vend", "vending",
}


# ── Clear chat ────────────────────────────────────────────────────────────────

async def cmd_clear(args: str, ctx) -> str | None:
    """!clear [amount] / !clear all"""
    if ctx is None or ctx.guild is None:
        return "Clear only works in a server channel."
    if not ctx.channel.permissions_for(ctx.author).manage_messages:
        return "You need **Manage Messages** permission to use this command."

    if not args:
        amount = 10
    elif args.lower() == "all":
        amount = 1000
    else:
        try:
            amount = int(args)
        except ValueError:
            return "Usage: `!clear [amount]` or `!clear all`"
        if not 1 <= amount <= 1000:
            return "Amount must be between 1 and 1000."

    try:
        deleted = await ctx.channel.purge(limit=amount + 1)
        confirmation = await ctx.channel.send(f"Cleared **{max(0, len(deleted) - 1)}** message(s).")
        await asyncio.sleep(5)
        await confirmation.delete()
        return None
    except discord.Forbidden:
        return "Bot lacks **Manage Messages** permission in this channel."
    except discord.HTTPException as e:
        return f"Failed to clear messages: `{e}`"


# ── Timers ────────────────────────────────────────────────────────────────────

async def cmd_timer(args: str) -> str:
    """!timer add <duration> [text] | !timer remove <id> | !timers"""
    if not args:
        return timer_manager.list_timers()
    parts = args.split(None, 1)
    sub = parts[0].lower()
    if sub in ("list", "ls"):
        return timer_manager.list_timers()
    if sub in ("add", "set", "create"):
        if len(parts) < 2:
            return "Usage: `!timer add <duration> [text]` e.g. `!timer add 15m Furnace check`"
        rest = parts[1].split(None, 1)
        _, message = timer_manager.add(rest[0], rest[1] if len(rest) > 1 else None)
        return message
    if sub in ("remove", "rm", "delete", "del"):
        if len(parts) < 2:
            return "Usage: `!timer remove <id>`"
        _, message = timer_manager.remove(parts[1])
        return message
    # "!timer 15m text" shortcut
    _, message = timer_manager.add(parts[0], parts[1] if len(parts) > 1 else None)
    return message


# ── Router ────────────────────────────────────────────────────────────────────

async def handle_query(
        query: str,
        manager: MultiUserServerManager,
        user_manager: UserManager,
        ctx=None,
        discord_id: Optional[str] = None,
        source: str = "discord",
):
    """
    Main command router. Returns str, discord.Embed, (caption, bytes) or None.
    source="ingame" restricts to INGAME_COMMANDS.
    """
    parts = query.strip().split(None, 1)
    if not parts:
        return None
    cmd = parts[0].lower()
    args = parts[1].strip() if len(parts) > 1 else ""

    if source == "ingame" and cmd not in INGAME_COMMANDS:
        return None
    if source == "ingame" and cmd == "vend" and args.split(None, 1)[:1] and \
            args.split(None, 1)[0].lower() in VEND_WRITE_SUBCOMMANDS:
        return "Vending watches are set from Discord: !vend watch <item> [max scrap each]"

    # Account
    if cmd == "register":
        response = await cmd_register(ctx, user_manager, args)
        if user_manager.has_user(str(ctx.author.id)) and isinstance(ctx.channel, discord.DMChannel):
            manager.start_fcm_listener_for_user(str(ctx.author.id), restart=True)
        return response
    if cmd in ("settoken", "token"):
        return await cmd_settoken(ctx, user_manager, args)
    if cmd in ("steamlogin", "autorenew"):
        return await cmd_steamlogin(ctx, user_manager)
    if cmd == "steamlogout":
        return await cmd_steamlogout(ctx, user_manager)
    if cmd in ("drops", "twitchdrops"):
        return await cmd_drops(args, discord_id or (str(ctx.author.id) if ctx else None), user_manager)
    if cmd == "whoami":
        return await cmd_whoami(ctx, user_manager)
    if cmd == "users":
        return await cmd_users(ctx, user_manager)
    if cmd == "unregister":
        manager.stop_fcm_listener_for_user(str(ctx.author.id))
        await manager.disconnect_user(str(ctx.author.id))
        return await cmd_unregister(ctx, user_manager)

    # No-socket commands
    if cmd == "help":
        return cmd_help(args)
    if cmd == "clear":
        return await cmd_clear(args, ctx)
    if cmd in ("timer", "timers"):
        return await cmd_timer(args)
    if cmd in ("fragments", "fragment", "bp"):
        return cmd_fragments(args)
    if cmd in ("vehicles", "vehiclecosts"):
        return cmd_vehicle_costs()
    if cmd in ("carmodules", "modules"):
        return cmd_car_module_costs()
    if cmd == "price":
        return cmd_price(args)
    if cmd == "prices":
        return local_data.fmt_price_list(args.strip().lower() or None)
    if cmd == "reloaddata":
        return cmd_reload_data(ctx)
    info_cmds = {"craft": game_data.craft, "recycle": game_data.recycle, "research": game_data.research,
                 "decay": game_data.decay, "upkeep": game_data.upkeep, "item": game_data.item_summary}
    if cmd in info_cmds:
        if not args:
            hint = "  (for your TC's upkeep timer use `!tc`)" if cmd == "upkeep" else ""
            return f"Usage: `!{cmd} <item>`  e.g. `!{cmd} ak`{hint}"
        return info_cmds[cmd](args)
    if cmd == "cctv":
        return game_data.cctv(args)

    # Everything below needs a registered user
    registered = discord_id and user_manager.has_user(discord_id)
    account_cmds = {"servers", "server", "change", "connect", "use", "removeserver", "delserver",
                    "rmserver", "devices", "smartitems", "switches", "alarms", "sms", "addswitch",
                    "addalarm", "addsm", "removedevice", "rmdevice", "removeswitch", "deletesm",
                    "removesm", "rename", "raidalarm", "stockalert", "stockalerts", "peak",
                    "pophistory", "queuealert", "auto", "automation", "automations"}
    if (cmd in account_cmds or cmd in LIVE_COMMANDS) and not registered:
        return ("**Not registered.**\nDM the bot `!register` with your `rustplus.config.json` "
                "attached. Use `!help register` for details.")

    if cmd in ("servers", "server"):
        return cmd_servers(manager, user_manager, discord_id)
    if cmd in ("change", "connect", "use"):
        return await cmd_change_server(args, manager, user_manager, discord_id)
    if cmd in ("removeserver", "delserver", "rmserver"):
        return await cmd_remove_server(args, manager, user_manager, discord_id)

    active = manager.get_active_server_for_user(discord_id) if registered else None

    if cmd == "raidalarm" and args.lower().strip() == "test":
        return await cmd_raidalarm(args, discord_id, user_manager)  # voice test needs no server

    if cmd in account_cmds:
        if not active:
            return _no_server_msg()
        skey = active["key"]
        if cmd in ("devices", "smartitems"):
            return cmd_devices(discord_id, active)
        if cmd == "switches":
            return cmd_devices(discord_id, active, "switch")
        if cmd == "alarms":
            return cmd_devices(discord_id, active, "alarm")
        if cmd == "sms":
            return cmd_devices(discord_id, active, "storage")
        if cmd in ("addswitch", "addalarm", "addsm"):
            dtype = {"addswitch": "switch", "addalarm": "alarm", "addsm": "storage"}[cmd]
            return cmd_add_device(discord_id, active, args, dtype, cmd)
        if cmd in ("removedevice", "rmdevice", "removeswitch", "deletesm", "removesm"):
            dtype = {"removeswitch": "switch", "deletesm": "storage", "removesm": "storage"}.get(cmd)
            if not args:
                return f"Usage: `!{cmd} <name>`"
            return device_store.remove(discord_id, skey, args, dtype)[1]
        if cmd == "rename":
            p = args.split()
            if len(p) != 2:
                return "Usage: `!rename <old name> <new name>`"
            return device_store.rename(discord_id, skey, p[0], p[1])[1]
        if cmd in ("stockalert", "stockalerts"):
            return cmd_stockalert(args, discord_id, active)
        if cmd in ("peak", "pophistory"):
            days = int(args) if args.isdigit() and 1 <= int(args) <= 60 else 14
            return format_peak(pop_history, skey, server_display_name(active), days)
        if cmd in ("auto", "automation", "automations"):
            return await cmd_auto(args, discord_id, active, server_display_name(active))
        if cmd == "queuealert":
            return cmd_queuealert(args, discord_id, skey, server_display_name(active))
        if cmd == "raidalarm":
            count = len(device_store.list(discord_id, skey, "alarm"))
            return await cmd_raidalarm(args, discord_id, user_manager, count)

    if cmd in LIVE_COMMANDS:
        if not active:
            return _no_server_msg()
        try:
            socket = await manager.get_live_socket(discord_id)
            active = manager.get_active_server_for_user(discord_id)
            return await _dispatch_live(cmd, args, socket, active, discord_id, ctx)
        except (ValueError, ConnectionError) as e:
            return str(e)
        except Exception as e:
            log.error("Live command error: %s", e, exc_info=True)
            return f"Couldn't reach the Rust+ server: `{e}`"

    if source == "ingame":
        return None
    return cmd_game_question(query)


def _no_server_msg() -> str:
    return ("No server paired yet.\n"
            "1. Join a Rust server in-game\n"
            "2. Press **ESC -> Rust+ -> Pair**\n"
            "3. The bot connects automatically")


# ── Server management ─────────────────────────────────────────────────────────

def cmd_servers(manager: MultiUserServerManager, user_manager: UserManager, discord_id: str) -> str:
    servers = manager.list_servers_for_user(discord_id)
    if not servers:
        return "**No servers paired yet.**\nJoin a Rust server and press **ESC -> Rust+ -> Pair**."

    active = manager.get_active_server_for_user(discord_id)
    lines = []
    for i, s in enumerate(servers, 1):
        tag = "`active`" if active and s["key"] == active["key"] else f"`{i}.`"
        if s.get("relay_server_id"):
            via = "relay"
        else:
            via = f"legacy `{s.get('ip')}:{s.get('port')}` - re-pair in-game"
        lines.append(f"{tag} **{server_display_name(s)}** ({via})")
    return "**Your Paired Servers:**\n" + "\n".join(lines) + \
        "\n\nUse `!change <name or number>` to switch."


async def cmd_change_server(identifier: str, manager: MultiUserServerManager,
                            user_manager: UserManager, discord_id: str) -> str:
    if not identifier:
        return "Usage: `!change <server name or number>` (see `!servers`)"
    try:
        server = await manager.switch_server_for_user(discord_id, identifier)
        if not server:
            return f"No server found matching `{identifier}`."
        return f"Switched to **{server_display_name(server)}**"
    except (ValueError, ConnectionError) as e:
        return str(e)
    except Exception as e:
        return f"Could not connect: `{e}`"


async def cmd_remove_server(identifier: str, manager: MultiUserServerManager,
                            user_manager: UserManager, discord_id: str) -> str:
    if not identifier:
        return "Usage: `!removeserver <server name or number>`"
    active = manager.get_active_server_for_user(discord_id)
    target = user_manager.find_user_server(discord_id, identifier)
    success, message = user_manager.remove_user_server(discord_id, identifier)
    if success and active and target and target["key"] == active["key"]:
        await manager.disconnect_user(discord_id)
        message += "\n\nThat server was active - disconnected. Use `!servers` to pick another."
    return message


# ── Help ──────────────────────────────────────────────────────────────────────

def cmd_help(topic: str = "") -> str:
    topic = topic.lower().strip()
    if topic in ("register", "setup", "token"):
        return (
            "**Setup**\n"
            "1. Run `pair.bat` (Windows) or `npx @liamcottle/rustplus.js fcm-register` and log in with Steam\n"
            "2. DM the bot `!register` and attach the generated `rustplus.config.json`\n"
            "3. In-game: **ESC -> Rust+ -> Pair** on a server - the bot connects automatically\n"
            "4. Pair smart devices in-game (hold E on the device -> Pair) - they appear in `!devices`\n\n"
            "The Rust+ auth token in that file lasts ~14 days. The bot DMs you before it expires; "
            "just repeat steps 1-2 (servers and devices are kept).\n\n"
            "**Auto-renew (optional):** DM `!steamlogin` once and scan the QR code with the Steam app. "
            "The bot then renews the token itself. `!steamlogout` turns it off.\n\n"
            "**Rust Twitch drops (optional):** link Steam + Twitch once on <https://twitch.facepunch.com/connect>, "
            "then `!drops on`. Using your `!steamlogin`, the bot presses *Check for Missing Drops* there every "
            "day, so drops you claimed on Twitch reach your Steam inventory."
        )
    return (
        "**Rust+ Companion Bot** - prefix `!`  (`!help register` for setup)\n\n"
        "**Account:** `register` (DM) - `settoken` (DM) - `steamlogin` / `steamlogout` (DM, auto-renew) - "
        "`whoami` - `unregister` - `drops [on|off|now]` (Rust Twitch drops)\n"
        "**Servers:** `servers` - `change <name|#>` - `removeserver <name|#>`\n"
        "**Server:** `status` - `pop` - `time` - `map` - `wipe` - `uptime` - `say <msg>`\n"
        "**Team:** `team` - `online` - `offline` - `afk` - `alive [name]` - `leader [name]` - `deaths [name]`\n"
        "**Events:** `events` - `heli` - `cargo` - `chinook` - `large` - `small` - `vendor`\n"
        "**Vending:** `vend <item>` (who sells / buys it) - `vend watch <item> [max scrap each]` (DM alert) - "
        "`vend unwatch <item|all>` - `vend watches`\n"
        "**Devices:** `devices` - `sson|ssoff|sstoggle <name>` - `ss <name>` - `rename <old> <new>` - "
        "`removedevice <name>`\n"
        "   add manually: `addswitch|addalarm|addsm <name> <entity_id>`\n"
        "**Storage / TC:** `sms` - `viewsm <name>` - `tc [name]` (upkeep left) - "
        "`stockalert <monitor> <item> <amount|off>` - `stockalerts`\n"
        "**Population:** `peak [days]` (daily peak / queue) - `queuealert <n|off>` (DM when queue < n)\n"
        "**Raid alarm:** `raidalarm [on|off|status|test]` (uses paired Smart Alarms; test plays the voice sound)\n"
        "**Automations:** `auto <switch> on|off [alarm <name>] [for 30m]` (when an alarm goes off) - "
        "`auto <switch> clear` - `auto` (list) - `auto test`\n"
        "**Timers:** `timer add 15m <text>` - `timer remove <id>` - `timers`\n"
        "**Info:** `craft` - `recycle` - `research` - `decay` - `upkeep` - `item` - `cctv` - "
        "`vehicles` - `carmodules` - `price <item>` - `prices` - `fragments`\n"
        "**Data:** edit `data/*.toml`, then `reloaddata` (needs Manage Server)\n"
        "**Utility:** `clear [n|all]`\n\n"
        "In-game team chat: `!pop` `!time` `!events` `!heli` `!cargo` `!large` `!small` `!vendor` "
        "`!online` `!afk` `!deaths` `!sson/ssoff <name>` `!tc` `!timer` `!vend <item>`"
    )


# ── Devices ───────────────────────────────────────────────────────────────────

def cmd_devices(discord_id: str, active: dict, dtype: Optional[str] = None) -> str:
    devices = device_store.list(discord_id, active["key"], dtype)
    label = TYPE_LABELS.get(dtype, "Device") + "s" if dtype else "Smart Devices"
    if not devices:
        return (f"**{label} on {server_display_name(active)}**\nNone yet.\n\n"
                "Pair a device in-game (hold **E** on it -> **Pair**) and it is added automatically, "
                "or add it manually with `!addswitch|!addalarm|!addsm <name> <entity_id>`.")
    lines = [f"`{d['name']}` - {TYPE_LABELS.get(d['type'], d['type'])} (`{d['entity_id']}`)"
             for d in devices]
    return f"**{label} on {server_display_name(active)}**\n" + "\n".join(lines)


def cmd_add_device(discord_id: str, active: dict, args: str, dtype: str, cmd: str) -> str:
    parts = args.split()
    if len(parts) != 2 or not parts[1].lstrip("-").isdigit():
        return f"Usage: `!{cmd} <name> <entity_id>`\nTip: pairing in-game adds devices automatically."
    ok, msg, _ = device_store.add(discord_id, active["key"], parts[0], int(parts[1]), dtype)
    return msg


def _find_device(discord_id: str, active: dict, name: str, dtype: str):
    dev = device_store.get(discord_id, active["key"], name, dtype)
    if dev:
        return dev, None
    names = ", ".join(f"`{d['name']}`" for d in device_store.list(discord_id, active["key"], dtype))
    return None, (f"No {TYPE_LABELS[dtype].lower()} called `{name}` on **{server_display_name(active)}**."
                  + (f"\nKnown: {names}" if names else ""))


async def _cmd_switch(cmd: str, args: str, socket, active: dict, discord_id: str) -> str:
    if not args:
        return f"Usage: `!{cmd} <switch name>` (see `!switches`)"
    dev, err = _find_device(discord_id, active, args, "switch")
    if err:
        return err
    eid = int(dev["entity_id"])
    info = await socket.get_entity_info(eid)
    if isinstance(info, RustError):
        return (f"Could not reach switch **{dev['name']}**: `{info.reason}` "
                "(destroyed, unpowered or not paired with your account?)")
    if cmd == "ss":
        return f"Switch **{dev['name']}** is **{'ON' if info.value else 'OFF'}**"
    target = {"sson": True, "ssoff": False}.get(cmd, not info.value)
    await socket.set_entity_value(eid, target)
    return f"Switch **{dev['name']}** turned **{'ON' if target else 'OFF'}**"


async def _cmd_view_storage(args: str, socket, active: dict, discord_id: str):
    monitors = device_store.list(discord_id, active["key"], "storage")
    if not args:
        if not monitors:
            return cmd_devices(discord_id, active, "storage")
        if len(monitors) > 1:
            return "Which one? " + ", ".join(f"`{m['name']}`" for m in monitors) + " - `!viewsm <name>`"
        dev = monitors[0]
    else:
        dev, err = _find_device(discord_id, active, args, "storage")
        if err:
            return err
    try:
        data = await read_storage(socket, dev["entity_id"])
    except RuntimeError as e:
        return f"Could not read **{dev['name']}**: `{e}`"
    device_store.update(discord_id, active["key"], dev["name"], last_items=data["items"])
    return format_storage_embed(dev["name"], dev["entity_id"], data, server_display_name(active))


async def _cmd_tc(args: str, socket, active: dict, discord_id: str) -> str:
    monitors = device_store.list(discord_id, active["key"], "storage")
    if args:
        dev, err = _find_device(discord_id, active, args, "storage")
        if err:
            return err
        monitors = [dev]
    if not monitors:
        return ("No storage monitors paired. Put a **Storage Monitor** on your Tool Cupboard, "
                "pair it in-game, then use `!tc`.")
    lines = []
    for dev in monitors:
        try:
            data = await read_storage(socket, dev["entity_id"])
        except RuntimeError as e:
            lines.append(f"> **{dev['name']}**: unreachable (`{e}`)")
            continue
        if data["is_tc"] or args:
            lines.append(f"> **{dev['name']}**: {fmt_upkeep(data['upkeep_secs']) if data['is_tc'] else 'not a TC'}")
    if not lines:
        return "None of your storage monitors are attached to a Tool Cupboard."
    return f"**Tool Cupboard upkeep - {server_display_name(active)}**\n" + "\n".join(lines)


def _parse_amount(text: str) -> Optional[int]:
    """'5000', '5,000', '5k', '1.5k' -> int."""
    t = text.lower().replace(",", "").replace("_", "")
    mult = 1000 if t.endswith("k") else 1
    try:
        value = int(float(t.rstrip("k")) * mult)
    except ValueError:
        return None
    return value if value > 0 else None


def cmd_stockalert(args: str, discord_id: str, active: dict) -> str:
    """!stockalert <monitor> <item> <amount|off>  /  !stockalerts"""
    skey = active["key"]
    parts = args.split()
    if not parts or parts[0].lower() == "list":
        lines = [f"> **{d['name']}**: " + ", ".join(f"{a['name']} < {a['below']:,}" + (" (LOW)" if a.get("low") else "")
                                                  for a in d["stock_alerts"].values())
                 for d in device_store.list(discord_id, skey, "storage") if d.get("stock_alerts")]
        if not lines:
            return ("No stock alerts. Example: `!stockalert loot sulfur 5k` warns when the box called `loot` "
                    "drops below 5,000 sulfur.")
        return f"**Stock alerts - {server_display_name(active)}**\n" + "\n".join(lines)
    if len(parts) < 3:
        return "Usage: `!stockalert <monitor> <item> <amount|off>` e.g. `!stockalert tc metal fragments 2000`"
    dev, err = _find_device(discord_id, active, parts[0], "storage")
    if err:
        return err
    item_q, amount_raw = " ".join(parts[1:-1]), parts[-1].lower()
    if not game_data.is_loaded():
        return "Item data isn't loaded yet - try again in a minute."
    iid = game_data.exact_item(item_q) or game_data.find_item(item_q)
    if iid is None:
        return f"No item called `{item_q}`."
    name = game_data.item_name(iid)
    alerts = {k: dict(v) for k, v in (dev.get("stock_alerts") or {}).items()}
    if amount_raw in ("off", "remove", "stop"):
        if not alerts.pop(str(iid), None):
            return f"No stock alert for **{name}** on **{dev['name']}**."
        device_store.update(discord_id, skey, dev["name"], stock_alerts=alerts)
        return f"Stock alert for **{name}** on **{dev['name']}** removed."
    amount = _parse_amount(amount_raw)
    if amount is None:
        return f"`{parts[-1]}` isn't an amount. Use e.g. `5000`, `5k` or `off`."
    alerts[str(iid)] = {"name": name, "below": amount, "low": False}
    device_store.update(discord_id, skey, dev["name"], stock_alerts=alerts)
    return (f"I'll warn when **{name}** in **{dev['name']}** drops below **{amount:,}** "
            "(checked every minute; if it's already below, you get the warning on the next check).")


# ── Info commands ─────────────────────────────────────────────────────────────

def cmd_fragments(args: str) -> str:
    t = args.strip().lower()
    if t and t not in local_data.fragments:
        return "Usage: `!fragments [" + "|".join(local_data.fragments) + "]`"
    return local_data.fmt_fragments(t or None)


def cmd_vehicle_costs() -> str:
    decay = game_data.vehicle_decay()
    return (local_data.fmt_price_list("vehicles") +
            ("\n\n" + decay if decay else "") + "\n\nUse `!price <vehicle>` for details.")


def cmd_car_module_costs() -> str:
    return game_data.car_modules()


def cmd_price(args: str) -> str:
    if not args:
        return "Usage: `!price <item>` e.g. `!price minicopter` (all prices: `!prices`)"
    name, entry = local_data.find_price(args)
    if entry:
        return local_data.fmt_price(name, entry)
    return f"No price for `{args}` in data/prices/. See `!prices`."


def cmd_reload_data(ctx) -> str:
    if ctx is not None and ctx.guild is not None and \
            not ctx.channel.permissions_for(ctx.author).manage_guild:
        return "You need **Manage Server** permission to reload data."
    problems = local_data.reload()
    summary = f"Reloaded data/: {len(local_data.crafting)} items, {len(local_data.prices)} prices."
    if problems:
        return summary + "\n**Problems:**\n" + "\n".join(f"> {p}" for p in problems[:15])
    return summary + " No problems found."


# ── Live dispatcher ───────────────────────────────────────────────────────────

async def _dispatch_live(cmd: str, args: str, socket, active: dict, discord_id: str, ctx):
    name = server_display_name(active)
    skey = active["key"]

    if cmd in ("status", "info"):
        user = None
        markers = await socket.get_markers()
        return await build_server_status_embed(active, socket, user,
                                               None if isinstance(markers, RustError) else markers)
    if cmd in ("players", "pop"):
        return await _cmd_players(socket, name)
    if cmd == "time":
        return await _cmd_time(socket, name, skey)
    if cmd == "wipe":
        return await _cmd_wipe(socket, name)
    if cmd == "uptime":
        return await _cmd_uptime(socket, name)
    if cmd == "map":
        return await _cmd_map(socket, active)
    if cmd == "say":
        if not args:
            return "Usage: `!say <message>`"
        sender = ctx.author.display_name if ctx else "Discord"
        await socket.send_team_message(f"[{sender}] {args}"[:256])
        return "Sent to team chat."

    if cmd in ("team", "online", "offline", "afk", "alive", "leader", "deaths", "cleardeaths"):
        if cmd == "cleardeaths":
            return death_tracker.clear_history(skey)[1]
        if cmd == "deaths":
            return format_death_history_embed(death_tracker.get_recent_deaths(skey, 10, args or None), name)
        team = await socket.get_team_info()
        if isinstance(team, RustError):
            return f"Error: {team.reason}"
        size = (await map_cache.get(skey, socket))["size"]
        team_activity.update(skey, team)
        if cmd == "team":
            return _cmd_team(team, size)
        if cmd == "online":
            return _cmd_online(team, size)
        if cmd == "offline":
            return _cmd_offline(team)
        if cmd == "afk":
            return _cmd_afk(team, skey)
        if cmd == "alive":
            return _cmd_alive(team, args, size)
        if cmd == "leader":
            return await _cmd_leader(socket, team, args, ctx, discord_id)

    if cmd in ("events", "heli", "cargo", "chinook", "large", "small", "vendor"):
        markers = await socket.get_markers()
        if isinstance(markers, RustError):
            return f"Error: {markers.reason}"
        map_data = await map_cache.get(skey, socket)
        event_tracker.observe(skey, markers)
        if cmd == "events":
            return _cmd_events(markers, map_data, skey, name)
        if cmd in ("large", "small"):
            return _cmd_oil_rig(LARGE_RIG if cmd == "large" else SMALL_RIG, markers, map_data, skey, name)
        mtype = {"heli": PATROL_HELI, "cargo": CARGO_SHIP, "chinook": CH47,
                 "vendor": TRAVELLING_VENDOR}[cmd]
        return _cmd_single_event(mtype, markers, map_data, skey, name)

    if cmd in ("vend", "vending"):
        markers = await socket.get_markers()
        if isinstance(markers, RustError):
            return f"Error: {markers.reason}"
        size = (await map_cache.get(skey, socket))["size"]
        return cmd_vend(args, markers, size, skey, name, discord_id)

    if cmd in ("sson", "ssoff", "sstoggle", "ss"):
        return await _cmd_switch(cmd, args, socket, active, discord_id)
    if cmd in ("viewsm", "storage", "sm"):
        return await _cmd_view_storage(args, socket, active, discord_id)
    if cmd == "tc":
        return await _cmd_tc(args, socket, active, discord_id)

    return None


# ── Server info ───────────────────────────────────────────────────────────────

async def _cmd_players(socket, name: str) -> str:
    info = await socket.get_info()
    if isinstance(info, RustError):
        return f"Error: {info.reason}"
    queued = f"\n> {info.queued_players} in queue" if info.queued_players else ""
    return f"**{name}**\n> {info.players}/{info.max_players} players online{queued}"


async def _cmd_wipe(socket, name: str) -> str:
    info = await socket.get_info()
    if isinstance(info, RustError):
        return f"Error: {info.reason}"
    if not info.wipe_time:
        return f"**{name}** - wipe time unknown"
    elapsed = _fmt_elapsed(int(_time_module.time()) - info.wipe_time)
    return f"**{name}** - Last wipe: **{_fmt_ts(info.wipe_time)}** ({elapsed} ago)"


async def _cmd_uptime(socket, name: str) -> str:
    bot_up = _fmt_elapsed(int(_time_module.time() - _BOT_START_TIME))
    info = await socket.get_info()
    if isinstance(info, RustError) or not info.wipe_time:
        server_line = "unknown"
    else:
        server_line = f"{_fmt_elapsed(int(_time_module.time()) - info.wipe_time)} since wipe"
    return f"**Uptime**\n> Bot: {bot_up}\n> Server ({name}): {server_line}"


async def _cmd_time(socket, name: str, skey: str) -> str:
    t = await socket.get_time()
    if isinstance(t, RustError):
        return f"Error: {t.reason}"
    time_tracker.update(skey, t)
    is_day, secs = time_tracker.seconds_until_change(skey, t)
    return (
        f"**{name} - In-Game Time**\n"
        f"> **Now:** {_fmt_time_val(t.raw_time)} ({'day' if is_day else 'night'})\n"
        f"> **Sunrise:** {_fmt_time_val(t.sunrise)}  |  **Sunset:** {_fmt_time_val(t.sunset)}\n"
        f"> {'Night' if is_day else 'Day'} in ~**{fmt_secs(secs)}**"
    )


async def _cmd_map(socket, active: dict):
    info = await socket.get_info()
    if isinstance(info, RustError):
        return f"Error: {info.reason}"
    name = server_display_name(active)
    url = f"https://rustmaps.com/map/{info.size}_{info.seed}"
    caption = (f"**{name}**\n"
               f"> **Seed:** `{info.seed}`  |  **Size:** {info.size}  |  **Map:** {info.map}\n"
               f"> [View on RustMaps](<{url}>)")
    try:
        img = await socket.get_map(add_icons=True, add_events=True,
                                   add_vending_machines=True, add_grid=True)
        if isinstance(img, RustError):
            raise RuntimeError(img.reason)
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=85)
        return caption, buf.getvalue()
    except Exception as e:
        log.warning("Map image failed: %s", e)
        return caption


# ── Team ──────────────────────────────────────────────────────────────────────

def _member_line(m, size: int) -> str:
    where = describe_position(m.x, m.y, size)
    state = "Online" if m.is_online else "Offline"
    if not m.is_alive:
        state += ", **dead**"
    return f"> **{m.name}** - {state} @ {where}"


def _cmd_team(team, size: int) -> str:
    if not team.members:
        return "No team members found. Are you in a team in-game?"
    leader = next((m.name for m in team.members if m.steam_id == team.leader_steam_id), None)
    head = f"**Team ({len(team.members)} members)**" + (f" - leader: {leader}" if leader else "")
    return head + "\n" + "\n".join(_member_line(m, size) for m in team.members)


def _cmd_online(team, size: int) -> str:
    online = [m for m in team.members if m.is_online]
    if not online:
        return "No team members currently online."
    return "**Online**\n" + "\n".join(_member_line(m, size) for m in online)


def _cmd_offline(team) -> str:
    offline = [m for m in team.members if not m.is_online]
    if not offline:
        return "All team members are online."
    return "**Offline**\n" + "\n".join(f"> **{m.name}**" for m in offline)


def _cmd_afk(team, skey: str) -> str:
    online = [m for m in team.members if m.is_online]
    if not online:
        return "No team members online."
    if not team_activity.has_data(skey):
        return "Collecting movement data - try again in a few minutes."
    lines = []
    for m in online:
        idle = team_activity.idle_seconds(skey, m.steam_id) or 0
        if idle >= 300:
            lines.append(f"> **{m.name}** - idle {fmt_secs(idle)}")
    return "**AFK (no movement for 5+ min)**\n" + "\n".join(lines) if lines else "Nobody is AFK."


def _cmd_alive(team, args: str, size: int) -> str:
    now = int(_time_module.time())
    members = team.members
    if args:
        members = [m for m in members if args.lower() in m.name.lower()]
        if not members:
            return f"No team member found matching `{args}`."
    lines = []
    for m in members:
        if m.is_alive:
            since = f" for {_fmt_elapsed(now - m.spawn_time)}" if m.spawn_time else ""
            lines.append(f"> **{m.name}** - alive{since}")
        else:
            ago = f" {_fmt_elapsed(now - m.death_time)} ago" if m.death_time else ""
            lines.append(f"> **{m.name}** - dead{ago} @ {describe_position(m.x, m.y, size)}")
    alive = sum(1 for m in team.members if m.is_alive)
    return f"**Team Status ({alive}/{len(team.members)} alive)**\n" + "\n".join(lines)


async def _cmd_leader(socket, team, args: str, ctx, discord_id: str) -> str:
    if not args:
        leader = next((m.name for m in team.members if m.steam_id == team.leader_steam_id), "unknown")
        return f"Team leader: **{leader}**\nUse `!leader <name>` to transfer leadership."
    match = next((m for m in team.members if args.lower() in m.name.lower()), None)
    if not match:
        return f"No team member found matching `{args}`."
    try:
        result = await socket.promote_to_team_leader(match.steam_id)
        if isinstance(result, RustError):
            return f"Error: {result.reason} (only the current leader can transfer leadership)"
        return f"**{match.name}** is now team leader."
    except Exception as e:
        return f"Could not transfer leadership: `{e}`"


# ── Events ────────────────────────────────────────────────────────────────────

def _age(skey: str, marker_id: int) -> str:
    first = event_tracker.first_seen(skey, marker_id)
    return f" - active for {fmt_secs(_time_module.time() - first)}" if first else ""


def _cmd_single_event(mtype: int, markers, map_data: dict, skey: str, name: str) -> str:
    found = [m for m in markers if m.type == mtype]
    label = EVENT_NAMES[mtype]
    if not found:
        return f"**{name}** - No {label} on the map right now."
    lines = []
    for m in found:
        extra = ""
        if mtype == CARGO_SHIP:
            crates = sum(1 for c in markers if c.type == LOCKED_CRATE and
                         distance(c.x, c.y, m.x, m.y) <= CARGO_CRATE_DISTANCE)
            extra = f" - {crates} locked crate(s) on board"
        lines.append(f"> {describe_position(m.x, m.y, map_data['size'])}{_age(skey, m.id)}{extra}")
    return f"**{name} - {label}**\n" + "\n".join(lines)


def _cmd_events(markers, map_data: dict, skey: str, name: str) -> str:
    size = map_data["size"]
    lines = []
    for mtype in (CARGO_SHIP, PATROL_HELI, CH47, TRAVELLING_VENDOR):
        for m in markers:
            if m.type == mtype:
                lines.append(f"> **{EVENT_NAMES[mtype]}** @ {describe_position(m.x, m.y, size)}{_age(skey, m.id)}")
    crates = rig_crates(markers, map_data.get("rigs", {}))
    for rig in (LARGE_RIG, SMALL_RIG):
        trig = event_tracker.rig_triggered_at(skey, rig)
        if trig and _time_module.time() - trig < HACKABLE_CRATE_UNLOCK_SECS + 600:
            left = HACKABLE_CRATE_UNLOCK_SECS - (_time_module.time() - trig)
            state = f"crate unlocks in ~{fmt_secs(left)}" if left > 0 else "crate should be unlocked"
            lines.append(f"> **{RIG_NAMES[rig]}** triggered - {state}")
        elif crates[rig]:
            lines.append(f"> **{RIG_NAMES[rig]}** - locked crate up")
    explosions = [m for m in markers if m.type == EXPLOSION]
    for m in explosions:
        lines.append(f"> Explosion @ {describe_position(m.x, m.y, size)}{_age(skey, m.id)}")
    if not lines:
        return f"**{name}** - No active events right now."
    return f"**{name} - Active Events**\n" + "\n".join(lines)


def _cmd_oil_rig(rig: str, markers, map_data: dict, skey: str, name: str) -> str:
    label = RIG_NAMES[rig]
    rigs = map_data.get("rigs", {})
    if rig not in rigs:
        return f"**{name}** - This map has no {label}."
    now = _time_module.time()
    trig = event_tracker.rig_triggered_at(skey, rig)
    crates = rig_crates(markers, rigs)[rig]
    if trig and now - trig < HACKABLE_CRATE_UNLOCK_SECS + 600:
        left = HACKABLE_CRATE_UNLOCK_SECS - (now - trig)
        status = (f"Triggered {fmt_secs(now - trig)} ago - crate unlocks in ~**{fmt_secs(left)}**"
                  if left > 0 else f"Triggered {fmt_secs(now - trig)} ago - crate should be **unlocked**")
    elif crates:
        status = "Locked crate is up (not triggered)"
    else:
        status = "No locked crate - looted or respawning"
    grid = describe_position(*rigs[rig], map_data["size"])
    return f"**{name} - {label}** ({grid})\n> {status}"


def cmd_game_question(query: str) -> str:
    answer = local_data.answer_question(query)
    if answer:
        return answer
    return f"Unknown command: `{query.split()[0]}`. Try `!help`."


# ── Formatting helpers ────────────────────────────────────────────────────────

def _fmt_ts(ts: int) -> str:
    if not ts:
        return "Unknown"
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%b %d, %Y %H:%M UTC")
    except Exception:
        return str(ts)


def _fmt_elapsed(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    if seconds < 86400:
        return f"{seconds // 3600}h {(seconds % 3600) // 60}m"
    return f"{seconds // 86400}d {(seconds % 86400) // 3600}h"
