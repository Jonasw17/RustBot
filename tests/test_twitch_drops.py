"""
Offline tests for the Twitch drops check (!drops): page parsing, the
twitch.facepunch.com sign-in flow (scripted, no network) and the daily scheduler.

Run from the project root:  python -m unittest discover -s tests -v
"""

import asyncio
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import steam_auth                                                    # noqa: E402
import twitch_drops as td                                            # noqa: E402
from test_auto_renew import TempDirTest, STEAM_ID, steam_refresh_token  # noqa: E402

VT = '<input name="__RequestVerificationToken" type="hidden" value="vt" />'


def connect_page(active: int) -> str:
    """The /connect page as Facepunch serves it (3 steps, one 'is-active')."""
    cls = lambda n: "step is-active" if n == active else "step "   # noqa: E731
    return f"""
<div class="{cls(1)}"><div class="step-body"><h2 class="step-title">Sign in with one of your accounts</h2>
  <form method="post"><button class="button steam" type="submit" formaction="/Connect?handler=Steam">Steam</button>
  <button class="button twitch" type="submit" formaction="/Connect?handler=Twitch">Twitch</button>{VT}</form></div></div>
<div class="{cls(2)}"><div class="step-body"><h2 class="step-title">Sign in with your other account</h2>
  <form method="post"><button class="button steam" type="submit" formaction="/Connect?handler=Steam">Steam</button>{VT}</form></div></div>
<div class="{cls(3)}"><div class="step-body"><h2 class="step-title">Activate Twitch Drops</h2>
  <p>Previously claimed drops can be sent to you by clicking on the "Check for missing drops" button on the next page.</p>
  <form method="post"><div class="button-row">
    <button class="button is-primary" type="submit" formaction="/Connect?handler=Enable">Activate Drops</button>
    <button title="Logout" class="button is-dark logout" formaction="/Connect?handler=Logout"></button></div>{VT}</form>
</div></div>"""


LINKED_PAGE = f"""
<div class="account"><h2>Your accounts are linked</h2>
<form method="post">
  <button class="button is-primary" type="submit" formaction="/Connect?handler=CheckMissing">
    <i class="mdi mdi-refresh"></i> Check for Missing Drops</button>
  <button class="button is-dark" formaction="/Connect?handler=Unlink">Unlink Account</button>{VT}
</form></div>"""

RESULT_PAGE = '<div class="notification is-success">We found 2 missing drops and sent them to your Steam inventory.</div>'


class ParserTests(unittest.TestCase):
    def test_missing_drops_button(self):
        method, url, fields = td.find_missing_drops(LINKED_PAGE, td.CONNECT_URL)
        self.assertEqual(method, "POST")
        self.assertEqual(url, "https://twitch.facepunch.com/Connect?handler=CheckMissing")
        self.assertEqual(fields, {"__RequestVerificationToken": "vt"})

    def test_missing_drops_link(self):
        html = '<a href="#account">Check for missing drops</a><a href="/missing">Check for missing drops</a>'
        self.assertEqual(td.find_missing_drops(html, td.CONNECT_URL),
                         ("GET", "https://twitch.facepunch.com/missing", {}))

    def test_signed_out_page_has_no_button(self):
        # The step text and FAQ mention the button, but it isn't there yet.
        self.assertIsNone(td.find_missing_drops(connect_page(1), td.CONNECT_URL))

    def test_active_step_and_enable(self):
        self.assertEqual(td.active_step(connect_page(2)), "Sign in with your other account")
        self.assertEqual(td.active_step(connect_page(3)), "Activate Twitch Drops")
        method, url, _ = td.find_enable(connect_page(3), td.CONNECT_URL)
        self.assertEqual((method, url), ("POST", "https://twitch.facepunch.com/Connect?handler=Enable"))

    def test_result_message(self):
        self.assertIn("2 missing drops", td.result_message(RESULT_PAGE))
        self.assertEqual(td.result_message("<p>Nothing here</p>"), "")
        self.assertIn("No missing drops were found",
                      td.result_message("<p>Hello. No missing drops were found for your account.</p>"))


class FlowTests(unittest.TestCase):
    """_sign_in + _press_missing_drops against scripted pages (no network)."""

    OPENID = ("https://steamcommunity.com/openid/login?openid.mode=checkid_setup&openid.ns=x"
              "&openid.return_to=https%3A%2F%2Ftwitch.facepunch.com%2Fsignin-steam")
    BACK = "https://twitch.facepunch.com/signin-steam?openid.mode=id_res"

    def run_flow(self, script):
        calls = []

        async def fake_request(session, method, url, data=None, hosts=steam_auth.LOGIN_HOSTS):
            self.assertEqual(hosts, td.DROPS_HOSTS)
            calls.append((method, url, data))
            # longest matching prefix wins (/connect?signed=1 before /connect)
            for (m, prefix), reply in sorted(script.items(), key=lambda kv: -len(kv[0][1])):
                if m == method and url.startswith(prefix):
                    return reply
            raise AssertionError(f"unexpected {method} {url}")

        async def flow():
            url, html = await td._sign_in(None)
            return await td._press_missing_drops(None, url, html)

        with mock.patch.object(steam_auth, "_request", fake_request):
            result = asyncio.run(flow())
        return result, calls

    CONSENT = """<title>Steam Community :: Sign In</title>
<form name="loginForm" id="openidForm" action="https://steamcommunity.com/openid/login" method="POST">
  <input type="hidden" name="action" value="steam_openid_login">
  <input type="hidden" name="openid.mode" value="checkid_setup">
  <input type="hidden" name="openidparams" value="abc">
  <input type="hidden" name="nonce" value="n0nce">
  <input type="submit" class="btn_green_white_innerfade" id="imageLogin" value="Sign In">
</form>"""

    def base_script(self, signed_in_page):
        return {
            ("GET", td.CONNECT_URL): (200, None, connect_page(1)),
            ("POST", td.STEAM_SIGNIN_URL): (302, self.OPENID, ""),
            ("GET", self.OPENID): (200, None, self.CONSENT),
            ("POST", steam_auth.OPENID_URL): (302, self.BACK, ""),
            ("GET", self.BACK): (302, "https://twitch.facepunch.com/connect?signed=1", ""),
            ("GET", "https://twitch.facepunch.com/connect?signed=1"): (200, None, signed_in_page),
        }

    def test_happy_path(self):
        script = self.base_script(LINKED_PAGE)
        script[("POST", "https://twitch.facepunch.com/Connect?handler=CheckMissing")] = (
            302, "https://twitch.facepunch.com/connect?done=1", "")
        script[("GET", "https://twitch.facepunch.com/connect?done=1")] = (200, None, RESULT_PAGE)
        said, calls = self.run_flow(script)
        self.assertIn("2 missing drops", said)
        self.assertEqual(calls[1][2], {"__RequestVerificationToken": "vt"})          # Sign in with Steam
        self.assertEqual(calls[3][2]["nonce"], "n0nce")                             # consent form submitted
        self.assertEqual(calls[3][2]["action"], "steam_openid_login")
        self.assertEqual(calls[-2][1], "https://twitch.facepunch.com/Connect?handler=CheckMissing")

    def test_consent_without_form_posts_openid_request(self):
        script = self.base_script(LINKED_PAGE)
        script[("GET", self.OPENID)] = (200, None, "<html>no form</html>")
        script[("POST", "https://twitch.facepunch.com/Connect?handler=CheckMissing")] = (200, None, RESULT_PAGE)
        said, calls = self.run_flow(script)
        self.assertIn("2 missing drops", said)
        self.assertEqual(calls[3][2]["openid.mode"], "checkid_setup")

    def test_activates_then_checks(self):
        script = self.base_script(connect_page(3))
        script[("POST", "https://twitch.facepunch.com/Connect?handler=Enable")] = (200, None, LINKED_PAGE)
        script[("POST", "https://twitch.facepunch.com/Connect?handler=CheckMissing")] = (200, None, RESULT_PAGE)
        said, _ = self.run_flow(script)
        self.assertIn("2 missing drops", said)

    def test_twitch_not_linked(self):
        with self.assertRaises(td.DropsError) as cm:
            self.run_flow(self.base_script(connect_page(2)))
        self.assertIn("twitch.facepunch.com/connect", str(cm.exception))

    def test_steam_login_not_accepted(self):
        script = self.base_script(LINKED_PAGE)
        script[("GET", self.OPENID)] = (302, "https://steamcommunity.com/openid/loginform/?goto=x", "")
        with self.assertRaises(td.DropsError) as cm:
            self.run_flow(script)
        self.assertIn("steamlogin", str(cm.exception))

    def test_refuses_other_hosts(self):
        self.assertFalse(steam_auth.is_allowed_url("https://evil.example/x", td.DROPS_HOSTS))
        self.assertTrue(steam_auth.is_allowed_url("https://twitch.facepunch.com/connect", td.DROPS_HOSTS))
        self.assertFalse(steam_auth.is_allowed_url("https://twitch.facepunch.com/connect"))  # Rust+ login set


class CheckerTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.um = self.make_user(token_exp=int(time.time()) + 10 * 86400)
        self.um.set_steam_login("1", steam_refresh_token(), STEAM_ID, int(time.time()) + 180 * 86400)
        self.c = td.DropsChecker()
        self.dms = []

        async def dm(uid, text):
            self.dms.append((uid, text))
        self.c.configure(self.um, dm)

    def run_all(self, result):
        calls = []

        async def fake(refresh_token):
            calls.append(refresh_token)
            if isinstance(result, Exception):
                raise result
            return result

        with mock.patch.object(td, "check_missing_drops", fake):
            asyncio.run(self.c.check_all())
        return calls

    def test_off_by_default(self):
        self.assertEqual(self.run_all("ok"), [])

    def test_daily_schedule(self):
        self.um.update_drops("1", enabled=True)
        self.assertEqual(len(self.run_all("Sent 1 drop.")), 1)
        info = self.um.drops_info("1")
        self.assertEqual(info["last_result"], "Sent 1 drop.")
        self.assertEqual(len(self.run_all("again")), 0)            # checked less than a day ago
        self.um.update_drops("1", last_check=int(time.time()) - td.CHECK_EVERY_SECS - 1)
        self.assertEqual(len(self.run_all("again")), 1)

    def test_failures_retry_then_dm_once(self):
        self.um.update_drops("1", enabled=True)
        self.run_all(td.DropsError("page changed"))
        self.assertEqual(self.dms, [])
        self.assertEqual(len(self.run_all(td.DropsError("page changed"))), 0)   # waits RETRY_SECS
        self.um.update_drops("1", last_attempt=int(time.time()) - td.RETRY_SECS - 1)
        self.run_all(td.DropsError("page changed"))
        self.assertEqual(len(self.dms), 1)
        self.assertIn("page changed", self.dms[0][1])
        self.um.update_drops("1", last_attempt=int(time.time()) - td.RETRY_SECS - 1)
        self.run_all(td.DropsError("page changed"))
        self.assertEqual(len(self.dms), 1)                         # no DM spam

    def test_settings_survive_reregister(self):
        self.um.update_drops("1", enabled=True)
        reregistered = self.make_user()                            # !register again, same Steam account
        self.assertTrue(reregistered.drops_info("1").get("enabled"))

    def test_command(self):
        async def fake(refresh_token):
            return "No missing drops."
        with mock.patch.object(td, "check_missing_drops", fake), mock.patch.object(td, "checker", self.c):
            text = asyncio.run(td.cmd_drops("on", "1", self.um))
        self.assertIn("No missing drops.", text)
        self.assertTrue(self.um.drops_info("1")["enabled"])
        self.assertIn("off", asyncio.run(td.cmd_drops("off", "1", self.um)))
        self.assertIn("Register first", asyncio.run(td.cmd_drops("on", "999", self.um)))


if __name__ == "__main__":
    unittest.main()
