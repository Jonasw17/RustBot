"""
twitch_drops.py
────────────────────────────────────────────────────────────────────────────
Rust Twitch drops: press "Check for Missing Drops" on twitch.facepunch.com,
so drops claimed on Twitch are actually sent to the Steam inventory.

  !drops on       check every day (DROPS_CHECK_HOURS, default 24) + right now
  !drops now      check once, now
  !drops off      stop the daily check
  !drops          status

Uses the Steam login stored by !steamlogin (no browser): refresh token ->
steamcommunity.com cookies -> twitch.facepunch.com "Sign in with Steam"
(Steam OpenID) -> the account page -> its "Check for Missing Drops" button.
The Twitch <-> Steam link itself has to be made once by hand on
https://twitch.facepunch.com/connect (needs a Twitch login the bot doesn't have).

Not an official API: if Facepunch changes the page, the check fails and the
user gets a DM with what the bot saw.
"""

import asyncio
import logging
import os
import re
import time
from html import unescape
from typing import Awaitable, Callable, Optional
from urllib.parse import urljoin

import secret_store
import steam_auth
from multi_user_auth import UserManager, fmt_remaining

log = logging.getLogger("TwitchDrops")

SITE = "https://twitch.facepunch.com"
CONNECT_URL = SITE + "/connect"
STEAM_SIGNIN_URL = SITE + "/Connect?handler=Steam"
# Only these hosts are ever requested with the Steam cookies.
DROPS_HOSTS = frozenset({"twitch.facepunch.com", "steamcommunity.com"})

def _hours_env() -> float:
    try:
        return float(os.getenv("DROPS_CHECK_HOURS", "24") or 24)
    except ValueError:
        log.warning("DROPS_CHECK_HOURS is not a number - using 24")
        return 24.0


CHECK_EVERY_SECS = max(_hours_env(), 1) * 3600
RETRY_SECS = 3 * 3600        # after a failed check
DM_AFTER_FAILURES = 2        # one failure can be a hiccup; DM on the 2nd in a row
MAX_HOPS = 10

_MISSING_RE = re.compile(r"missing\s+drops", re.I)


class DropsError(Exception):
    pass


# ── Page parsing (offline-testable) ───────────────────────────────────────────

def page_text(html: str) -> str:
    html = re.sub(r"<(script|style)[^>]*>[\s\S]*?</\1>", " ", html, flags=re.I)
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html))).strip()


def find_button_action(html: str, base_url: str,
                       match: Callable[[str, dict], bool]) -> Optional[tuple[str, str, dict]]:
    """
    First form button / link for which match(label, attrs) is true.
    Returns (method, absolute url, form fields) - what clicking it would send.
    """
    attrs = steam_auth._attrs
    for fm in re.finditer(r"<form([^>]*)>([\s\S]*?)</form>", html, re.I):
        form_attrs, body = attrs(fm.group(1)), fm.group(2)
        buttons = [(attrs(m.group(1)), page_text(m.group(2)))
                   for m in re.finditer(r"<button([^>]*)>([\s\S]*?)</button>", body, re.I)]
        buttons += [(a, a.get("value", "")) for a in
                    (attrs(m.group(1)) for m in re.finditer(r"<input([^>]*)>", body, re.I))
                    if a.get("type", "").lower() == "submit"]
        for b_attrs, label in buttons:
            if not match(f"{label} {b_attrs.get('title', '')}".strip(), b_attrs):
                continue
            fields = {}
            for im in re.finditer(r"<input([^>]*)>", body, re.I):
                ia = attrs(im.group(1))
                if ia.get("name") and ia.get("type", "").lower() not in ("submit", "button", "image"):
                    fields[ia["name"]] = ia.get("value", "")
            if b_attrs.get("name"):
                fields[b_attrs["name"]] = b_attrs.get("value", "")
            action = b_attrs.get("formaction") or form_attrs.get("action") or base_url
            method = (b_attrs.get("formmethod") or form_attrs.get("method") or "get").upper()
            return method, urljoin(base_url, action), fields
    for am in re.finditer(r"<a([^>]*)>([\s\S]*?)</a>", html, re.I):
        a = attrs(am.group(1))
        href = a.get("href", "")
        if href and not href.startswith("#") and match(page_text(am.group(2)), a):
            return "GET", urljoin(base_url, href), {}
    return None


def find_missing_drops(html: str, base_url: str) -> Optional[tuple[str, str, dict]]:
    return find_button_action(html, base_url, lambda label, _a: bool(_MISSING_RE.search(label)))


def find_enable(html: str, base_url: str) -> Optional[tuple[str, str, dict]]:
    return find_button_action(html, base_url,
                              lambda _l, a: "handler=enable" in a.get("formaction", "").lower())


def active_step(html: str) -> Optional[str]:
    """Title of the highlighted step on the /connect page ("Sign in with your other account", ...)."""
    m = re.search(r"""class=["'][^"']*\bstep\b[^"']*\bis-active\b[^"']*["'][\s\S]*?"""
                  r"""class=["'][^"']*\bstep-title\b[^"']*["'][^>]*>([\s\S]*?)</""", html, re.I)
    return page_text(m.group(1)) if m else None


def result_message(html: str) -> str:
    """What the page says after pressing the button (best effort)."""
    for m in re.finditer(r"""<(div|p|span|section|li)[^>]*class=["'][^"']*"""
                         r"""(notification|alert|toast|flash|message|status)[^"']*["'][^>]*>([\s\S]*?)</\1>""",
                         html, re.I):
        text = page_text(m.group(3))
        if text:
            return text[:300]
    sentences = re.split(r"(?<=[.!?])\s+", page_text(html))
    hits = [s for s in sentences
            if re.search(r"drop|item", s, re.I)
            and re.search(r"\b(sent|found|queued|granted|no (missing|new)|already|success|nothing)\b", s, re.I)
            # skip the page's own instructions ("...click the 'Check for Missing Drops' button")
            and not re.search(r"check for missing drops|button|click", s, re.I)]
    return " ".join(hits[:2])[:300]


# ── Network flow ──────────────────────────────────────────────────────────────

async def _req(session, method: str, url: str, data=None):
    return await steam_auth._request(session, method, url, data=data, hosts=DROPS_HOSTS)


def _not_accepted() -> DropsError:
    return DropsError("Steam did not accept the stored login (it showed the sign-in form). "
                      "DM me `!steamlogin` to log in again.")


async def _follow(session, status: int, loc: Optional[str], html: str, url: str) -> tuple[str, str]:
    """Follow GET redirects. Returns (final url, html)."""
    for _ in range(MAX_HOPS):
        if not (loc and 300 <= status < 400):
            return url, html
        if steam_auth.is_steam_login_url(loc):
            raise _not_accepted()
        url = loc
        status, loc, html = await _req(session, "GET", url)
    raise DropsError("twitch.facepunch.com kept redirecting (redirect loop).")


async def _sign_in(session) -> tuple[str, str]:
    """Steam cookies in the jar -> signed in on twitch.facepunch.com. Returns (url, html)."""
    _, _, html = await _req(session, "GET", CONNECT_URL)
    vt = steam_auth.extract_verification_token(html)
    if not vt:
        raise DropsError("The twitch.facepunch.com/connect page changed (no verification token).")
    status, loc, _ = await _req(session, "POST", STEAM_SIGNIN_URL, data={"__RequestVerificationToken": vt})
    if not loc:
        raise DropsError(f"Facepunch's \"Sign in with Steam\" did not redirect to Steam (HTTP {status}).")
    if steam_auth.is_steam_login_url(loc):
        raise _not_accepted()
    if not steam_auth.build_openid_login_fields(loc):
        raise DropsError("Facepunch's \"Sign in with Steam\" went somewhere unexpected.")

    # Like a browser: open Steam's OpenID consent page, then submit its "Sign In" form.
    status, nxt, html = await _req(session, "GET", loc)
    if (nxt and steam_auth.is_steam_login_url(nxt)) or steam_auth.is_steam_login_page(html):
        raise _not_accepted()
    if nxt and 300 <= status < 400:  # Steam sent us straight back
        return await _follow(session, status, nxt, html, loc)
    form = steam_auth.find_form(html, lambda f: any(k.startswith("openid.") for k in f["fields"]))
    if form:
        form["fields"].setdefault("action", "steam_openid_login")
        target = urljoin(loc, form["action"]) if form["action"] else loc.split("?")[0]
        data = (steam_auth._multipart(form["fields"]) if form["enctype"].startswith("multipart/form-data")
                else form["fields"])
    else:  # consent page without a parsable form: post the OpenID request ourselves
        target, data = steam_auth.OPENID_URL, steam_auth.build_openid_login_fields(loc)
    status, back, html = await _req(session, "POST", target, data=data)
    if not back:
        if steam_auth.is_steam_login_page(html):
            raise _not_accepted()
        raise DropsError(f"Steam did not send the sign-in back to Facepunch ({steam_auth.describe_page(html)}).")
    if steam_auth.is_steam_login_url(back):
        raise _not_accepted()
    return await _follow(session, status, back, html, loc)


async def _press_missing_drops(session, url: str, html: str) -> str:
    enabled_once = False
    for _ in range(2):
        action = find_missing_drops(html, url)
        if action:
            method, target, fields = action
            status, loc, html = await _req(session, method, target, data=fields if method == "POST" else None)
            if not (200 <= status < 400):
                raise DropsError(f"Facepunch answered HTTP {status} to \"Check for Missing Drops\".")
            _, html = await _follow(session, status, loc, html, target)
            return result_message(html)
        step = active_step(html) or ""
        enable = find_enable(html, url)
        if enable and not enabled_once and re.search(r"activate", step, re.I):
            # Both accounts known but drops never activated: that's the "Activate Twitch Drops" step.
            enabled_once = True
            method, target, fields = enable
            status, loc, html = await _req(session, method, target, data=fields)
            url, html = await _follow(session, status, loc, html, target)
            continue
        if re.search(r"sign in", step, re.I):
            raise DropsError("Facepunch doesn't see a Twitch account linked to your Steam account. Link them "
                             f"once on <{CONNECT_URL}> (sign in with Steam and with Twitch), then try again.")
        break
    raise DropsError("Signed in, but the \"Check for Missing Drops\" button wasn't on the page "
                     f"({steam_auth.describe_page(html)}; step: {active_step(html) or 'none'}). "
                     "Facepunch may have changed the site.")


async def check_missing_drops(refresh_token: str) -> str:
    """Stored Steam refresh token -> press "Check for Missing Drops". Returns what the page said."""
    async with steam_auth._new_session() as s:
        try:
            await steam_auth._steam_web_login(s, refresh_token)
        except steam_auth.SteamAuthError as e:
            raise DropsError(str(e)) from None
        url, html = await _sign_in(s)
        return await _press_missing_drops(s, url, html)


# ── Per-user scheduling ───────────────────────────────────────────────────────

DmFunc = Callable[[str, str], Awaitable[None]]


class DropsChecker:
    def __init__(self):
        self.users: Optional[UserManager] = None
        self._dm: Optional[DmFunc] = None
        self._locks: dict[str, asyncio.Lock] = {}

    def configure(self, user_manager: UserManager, dm: DmFunc) -> None:
        self.users, self._dm = user_manager, dm

    def enabled(self, discord_id: str) -> bool:
        return bool(self.users and self.users.drops_info(discord_id).get("enabled"))

    async def check(self, discord_id: str) -> tuple[bool, str]:
        """Check now. Returns (ok, message for the user)."""
        lock = self._locks.setdefault(discord_id, asyncio.Lock())
        async with lock:
            ok, msg = await self._check(discord_id)
        info = self.users.drops_info(discord_id)
        now = int(time.time())
        if ok:
            self.users.update_drops(discord_id, last_check=now, last_attempt=now, last_result=msg,
                                    last_error=None, failures=0)
        else:
            self.users.update_drops(discord_id, last_attempt=now, last_error=msg[:300],
                                    failures=int(info.get("failures") or 0) + 1)
            log.warning("Drops check for %s failed: %s", discord_id, msg)
        return ok, msg

    async def _check(self, discord_id: str) -> tuple[bool, str]:
        info = self.users.steam_login_info(discord_id)
        if not info:
            return False, "No Steam login stored - DM me `!steamlogin` first."
        if info.get("expires") and info["expires"] < time.time():
            return False, "Your stored Steam login has expired - DM me `!steamlogin` again."
        try:
            refresh_token = self.users.get_steam_refresh_token(discord_id)
        except secret_store.SecretError as e:
            return False, f"{e} DM me `!steamlogin` again."
        try:
            said = await check_missing_drops(refresh_token)
        except DropsError as e:
            return False, str(e)
        except Exception as e:  # network errors etc.
            log.debug("Drops check error", exc_info=True)
            return False, f"{type(e).__name__}: {e}"
        log.info("Checked missing drops for %s", discord_id)
        return True, said or "(the page showed no message)"

    async def check_all(self) -> None:
        """Called hourly from main: run the daily check for everyone who turned it on."""
        if not self.users:
            return
        now = time.time()
        for uid in self.users.all_user_ids():
            info = self.users.drops_info(uid)
            if not info.get("enabled"):
                continue
            failures = int(info.get("failures") or 0)
            last = info.get("last_attempt") if failures else info.get("last_check")
            if last and now - last < (RETRY_SECS if failures else CHECK_EVERY_SECS):
                continue
            ok, msg = await self.check(uid)
            if not ok and int(self.users.drops_info(uid).get("failures") or 0) == DM_AFTER_FAILURES and self._dm:
                await self._dm(uid, f"Twitch drops: pressing **Check for Missing Drops** on Facepunch failed "
                                    f"{DM_AFTER_FAILURES} times in a row:\n> {msg}\n"
                                    "I'll keep retrying every few hours. Press it by hand meanwhile: "
                                    f"<{CONNECT_URL}>")

    def status_text(self, discord_id: str) -> str:
        info = self.users.drops_info(discord_id)
        lines = [f"**Twitch drops check:** {'**on**' if info.get('enabled') else 'off'}"
                 f" (every {_every()})"]
        if not self.users.steam_login_info(discord_id):
            lines.append("> Needs your Steam login: DM me `!steamlogin` first.")
        if info.get("last_check"):
            lines.append(f"> Last check: {fmt_remaining(time.time() - info['last_check'])} ago"
                         + (f" - {info['last_result']}" if info.get("last_result") else ""))
        if info.get("last_error"):
            lines.append(f"> Last attempt failed: {info['last_error']}")
        lines.append("`!drops on` / `!drops off` / `!drops now`")
        return "\n".join(lines)


def _every() -> str:
    return f"{CHECK_EVERY_SECS / 3600:g}h"


checker = DropsChecker()


# ── Command ───────────────────────────────────────────────────────────────────

async def cmd_drops(args: str, discord_id: str, user_manager: UserManager) -> str:
    """!drops [on|off|now|status] - press Facepunch's "Check for Missing Drops" for Rust Twitch drops."""
    if not discord_id or not user_manager.has_user(discord_id):
        return "Register first: DM me `!register` with your rustplus.config.json attached."
    sub = (args.split() or ["status"])[0].lower()
    if sub in ("status", "info"):
        return checker.status_text(discord_id)
    if sub in ("off", "disable", "stop"):
        user_manager.update_drops(discord_id, enabled=False)
        return "Daily Twitch drops check is **off**."
    if sub not in ("on", "enable", "now", "check", "claim"):
        return "Usage: `!drops [on|off|now|status]`"
    if not user_manager.steam_login_info(discord_id):
        return ("This uses the Steam login from `!steamlogin` (DM me that first, it's a QR code scan). "
                f"Also make sure your Steam and Twitch accounts are linked once on <{CONNECT_URL}>.")
    turned_on = sub in ("on", "enable")
    if turned_on:
        user_manager.update_drops(discord_id, enabled=True)
    ok, msg = await checker.check(discord_id)
    head = "Pressed **Check for Missing Drops** on twitch.facepunch.com." if ok else \
        f"Checking for missing drops failed:\n> {msg}"
    body = f"\nFacepunch says: {msg}" if ok else ""
    tail = (f"\nDaily check is **on** (every {_every()}); I DM you if it keeps failing."
            if turned_on else "")
    return head + body + tail
