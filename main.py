"""
main.py
--------
Entry point for the Rust+ Companion Bot.  Run: python main.py

.env:
    DISCORD_TOKEN=...
    COMMAND_CHANNEL_ID=123        # 0 = respond in every channel
    NOTIFICATION_CHANNEL_ID=123   # events, deaths, alarms, status embed
    CHAT_RELAY_CHANNEL_ID=123     # optional: team chat <-> Discord
    VOICE_CHANNEL_ID=123          # optional: raid alarm sound if the owner is not in voice
    RAID_ALARM_SOUND=alarm.mp3    # optional: needs ffmpeg
    RAID_ALARM_TTS=0              # optional: 1 = Discord TTS for alarms
    STATUS_EMBED=1                # optional: 0 disables the live status embed
    UPKEEP_WARN_HOURS=24,6,1      # optional: TC upkeep warning thresholds (hours)
    TIMEZONE=Europe/Brussels      # optional: day boundaries for !peak (default: bot's clock)
    HUB_URL=wss://.../bot         # optional: web chat through Bot Hub
    HUB_TOKEN=...                 # optional: this bot's token from the hub's BOT_TOKENS
"""

import asyncio
import io
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

import discord
from dotenv import load_dotenv
from rustplus import RustError

import game_data
import secret_store
from auto_renew import renewer
from automations import runner as automation_runner
from twitch_drops import checker as drops_checker
from commands import handle_query
from death_tracker import death_tracker, format_death_embed
from devices import device_store, TYPE_LABELS
from error_logger import setup_error_logging
from hub_bridge import bind_hub
from multi_user_auth import UserManager, server_display_name, fmt_remaining
from raid_alarm import raid_alarm
from rust_events import map_cache, event_tracker, time_tracker, team_activity
from server_manager_multiuser import MultiUserServerManager
from status_embed import build_server_status_embed
from server_watch import wipe_watch, pop_history, queue_alerts
from storage_monitor import read_storage, diff_items, fmt_upkeep, next_upkeep_level, check_stock_alerts
from timers import timer_manager
from vending import vend_store, vend_tracker

# ---------------------------------------------------------------------------
# Logging / environment
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
setup_error_logging("errors.log")
# rustplus attaches its own DEBUG console handler unless the logger already has one
_rp_log = logging.getLogger("rustplus.py")
_rp_log.addHandler(logging.NullHandler())
_rp_log.setLevel(logging.WARNING)
log = logging.getLogger("Bot")

load_dotenv()


def _env_int(name: str) -> int:
    try:
        return int(os.getenv(name, "0") or 0)
    except ValueError:
        log.warning("%s is not a number - ignoring", name)
        return 0


TOKEN = os.getenv("DISCORD_TOKEN", "")
COMMAND_CHANNEL_ID = _env_int("COMMAND_CHANNEL_ID")
NOTIFY_CHANNEL_ID = _env_int("NOTIFICATION_CHANNEL_ID")
CHAT_RELAY_ID = _env_int("CHAT_RELAY_CHANNEL_ID")
VOICE_CHANNEL_ID = _env_int("VOICE_CHANNEL_ID")
RAID_ALARM_TTS = os.getenv("RAID_ALARM_TTS", "0") == "1"
STATUS_EMBED = os.getenv("STATUS_EMBED", "1") != "0"
COMMAND_PREFIX = "!"
BOT_CHAT_PREFIX = "[Bot]"

POLL_INTERVAL = 30          # events / deaths / team
STORAGE_INTERVAL = 60       # storage monitors
STATUS_INTERVAL = 60        # live status embed
RECONNECT_INTERVAL = 120
TOKEN_CHECK_INTERVAL = 3600

STATUS_FILE = Path("status_messages.json")

if not TOKEN:
    log.error("DISCORD_TOKEN is not set in .env - cannot start.")
    sys.exit(1)

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
bot = discord.Client(intents=intents)
raid_alarm.attach(bot, VOICE_CHANNEL_ID)

# Credential files: owner-only permissions (Linux)
secret_store.harden_permissions("users.json", "secret.key", ".env", "rustplus.config.json")

user_manager = UserManager()
manager = MultiUserServerManager(user_manager)
renewer.configure(user_manager, lambda uid, text: _dm(uid, text))
drops_checker.configure(user_manager, lambda uid, text: _dm(uid, text))
automation_runner.configure(lambda uid, skey: _automation_socket(uid, skey),
                            lambda uid, text: _notify(f"<@{uid}> {text}"))

_started = False
_recent_chat: dict = {}        # dedupe team chat across registered teammates
_sent_to_game: dict = {}       # messages we sent, so we don't relay them back
_status_messages: dict = {}
_last_reconnect_try: dict = {}
_hub_task = None             # Bot Hub web chat connection


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _channel_allowed(message: discord.Message) -> bool:
    if isinstance(message.channel, discord.DMChannel):
        return True
    if COMMAND_CHANNEL_ID == 0:
        return True
    return message.channel.id in (COMMAND_CHANNEL_ID, CHAT_RELAY_ID)


async def _send_response(channel, response) -> None:
    """Send a string, embed, or (caption, bytes) tuple."""
    if response is None:
        return
    if isinstance(response, discord.Embed):
        await channel.send(embed=response)
    elif isinstance(response, tuple) and len(response) == 2:
        caption, img_bytes = response
        if isinstance(img_bytes, bytes):
            await channel.send(content=caption, file=discord.File(io.BytesIO(img_bytes), filename="map.jpg"))
        else:
            await channel.send(content=caption)
    else:
        text = str(response)
        chunks, current = [], ""
        for line in text.splitlines(keepends=True):
            while len(line) > 1990:
                chunks.append(line[:1990])
                line = line[1990:]
            if len(current) + len(line) > 1990:
                chunks.append(current)
                current = line
            else:
                current += line
        if current:
            chunks.append(current)
        for chunk in chunks:
            await channel.send(chunk)


async def _notify(content=None, embed=None):
    ch = bot.get_channel(NOTIFY_CHANNEL_ID) if NOTIFY_CHANNEL_ID else None
    if ch:
        try:
            await ch.send(content=content, embed=embed)
        except Exception as e:
            log.error("Notification send failed: %s", e)


async def _dm(discord_id: str, content=None, embed=None):
    try:
        user = bot.get_user(int(discord_id)) or await bot.fetch_user(int(discord_id))
        await user.send(content=content, embed=embed)
    except Exception as e:
        log.warning("Could not DM %s: %s", discord_id, e)


def _to_game_text(response) -> list:
    """Convert a command response to short plain-text team chat lines."""
    if response is None:
        return []
    if isinstance(response, discord.Embed):
        parts = [response.title or ""]
        if response.description:
            parts.append(response.description)
        parts += [f"{f.name}: {f.value}" for f in response.fields]
        text = "\n".join(parts)
    elif isinstance(response, tuple):
        text = str(response[0])
    else:
        text = str(response)
    text = re.sub(r"<@!?\d+>", "", text)
    text = re.sub(r"\[([^\]]+)\]\(<?[^)]+>?\)", r"\1", text)
    text = text.replace("**", "").replace("`", "").replace("__", "")
    lines = [ln.lstrip("> ").strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    out, current = [], ""
    for ln in lines:
        candidate = f"{current} | {ln}" if current else ln
        if len(candidate) > 120:
            if current:
                out.append(current)
            current = ln[:120]
        else:
            current = candidate
    if current:
        out.append(current)
    return out[:4]


def _seen(cache: dict, key, ttl: float = 120) -> bool:
    now = time.time()
    for k, ts in list(cache.items()):
        if now - ts > ttl:
            del cache[k]
    if key in cache:
        return True
    cache[key] = now
    return False


async def _send_team_chat(socket, text: str):
    _seen(_sent_to_game, text.strip(), ttl=60)
    await socket.send_team_message(text)


def _load_status_messages():
    global _status_messages
    try:
        if STATUS_FILE.exists():
            _status_messages = json.loads(STATUS_FILE.read_text())
    except Exception:
        _status_messages = {}


def _save_status_messages():
    try:
        STATUS_FILE.write_text(json.dumps(_status_messages))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Discord events
# ---------------------------------------------------------------------------

@bot.event
async def on_ready():
    global _started, _hub_task
    log.info("Logged in as %s (ID: %s) - discord.py %s", bot.user, bot.user.id, discord.__version__)
    if _started:
        return  # on_ready fires again after gateway reconnects
    _started = True
    _load_status_messages()

    async def _timer_notify(label: str, text: str):
        await _notify(f"[Timer] **{text}** ({label})")
    timer_manager.set_notify_callback(_timer_notify)

    manager.set_fcm_handlers(
        on_server_paired=_on_server_paired,
        on_entity_paired=_on_entity_paired,
        on_alarm=_on_alarm,
        on_server_key_changed=_on_server_key_changed,
    )
    manager.on_team_message(_on_team_message)
    await manager.start_all_fcm_listeners()

    await game_data.ensure_loaded()
    asyncio.create_task(game_data.refresh_loop())
    asyncio.create_task(timer_manager.run_loop())
    asyncio.create_task(_reconnect_loop())
    asyncio.create_task(_poll_loop())
    asyncio.create_task(_storage_loop())
    asyncio.create_task(_token_check_loop())
    if STATUS_EMBED:
        asyncio.create_task(_status_loop())

    # Optional web chat through Bot Hub (HUB_URL + HUB_TOKEN in .env)
    hub = bind_hub(bot, manager, user_manager)
    if hub:
        _hub_task = asyncio.create_task(hub.client.run(), name="bot-hub")
    log.info("Bot is ready.")


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    # Chat relay: Discord -> in-game team chat
    if CHAT_RELAY_ID and message.channel.id == CHAT_RELAY_ID and \
            not message.content.startswith(COMMAND_PREFIX):
        await _relay_discord_to_game(message)
        return

    if not message.content.startswith(COMMAND_PREFIX) or not _channel_allowed(message):
        return
    query = message.content[len(COMMAND_PREFIX):].strip()
    if not query:
        return

    async with message.channel.typing():
        try:
            response = await handle_query(query=query, manager=manager, user_manager=user_manager,
                                          ctx=message, discord_id=str(message.author.id))
            await _send_response(message.channel, response)
        except Exception as e:
            log.error("Unhandled error in handle_query: %s", e, exc_info=True)
            await message.channel.send(f"An error occurred: `{type(e).__name__}: {e}`")


async def _relay_discord_to_game(message: discord.Message):
    if not message.content.strip():
        return
    sender_id = str(message.author.id)
    connected = manager.connected_users()
    uid = sender_id if sender_id in connected else next(iter(connected), None)
    if not uid:
        await message.add_reaction("❌")
        return
    text = f"[{message.author.display_name}] {message.clean_content}"[:256]
    try:
        socket = await manager.get_live_socket(uid)
        await _send_team_chat(socket, text)
        await message.add_reaction("✅")
    except Exception as e:
        log.warning("Relay to game failed: %s", e)
        await message.add_reaction("❌")


# ---------------------------------------------------------------------------
# FCM handlers
# ---------------------------------------------------------------------------

async def _on_server_paired(discord_id: str, server: dict, error):
    user = user_manager.get_user(discord_id)
    who = user["discord_name"] if user else discord_id
    name = server_display_name(server)
    if error:
        await _dm(discord_id, f"Paired **{name}**, but connecting failed:\n{error}")
    else:
        await _dm(discord_id, f"Paired and connected to **{name}**. Try `!status`.")
    await _notify(f"[Paired] **{who}** paired **{name}**")


async def _on_entity_paired(discord_id: str, server: dict, entity_id: int, entity_type: str, entity_name: str):
    existing = device_store.find_by_entity(discord_id, server["key"], entity_id)
    if existing:
        await _dm(discord_id, f"{TYPE_LABELS.get(entity_type, 'Device')} **{existing['name']}** "
                              f"re-paired on **{server_display_name(server)}**.")
        return
    dtype = entity_type if entity_type in ("switch", "alarm", "storage") else "switch"
    name = device_store.auto_name(discord_id, server["key"], dtype, entity_name)
    ok, msg, _ = device_store.add(discord_id, server["key"], name, entity_id, dtype)
    usage = {
        "switch": f"`!sson {name}` / `!ssoff {name}`",
        "alarm": "raid alerts via DM (`!raidalarm`)",
        "storage": f"`!viewsm {name}` / `!tc`",
    }[dtype]
    await _dm(discord_id, f"{msg}\nServer: **{server_display_name(server)}**\nUse: {usage}\n"
                          f"Rename it with `!rename {name} <new name>`.")


async def _on_alarm(discord_id: str, server, title: str, message: str):
    name = server_display_name(server) if server else "Rust server"

    async def run_automations():
        # Switch turrets / lights first - every second counts
        try:
            skey = server["key"] if server else manager.get_active_server_key(discord_id)
            result = await automation_runner.on_alarm(discord_id, skey, title)
            if result:
                await _notify(f"{result}  _({name})_")
        except Exception as e:
            log.error("Automations for %s failed: %s", discord_id, e, exc_info=True)

    await asyncio.gather(
        run_automations(),
        raid_alarm.trigger(bot, discord_id, name, title, message,
                           NOTIFY_CHANNEL_ID, VOICE_CHANNEL_ID, RAID_ALARM_TTS))


async def _automation_socket(discord_id: str, server_key: str):
    """Live socket for the user's server, or None when they're on another server / offline."""
    active = manager.get_active_server_for_user(discord_id)
    if not active or active["key"] != server_key:
        return None
    try:
        return await manager.get_live_socket(discord_id)
    except Exception as e:
        log.warning("Automation: no connection for %s: %s", discord_id, e)
        return None


async def _on_server_key_changed(discord_id: str, old_key: str, new_key: str):
    log.info("Moving data for %s from %s to %s", discord_id, old_key, new_key)
    device_store.move_server(discord_id, old_key, new_key)
    vend_store.move_server(discord_id, old_key, new_key)
    queue_alerts.move_server(discord_id, old_key, new_key)
    wipe_watch.move_server(old_key, new_key)
    pop_history.move_server(old_key, new_key)
    death_tracker.move_server(old_key, new_key)


# ---------------------------------------------------------------------------
# Team chat: relay + in-game commands
# ---------------------------------------------------------------------------

async def _on_team_message(discord_id: str, server: dict, event):
    msg = event.message
    if getattr(event, "is_clan", False):
        return
    text = (msg.message or "").strip()
    if _seen(_recent_chat, (server["key"], msg.steam_id, msg.time, text)):
        return
    from_bot = text.startswith(BOT_CHAT_PREFIX) or text in _sent_to_game

    if CHAT_RELAY_ID and not from_bot:
        ch = bot.get_channel(CHAT_RELAY_ID)
        if ch:
            embed = discord.Embed(description=discord.utils.escape_mentions(text)[:4000], color=0xCE422B)
            embed.set_author(name=f"{msg.name} (in-game)")
            embed.set_footer(text=server_display_name(server))
            try:
                await ch.send(embed=embed)
            except discord.HTTPException as e:
                log.error("Relay send failed: %s", e)

    if from_bot or not text.startswith(COMMAND_PREFIX):
        return
    query = text[len(COMMAND_PREFIX):].strip()
    if not query:
        return
    # Run as the teammate who typed it if they're registered and on this server,
    # so their own devices (switches, monitors) are found.
    for uid, srv in manager.connected_users().items():
        user = user_manager.get_user(uid)
        if srv["key"] == server["key"] and user and int(user["steam_id"]) == int(msg.steam_id):
            discord_id = uid
            break
    try:
        response = await handle_query(query=query, manager=manager, user_manager=user_manager,
                                      ctx=None, discord_id=discord_id, source="ingame")
        lines = _to_game_text(response)
        if lines:
            socket = await manager.get_live_socket(discord_id)
            for line in lines:
                await _send_team_chat(socket, f"{BOT_CHAT_PREFIX} {line}")
    except Exception as e:
        log.warning("In-game command '%s' failed: %s", query, e)


# ---------------------------------------------------------------------------
# Background loops
# ---------------------------------------------------------------------------

def _one_socket_per_server():
    """Yield (server_key, server, discord_id, socket) once per unique server."""
    seen = set()
    for uid, server in manager.connected_users().items():
        if server["key"] in seen:
            continue
        seen.add(server["key"])
        yield server["key"], server, uid, manager.get_socket_for_user(uid)


async def _reconnect_loop():
    """Connect everyone to their last server at startup and after drops."""
    await bot.wait_until_ready()
    while not bot.is_closed():
        for uid in user_manager.all_user_ids():
            if uid in manager.connected_users():
                continue
            key = manager.get_active_server_key(uid)
            if not key:
                continue
            if time.time() - _last_reconnect_try.get(uid, 0) < RECONNECT_INTERVAL:
                continue
            state, _ = user_manager.auth_token_status(uid)
            server = user_manager.get_user_server(uid, key)
            if server and server.get("relay_server_id") and state in ("missing", "expired"):
                continue
            _last_reconnect_try[uid] = time.time()
            try:
                await manager.connect_for_user(uid, key)
            except Exception as e:
                log.info("Reconnect for %s failed: %s", uid, str(e).splitlines()[0])
        await asyncio.sleep(15)


async def _poll_loop():
    """Events, deaths, AFK tracking - once per server."""
    await bot.wait_until_ready()
    await asyncio.sleep(10)
    while not bot.is_closed():
        for skey, server, uid, socket in list(_one_socket_per_server()):
            try:
                info = await socket.get_info()
                if not isinstance(info, RustError):
                    if wipe_watch.check(skey, info.wipe_time):
                        map_cache.invalidate(skey)
                        await _on_wipe(skey, server)
                    pop_history.record(skey, info.players, info.max_players, info.queued_players,
                                       info.wipe_time)
                    for to_uid, below in queue_alerts.update(skey, info.queued_players):
                        await _dm(to_uid, f"[Queue] **{server_display_name(server)}**: queue is down to "
                                          f"**{info.queued_players}** (below {below}) - "
                                          f"{info.players}/{info.max_players} online.")
                map_data = await map_cache.get(skey, socket)
                markers = await socket.get_markers()
                if not isinstance(markers, RustError):
                    for text in event_tracker.update(skey, markers, map_data):
                        await _notify(f"[Event] {text}  _({server_display_name(server)})_")
                    for to_uid, text in vend_tracker.update(skey, markers, map_data["size"], vend_store,
                                                            server_display_name(server)):
                        await _dm(to_uid, text)

                team = await socket.get_team_info()
                if not isinstance(team, RustError):
                    team_activity.update(skey, team)
                    for death in death_tracker.process_team(skey, team, map_data["size"]):
                        await _notify(embed=format_death_embed(death, server_display_name(server)))

                t = await socket.get_time()
                if not isinstance(t, RustError):
                    time_tracker.update(skey, t)
            except Exception as e:
                log.debug("Poll failed for %s: %s", skey, e)
        await asyncio.sleep(POLL_INTERVAL)


async def _storage_loop():
    """Storage monitor change notifications + TC upkeep warnings."""
    await bot.wait_until_ready()
    await asyncio.sleep(20)
    while not bot.is_closed():
        connected = manager.connected_users()
        for uid, skey, dev in list(device_store.all_of_type("storage")):
            server = connected.get(uid)
            if not server or server["key"] != skey:
                continue
            try:
                data = await read_storage(manager.get_socket_for_user(uid), dev["entity_id"])
            except Exception as e:
                log.debug("Storage read %s failed: %s", dev["name"], e)
                continue
            old = dev.get("last_items")
            changes = diff_items(old, data["items"]) if old is not None else []
            updates = {"last_items": data["items"]}
            if changes:
                text = ", ".join(changes)
                await _notify(f"[Storage] **{dev['name']}** changed: {text[:1500]}  "
                              f"_({server_display_name(server)})_")
            if data["is_tc"]:
                await _check_upkeep(uid, server, dev, data["upkeep_secs"] or 0, updates)
            if dev.get("stock_alerts"):
                alerts = {k: dict(v) for k, v in dev["stock_alerts"].items()}
                for item, qty, below in check_stock_alerts(alerts, data["by_id"]):
                    await _notify(f"[Stock] <@{uid}> **{dev['name']}**: {item} is down to **{qty:,}** "
                                  f"(alert below {below:,})  _({server_display_name(server)})_")
                updates["stock_alerts"] = alerts
            device_store.update(uid, skey, dev["name"], **updates)
        await asyncio.sleep(STORAGE_INTERVAL)


async def _on_wipe(skey: str, server: dict):
    """The map was wiped: paired devices no longer exist, old deaths don't matter."""
    name = server_display_name(server)
    removed = device_store.clear_server(skey)
    death_tracker.clear_history(skey)
    log.info("Wipe detected on %s - removed devices: %s", name, removed)
    text = f"[Wipe] **{name}** was wiped. Death history cleared"
    if removed:
        text += ", and these paired devices were removed (they're gone with the map): " + "; ".join(
            f"<@{uid}> {', '.join(names)}" for uid, names in removed.items())
    await _notify(text + ". Vending watches, queue alerts and population history are kept.")
    for uid, names in removed.items():
        await _dm(uid, f"**{name}** wiped - I removed your paired devices ({', '.join(names)}). "
                       "Pair the new ones in-game and they're added automatically.")


async def _check_upkeep(uid: str, server: dict, dev: dict, secs: float, updates: dict):
    """Warn once per threshold crossed (UPKEEP_WARN_HOURS) and when the base starts decaying.
    Topping the TC up re-arms the warnings."""
    previous = dev.get("upkeep_level", 0)
    level, warn = next_upkeep_level(previous, secs)
    if level != previous:
        updates["upkeep_level"] = level
    if not warn:
        return
    if secs <= 0:
        text, game = (f"TC **{dev['name']}** is **DECAYING** - no upkeep left!",
                      f"TC {dev['name']} is DECAYING - no upkeep left!")
    else:
        text, game = (f"TC **{dev['name']}** upkeep: **{fmt_upkeep(secs)}** left - add resources!",
                      f"TC {dev['name']} upkeep: {fmt_upkeep(secs)} left - add resources!")
    await _notify(f"[Upkeep] <@{uid}> {text}  _({server_display_name(server)})_")
    try:
        await _send_team_chat(manager.get_socket_for_user(uid), f"{BOT_CHAT_PREFIX} {game}")
    except Exception as e:
        log.debug("Upkeep team chat warning failed: %s", e)


async def _status_loop():
    """Keep one live status embed per server in the notification channel (edited in place)."""
    await bot.wait_until_ready()
    await asyncio.sleep(15)
    while not bot.is_closed():
        ch = bot.get_channel(NOTIFY_CHANNEL_ID) if NOTIFY_CHANNEL_ID else None
        if ch:
            for skey, server, uid, socket in list(_one_socket_per_server()):
                try:
                    markers = await socket.get_markers()
                    embed = await build_server_status_embed(
                        server, socket, user_manager.get_user(uid),
                        None if isinstance(markers, RustError) else markers)
                    msg_id = _status_messages.get(skey)
                    msg = None
                    if msg_id:
                        try:
                            msg = await ch.fetch_message(int(msg_id))
                        except discord.NotFound:
                            msg = None
                    if msg:
                        await msg.edit(embed=embed)
                    else:
                        msg = await ch.send(embed=embed)
                        _status_messages[skey] = msg.id
                        _save_status_messages()
                except Exception as e:
                    log.debug("Status update for %s failed: %s", skey, e)
        await asyncio.sleep(STATUS_INTERVAL)


async def _token_check_loop():
    """DM users before / when their Rust+ auth token expires."""
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            await renewer.check_all()
        except Exception as e:
            log.error("Auto-renew check failed: %s", e, exc_info=True)
        try:
            await drops_checker.check_all()
        except Exception as e:
            log.error("Twitch drops check failed: %s", e, exc_info=True)
        for uid in user_manager.all_user_ids():
            if renewer.enabled(uid) and not renewer.failing(uid):
                continue  # auto-renew handles it (and DMs on repeated failure)
            state, left = user_manager.auth_token_status(uid)
            user = user_manager.get_user(uid)
            if state in ("expiring", "expired") and user.get("auth_warned_for") != user.get("auth_token_expires"):
                when = "has **expired**" if state == "expired" else f"expires in **{fmt_remaining(left)}**"
                await _dm(uid, f"Your Rust+ auth token {when}. The bot can't connect to your servers "
                               "without it.\nRe-run `pair.bat`, then DM me `!register` with the new "
                               "rustplus.config.json - your servers and devices are kept."
                               + ("" if renewer.enabled(uid) else
                                  " Tip: DM me `!steamlogin` once and I renew it automatically from now on."))
                user_manager.mark_token_warned(uid)
        await asyncio.sleep(TOKEN_CHECK_INTERVAL)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    log.info("Starting Rust+ Companion Bot...")
    try:
        bot.run(TOKEN, log_handler=None)
    except discord.LoginFailure:
        log.error("Invalid Discord token. Check your .env file.")
    except KeyboardInterrupt:
        log.info("Shutdown requested.")
    finally:
        # FCM listener threads block on sockets; exit without waiting for them.
        logging.shutdown()
        os._exit(0)
