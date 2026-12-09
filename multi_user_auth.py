"""
multi_user_auth.py
────────────────────────────────────────────────────────────────────────────
Allows multiple Discord users to pair their own Rust+ accounts with the bot.

How it works:
1. Each user runs their own FCM registration (pair.bat / rustplus.js fcm-register)
2. They DM the bot `!register` with the generated rustplus.config.json attached
3. The bot stores their FCM credentials + Rust+ auth token
4. When someone uses a command, the bot uses THEIR credentials

Since the Nov 5, 2026 Rust update, game servers no longer accept direct Rust+
connections on the app port. Connections go through the Facepunch relay
(wss://companion-rust.facepunch.com/socket/<server id>), which needs the
user's `rustplus_auth_token` (valid ~14 days). Pairing notifications now carry
a server `id` instead of ip/port.
"""

import base64
import json
import logging
import time
import urllib.parse
from pathlib import Path
from typing import Optional, Dict
import discord

import secret_store
from steam_auth import token_hash

log = logging.getLogger("MultiUserAuth")

USERS_FILE = Path("users.json")

# Warn users this long before their Rust+ auth token expires
TOKEN_WARN_BEFORE_SECS = 48 * 3600


# ── Helpers ───────────────────────────────────────────────────────────────────

def make_server_key(ip: Optional[str] = None, port=None,
                    relay_server_id: Optional[str] = None) -> str:
    """
    Stable key for a paired server.
    Relay servers (post Nov 2026): "relay-<id>"
    Legacy servers (direct ip:port): "ip:port"
    """
    if relay_server_id:
        return f"relay-{relay_server_id}"
    return f"{ip}:{port}"


def server_display_name(server: dict) -> str:
    return server.get("name") or server.get("ip") or server.get("key", "Unknown server")


def normalise_auth_token(token: str) -> str:
    token = (token or "").strip().strip('"')
    if "%" in token:
        token = urllib.parse.unquote(token)
    return token


def parse_auth_token(token: str) -> dict:
    """
    Decode the payload part of a Rust+ auth token ("<b64 payload>.<signature>").
    Returns {} when the token cannot be parsed.
    """
    token = normalise_auth_token(token)
    if not token:
        return {}
    try:
        payload_b64 = token.split(".")[0]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        decoded = base64.urlsafe_b64decode(payload_b64)
        payload = json.loads(decoded)
        return payload if isinstance(payload, dict) else {}
    except Exception as exc:
        log.debug("Could not parse rustplus_auth_token: %s", exc)
        return {}


def auth_token_steam_id(payload: dict) -> Optional[int]:
    raw_id = payload.get("steamId") or payload.get("steam_id")
    try:
        return int(str(raw_id)) if raw_id else None
    except ValueError:
        return None


def auth_token_expiry(payload: dict) -> Optional[int]:
    """Expiry as unix seconds (accepts `exp`/`expiresAt`, seconds or ms)."""
    raw = payload.get("exp") or payload.get("expiresAt") or payload.get("expires_at")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if value > 10_000_000_000:  # milliseconds
        value //= 1000
    return value


def fmt_remaining(seconds: float) -> str:
    seconds = int(seconds)
    if seconds <= 0:
        return "expired"
    days, rem = divmod(seconds, 86400)
    hours = rem // 3600
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {(rem % 3600) // 60}m"


def _normalize_fcm_config(raw: dict) -> dict:
    """
    Accept both config formats.

    Old format (old pair.bat): {"gcm": {...}, "fcm": {...}}
    New format (rustplus.js fcm-register):
        {
          "fcm_credentials": {"gcm": {...}, "fcm": {...}},
          "expo_push_token": "...",
          "rustplus_auth_token": "<payload>.<signature>"
        }

    Returns dict with keys: fcm_credentials, steam_id, auth_token, auth_expires, expo_push_token
    """
    creds = raw.get("fcm_credentials", raw)
    token = normalise_auth_token(raw.get("rustplus_auth_token", ""))
    payload = parse_auth_token(token)
    return {
        "fcm_credentials": creds,
        "steam_id": auth_token_steam_id(payload),
        "auth_token": token or None,
        "auth_expires": auth_token_expiry(payload),
        "expo_push_token": raw.get("expo_push_token") or None,
    }


# ── User store ────────────────────────────────────────────────────────────────

class UserManager:
    """
    Manages multiple users' Rust+ credentials.

    users.json schema:
    {
      "discord_user_id": {
        "discord_name": "Player",
        "steam_id": 76561198...,
        "fcm_credentials": {"gcm": {...}, "fcm": {...}},
        "rustplus_auth_token": "...",            # needed for relay connections
        "auth_token_expires": 1767225600,        # unix seconds (or null)
        "active_server": "relay-<id>",           # last used server key
        "paired_servers": {
          "relay-<id>" | "ip:port": {
            "key": "...", "name": "...", "player_token": -123,
            "relay_server_id": "..." | null, "ip": "..." | null, "port": "..." | null
          }
        }
      }
    }
    """

    def __init__(self):
        self._users: Dict = self._load()

    def _load(self) -> dict:
        if USERS_FILE.exists():
            try:
                users = json.loads(USERS_FILE.read_text(encoding="utf-8"))
                for user in users.values():
                    for key, server in user.setdefault("paired_servers", {}).items():
                        server.setdefault("key", key)
                        server.setdefault("relay_server_id", None)
                return users
            except Exception as e:
                log.warning(f"Could not load users.json: {e}")
        return {}

    def _save(self):
        try:
            # Holds credentials: owner-only permissions (0600) on Linux
            secret_store.write_private(USERS_FILE, json.dumps(self._users, indent=2))
        except Exception as e:
            log.error(f"Could not save users: {e}")

    # ── User Registration ─────────────────────────────────────────────────────
    def add_user(self, discord_id: str, discord_name: str, steam_id: int,
                 fcm_creds: dict, auth_token: Optional[str] = None,
                 auth_expires: Optional[int] = None,
                 expo_push_token: Optional[str] = None) -> bool:
        """
        Register (or refresh) a user's Rust+ credentials.
        Re-registering keeps the user's paired servers, so refreshing an
        expired auth token does not lose anything.
        """
        try:
            discord_id = str(discord_id)
            existing = self._users.get(discord_id, {})
            same_steam = existing.get("steam_id") == steam_id
            self._users[discord_id] = {
                "discord_name": discord_name,
                "steam_id": steam_id,
                "fcm_credentials": fcm_creds,
                "rustplus_auth_token": auth_token or (existing.get("rustplus_auth_token") if same_steam else None),
                "auth_token_expires": auth_expires if auth_token else (existing.get("auth_token_expires") if same_steam else None),
                "auth_warned_for": existing.get("auth_warned_for") if same_steam else None,
                "active_server": existing.get("active_server") if same_steam else None,
                "paired_servers": existing.get("paired_servers", {}) if same_steam else {},
                # Auto-renew login (encrypted Steam refresh token) survives re-registering
                "steam_login": existing.get("steam_login") if same_steam else None,
                # !drops settings (daily "Check for Missing Drops" on twitch.facepunch.com)
                "twitch_drops": existing.get("twitch_drops") if same_steam else None,
                # New FCM credentials = new push device; pair.bat already registered it
                "push": {"expo_push_token": expo_push_token,
                         "token_hash": token_hash(auth_token) if auth_token and expo_push_token else None,
                         "expires": None, "last_error": None},
            }
            self._save()
            log.info(f"Registered user: {discord_name} (Steam: {steam_id})")
            return True
        except Exception as e:
            log.error(f"Failed to add user: {e}")
            return False

    def set_auth_token(self, discord_id: str, token: str) -> tuple[bool, str]:
        user = self.get_user(discord_id)
        if not user:
            return False, "You are not registered. Use `!register` first."
        token = normalise_auth_token(token)
        payload = parse_auth_token(token)
        if not payload:
            return False, "That does not look like a Rust+ auth token."
        token_steam = auth_token_steam_id(payload)
        if token_steam and token_steam != int(user["steam_id"]):
            return False, (f"That token belongs to Steam ID `{token_steam}`, "
                           f"but you are registered as `{user['steam_id']}`.")
        user["rustplus_auth_token"] = token
        user["auth_token_expires"] = auth_token_expiry(payload)
        user["auth_warned_for"] = None
        self._save()
        return True, "Rust+ auth token updated."

    def get_auth_token(self, discord_id: str) -> Optional[str]:
        user = self.get_user(discord_id)
        return user.get("rustplus_auth_token") if user else None

    def auth_token_status(self, discord_id: str) -> tuple[str, Optional[float]]:
        """Returns (state, seconds_left) where state is missing|expired|expiring|ok|unknown."""
        user = self.get_user(discord_id)
        if not user or not user.get("rustplus_auth_token"):
            return "missing", None
        expires = user.get("auth_token_expires")
        if not expires:
            return "unknown", None
        left = expires - time.time()
        if left <= 0:
            return "expired", left
        if left <= TOKEN_WARN_BEFORE_SECS:
            return "expiring", left
        return "ok", left

    def mark_token_warned(self, discord_id: str):
        user = self.get_user(discord_id)
        if user:
            user["auth_warned_for"] = user.get("auth_token_expires")
            self._save()

    # ── Auto-renew (Steam login) ──────────────────────────────────────────────
    def set_steam_login(self, discord_id: str, refresh_token: str, steam_id: int,
                        expires: Optional[int]) -> None:
        """Store the Steam refresh token, encrypted (see secret_store)."""
        user = self.get_user(discord_id)
        if not user:
            raise KeyError("not registered")
        user["steam_login"] = {
            "refresh_token": secret_store.encrypt(refresh_token),
            "steam_id": int(steam_id),
            "expires": expires,
            "added": int(time.time()),
            "last_renewed": None,
            "last_error": None,
            "warned_for": None,
        }
        self._save()

    def get_steam_refresh_token(self, discord_id: str) -> Optional[str]:
        """Decrypted refresh token, None if not set. Raises secret_store.SecretError."""
        info = (self.get_user(discord_id) or {}).get("steam_login")
        if not info or not info.get("refresh_token"):
            return None
        return secret_store.decrypt(info["refresh_token"])

    def steam_login_info(self, discord_id: str) -> Optional[dict]:
        """Auto-renew metadata without the token itself."""
        info = (self.get_user(discord_id) or {}).get("steam_login")
        if not info:
            return None
        return {k: v for k, v in info.items() if k != "refresh_token"}

    def update_steam_login(self, discord_id: str, **fields) -> None:
        info = (self.get_user(discord_id) or {}).get("steam_login")
        if info:
            info.update({k: v for k, v in fields.items() if k != "refresh_token"})
            self._save()

    def clear_steam_login(self, discord_id: str) -> bool:
        user = self.get_user(discord_id)
        if user and user.get("steam_login"):
            user["steam_login"] = None
            self._save()
            return True
        return False

    def push_info(self, discord_id: str) -> dict:
        user = self.get_user(discord_id) or {}
        return dict(user.get("push") or {})

    def update_push(self, discord_id: str, **fields) -> None:
        user = self.get_user(discord_id)
        if user:
            if not isinstance(user.get("push"), dict):
                user["push"] = {}
            user["push"].update(fields)
            self._save()

    def drops_info(self, discord_id: str) -> dict:
        user = self.get_user(discord_id) or {}
        return dict(user.get("twitch_drops") or {})

    def update_drops(self, discord_id: str, **fields) -> None:
        user = self.get_user(discord_id)
        if user:
            if not isinstance(user.get("twitch_drops"), dict):
                user["twitch_drops"] = {}
            user["twitch_drops"].update(fields)
            self._save()

    def fcm_token(self, discord_id: str) -> Optional[str]:
        creds = (self.get_user(discord_id) or {}).get("fcm_credentials") or {}
        return (creds.get("fcm") or {}).get("token")

    def get_user(self, discord_id: str) -> Optional[dict]:
        return self._users.get(str(discord_id))

    def has_user(self, discord_id: str) -> bool:
        return str(discord_id) in self._users

    def all_user_ids(self) -> list:
        return list(self._users.keys())

    def list_users(self) -> list:
        return [
            {
                "discord_id": uid,
                "discord_name": data["discord_name"],
                "steam_id": data["steam_id"],
                "server_count": len(data.get("paired_servers", {}))
            }
            for uid, data in self._users.items()
        ]

    # ── Server Pairing per User ───────────────────────────────────────────────
    def add_user_server(self, discord_id: str, name: str, player_token: int,
                        ip: Optional[str] = None, port=None,
                        relay_server_id: Optional[str] = None) -> tuple[Optional[str], Optional[str]]:
        """
        Add (or update) a paired server.
        Returns (server_key, replaced_legacy_key) - server_key is None on failure.

        If a relay pairing arrives for a server that was previously paired the
        old way (ip:port), the old entry is upgraded in place so devices stay
        linked to it.
        """
        user = self.get_user(discord_id)
        if not user:
            log.warning(f"Cannot add server for unregistered user {discord_id}")
            return None, None

        servers = user.setdefault("paired_servers", {})
        key = make_server_key(ip, port, relay_server_id)
        legacy_key = None

        # Upgrade a legacy ip:port entry to a relay entry
        if relay_server_id and key not in servers:
            if ip and port and f"{ip}:{port}" in servers:
                legacy_key = f"{ip}:{port}"
            else:
                for k, s in servers.items():
                    if not s.get("relay_server_id") and s.get("name") == name:
                        legacy_key = k
                        break
            if legacy_key:
                old = servers.pop(legacy_key)
                ip = ip or old.get("ip")
                port = port or old.get("port")
                if user.get("active_server") == legacy_key:
                    user["active_server"] = key
                log.info(f"Upgraded legacy server entry {legacy_key} -> {key}")

        servers[key] = {
            "key": key,
            "name": name,
            "player_token": int(player_token),
            "relay_server_id": relay_server_id,
            "ip": ip,
            "port": str(port) if port else None,
        }
        self._save()
        log.info(f"Added server {name} ({key}) for user {user['discord_name']}")
        return key, legacy_key

    def get_user_server(self, discord_id: str, key: str) -> Optional[dict]:
        user = self.get_user(discord_id)
        if not user:
            return None
        return user.get("paired_servers", {}).get(key)

    def get_user_servers(self, discord_id: str) -> list:
        user = self.get_user(discord_id)
        if not user:
            return []
        return list(user.get("paired_servers", {}).values())

    def set_active_server(self, discord_id: str, key: Optional[str]):
        user = self.get_user(discord_id)
        if user and user.get("active_server") != key:
            user["active_server"] = key
            self._save()

    def find_user_server(self, discord_id: str, identifier: str) -> Optional[dict]:
        """Find a server by 1-based index or case-insensitive name substring."""
        servers = self.get_user_servers(discord_id)
        if not servers:
            return None
        identifier = identifier.strip()
        if identifier.isdigit():
            idx = int(identifier) - 1
            return servers[idx] if 0 <= idx < len(servers) else None
        ident = identifier.lower()
        for s in servers:
            if ident == s.get("key", "").lower() or ident in s.get("name", "").lower():
                return s
        return None

    def remove_user_server(self, discord_id: str, identifier: str) -> tuple[bool, str]:
        """Remove a server by name or index. Returns (success, message)."""
        user = self.get_user(discord_id)
        if not user:
            return False, "User not registered"
        servers = user.get("paired_servers", {})
        if not servers:
            return False, "No servers paired"

        server = self.find_user_server(discord_id, identifier)
        if not server:
            if identifier.strip().isdigit():
                return False, f"Invalid index. Use 1-{len(servers)}"
            return False, f"No server found matching `{identifier}`"

        del servers[server["key"]]
        if user.get("active_server") == server["key"]:
            user["active_server"] = None
        self._save()
        log.info(f"Removed server {server['name']} for user {user['discord_name']}")
        return True, f"Removed server **{server_display_name(server)}**"

    def remove_user(self, discord_id: str) -> bool:
        if str(discord_id) in self._users:
            name = self._users[str(discord_id)]["discord_name"]
            del self._users[str(discord_id)]
            self._save()
            log.info(f"Removed user: {name}")
            return True
        return False


# ── Command Handlers ──────────────────────────────────────────────────────────

_REGISTER_HELP = (
    "**How to register:**\n"
    "1. Run `pair.bat` (or `npx @liamcottle/rustplus.js fcm-register`) and log in with Steam\n"
    "2. It creates `rustplus.config.json`\n"
    "3. DM me `!register` with that file attached\n\n"
    "The file contains a Rust+ auth token that lasts about **14 days**. When it expires, "
    "repeat these steps - your paired servers are kept.\n"
    "Or, after registering, DM me `!steamlogin` once and I renew it automatically."
)


async def cmd_register(message, user_manager: UserManager, args: str = "") -> str:
    """
    !register [steam_id]   (DM only, attach rustplus.config.json)
    Re-registering refreshes the auth token and keeps paired servers.
    """
    if not isinstance(message.channel, discord.DMChannel):
        try:
            await message.delete()  # don't leave config files in public channels
        except Exception:
            pass
        return "Please use `!register` in a **DM with the bot** for security.\n\n" + _REGISTER_HELP

    if not message.attachments:
        return "Please attach your `rustplus.config.json` file.\n\n" + _REGISTER_HELP

    attachment = message.attachments[0]
    if not attachment.filename.endswith(".json"):
        return "Please attach a .json file (rustplus.config.json)."

    try:
        file_bytes = await attachment.read()
        raw_config = json.loads(file_bytes.decode("utf-8"))
    except json.JSONDecodeError:
        return "Invalid JSON file. Make sure you uploaded the correct rustplus.config.json."
    except Exception as e:
        log.error("Failed to read attachment: {}".format(e), exc_info=True)
        return "Could not read the attached file: {}".format(e)

    cfg = _normalize_fcm_config(raw_config)
    fcm_creds = cfg["fcm_credentials"]

    if not isinstance(fcm_creds, dict) or "gcm" not in fcm_creds or "fcm" not in fcm_creds:
        return (
            "This does not look like a valid rustplus.config.json file.\n"
            "Expected `fcm_credentials` with `gcm` and `fcm` inside.\n\n" + _REGISTER_HELP
        )

    steam_id_str = args.strip()
    if cfg["steam_id"]:
        steam_id = cfg["steam_id"]
    elif steam_id_str:
        if not steam_id_str.isdigit() or len(steam_id_str) != 17 or not steam_id_str.startswith("765"):
            return (
                "Invalid Steam ID: `{}`\n"
                "A Steam ID must be a 17-digit number starting with 765.\n"
                "Get yours at: https://steamid.io".format(steam_id_str)
            )
        steam_id = int(steam_id_str)
    else:
        return (
            "Could not read your Steam ID from the file.\n"
            "Provide it manually: `!register 76561198012345678` (and attach the file)"
        )

    if cfg["auth_token"] and cfg["steam_id"] and steam_id_str and int(steam_id_str) != cfg["steam_id"]:
        return "The Steam ID you typed does not match the one in the file's auth token."

    was_registered = user_manager.has_user(str(message.author.id))
    success = user_manager.add_user(
        str(message.author.id), str(message.author), steam_id, fcm_creds,
        cfg["auth_token"], cfg["auth_expires"], cfg["expo_push_token"],
    )
    if not success:
        return "Registration failed. Check bot logs for details."

    if cfg["auth_token"]:
        if cfg["auth_expires"]:
            token_line = f"> Rust+ auth token: valid for **{fmt_remaining(cfg['auth_expires'] - time.time())}**"
        else:
            token_line = "> Rust+ auth token: stored"
    else:
        token_line = (
            "> Rust+ auth token: **missing** - the bot cannot connect through the Facepunch relay.\n"
            "> Re-run `pair.bat` with the latest rustplus.js, or use `!settoken <token>`."
        )

    if user_manager.steam_login_info(str(message.author.id)):
        token_line += "\n> Auto-renew: **on** (your `!steamlogin` was kept)"
    else:
        token_line += "\n> Auto-renew: off - DM me `!steamlogin` so you never have to redo this"

    servers = len(user_manager.get_user_servers(str(message.author.id)))
    next_steps = (
        f"Your {servers} paired server(s) were kept."
        if was_registered and servers else
        "Next: join a Rust server, press **ESC -> Rust+ -> Pair**, and the bot connects automatically."
    )
    return (
        ("Credentials refreshed!" if was_registered else "Registration successful!") + "\n\n"
        f"> Steam ID: `{steam_id}`\n"
        f"> Discord: {message.author.mention}\n"
        f"{token_line}\n\n"
        f"{next_steps}"
    )


async def cmd_settoken(message, user_manager: UserManager, args: str = "") -> str:
    """!settoken <rustplus_auth_token>  (DM only)"""
    if not isinstance(message.channel, discord.DMChannel):
        try:
            await message.delete()
        except Exception:
            pass
        return "Use `!settoken` in a **DM with the bot** - auth tokens are secret."
    if not args:
        return ("Usage: `!settoken <rustplus_auth_token>`\n"
                "The token is the `rustplus_auth_token` value in rustplus.config.json.")
    ok, msg = user_manager.set_auth_token(str(message.author.id), args)
    if ok:
        state, left = user_manager.auth_token_status(str(message.author.id))
        if left:
            msg += f" Valid for **{fmt_remaining(left)}**."
    return msg


async def cmd_whoami(message, user_manager: UserManager) -> str:
    """!whoami - Check your registration status"""
    discord_id = str(message.author.id)
    user = user_manager.get_user(discord_id)
    if not user:
        return "You are not registered yet.\n\n" + _REGISTER_HELP

    state, left = user_manager.auth_token_status(discord_id)
    token_text = {
        "missing": "**missing** - re-register or use `!settoken`",
        "expired": "**expired** - re-run pair.bat and `!register` again",
        "expiring": f"expires in **{fmt_remaining(left or 0)}** - refresh soon",
        "ok": f"valid for {fmt_remaining(left or 0)}",
        "unknown": "stored (expiry unknown)",
    }[state]

    return (
        "**Your Account:**\n"
        f"> Discord: {message.author.mention}\n"
        f"> Steam ID: `{user['steam_id']}`\n"
        f"> Rust+ auth token: {token_text}\n"
        f"> Auto-renew: {_auto_renew_text(user_manager, discord_id)}\n"
        f"> Paired Servers: **{len(user.get('paired_servers', {}))}**\n\n"
        "Use `!servers` to see your paired servers."
    )


def _auto_renew_text(user_manager: UserManager, discord_id: str) -> str:
    info = user_manager.steam_login_info(discord_id)
    if not info:
        return "off - DM me `!steamlogin` to enable"
    parts = ["**on**"]
    if info.get("expires"):
        parts.append(f"Steam login valid for {fmt_remaining(info['expires'] - time.time())}")
    if info.get("last_renewed"):
        parts.append(f"last renewed {fmt_remaining(time.time() - info['last_renewed'])} ago")
    text = " - ".join(parts)
    if info.get("last_error"):
        text += f"\n>   last attempt failed: {info['last_error']}"
    return text


async def cmd_users(message, user_manager: UserManager) -> str:
    """!users - List all registered users (admin only)"""
    if message.guild is None:
        return "Use this command in a server channel."
    if not message.author.guild_permissions.administrator and \
            not discord.utils.get(message.author.roles, name="Admin"):
        return "You don't have permission to use this command."
    users = user_manager.list_users()
    if not users:
        return "No users registered yet."
    lines = [
        f"> **{u['discord_name']}** - Steam: `{u['steam_id']}` - {u['server_count']} server(s)"
        for u in users
    ]
    return f"**Registered Users ({len(users)}):**\n" + "\n".join(lines)


async def cmd_unregister(message, user_manager: UserManager) -> str:
    """!unregister - Remove your credentials from the bot"""
    if not user_manager.has_user(str(message.author.id)):
        return "You're not registered."
    user_manager.remove_user(str(message.author.id))
    return "Your credentials have been removed from the bot."
