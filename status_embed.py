"""
status_embed.py
────────────────────────────────────────────────────────────────────────────
Server status embed builder - shared between main.py and commands.py
"""

import asyncio
import logging
import time

import discord
from rustplus import RustError

from rust_events import time_tracker, fmt_secs, EVENT_NAMES

log = logging.getLogger("StatusEmbed")


def _parse_time_to_float(t) -> float:
    """Parse "19:21", "19.35" or 19.35 into hours as float (0.0 on error)."""
    try:
        if isinstance(t, (int, float)):
            return float(t)
        if isinstance(t, str) and ":" in t:
            h, _, m = t.partition(":")
            return int(h) + int(m or 0) / 60.0
        return float(t)
    except (ValueError, TypeError, AttributeError):
        return 0.0


def _fmt_time_val(t) -> str:
    """Format a time value as 12-hour clock."""
    try:
        f = _parse_time_to_float(t)
        h, m = int(f), int(round((f - int(f)) * 60))
        if m == 60:
            h, m = h + 1, 0
        h %= 24
        return f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"
    except Exception:
        return str(t)


def _title_name(server: dict) -> str:
    return server.get("name") or server.get("ip") or "Rust server"


def _connect_value(server: dict):
    if server.get("ip") and server.get("port"):
        return f"`client.connect {server['ip']}:{server['port']}`"
    return None


def _build_minimal_embed(server: dict, status: str) -> discord.Embed:
    embed = discord.Embed(title=f"[!] {_title_name(server)}", description=status,
                          color=0xFFA500, timestamp=discord.utils.utcnow())
    connect = _connect_value(server)
    if connect:
        embed.add_field(name="Connect", value=connect)
    return embed


async def build_server_status_embed(server: dict, socket, user_info: dict = None,
                                    markers=None) -> discord.Embed:
    """Build a rich server status embed with live data."""
    try:
        info = await asyncio.wait_for(socket.get_info(), timeout=10.0)
        time_obj = await asyncio.wait_for(socket.get_time(), timeout=10.0)
        if isinstance(info, RustError):
            raise RuntimeError(f"get_info failed: {info.reason}")
        if isinstance(time_obj, RustError):
            raise RuntimeError(f"get_time failed: {time_obj.reason}")

        key = server.get("key", "")
        time_tracker.update(key, time_obj)
        is_day, secs = time_tracker.seconds_until_change(key, time_obj)

        wipe_ts = info.wipe_time or 0
        wipe_days = (time.time() - wipe_ts) / 86400 if wipe_ts else 0

        players = f"{info.players}/{info.max_players}"
        if info.queued_players:
            players += f" ({info.queued_players} queued)"

        embed = discord.Embed(title=f"[ONLINE] {info.name or _title_name(server)}",
                              color=0xCE422B, timestamp=discord.utils.utcnow())
        embed.add_field(name="Players", value=players, inline=True)
        embed.add_field(name="Time",
                        value=f"{'[Day]' if is_day else '[Night]'} {_fmt_time_val(time_obj.raw_time)}",
                        inline=True)
        embed.add_field(name="Next Phase",
                        value=f"{'Night' if is_day else 'Day'} in {fmt_secs(secs)}", inline=True)
        embed.add_field(name="Since Wipe", value=f"{wipe_days:.1f} days", inline=True)
        embed.add_field(name="Map", value=f"{info.map} ({info.size})", inline=True)
        embed.add_field(name="Seed", value=f"`{info.seed}`", inline=True)

        if markers is not None:
            active = sorted({EVENT_NAMES[m.type] for m in markers
                             if m.type in EVENT_NAMES and m.type != 2})
            embed.add_field(name="Events", value=", ".join(active) if active else "None", inline=False)

        connect = _connect_value(server)
        if connect:
            embed.add_field(name="Connect", value=connect, inline=False)

        footer = "Updates every minute"
        if user_info:
            footer = f"Connected via {user_info.get('discord_name', 'user')} | " + footer
        embed.set_footer(text=footer)
        return embed

    except asyncio.TimeoutError:
        log.warning("Server status timeout for %s", _title_name(server))
        return _build_minimal_embed(server, "[!] Connection timeout")
    except Exception as e:
        log.error("Error building status embed: %s", e)
        return _build_minimal_embed(server, f"[!] Error: {str(e)[:80]}")
