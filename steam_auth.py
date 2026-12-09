"""
steam_auth.py
────────────────────────────────────────────────────────────────────────────
Renew the 14-day Rust+ auth token without a browser.

1. Once: Steam QR login (IAuthenticationService). The user scans a QR code
   with the Steam mobile app; the bot gets a Steam *refresh token*
   (web-browser session, lasts months). No password or 2FA code is seen.
2. Each renewal: refresh token -> steamcommunity.com session cookies
   (login.steampowered.com/jwt/finalizelogin) -> the Rust+ login page
   (companion-rust.facepunch.com/login) -> Steam OpenID -> new Rust+ token.
3. Re-register push notifications with the new token
   (companion-rust.facepunch.com/api/push/register), otherwise pairing and
   alarm notifications stop when the old token expires.

This is the same flow as the Rust+ app / rustplus.js, done headless. It is not
an official API: if Facepunch or Steam change their login pages, renewal fails
and the bot falls back to asking the user for a new rustplus.config.json.
Flow details follow the rustplusplus fork by HaxXorHardy (GPL-3), re-implemented.
"""

import asyncio
import base64
import hashlib
import json
import logging
import re
import secrets
import time
from html import unescape
from typing import Awaitable, Callable, Optional
from urllib.parse import parse_qsl, urljoin, urlsplit

import aiohttp
from yarl import URL

log = logging.getLogger("SteamAuth")

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
DEVICE_NAME = "RustBot (Discord)"

STEAM_AUTH_API = "https://api.steampowered.com/IAuthenticationService"
FINALIZE_URL = "https://login.steampowered.com/jwt/finalizelogin"
COMMUNITY = "https://steamcommunity.com"
OPENID_URL = "https://steamcommunity.com/openid/login"
RUSTPLUS_LOGIN_URL = "https://companion-rust.facepunch.com/login"
PUSH_REGISTER_URL = "https://companion-rust.facepunch.com/api/push/register"
EXPO_PUSH_TOKEN_URL = "https://exp.host/--/api/v2/push/getExpoPushToken"
EXPO_PROJECT_ID = "49451aca-a822-41e6-ad59-955718d0ff9c"
EXPO_APP_ID = "com.facepunch.rust.companion"
PUSH_DEVICE_ID = "rustplus.js"  # same id pair.bat registers with, so we replace it
PUSH_KIND_EXPO = 3
PLATFORM_WEB_BROWSER = 2
AUTHORIZED_DEVICES_URL = "https://store.steampowered.com/account/authorizeddevices"

# The Rust+ login only ever talks to these hosts; redirects elsewhere are refused
# (Steam cookies must not leak to another site).
LOGIN_HOSTS = {"companion-rust.facepunch.com", "steamcommunity.com"}

API_HEADERS = {
    "User-Agent": USER_AGENT,
    "Origin": COMMUNITY,
    "Referer": COMMUNITY + "/",
    "Accept": "application/json, text/plain, */*",
}

TIMEOUT = aiohttp.ClientTimeout(total=30)


class SteamAuthError(Exception):
    pass


# ── Small helpers ─────────────────────────────────────────────────────────────

def jwt_payload(token: str) -> dict:
    """Payload of a JWT ('header.payload.signature'); {} if unreadable."""
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        data = json.loads(base64.urlsafe_b64decode(part))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def refresh_token_info(refresh_token: str) -> tuple[Optional[int], Optional[int]]:
    """(steam_id, expires_unix) of a Steam refresh token."""
    p = jwt_payload(refresh_token)
    sid = p.get("sub")
    exp = p.get("exp")
    return (int(sid) if str(sid).isdigit() else None,
            int(exp) if isinstance(exp, (int, float)) else None)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def _new_session() -> aiohttp.ClientSession:
    try:
        jar = aiohttp.CookieJar(quote_cookie=False)
    except TypeError:  # very old aiohttp
        jar = aiohttp.CookieJar()
    return aiohttp.ClientSession(cookie_jar=jar, timeout=TIMEOUT)


def _multipart(fields: dict) -> aiohttp.MultipartWriter:
    mp = aiohttp.MultipartWriter("form-data")
    for name, value in fields.items():
        part = mp.append(str(value))
        part.set_content_disposition("form-data", name=name)
    return mp


# ── Steam: QR login ───────────────────────────────────────────────────────────

async def _auth_api(session: aiohttp.ClientSession, method: str, params: dict) -> tuple[int, dict]:
    """POST IAuthenticationService/<method>/v1. Returns (eresult, response)."""
    async with session.post(f"{STEAM_AUTH_API}/{method}/v1", data=params, headers=API_HEADERS) as r:
        if r.status != 200:
            raise SteamAuthError(f"Steam {method} failed (HTTP {r.status}).")
        eresult = int(r.headers.get("x-eresult") or 0)
        try:
            data = await r.json(content_type=None)
        except Exception:
            data = {}
    return eresult, (data or {}).get("response") or {}


class QRLogin:
    """
    One Steam QR login attempt.
        refresh_token = await QRLogin().run(on_challenge)
    on_challenge(url) is awaited with the URL to show as a QR code (again when
    Steam rotates it). Raises SteamAuthError on expiry / timeout.
    """

    def __init__(self, timeout: float = 300):
        self.timeout = timeout

    async def run(self, on_challenge: Callable[[str], Awaitable[None]]) -> str:
        async with _new_session() as s:
            eresult, resp = await _auth_api(s, "BeginAuthSessionViaQR", {
                "device_friendly_name": DEVICE_NAME,
                "platform_type": PLATFORM_WEB_BROWSER,
                "website_id": "Community",
            })
            if eresult != 1 or not resp.get("challenge_url"):
                raise SteamAuthError(f"Steam did not start a QR login (eresult {eresult}).")
            client_id, request_id = resp["client_id"], resp["request_id"]
            interval = max(float(resp.get("interval") or 5), 2.0)
            await on_challenge(resp["challenge_url"])

            deadline = time.monotonic() + self.timeout
            while time.monotonic() < deadline:
                await asyncio.sleep(interval)
                eresult, poll = await _auth_api(s, "PollAuthSessionStatus",
                                                {"client_id": client_id, "request_id": request_id})
                if eresult != 1:
                    raise SteamAuthError("The QR code expired or was declined. Run `!steamlogin` again.")
                if poll.get("new_client_id"):
                    client_id = poll["new_client_id"]
                if poll.get("new_challenge_url"):
                    await on_challenge(poll["new_challenge_url"])
                if poll.get("refresh_token"):
                    return poll["refresh_token"]
        raise SteamAuthError("Timed out waiting for the QR code to be approved.")


# ── Steam: refresh token -> community cookies ─────────────────────────────────

async def _steam_web_login(session: aiohttp.ClientSession, refresh_token: str) -> str:
    """Put steamcommunity.com session cookies into the session's jar. Returns the steam id."""
    sessionid = secrets.token_hex(12)
    async with session.post(FINALIZE_URL, headers=API_HEADERS, data=_multipart({
        "nonce": refresh_token,
        "sessionid": sessionid,
        "redir": f"{COMMUNITY}/login/home/?goto=",
    })) as r:
        try:
            data = await r.json(content_type=None)
        except Exception:
            data = {}
    if not isinstance(data, dict) or data.get("error") or not data.get("transfer_info"):
        err = data.get("error") if isinstance(data, dict) else None
        raise SteamAuthError(f"Steam refused the stored login (error {err}). It may have been revoked or "
                             "expired - DM me `!steamlogin` to log in again.")
    steam_id = str(data.get("steamID") or "")
    for transfer in data["transfer_info"]:
        url = transfer.get("url") or ""
        if urlsplit(url).hostname != "steamcommunity.com":
            continue  # only the community session is needed
        params = dict(transfer.get("params") or {})
        params["steamID"] = steam_id
        async with session.post(url, headers=API_HEADERS, data=_multipart(params),
                                allow_redirects=False) as r:
            await r.read()
    session.cookie_jar.update_cookies({"sessionid": sessionid}, URL(COMMUNITY + "/"))
    if "steamLoginSecure" not in session.cookie_jar.filter_cookies(URL(OPENID_URL)):
        raise SteamAuthError("Steam did not hand out a steamcommunity.com session.")
    return steam_id


# ── Rust+ login page (HTML helpers, testable offline) ─────────────────────────

def is_allowed_url(url: str, hosts: frozenset | set = LOGIN_HOSTS) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and (parts.hostname or "").lower() in hosts


def extract_verification_token(html: str) -> Optional[str]:
    m = (re.search(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', html, re.I) or
         re.search(r'value="([^"]+)"[^>]*name="__RequestVerificationToken"', html, re.I))
    return unescape(m.group(1)) if m else None


def build_openid_login_fields(url: str) -> Optional[dict]:
    """The OpenID request in Steam's redirect URL, ready to post back (what the consent button does)."""
    parts = urlsplit(url)
    if parts.hostname != "steamcommunity.com" or not re.fullmatch(r"/openid/login/?", parts.path or "", re.I):
        return None
    fields = {k: v for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.startswith("openid.")}
    if fields.get("openid.mode") not in ("checkid_setup", "checkid_immediate"):
        return None
    fields["action"] = "steam_openid_login"
    return fields


_ATTR_RE = re.compile(r"""([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""")


def _attrs(tag: str) -> dict:
    out = {}
    for m in _ATTR_RE.finditer(tag):
        value = next(g for g in (m.group(2), m.group(3), m.group(4)) if g is not None)
        out[m.group(1).lower()] = unescape(value)
    return out


def find_form(html: str, predicate: Optional[Callable[[dict], bool]] = None) -> Optional[dict]:
    for fm in re.finditer(r"<form([^>]*)>([\s\S]*?)</form>", html, re.I):
        a = _attrs(fm.group(1))
        fields = {}
        for im in re.finditer(r"<input([^>]*)>", fm.group(2), re.I):
            ia = _attrs(im.group(1))
            if ia.get("name"):
                fields[ia["name"]] = ia.get("value", "")
        form = {"action": a.get("action"), "method": a.get("method", "get").lower(),
                "enctype": a.get("enctype", "application/x-www-form-urlencoded").lower(), "fields": fields}
        if (predicate(form) if predicate else bool(fields)):
            return form
    return None


def page_title(html: str) -> str:
    m = re.search(r"<title[^>]*>([\s\S]*?)</title>", html, re.I)
    return re.sub(r"\s+", " ", m.group(1)).strip()[:80] if m else "none"


def is_steam_login_page(html: str) -> bool:
    if re.search(r"""name=["']?openid\.""", html, re.I):
        return False
    if re.search(r"""<input[^>]*name=["']?username""", html, re.I):
        return True
    if re.search(r"(^|::\s*)sign in$", page_title(html), re.I):
        return True
    return bool(re.search(r"""(id=["']?(authcode|twofactorcode_entry)["']?|authcode_entry_input)""", html, re.I))


def is_steam_login_url(url: str) -> bool:
    """Steam sends sessions it doesn't accept to its sign-in form."""
    parts = urlsplit(url)
    return parts.hostname == "steamcommunity.com" and \
        bool(re.match(r"/(openid/loginform|login)(/|$)", parts.path or "", re.I))


def describe_page(html: str) -> str:
    return (f'title "{page_title(html)}", forms {len(re.findall(r"<form", html, re.I))}, '
            f'steam login form {"yes" if is_steam_login_page(html) else "no"}')


def parse_auth_from_html(html: str) -> Optional[tuple[str, str]]:
    """
    The final Rust+ page hands {SteamId, Token} to the app's webview bridge
    (ReactNativeWebView.postMessage). Returns (steam_id, token) or None.
    """
    text = html.replace('\\"', '"').replace("\\'", "'")
    sid = (re.search(r"""(?<![\w$-])["']?SteamId["']?\s*:\s*["']?(\d{17})""", text, re.I) or
           re.search(r"[?&]steamId=(\d{17})", text, re.I))
    tok = (re.search(r"""(?<![\w$-])["']?Token["']?\s*:\s*["']([^"']{20,})["']""", text, re.I) or
           re.search(r"""[?&]token=([^&"'\s]{20,})""", text, re.I))
    if sid and tok:
        return sid.group(1), tok.group(1)
    for m in re.finditer(r"\{[^{}]{20,400}\}", text):
        try:
            data = json.loads(m.group(0))
        except ValueError:
            continue
        if isinstance(data, dict):
            s = data.get("SteamId") or data.get("steamId")
            t = data.get("Token") or data.get("token")
            if s and t:
                return str(s), str(t)
    return None


def find_redirect_target(html: str, base_url: str) -> Optional[str]:
    candidates = []
    m = re.search(r"""<meta[^>]*http-equiv=["']?refresh["']?[^>]*content=["']?[^"'>]*url=([^"'>\s]+)""", html, re.I)
    if m:
        candidates.append(m.group(1))
    m = re.search(r"""(?:window\.)?location(?:\.href)?\s*=\s*["']([^"']+)["']""", html, re.I)
    if m:
        candidates.append(m.group(1))
    m = re.search(r"""<a[^>]*href=["']([^"']*signin-steam[^"']*)["']""", html, re.I)
    if m:
        candidates.append(m.group(1))
    for c in candidates:
        url = urljoin(base_url, c.replace("&amp;", "&"))
        if url != base_url:
            return url
    return None


# ── Rust+ login (network) ─────────────────────────────────────────────────────

async def _request(session, method: str, url: str, data=None,
                   hosts: frozenset | set = LOGIN_HOSTS) -> tuple[int, Optional[str], str]:
    """One hop without following redirects. Returns (status, absolute Location or None, body).
    Only https URLs on `hosts` are requested (Steam cookies must not leak elsewhere)."""
    if not is_allowed_url(url, hosts):
        raise SteamAuthError(f"Login: refusing to follow a redirect to {urlsplit(url).netloc or url[:40]}.")
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
               "Accept-Language": "en-US,en;q=0.9"}
    if method == "POST" and urlsplit(url).hostname == "steamcommunity.com":
        headers["Origin"] = COMMUNITY
        headers["Referer"] = url.split("?")[0]
    async with session.request(method, URL(url, encoded=True), data=data, headers=headers,
                               allow_redirects=False) as r:
        body = await r.text(errors="replace")
        loc = r.headers.get("Location")
        return r.status, (urljoin(url, loc) if loc else None), body


async def _post_form(session, url: str, form: dict):
    if form["enctype"].startswith("multipart/form-data"):
        return await _request(session, "POST", url, data=_multipart(form["fields"]))
    return await _request(session, "POST", url, data=form["fields"])


def _checked(auth: tuple[str, str]) -> tuple[str, str]:
    steam_id, token = auth
    if not re.fullmatch(r"\d{17}", steam_id) or len(token) < 20:
        raise SteamAuthError("The Rust+ login returned unreadable account data.")
    return auth


async def _rustplus_login(session) -> tuple[str, str]:
    """Steam cookies in the jar -> (steam_id, rustplus_auth_token)."""
    _, _, html = await _request(session, "GET", RUSTPLUS_LOGIN_URL)
    vt = extract_verification_token(html)
    if not vt:
        raise SteamAuthError("The Rust+ login page changed (no verification token).")
    status, url, html = await _request(session, "POST", RUSTPLUS_LOGIN_URL,
                                       data={"returnUrl": "", "__RequestVerificationToken": vt})
    if not url:
        raise SteamAuthError(f"The Rust+ login did not redirect to Steam (HTTP {status}).")

    fields = build_openid_login_fields(url)
    if fields:
        _, loc, html = await _request(session, "POST", OPENID_URL, data=fields)
        if loc:
            url = loc
        else:
            auth = parse_auth_from_html(html)
            if auth:
                return _checked(auth)

    not_accepted = SteamAuthError("Steam did not accept the stored login (it showed the sign-in form). "
                                  "DM me `!steamlogin` to log in again.")
    visited = []
    for _ in range(12):
        if url in visited:
            break
        if is_steam_login_url(url):
            raise not_accepted
        visited.append(url)
        status, loc, html = await _request(session, "GET", url)
        if 300 <= status < 400 and loc:
            url = loc
            continue
        if is_steam_login_page(html):
            raise not_accepted
        form = find_form(html, lambda f: any(k.startswith("openid.") for k in f["fields"]))
        if form:
            form["fields"].setdefault("action", "steam_openid_login")
            action = urljoin(url, form["action"]) if form["action"] else url.split("?")[0]
            status, loc, html = await _post_form(session, action, form)
            if loc:
                url = loc
                continue
        auth = parse_auth_from_html(html)
        if auth:
            return _checked(auth)
        nxt = find_redirect_target(html, url)
        if nxt and nxt not in visited:
            url = nxt
            continue
        raise SteamAuthError(f"The Rust+ login ended on an unexpected page ({describe_page(html)}).")
    raise SteamAuthError("The Rust+ login did not finish (redirect loop).")


async def renew_rustplus_token(refresh_token: str) -> tuple[str, str]:
    """Stored Steam refresh token -> (steam_id, new rustplus_auth_token)."""
    async with _new_session() as s:
        await _steam_web_login(s, refresh_token)
        return await _rustplus_login(s)


# ── Push notifications ────────────────────────────────────────────────────────

async def get_expo_push_token(fcm_token: str, device_id: str) -> str:
    async with _new_session() as s:
        async with s.post(EXPO_PUSH_TOKEN_URL, json={
            "type": "fcm", "deviceId": device_id, "development": False,
            "appId": EXPO_APP_ID, "deviceToken": fcm_token, "projectId": EXPO_PROJECT_ID,
        }) as r:
            try:
                data = await r.json(content_type=None)
            except Exception:
                data = {}
    token = ((data or {}).get("data") or {}).get("expoPushToken")
    if r.status != 200 or not token:
        raise SteamAuthError(f"Expo push token request failed (HTTP {r.status}).")
    return token


async def register_push(auth_token: str, expo_push_token: str) -> Optional[str]:
    """
    Point Facepunch's notifications for this account at our FCM device.
    Returns the token in the answer (a Rust+ style token whose expiry is the
    registration's lifetime), or None.
    """
    async with _new_session() as s:
        async with s.post(PUSH_REGISTER_URL, headers={"User-Agent": USER_AGENT}, json={
            "AuthToken": auth_token, "DeviceId": PUSH_DEVICE_ID,
            "PushKind": PUSH_KIND_EXPO, "PushToken": expo_push_token,
        }) as r:
            if r.status != 200:
                raise SteamAuthError(f"Rust+ push registration failed (HTTP {r.status}).")
            try:
                data = await r.json(content_type=None)
            except Exception:
                data = {}
    returned = data.get("token") if isinstance(data, dict) else None
    return returned if isinstance(returned, str) else None
