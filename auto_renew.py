"""
auto_renew.py
────────────────────────────────────────────────────────────────────────────
Automatic Rust+ auth token renewal (opt-in per user).

  !steamlogin   (DM) scan a QR code with the Steam app once; the bot stores an
                encrypted Steam refresh token and renews the 14-day Rust+ token
                ~3 days before it expires, then re-registers push notifications.
  !steamlogout  (DM) delete the stored Steam login.

Failures retry hourly; after 3 in a row the user gets a DM with the reason and
the manual fallback (pair.bat + !register).
"""

import asyncio
import importlib.util
import io
import logging
import time
import uuid
from typing import Awaitable, Callable, Optional

import discord

import secret_store
import steam_auth
from multi_user_auth import UserManager, fmt_remaining, parse_auth_token, auth_token_expiry

log = logging.getLogger("AutoRenew")

RENEW_BEFORE_SECS = 3 * 86400        # renew when the Rust+ token has less than this left
RETRY_SECS = 3600                    # after a failed attempt
SLOW_RETRY_SECS = 3 * 3600           # after FAIL_DM_AFTER failures in a row
FAIL_DM_AFTER = 3
USELESS_PAUSE_SECS = 12 * 3600       # renewal returned a token that is still about to expire
STEAM_WARN_BEFORE_SECS = 7 * 86400   # warn before the Steam login itself expires
PUSH_RENEW_BEFORE_SECS = 86400

DmFunc = Callable[[str, str], Awaitable[None]]


class AutoRenewer:
    def __init__(self):
        self.users: Optional[UserManager] = None
        self._dm: Optional[DmFunc] = None
        self._locks: dict[str, asyncio.Lock] = {}
        self._failures: dict[str, int] = {}
        self._next_try: dict[str, float] = {}
        self._logins: dict[str, asyncio.Task] = {}

    def configure(self, user_manager: UserManager, dm: DmFunc) -> None:
        self.users, self._dm = user_manager, dm

    # ── State ────────────────────────────────────────────────────────────────
    def enabled(self, discord_id: str) -> bool:
        return bool(self.users and self.users.steam_login_info(discord_id))

    def failing(self, discord_id: str) -> bool:
        return self._failures.get(discord_id, 0) >= FAIL_DM_AFTER

    async def _send(self, discord_id: str, text: str) -> None:
        if self._dm:
            await self._dm(discord_id, text)

    # ── Renewal ──────────────────────────────────────────────────────────────
    async def renew(self, discord_id: str) -> tuple[bool, str]:
        """Renew now. Returns (ok, message for the user)."""
        lock = self._locks.setdefault(discord_id, asyncio.Lock())
        async with lock:
            ok, msg = await self._renew(discord_id)
        now = time.time()
        if ok:
            self._failures[discord_id] = 0
            _, left = self.users.auth_token_status(discord_id)
            if left is not None and left < RENEW_BEFORE_SECS:
                log.warning("Renewed token for %s still expires in %s - pausing renewal",
                            discord_id, fmt_remaining(left))
                self._next_try[discord_id] = now + USELESS_PAUSE_SECS
            else:
                self._next_try.pop(discord_id, None)
        else:
            n = self._failures[discord_id] = self._failures.get(discord_id, 0) + 1
            self._next_try[discord_id] = now + (RETRY_SECS if n < FAIL_DM_AFTER else SLOW_RETRY_SECS)
            self.users.update_steam_login(discord_id, last_error=msg[:300])
            log.warning("Token renewal for %s failed (%d in a row): %s", discord_id, n, msg)
        return ok, msg

    async def _renew(self, discord_id: str) -> tuple[bool, str]:
        user = self.users.get_user(discord_id)
        info = self.users.steam_login_info(discord_id)
        if not user or not info:
            return False, "No Steam login stored - DM me `!steamlogin`."
        if info.get("expires") and info["expires"] < time.time():
            return False, "Your Steam login for auto-renew has expired - DM me `!steamlogin` again."
        try:
            refresh_token = self.users.get_steam_refresh_token(discord_id)
        except secret_store.SecretError as e:
            return False, f"{e} DM me `!steamlogin` again."
        try:
            steam_id, token = await steam_auth.renew_rustplus_token(refresh_token)
        except steam_auth.SteamAuthError as e:
            return False, str(e)
        except Exception as e:  # network errors etc.
            log.debug("Renewal error", exc_info=True)
            return False, f"{type(e).__name__}: {e}"
        if int(steam_id) != int(user["steam_id"]):
            return False, f"The Steam login belongs to `{steam_id}`, not your registered `{user['steam_id']}`."
        ok, msg = self.users.set_auth_token(discord_id, token)
        if not ok:
            return False, msg
        self.users.update_steam_login(discord_id, last_renewed=int(time.time()), last_error=None)
        _, left = self.users.auth_token_status(discord_id)
        text = "Rust+ auth token renewed" + (f", valid for **{fmt_remaining(left)}**." if left else ".")
        push_ok, push_msg = await self.ensure_push(discord_id, force=True)
        if not push_ok:
            text += f"\nPush notifications could not be re-registered: {push_msg}"
        log.info("Renewed Rust+ token for %s", discord_id)
        return True, text

    async def ensure_push(self, discord_id: str, force: bool = False) -> tuple[bool, str]:
        """Register push notifications with the current token if needed."""
        token = self.users.get_auth_token(discord_id)
        if not token:
            return False, "no Rust+ token"
        push = self.users.push_info(discord_id)
        fresh = push.get("expires") and push["expires"] - time.time() > PUSH_RENEW_BEFORE_SECS
        if not force and push.get("token_hash") == steam_auth.token_hash(token) and (fresh or not push.get("expires")):
            return True, "up to date"
        try:
            expo = push.get("expo_push_token")
            if not expo:
                fcm = self.users.fcm_token(discord_id)
                if not fcm:
                    return False, "no FCM token stored - re-run pair.bat and `!register`"
                device = push.get("expo_device_id") or str(uuid.uuid4())
                expo = await steam_auth.get_expo_push_token(fcm, device)
                self.users.update_push(discord_id, expo_push_token=expo, expo_device_id=device)
            returned = await steam_auth.register_push(token, expo)
        except Exception as e:
            msg = str(e) or type(e).__name__
            self.users.update_push(discord_id, last_error=msg[:300])
            log.warning("Push registration for %s failed: %s", discord_id, msg)
            return False, msg
        expires = auth_token_expiry(parse_auth_token(returned)) if returned else None
        self.users.update_push(discord_id, token_hash=steam_auth.token_hash(token),
                               expires=expires, last_error=None)
        log.info("Push notifications registered for %s", discord_id)
        return True, "registered"

    # ── Periodic check (called hourly from main) ─────────────────────────────
    async def check_all(self) -> None:
        if not self.users:
            return
        now = time.time()
        for uid in self.users.all_user_ids():
            info = self.users.steam_login_info(uid)
            if not info:
                continue
            await self._warn_steam_expiry(uid, info, now)
            if now < self._next_try.get(uid, 0):
                continue
            state, left = self.users.auth_token_status(uid)
            if state in ("missing", "expired") or (left is not None and left < RENEW_BEFORE_SECS):
                ok, msg = await self.renew(uid)
                if not ok and self._failures.get(uid) == FAIL_DM_AFTER:
                    await self._send(uid, (
                        f"Automatic Rust+ token renewal failed {FAIL_DM_AFTER} times:\n> {msg}\n"
                        "I'll keep retrying every few hours. If it keeps failing, re-run `pair.bat` and DM me "
                        "`!register` with the new rustplus.config.json (or `!steamlogin` to log in again)."))
            elif state in ("ok", "expiring"):
                await self.ensure_push(uid)

    async def _warn_steam_expiry(self, uid: str, info: dict, now: float) -> None:
        exp = info.get("expires")
        if not exp or exp - now > STEAM_WARN_BEFORE_SECS or info.get("warned_for") == exp:
            return
        when = "has expired" if exp <= now else f"expires in **{fmt_remaining(exp - now)}**"
        await self._send(uid, f"Your Steam login for automatic Rust+ token renewal {when}.\n"
                              "DM me `!steamlogin` to scan a new QR code and keep auto-renew on.")
        self.users.update_steam_login(uid, warned_for=exp)

    # ── Login flow ───────────────────────────────────────────────────────────
    def start_login(self, message: discord.Message) -> None:
        uid = str(message.author.id)
        old = self._logins.pop(uid, None)
        if old and not old.done():
            old.cancel()
        self._logins[uid] = asyncio.create_task(self._login_flow(message))

    async def _login_flow(self, message: discord.Message) -> None:
        uid = str(message.author.id)
        channel = message.channel
        qr_msg: list[Optional[discord.Message]] = [None]

        async def show(url: str):
            if qr_msg[0]:
                try:
                    await qr_msg[0].delete()
                except Exception:
                    pass
            qr_msg[0] = await channel.send(
                "**Steam login for automatic Rust+ token renewal**\n"
                "1. Open the **Steam app** on your phone -> **Steam Guard** (shield icon) -> **scan the QR code**\n"
                f"2. Approve the sign-in for **{steam_auth.DEVICE_NAME}**\n"
                "Only approve if you just typed `!steamlogin`. The code expires in a few minutes.",
                file=discord.File(io.BytesIO(_qr_png(url)), filename="steam-login.png"))

        try:
            refresh_token = await steam_auth.QRLogin().run(show)
        except asyncio.CancelledError:
            await channel.send("Previous Steam login cancelled.")
            raise
        except steam_auth.SteamAuthError as e:
            await channel.send(f"Steam login failed: {e}")
            return
        except Exception as e:
            log.error("Steam QR login error", exc_info=True)
            await channel.send(f"Steam login failed: `{type(e).__name__}: {e}`")
            return
        finally:
            if qr_msg[0]:
                try:
                    await qr_msg[0].delete()
                except Exception:
                    pass
            if self._logins.get(uid) is asyncio.current_task():
                self._logins.pop(uid, None)

        steam_id, expires = steam_auth.refresh_token_info(refresh_token)
        user = self.users.get_user(uid)
        if not user:
            await channel.send("You were unregistered meanwhile - nothing stored.")
            return
        if steam_id and steam_id != int(user["steam_id"]):
            await channel.send(f"You logged in as Steam ID `{steam_id}`, but you're registered as "
                               f"`{user['steam_id']}`. Nothing stored - log in with the same account.")
            return
        try:
            self.users.set_steam_login(uid, refresh_token, steam_id or int(user["steam_id"]), expires)
        except secret_store.SecretError as e:
            await channel.send(f"Could not store the Steam login securely: {e}")
            return
        del refresh_token
        self._failures.pop(uid, None)
        self._next_try.pop(uid, None)

        await channel.send("Steam login stored (encrypted). Getting a fresh Rust+ token now...")
        ok, msg = await self.renew(uid)
        valid = f" Steam login valid for **{fmt_remaining(expires - time.time())}**." if expires else ""
        if ok:
            await channel.send(f"{msg}\n\nAuto-renew is **on**.{valid} I'll renew the token before it expires.\n"
                               f"Turn it off with `!steamlogout`. To revoke the bot's Steam access, also remove "
                               f"**{steam_auth.DEVICE_NAME}** at <{steam_auth.AUTHORIZED_DEVICES_URL}>.")
        else:
            await channel.send(f"The Steam login is stored, but the first renewal failed:\n> {msg}\n"
                               "I'll retry automatically. If it keeps failing, use `!steamlogout`.")


def _qr_png(data: str) -> bytes:
    import qrcode
    img = qrcode.make(data, box_size=8, border=3)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


renewer = AutoRenewer()


# ── Commands ──────────────────────────────────────────────────────────────────

async def _dm_only(message, name: str) -> Optional[str]:
    if isinstance(message.channel, discord.DMChannel):
        return None
    return f"Use `!{name}` in a **DM with the bot**."


async def cmd_steamlogin(message, user_manager: UserManager) -> Optional[str]:
    """!steamlogin (DM) - enable automatic Rust+ token renewal via a Steam QR login."""
    if (err := await _dm_only(message, "steamlogin")):
        return err
    if not user_manager.has_user(str(message.author.id)):
        return "Register first: DM me `!register` with your rustplus.config.json attached."
    if importlib.util.find_spec("qrcode") is None:
        return "The bot is missing the `qrcode` package (pip install qrcode)."
    await message.channel.send(
        "**Heads-up:** this stores a Steam login (encrypted) so I can renew your Rust+ token without you. "
        "It gives access to your Steam web account, not just Rust+. Trades and market listings still need "
        "confirmation in your Steam app. You can revoke it any time with `!steamlogout` and in Steam's "
        f"authorized devices (<{steam_auth.AUTHORIZED_DEVICES_URL}>).")
    renewer.start_login(message)
    return None


async def cmd_steamlogout(message, user_manager: UserManager) -> str:
    """!steamlogout (DM) - delete the stored Steam login."""
    if (err := await _dm_only(message, "steamlogout")):
        return err
    uid = str(message.author.id)
    if not user_manager.clear_steam_login(uid):
        return "Auto-renew is not on - there's no Steam login stored."
    _, left = user_manager.auth_token_status(uid)
    left_text = f" Your current Rust+ token still works for {fmt_remaining(left)}." if left and left > 0 else ""
    return ("Steam login deleted, auto-renew is **off**." + left_text + "\n"
            f"To fully revoke it, also remove **{steam_auth.DEVICE_NAME}** at "
            f"<{steam_auth.AUTHORIZED_DEVICES_URL}>.")
