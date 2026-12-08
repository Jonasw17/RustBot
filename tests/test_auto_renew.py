"""
Offline tests for automatic token renewal: encryption, Steam/Rust+ login page
parsing, the login flow (scripted, no network) and the renewal scheduler.

Run from the project root:  python -m unittest discover -s tests -v
"""

import asyncio
import base64
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import secret_store                                  # noqa: E402
import steam_auth                                    # noqa: E402
import multi_user_auth as mua                        # noqa: E402
import auto_renew                                    # noqa: E402

STEAM_ID = 76561198000000001
KEY = base64.b64encode(b"k" * 32).decode()


def rustplus_token(steam_id=STEAM_ID, exp=None):
    payload = {"steamId": str(steam_id), "version": 0, "iss": 1}
    if exp is not None:
        payload["exp"] = exp
    b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"{b64}.c2lnbmF0dXJl"


def steam_refresh_token(steam_id=STEAM_ID, exp=None):
    def part(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{part({'typ': 'JWT'})}.{part({'sub': str(steam_id), 'exp': exp or int(time.time()) + 180 * 86400})}.sig"


class TempDirTest(unittest.TestCase):
    """Each test gets its own folder for users.json / secret.key."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rustbot-renew-"))
        self._patches = [
            mock.patch.object(mua, "USERS_FILE", self.tmp / "users.json"),
            mock.patch.object(secret_store, "KEY_FILE", self.tmp / "secret.key"),
            mock.patch.dict(os.environ, {"BOT_SECRET_KEY": KEY}),
        ]
        for p in self._patches:
            p.start()
        secret_store._reset_for_tests()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        secret_store._reset_for_tests()

    def make_user(self, token_exp=None):
        um = mua.UserManager()
        um.add_user("1", "tester", STEAM_ID, {"gcm": {}, "fcm": {"token": "fcm-token"}},
                    rustplus_token(exp=token_exp), token_exp, "ExponentPushToken[abc]")
        return um


class SecretStoreTests(TempDirTest):
    def test_roundtrip(self):
        enc = secret_store.encrypt("hello")
        self.assertTrue(enc.startswith("enc:v1:"))
        self.assertNotIn("hello", enc)
        self.assertEqual(secret_store.decrypt(enc), "hello")

    def test_wrong_key(self):
        enc = secret_store.encrypt("hello")
        secret_store._reset_for_tests()
        with mock.patch.dict(os.environ, {"BOT_SECRET_KEY": base64.b64encode(b"x" * 32).decode()}):
            with self.assertRaises(secret_store.SecretError):
                secret_store.decrypt(enc)

    def test_bad_key_format(self):
        secret_store._reset_for_tests()
        with mock.patch.dict(os.environ, {"BOT_SECRET_KEY": "too-short"}):
            with self.assertRaises(secret_store.SecretError):
                secret_store.encrypt("x")

    def test_key_file_generated_once(self):
        secret_store._reset_for_tests()
        with mock.patch.dict(os.environ, {"BOT_SECRET_KEY": ""}):
            enc = secret_store.encrypt("hello")
            key_file = self.tmp / "secret.key"
            self.assertTrue(key_file.is_file())
            secret_store._reset_for_tests()
            self.assertEqual(secret_store.decrypt(enc), "hello")  # reads the same file

    def test_write_private(self):
        path = self.tmp / "x.json"
        secret_store.write_private(path, "{}")
        self.assertEqual(path.read_text(), "{}")
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class UserStoreTests(TempDirTest):
    def test_steam_login_encrypted_on_disk(self):
        um = self.make_user()
        rt = steam_refresh_token()
        um.set_steam_login("1", rt, STEAM_ID, 123)
        raw = (self.tmp / "users.json").read_text()
        self.assertNotIn(rt, raw)
        self.assertEqual(um.get_steam_refresh_token("1"), rt)
        self.assertNotIn("refresh_token", um.steam_login_info("1"))
        # survives a reload
        self.assertEqual(mua.UserManager().get_steam_refresh_token("1"), rt)

    def test_reregister_keeps_steam_login(self):
        um = self.make_user()
        um.set_steam_login("1", steam_refresh_token(), STEAM_ID, None)
        um.add_user("1", "tester", STEAM_ID, {"gcm": {}, "fcm": {}}, rustplus_token(), None)
        self.assertIsNotNone(um.steam_login_info("1"))
        um.add_user("1", "tester", 76561198000000002, {"gcm": {}, "fcm": {}}, None, None)
        self.assertIsNone(um.steam_login_info("1"))

    def test_register_records_pairbat_push(self):
        um = self.make_user()
        push = um.push_info("1")
        self.assertEqual(push["expo_push_token"], "ExponentPushToken[abc]")
        self.assertEqual(push["token_hash"], steam_auth.token_hash(um.get_auth_token("1")))

    def test_clear(self):
        um = self.make_user()
        um.set_steam_login("1", steam_refresh_token(), STEAM_ID, None)
        self.assertTrue(um.clear_steam_login("1"))
        self.assertFalse(um.clear_steam_login("1"))
        self.assertIsNone(um.get_steam_refresh_token("1"))


class ParserTests(unittest.TestCase):
    def test_refresh_token_info(self):
        sid, exp = steam_auth.refresh_token_info(steam_refresh_token(exp=1999999999))
        self.assertEqual((sid, exp), (STEAM_ID, 1999999999))
        self.assertEqual(steam_auth.refresh_token_info("garbage"), (None, None))

    def test_verification_token(self):
        html = '<form method="post"><input type="hidden" name="returnUrl" value="" />' \
               '<input name="__RequestVerificationToken" type="hidden" value="CfDJ8&amp;x" /></form>'
        self.assertEqual(steam_auth.extract_verification_token(html), "CfDJ8&x")
        self.assertIsNone(steam_auth.extract_verification_token("<html></html>"))

    def test_openid_fields(self):
        url = ("https://steamcommunity.com/openid/login?openid.mode=checkid_setup"
               "&openid.return_to=https%3A%2F%2Fcompanion-rust.facepunch.com%2Fsignin-steam&other=1")
        fields = steam_auth.build_openid_login_fields(url)
        self.assertEqual(fields["openid.mode"], "checkid_setup")
        self.assertEqual(fields["openid.return_to"], "https://companion-rust.facepunch.com/signin-steam")
        self.assertEqual(fields["action"], "steam_openid_login")
        self.assertNotIn("other", fields)
        self.assertIsNone(steam_auth.build_openid_login_fields("https://evil.example/openid/login?openid.mode=x"))

    def test_find_form(self):
        html = ("<form action='/a'><input name='q'></form>"
                '<form id=openidForm action="https://steamcommunity.com/openid/login" method=post '
                'enctype="multipart/form-data"><input type="hidden" name="openid.mode" value="id_res">'
                '<input name="nonce" value="a&amp;b"><input type="submit"></form>')
        form = steam_auth.find_form(html, lambda f: "openid.mode" in f["fields"])
        self.assertEqual(form["enctype"], "multipart/form-data")
        self.assertEqual(form["fields"], {"openid.mode": "id_res", "nonce": "a&b"})

    def test_parse_auth_postmessage(self):
        tok = rustplus_token()
        html = ('<script>window.ReactNativeWebView.postMessage('
                f'"{{\\"SteamId\\":\\"{STEAM_ID}\\",\\"Token\\":\\"{tok}\\"}}");</script>')
        self.assertEqual(steam_auth.parse_auth_from_html(html), (str(STEAM_ID), tok))

    def test_parse_auth_ignores_other_keys(self):
        html = f'<script>var x = {{"csrfToken": "{"a" * 30}", "mySteamId": "{STEAM_ID}"}};</script>'
        self.assertIsNone(steam_auth.parse_auth_from_html(html))

    def test_login_page_detection(self):
        self.assertTrue(steam_auth.is_steam_login_page('<input name="username">'))
        self.assertFalse(steam_auth.is_steam_login_page('<input name="openid.mode"><input name="username">'))

    def test_redirect_target_and_hosts(self):
        html = '<meta http-equiv="refresh" content="0;url=/next?a=1&amp;b=2">'
        self.assertEqual(steam_auth.find_redirect_target(html, "https://companion-rust.facepunch.com/x"),
                         "https://companion-rust.facepunch.com/next?a=1&b=2")
        self.assertTrue(steam_auth.is_allowed_url("https://steamcommunity.com/openid/login"))
        self.assertFalse(steam_auth.is_allowed_url("http://steamcommunity.com/"))
        self.assertFalse(steam_auth.is_allowed_url("https://steamcommunity.com.evil.example/"))


class LoginFlowTests(unittest.TestCase):
    """_rustplus_login against a scripted sequence of pages (no network)."""

    def run_flow(self, script):
        calls = []

        async def fake_request(session, method, url, data=None):
            calls.append((method, url))
            for (m, prefix), reply in script.items():
                if m == method and url.startswith(prefix):
                    return reply
            raise AssertionError(f"unexpected {method} {url}")

        with mock.patch.object(steam_auth, "_request", fake_request):
            result = asyncio.run(steam_auth._rustplus_login(None))
        return result, calls

    def test_happy_path(self):
        tok = rustplus_token()
        openid = "https://steamcommunity.com/openid/login?openid.mode=checkid_setup&openid.ns=x"
        back = "https://companion-rust.facepunch.com/signin-steam?openid.mode=id_res"
        final = f'<script>postMessage(JSON.stringify({{"SteamId":"{STEAM_ID}","Token":"{tok}"}}))</script>'
        script = {
            ("GET", steam_auth.RUSTPLUS_LOGIN_URL): (200, None,
                '<input name="__RequestVerificationToken" value="vt">'),
            ("POST", steam_auth.RUSTPLUS_LOGIN_URL): (302, openid, ""),
            ("POST", steam_auth.OPENID_URL): (302, back, ""),
            ("GET", back): (200, None, final),
        }
        (sid, token), calls = self.run_flow(script)
        self.assertEqual((sid, token), (str(STEAM_ID), tok))
        self.assertEqual([m for m, _ in calls], ["GET", "POST", "POST", "GET"])

    def test_session_not_accepted(self):
        openid = "https://steamcommunity.com/openid/login?openid.mode=checkid_setup"
        script = {
            ("GET", steam_auth.RUSTPLUS_LOGIN_URL): (200, None, '<input name="__RequestVerificationToken" value="v">'),
            ("POST", steam_auth.RUSTPLUS_LOGIN_URL): (302, openid, ""),
            ("POST", steam_auth.OPENID_URL): (200, None, "<html>consent</html>"),
            ("GET", openid): (200, None, '<title>Sign In</title><input name="username">'),
        }
        with self.assertRaises(steam_auth.SteamAuthError) as cm:
            self.run_flow(script)
        self.assertIn("steamlogin", str(cm.exception))


class RenewerTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.um = self.make_user(token_exp=int(time.time()) + 3600)  # expires in 1h -> due
        self.um.set_steam_login("1", steam_refresh_token(), STEAM_ID, int(time.time()) + 180 * 86400)
        self.r = auto_renew.AutoRenewer()
        self.dms = []

        async def dm(uid, text):
            self.dms.append((uid, text))
        self.r.configure(self.um, dm)

    def test_renews_due_token_and_registers_push(self):
        new = rustplus_token(exp=int(time.time()) + 14 * 86400)
        with mock.patch.object(steam_auth, "renew_rustplus_token",
                               mock.AsyncMock(return_value=(str(STEAM_ID), new))), \
                mock.patch.object(steam_auth, "register_push", mock.AsyncMock(return_value=None)) as push:
            asyncio.run(self.r.check_all())
        self.assertEqual(self.um.get_auth_token("1"), new)
        push.assert_awaited_once_with(new, "ExponentPushToken[abc]")
        self.assertEqual(self.um.push_info("1")["token_hash"], steam_auth.token_hash(new))
        self.assertIsNotNone(self.um.steam_login_info("1")["last_renewed"])
        self.assertEqual(self.dms, [])

    def test_not_due_does_nothing(self):
        self.um.set_auth_token("1", rustplus_token(exp=int(time.time()) + 10 * 86400))
        renew = mock.AsyncMock()
        with mock.patch.object(steam_auth, "renew_rustplus_token", renew), \
                mock.patch.object(steam_auth, "register_push", mock.AsyncMock(return_value=None)):
            asyncio.run(self.r.check_all())
        renew.assert_not_awaited()

    def test_failures_back_off_then_dm(self):
        fail = mock.AsyncMock(side_effect=steam_auth.SteamAuthError("nope"))
        with mock.patch.object(steam_auth, "renew_rustplus_token", fail):
            for _ in range(auto_renew.FAIL_DM_AFTER):
                self.r._next_try.clear()  # skip the wait between attempts
                asyncio.run(self.r.check_all())
            asyncio.run(self.r.check_all())  # inside the back-off window: no attempt
        self.assertEqual(fail.await_count, auto_renew.FAIL_DM_AFTER)
        self.assertEqual(len(self.dms), 1)
        self.assertIn("nope", self.dms[0][1])
        self.assertTrue(self.r.failing("1"))
        self.assertEqual(self.um.steam_login_info("1")["last_error"], "nope")

    def test_wrong_account_rejected(self):
        other = rustplus_token(steam_id=76561198000000002)
        with mock.patch.object(steam_auth, "renew_rustplus_token",
                               mock.AsyncMock(return_value=("76561198000000002", other))):
            ok, msg = asyncio.run(self.r.renew("1"))
        self.assertFalse(ok)
        self.assertNotEqual(self.um.get_auth_token("1"), other)

    def test_expired_steam_login(self):
        self.um.update_steam_login("1", expires=int(time.time()) - 10)
        ok, msg = asyncio.run(self.r.renew("1"))
        self.assertFalse(ok)
        self.assertIn("steamlogin", msg)


if __name__ == "__main__":
    unittest.main()
