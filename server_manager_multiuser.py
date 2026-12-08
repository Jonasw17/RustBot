"""
server_manager_multiuser.py
────────────────────────────────────────────────────────────────────────────
Rust+ connection manager for multiple Discord users.

- Each Discord user connects with THEIR OWN Steam ID / player token
- Connections go through the Facepunch relay (required since the Nov 5, 2026
  Rust update, which stopped game servers accepting direct app-port
  connections). Legacy ip:port pairings fall back to a direct connection.
- One FCM (push notification) listener per user, which receives:
    * server pairing        (channelId "pairing", type "server")
    * smart device pairing  (channelId "pairing", type "entity")
    * Smart Alarm triggers  (channelId "alarm")
"""

import asyncio
import json
import logging
import threading
import time
from pathlib import Path
from typing import Callable, Optional, Dict, Awaitable

from push_receiver import PushReceiver
from rustplus import RustSocket, ServerDetails, ChatEvent, ChatEventPayload, RustError

from multi_user_auth import make_server_key, server_display_name

log = logging.getLogger("ServerManager")

# push_receiver logs every notification (incl. player tokens) at INFO
logging.getLogger("push_receiver").setLevel(logging.WARNING)

PERSISTENT_IDS_FILE = Path("fcm_persistent_ids.json")
MAX_PERSISTENT_IDS = 200

# Rust+ entity types as sent in pairing notifications
ENTITY_TYPES = {1: "switch", 2: "alarm", 3: "storage"}


# ── Notification parsing ──────────────────────────────────────────────────────

def parse_notification(data) -> Optional[dict]:
    """
    Normalise a raw FCM app_data dict into
    {"channel": str, "body": dict, "title": str, "message": str}
    """
    if not isinstance(data, dict):
        return None

    body_raw = data.get("body") or data.get("Body") or {}
    body = {}
    if isinstance(body_raw, dict):
        body = body_raw
    elif isinstance(body_raw, str) and body_raw.strip().startswith("{"):
        try:
            body = json.loads(body_raw)
        except (json.JSONDecodeError, ValueError):
            body = {}

    channel = data.get("channelId") or data.get("channel_id") or ""
    if not channel and body.get("type") in ("server", "entity"):
        channel = "pairing"
    if not channel and not body:
        return None

    return {
        "channel": channel,
        "body": body,
        "title": data.get("title") or body.get("title") or "",
        "message": data.get("message") or body.get("message") or "",
    }


def server_fields_from_body(body: dict) -> dict:
    """Extract server identity fields from a notification body."""
    relay_id = body.get("id") or body.get("serverId") or body.get("server_id")
    ip = str(body.get("ip") or "").strip() or None
    port = str(body.get("port") or "").strip() or None
    token_raw = body.get("playerToken") or body.get("player_token")
    try:
        player_token = int(token_raw) if token_raw not in (None, "") else None
    except (TypeError, ValueError):
        player_token = None
    return {
        "relay_server_id": str(relay_id) if relay_id else None,
        "ip": ip,
        "port": port,
        "name": str(body.get("name") or ip or relay_id or "Unknown server").strip(),
        "player_token": player_token,
    }


def _load_persistent_ids() -> Dict[str, list]:
    try:
        if PERSISTENT_IDS_FILE.exists():
            return json.loads(PERSISTENT_IDS_FILE.read_text())
    except Exception:
        pass
    return {}


class MultiUserServerManager:
    """
    Manages Rust+ connections for multiple Discord users.

    When a user runs a command, the bot uses THEIR credentials.
    """

    def __init__(self, user_manager):
        self.user_manager = user_manager
        self._active_sockets: Dict[str, RustSocket] = {}
        self._active_servers: Dict[str, dict] = {}
        self._connect_locks: Dict[str, asyncio.Lock] = {}
        self._chat_callbacks: list = []
        self._registered_chat: set = set()

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._fcm_threads: Dict[str, threading.Thread] = {}
        self._fcm_receivers: Dict[str, PushReceiver] = {}
        self._fcm_stop: Dict[str, threading.Event] = {}
        self._persistent_ids = _load_persistent_ids()
        self._persistent_lock = threading.Lock()

        # FCM handlers (set by main.py)
        self._on_server_paired: Optional[Callable[..., Awaitable]] = None
        self._on_entity_paired: Optional[Callable[..., Awaitable]] = None
        self._on_alarm: Optional[Callable[..., Awaitable]] = None
        self._on_server_key_changed: Optional[Callable[..., Awaitable]] = None

    # -------------------------------------------------------------------------
    # Callbacks
    # -------------------------------------------------------------------------

    def on_team_message(self, callback: Callable):
        """Register callback(discord_id, server, event) for team chat messages."""
        self._chat_callbacks.append(callback)

    def set_fcm_handlers(self, on_server_paired=None, on_entity_paired=None,
                         on_alarm=None, on_server_key_changed=None):
        """
        on_server_paired(discord_id, server)
        on_entity_paired(discord_id, server, entity_id, entity_type, entity_name)
        on_alarm(discord_id, server_or_None, title, message)
        on_server_key_changed(discord_id, old_key, new_key)
        """
        self._on_server_paired = on_server_paired
        self._on_entity_paired = on_entity_paired
        self._on_alarm = on_alarm
        self._on_server_key_changed = on_server_key_changed

    # -------------------------------------------------------------------------
    # Connections
    # -------------------------------------------------------------------------

    def _build_server_details(self, user: dict, server: dict) -> ServerDetails:
        steam_id = int(user["steam_id"])
        player_token = int(server["player_token"])
        relay_id = server.get("relay_server_id")

        if relay_id:
            token = user.get("rustplus_auth_token")
            if not token:
                raise ConnectionError(
                    "No Rust+ auth token stored for your account, so the bot can't use the "
                    "Facepunch relay.\nRe-run `pair.bat` and DM me `!register` with the new "
                    "rustplus.config.json (your servers are kept)."
                )
            expires = user.get("auth_token_expires")
            if expires and expires < time.time():
                raise ConnectionError(
                    "Your Rust+ auth token has **expired** (they last ~14 days).\n"
                    "Re-run `pair.bat` and DM me `!register` with the new rustplus.config.json.\n"
                    "Tip: `!steamlogin` (DM) makes the bot renew it automatically."
                )
            return ServerDetails.facepunch(relay_id, token, steam_id, player_token)

        if server.get("ip") and server.get("port"):
            return ServerDetails.direct(server["ip"], int(server["port"]), steam_id, player_token)

        raise ConnectionError("This server entry has no relay id or address - pair it again in-game.")

    @staticmethod
    def is_socket_alive(socket: Optional[RustSocket]) -> bool:
        if socket is None:
            return False
        ws = getattr(socket, "ws", None)
        if ws is None or ws.connection is None:
            return False
        if ws.task is not None and ws.task.done():
            return False
        return not getattr(ws.connection, "closed", False)

    async def connect_for_user(self, discord_id: str, server_key: str) -> RustSocket:
        """Connect a user to one of their paired servers (by server key)."""
        discord_id = str(discord_id)
        lock = self._connect_locks.setdefault(discord_id, asyncio.Lock())
        async with lock:
            user = self.user_manager.get_user(discord_id)
            if not user:
                raise ValueError("You are not registered. DM the bot `!register` first.")

            server = self.user_manager.get_user_server(discord_id, server_key)
            if not server:
                raise ValueError(
                    "That server is not paired for your account.\n"
                    "Join it in-game and press ESC -> Rust+ -> Pair."
                )

            await self._disconnect_socket(discord_id)

            details = self._build_server_details(user, server)
            name = server_display_name(server)
            via = "relay" if server.get("relay_server_id") else "direct"
            log.info("Connecting %s to %s (%s)", user["discord_name"], name, via)

            socket = RustSocket(details)
            if not await socket.connect():
                raise ConnectionError(self._connect_failure_hint(discord_id, server))

            info = await socket.get_info()
            if isinstance(info, RustError):
                await socket.disconnect()
                raise ConnectionError(
                    f"Rust+ refused the connection to **{name}**: `{info.reason}`.\n"
                    "If the server wiped or your token changed, pair it again in-game (ESC -> Rust+ -> Pair)."
                )

            # Keep server name in sync with the live server
            if info.name and info.name != server.get("name"):
                server["name"] = info.name
                self.user_manager._save()

            self._register_chat_handler(discord_id, server, details)
            if self._chat_callbacks:
                # Make sure the server starts pushing team chat broadcasts
                try:
                    await socket.get_team_chat()
                except Exception:
                    pass

            self._active_sockets[discord_id] = socket
            self._active_servers[discord_id] = server
            self.user_manager.set_active_server(discord_id, server_key)
            log.info("Connected %s to %s", user["discord_name"], name)
            return socket

    def _connect_failure_hint(self, discord_id: str, server: dict) -> str:
        name = server_display_name(server)
        if server.get("relay_server_id"):
            state, _ = self.user_manager.auth_token_status(discord_id)
            if state in ("expired", "missing"):
                return (f"Could not connect to **{name}** through the Facepunch relay - your Rust+ "
                        "auth token is " + state + ". Re-run `pair.bat` and `!register` again.")
            return (f"Could not connect to **{name}** through the Facepunch relay.\n"
                    "The server may be offline or have Rust+ disabled. If it keeps failing, "
                    "refresh your token (`pair.bat` + `!register`) and pair the server again in-game.")
        return (
            f"Could not connect to **{name}** directly.\n"
            "Since the Nov 5, 2026 Rust update servers no longer accept direct Rust+ connections. "
            "Pair the server again in-game (ESC -> Rust+ -> Pair) so the bot gets a relay id."
        )

    def _register_chat_handler(self, discord_id: str, server: dict, details: ServerDetails):
        if not self._chat_callbacks or details in self._registered_chat:
            return
        self._registered_chat.add(details)
        callbacks = self._chat_callbacks

        @ChatEvent(details)
        async def _chat_handler(event: ChatEventPayload):
            for cb in callbacks:
                try:
                    await cb(discord_id, server, event)
                except Exception as exc:
                    log.error("Chat callback error: %s", exc, exc_info=True)

    async def _disconnect_socket(self, discord_id: str):
        socket = self._active_sockets.pop(discord_id, None)
        if socket:
            try:
                await socket.disconnect()
            except Exception:
                pass

    async def get_live_socket(self, discord_id: str) -> RustSocket:
        """
        Return a working socket for the user's active server, reconnecting if
        the connection dropped. Raises ValueError/ConnectionError with a
        user-friendly message on failure.
        """
        discord_id = str(discord_id)
        socket = self._active_sockets.get(discord_id)
        if self.is_socket_alive(socket):
            return socket

        key = self.get_active_server_key(discord_id)
        if not key:
            raise ValueError(
                "No server paired yet. Join a Rust server and press ESC -> Rust+ -> Pair."
            )
        return await self.connect_for_user(discord_id, key)

    # Backwards-compatible name
    async def ensure_connected_for_user(self, discord_id: str):
        await self.get_live_socket(discord_id)

    def get_active_server_key(self, discord_id: str) -> Optional[str]:
        discord_id = str(discord_id)
        active = self._active_servers.get(discord_id)
        if active:
            return active["key"]
        user = self.user_manager.get_user(discord_id)
        if not user:
            return None
        servers = user.get("paired_servers", {})
        if user.get("active_server") in servers:
            return user["active_server"]
        # Prefer relay-capable servers
        for key, s in servers.items():
            if s.get("relay_server_id"):
                return key
        return next(iter(servers), None)

    def get_socket_for_user(self, discord_id: str) -> Optional[RustSocket]:
        return self._active_sockets.get(str(discord_id))

    def get_active_server_for_user(self, discord_id: str) -> Optional[dict]:
        """Active (connected) server, or the server the bot will connect to next."""
        discord_id = str(discord_id)
        if discord_id in self._active_servers:
            return self._active_servers[discord_id]
        key = self.get_active_server_key(discord_id)
        return self.user_manager.get_user_server(discord_id, key) if key else None

    def connected_users(self) -> Dict[str, dict]:
        """discord_id -> server for users with a live socket."""
        return {
            uid: server for uid, server in self._active_servers.items()
            if self.is_socket_alive(self._active_sockets.get(uid))
        }

    async def disconnect_user(self, discord_id: str):
        discord_id = str(discord_id)
        await self._disconnect_socket(discord_id)
        self._active_servers.pop(discord_id, None)

    async def disconnect_all(self):
        for uid in list(self._active_sockets):
            await self.disconnect_user(uid)

    # -------------------------------------------------------------------------
    # Server switching
    # -------------------------------------------------------------------------

    async def switch_server_for_user(self, discord_id: str, identifier: str) -> Optional[dict]:
        if not self.user_manager.get_user_servers(discord_id):
            raise ValueError("No servers paired")
        server = self.user_manager.find_user_server(discord_id, identifier)
        if not server:
            return None
        await self.connect_for_user(discord_id, server["key"])
        return server

    def list_servers_for_user(self, discord_id: str) -> list:
        return self.user_manager.get_user_servers(discord_id)

    # -------------------------------------------------------------------------
    # FCM listeners
    # -------------------------------------------------------------------------

    def _remember_persistent_id(self, discord_id: str, pid: str):
        if not pid:
            return
        with self._persistent_lock:
            ids = self._persistent_ids.setdefault(discord_id, [])
            if pid in ids:
                return
            ids.append(pid)
            del ids[:-MAX_PERSISTENT_IDS]
            try:
                PERSISTENT_IDS_FILE.write_text(json.dumps(self._persistent_ids))
            except Exception as e:
                log.debug("Could not save FCM persistent ids: %s", e)

    async def start_all_fcm_listeners(self):
        self._loop = asyncio.get_running_loop()
        users = self.user_manager.all_user_ids()
        log.info("Starting FCM listeners for %d user(s)", len(users))
        for discord_id in users:
            self.start_fcm_listener_for_user(discord_id)

    def stop_fcm_listener_for_user(self, discord_id: str):
        stop = self._fcm_stop.pop(discord_id, None)
        if stop:
            stop.set()
        receiver = self._fcm_receivers.pop(discord_id, None)
        if receiver:
            try:
                receiver._PushReceiver__close_socket()
            except Exception:
                pass
        self._fcm_threads.pop(discord_id, None)

    def start_fcm_listener_for_user(self, discord_id: str, restart: bool = False):
        """Start (or restart) the push-notification listener for one user."""
        discord_id = str(discord_id)
        user = self.user_manager.get_user(discord_id)
        if not user:
            return
        creds = user.get("fcm_credentials") or {}
        if "gcm" not in creds or "fcm" not in creds:
            log.error("User %s has invalid FCM credentials (missing gcm/fcm)", user["discord_name"])
            return
        if self._loop is None:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                log.error("FCM listener needs a running event loop")
                return

        existing = self._fcm_threads.get(discord_id)
        if existing and existing.is_alive():
            if not restart:
                return
            self.stop_fcm_listener_for_user(discord_id)

        stop = threading.Event()
        self._fcm_stop[discord_id] = stop
        name = user["discord_name"]

        def _callback(obj, notification, data_message):
            try:
                self._remember_persistent_id(discord_id, getattr(data_message, "persistent_id", ""))
                self._handle_notification(discord_id, notification)
            except Exception as e:
                log.error("[FCM] Error handling notification for %s: %s", name, e, exc_info=True)

        def _run():
            backoff = 5
            while not stop.is_set():
                started = time.time()
                try:
                    log.info("[FCM] Listening for %s", name)
                    receiver = PushReceiver(
                        credentials=creds,
                        received_persistent_ids=list(self._persistent_ids.get(discord_id, [])),
                    )
                    self._fcm_receivers[discord_id] = receiver
                    receiver.listen(callback=_callback)
                except Exception as e:
                    if stop.is_set():
                        break
                    log.warning("[FCM] Listener for %s stopped: %s", name, e)
                if time.time() - started > 600:
                    backoff = 5
                stop.wait(backoff)
                backoff = min(backoff * 2, 300)
            log.info("[FCM] Listener for %s ended", name)

        thread = threading.Thread(target=_run, daemon=True, name=f"FCM-{name}")
        thread.start()
        self._fcm_threads[discord_id] = thread

    def _dispatch(self, coro):
        if self._loop and coro is not None:
            asyncio.run_coroutine_threadsafe(coro, self._loop)

    def _handle_notification(self, discord_id: str, raw: dict):
        """Runs in the FCM thread."""
        note = parse_notification(raw)
        if not note:
            return
        channel, body = note["channel"], note["body"]
        user = self.user_manager.get_user(discord_id)
        if not user:
            return
        log.debug("[FCM] %s notification for %s: keys=%s", channel, user["discord_name"], list(body))

        if channel == "pairing":
            fields = server_fields_from_body(body)
            if not fields["player_token"] or not (fields["relay_server_id"] or fields["ip"]):
                log.warning("[FCM] Pairing notification without server id/token (keys=%s)", list(body))
                return
            if not fields["relay_server_id"]:
                log.warning("[FCM] Pairing without relay id - direct connections may not work")

            key, legacy_key = self.user_manager.add_user_server(discord_id, **{
                k: fields[k] for k in ("name", "player_token", "ip", "port", "relay_server_id")
            })
            if not key:
                return
            server = self.user_manager.get_user_server(discord_id, key)
            if legacy_key and self._on_server_key_changed:
                self._dispatch(self._on_server_key_changed(discord_id, legacy_key, key))

            if body.get("type") == "entity":
                try:
                    entity_id = int(body.get("entityId"))
                except (TypeError, ValueError):
                    log.warning("[FCM] Entity pairing without entityId")
                    return
                try:
                    entity_type = ENTITY_TYPES.get(int(body.get("entityType")), "unknown")
                except (TypeError, ValueError):
                    entity_type = "unknown"
                entity_name = str(body.get("entityName") or "").strip()
                log.info("[Pairing] %s paired %s %s on %s", user["discord_name"],
                         entity_type, entity_id, server["name"])
                if self._on_entity_paired:
                    self._dispatch(self._on_entity_paired(discord_id, server, entity_id,
                                                          entity_type, entity_name))
                return

            log.info("[Pairing] %s paired server %s (%s)", user["discord_name"], server["name"], key)
            self._dispatch(self._after_server_paired(discord_id, server))
            return

        if channel == "alarm":
            fields = server_fields_from_body(body)
            server = None
            if fields["relay_server_id"] or fields["ip"]:
                key = make_server_key(fields["ip"], fields["port"], fields["relay_server_id"])
                server = self.user_manager.get_user_server(discord_id, key)
            log.info("[Alarm] %s: %s - %s", user["discord_name"], note["title"], note["message"])
            if self._on_alarm:
                self._dispatch(self._on_alarm(discord_id, server, note["title"], note["message"]))
            return

        log.debug("[FCM] Ignoring %s notification for %s", channel or "unknown", user["discord_name"])

    async def _after_server_paired(self, discord_id: str, server: dict):
        error = None
        try:
            await asyncio.sleep(1)
            await self.connect_for_user(discord_id, server["key"])
        except Exception as e:
            error = str(e)
            log.error("[Pairing] Post-pairing connection failed for %s: %s", server["name"], e)
        if self._on_server_paired:
            await self._on_server_paired(discord_id, server, error)
