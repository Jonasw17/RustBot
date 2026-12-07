"""
Offline tests (no Discord / Rust+ connection needed).

Run from the project root:  python -m unittest discover -s tests -v
All data files are written to a temporary directory.
"""

import asyncio
import base64
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="rustbot-test-")
os.chdir(_TMP)  # every module writes its JSON files relative to cwd

import multi_user_auth as mua                       # noqa: E402
import server_manager_multiuser as smm              # noqa: E402
from devices import DeviceStore                     # noqa: E402
from death_tracker import DeathTracker              # noqa: E402
from grid_coordinates import world_to_grid, grid_to_world  # noqa: E402
import rust_events as ev                            # noqa: E402
import commands                                     # noqa: E402


def make_token(steam_id=76561198000000001, exp=None):
    payload = {"steamId": str(steam_id), "version": 0, "iss": 1}
    if exp is not None:
        payload["exp"] = exp
    b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"{b64}.c2lnbmF0dXJl"


def marker(mid, mtype, x, y):
    return types.SimpleNamespace(id=mid, type=mtype, x=x, y=y)


def member(sid, name, x=100.0, y=100.0, online=True, alive=True, death_time=0, spawn_time=0):
    return types.SimpleNamespace(steam_id=sid, name=name, x=x, y=y, is_online=online,
                                 is_alive=alive, death_time=death_time, spawn_time=spawn_time)


FCM = {"gcm": {"androidId": "1", "securityToken": "2"}, "fcm": {"token": "t"}}


class AuthTokenTests(unittest.TestCase):
    def test_parse_token_and_expiry(self):
        exp = int(time.time()) + 14 * 86400
        cfg = mua._normalize_fcm_config({"fcm_credentials": FCM, "rustplus_auth_token": make_token(exp=exp)})
        self.assertEqual(cfg["steam_id"], 76561198000000001)
        self.assertEqual(cfg["auth_expires"], exp)
        self.assertEqual(cfg["fcm_credentials"], FCM)

    def test_url_encoded_token_and_ms_expiry(self):
        token = make_token(exp=int(time.time() * 1000) + 10_000_000).replace("=", "%3D")
        payload = mua.parse_auth_token(token)
        self.assertTrue(mua.auth_token_expiry(payload) < 10_000_000_000)

    def test_bad_token(self):
        self.assertEqual(mua.parse_auth_token("not-a-token"), {})


class UserManagerTests(unittest.TestCase):
    def setUp(self):
        Path("users.json").unlink(missing_ok=True)
        self.um = mua.UserManager()
        self.um.add_user("1", "alice", 76561198000000001, FCM, make_token(), None)

    def test_reregister_keeps_servers(self):
        self.um.add_user_server("1", "Srv", 123, relay_server_id="abc")
        self.um.add_user("1", "alice", 76561198000000001, FCM, make_token(), int(time.time()) + 100)
        self.assertEqual(len(self.um.get_user_servers("1")), 1)

    def test_legacy_server_upgraded_to_relay(self):
        key, legacy = self.um.add_user_server("1", "Rusty", 5, ip="1.2.3.4", port="28082")
        self.assertEqual(key, "1.2.3.4:28082")
        self.um.set_active_server("1", key)
        key2, legacy2 = self.um.add_user_server("1", "Rusty", 6, relay_server_id="srv-1")
        self.assertEqual(key2, "relay-srv-1")
        self.assertEqual(legacy2, "1.2.3.4:28082")
        servers = self.um.get_user_servers("1")
        self.assertEqual(len(servers), 1)
        self.assertEqual(servers[0]["ip"], "1.2.3.4")  # address kept for the status embed
        self.assertEqual(self.um.get_user("1")["active_server"], "relay-srv-1")

    def test_set_token_rejects_other_steam_id(self):
        ok, _ = self.um.set_auth_token("1", make_token(steam_id=76561198999999999))
        self.assertFalse(ok)

    def test_token_status(self):
        self.um.get_user("1")["auth_token_expires"] = int(time.time()) + 3600
        self.assertEqual(self.um.auth_token_status("1")[0], "expiring")
        self.um.get_user("1")["auth_token_expires"] = int(time.time()) - 1
        self.assertEqual(self.um.auth_token_status("1")[0], "expired")


class NotificationTests(unittest.TestCase):
    def setUp(self):
        Path("users.json").unlink(missing_ok=True)
        self.um = mua.UserManager()
        self.um.add_user("1", "alice", 76561198000000001, FCM, make_token(), None)
        self.mgr = smm.MultiUserServerManager(self.um)
        self.dispatched = []
        self.mgr._dispatch = lambda coro: (self.dispatched.append(coro), coro.close())

    def _note(self, body, channel="pairing", **extra):
        return {"channelId": channel, "body": json.dumps(body), **extra}

    def test_relay_server_pairing_without_ip(self):
        body = {"id": "f3a1", "name": "Rusty Moose", "desc": "", "img": "", "logo": "", "url": "",
                "playerId": "76561198000000001", "playerToken": "-12345", "type": "server"}
        self.mgr._handle_notification("1", self._note(body))
        server = self.um.get_user_server("1", "relay-f3a1")
        self.assertIsNotNone(server)
        self.assertEqual(server["player_token"], -12345)
        self.assertEqual(len(self.dispatched), 1)

    def test_entity_pairing(self):
        got = {}

        async def on_entity(uid, server, eid, etype, ename):
            got.update(eid=eid, etype=etype, ename=ename)
        self.mgr._on_entity_paired = on_entity
        self.mgr._dispatch = lambda coro: asyncio.run(coro)
        body = {"id": "f3a1", "name": "Rusty Moose", "playerToken": "7", "type": "entity",
                "entityId": "998877", "entityType": "1", "entityName": "Smart Switch"}
        self.mgr._handle_notification("1", self._note(body))
        self.assertEqual(got, {"eid": 998877, "etype": "switch", "ename": "Smart Switch"})

    def test_alarm(self):
        got = {}

        async def on_alarm(uid, server, title, message):
            got.update(server=server, title=title, message=message)
        self.um.add_user_server("1", "Rusty Moose", 7, relay_server_id="f3a1")
        self.mgr._on_alarm = on_alarm
        self.mgr._dispatch = lambda coro: asyncio.run(coro)
        self.mgr._handle_notification("1", self._note({"id": "f3a1", "name": "Rusty Moose"}, "alarm",
                                                      title="Base", message="Raid!"))
        self.assertEqual(got["title"], "Base")
        self.assertEqual(got["server"]["key"], "relay-f3a1")

    def test_server_details_use_relay(self):
        self.um.add_user_server("1", "Rusty Moose", 7, relay_server_id="f3a1")
        user = self.um.get_user("1")
        details = self.mgr._build_server_details(user, self.um.get_user_server("1", "relay-f3a1"))
        self.assertTrue(details.endpoint.uri().startswith("wss://companion-rust.facepunch.com/socket/f3a1"))
        kwargs = details.endpoint.connect_kwargs()
        self.assertEqual(kwargs["origin"], "https://app.playrust.com")
        self.assertEqual(kwargs["subprotocols"][0], "rustplus.auth.v1")

    def test_expired_token_blocks_relay(self):
        self.um.add_user_server("1", "Rusty Moose", 7, relay_server_id="f3a1")
        user = self.um.get_user("1")
        user["auth_token_expires"] = int(time.time()) - 10
        with self.assertRaises(ConnectionError):
            self.mgr._build_server_details(user, self.um.get_user_server("1", "relay-f3a1"))


class GridTests(unittest.TestCase):
    def test_corners_and_rows_from_top(self):
        self.assertEqual(world_to_grid(0, 4500, 4500), "A0")     # top-left
        self.assertEqual(world_to_grid(10, 10, 4500), "A29")     # bottom-left
        self.assertEqual(world_to_grid(4499, 4499, 4500), "AD0")
        self.assertEqual(world_to_grid(147, 4500 - 147, 4500), "B1")

    def test_roundtrip(self):
        x, y = grid_to_world("K15", 4000)
        self.assertEqual(world_to_grid(x, y, 4000), "K15")


class EventTests(unittest.TestCase):
    def test_marker_ids_and_announcements(self):
        tr = ev.EventTracker()
        map_data = {"size": 4000, "rigs": {ev.LARGE_RIG: (500.0, 500.0)}}
        self.assertEqual(tr.update("s", [], map_data), [])           # baseline
        msgs = tr.update("s", [marker(1, 5, 0, 0), marker(2, 8, 2000, 2000),
                               marker(3, 9, 1000, 1000)], map_data)
        joined = " ".join(msgs)
        self.assertIn("Cargo Ship entered", joined)
        self.assertIn("Patrol Helicopter entered", joined)
        self.assertIn("Travelling Vendor", joined)
        # Vending machines (3) and players (1) are not events
        self.assertEqual(tr.update("s", [marker(1, 5, 0, 0), marker(2, 8, 2000, 2000), marker(3, 9, 1000, 1000),
                                         marker(4, 3, 10, 10), marker(5, 1, 10, 10)], map_data), [])

    def test_oil_rig_trigger_and_heli_down(self):
        tr = ev.EventTracker()
        map_data = {"size": 4000, "rigs": {ev.LARGE_RIG: (500.0, 500.0)}}
        tr.update("s", [marker(2, 8, 2000, 2000)], map_data)
        msgs = tr.update("s", [marker(10, 4, 700, 600), marker(11, 2, 2050, 2000)], map_data)
        joined = " ".join(msgs)
        self.assertIn("Large Oil Rig triggered", joined)
        self.assertIn("taken down", joined)
        self.assertIsNotNone(tr.rig_triggered_at("s", ev.LARGE_RIG))

    def test_command_lookup_does_not_swallow_announcements(self):
        tr = ev.EventTracker()
        map_data = {"size": 4000, "rigs": {}}
        tr.update("s", [], map_data)
        tr.observe("s", [marker(7, 5, 0, 0)])          # a user ran !cargo
        self.assertTrue(any("Cargo Ship entered" in m for m in tr.update("s", [marker(7, 5, 0, 0)], map_data)))

    def test_time_tracker_default_rate(self):
        t = types.SimpleNamespace(raw_time=12.0, sunrise="7:00", sunset="19:00", day_length=60)
        is_day, secs = ev.TimeTracker().seconds_until_change("x", t)
        self.assertTrue(is_day)
        self.assertAlmostEqual(secs, 7 * (60 * 0.75 * 60 / 12), delta=1)


class DeviceTests(unittest.TestCase):
    def test_add_get_rename_remove(self):
        store = DeviceStore(Path("devices_test.json"))
        ok, _, _ = store.add("1", "k", "Main Gate", 42, "switch")
        self.assertTrue(ok)
        self.assertEqual(store.get("1", "k", "main_gate")["entity_id"], 42)
        self.assertEqual(store.get("1", "k", "42")["name"], "Main_Gate")
        self.assertEqual(store.auto_name("1", "k", "switch", "Main Gate"), "Main_Gate2")
        self.assertTrue(store.rename("1", "k", "main_gate", "door")[0])
        store.move_server("1", "k", "relay-x")
        self.assertIsNotNone(store.get("1", "relay-x", "door"))
        self.assertTrue(store.remove("1", "relay-x", "door")[0])


class DeathTests(unittest.TestCase):
    def test_death_detected_by_death_time(self):
        dt = DeathTracker()
        team = types.SimpleNamespace(members=[member(1, "bob", death_time=100)])
        self.assertEqual(dt.process_team("srv", team, 4000), [])     # baseline
        team = types.SimpleNamespace(members=[member(1, "bob", x=147, y=4000 - 147, alive=False, death_time=200)])
        deaths = dt.process_team("srv", team, 4000)
        self.assertEqual(len(deaths), 1)
        self.assertEqual(deaths[0]["grid"], "B1")
        self.assertEqual(dt.process_team("srv", team, 4000), [])     # not announced twice


class FakeSocket:
    def __init__(self, markers):
        self._markers = markers
        self.entity_values = {}

    async def get_markers(self):
        return self._markers

    async def get_info(self):
        return types.SimpleNamespace(size=4000, seed=1, map="Procedural Map", wipe_time=int(time.time()) - 3600,
                                     name="Test", players=10, max_players=100, queued_players=0)

    async def get_map_info(self):
        return types.SimpleNamespace(monuments=[types.SimpleNamespace(token="large_oil_rig", x=500.0, y=500.0)])

    async def get_entity_info(self, eid):
        return types.SimpleNamespace(type=1, value=self.entity_values.get(eid, False))

    async def set_entity_value(self, eid, value=False):
        self.entity_values[eid] = value


class CommandRoutingTests(unittest.TestCase):
    def setUp(self):
        Path("users.json").unlink(missing_ok=True)
        self.um = mua.UserManager()
        self.um.add_user("1", "alice", 76561198000000001, FCM, make_token(), None)
        self.um.add_user_server("1", "Test", 7, relay_server_id="abc")
        self.socket = FakeSocket([marker(1, 8, 1000, 1000), marker(2, 3, 50, 50)])
        mgr = smm.MultiUserServerManager(self.um)

        async def live(uid):
            return self.socket
        mgr.get_live_socket = live
        self.mgr = mgr

    def run_cmd(self, q, source="discord"):
        return asyncio.run(commands.handle_query(q, self.mgr, self.um, ctx=None, discord_id="1", source=source))

    def test_heli_uses_correct_marker_type(self):
        self.assertIn("Patrol Helicopter", self.run_cmd("heli"))
        self.assertIn("No Cargo Ship", self.run_cmd("cargo"))

    def test_uptime_no_longer_crashes(self):
        self.assertIn("since wipe", self.run_cmd("uptime"))

    def test_switch_toggle(self):
        commands.device_store.add("1", "relay-abc", "gate", 55, "switch")
        self.assertIn("ON", self.run_cmd("sson gate"))
        self.assertTrue(self.socket.entity_values[55])
        self.assertIn("OFF", self.run_cmd("ssoff gate"))

    def test_ingame_restricts_commands(self):
        self.assertIsNone(self.run_cmd("removeserver 1", source="ingame"))
        self.assertIn("Patrol Helicopter", self.run_cmd("heli", source="ingame"))

    def test_unknown_command(self):
        self.assertIn("Unknown command", self.run_cmd("blah"))

    def test_large_rig(self):
        self.assertIn("Large Oil Rig", self.run_cmd("large"))
        self.assertIn("no Small Oil Rig", self.run_cmd("small"))



class LocalDataTests(unittest.TestCase):
    def setUp(self):
        import local_data
        self.ld = local_data
        self.ld.DATA_DIR = ROOT / "data"
        self.assertEqual(self.ld.reload(), [])

    def test_repo_data_files_are_valid(self):
        self.assertGreater(len(self.ld.crafting), 50)
        self.assertIn("vehicles", {e["category"] for e in self.ld.prices.values()})

    def test_alias_and_override_used_by_commands(self):
        out = asyncio.run(commands.handle_query("craft ak", None, None))
        self.assertIn("Assault Rifle", out)
        self.assertIn("High Quality Metal", out)
        self.assertIn("Minicopter", commands.cmd_price("mini"))

    def test_edits_are_picked_up_and_errors_reported(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "crafting").mkdir()
        (tmp / "crafting" / "weapons.toml").write_text(
            '["Assault Rifle"]\naliases = ["ak"]\nworkbench = 3\ncraft = { "Wood" = 1 }\n', encoding="utf-8")
        (tmp / "crafting" / "broken.toml").write_text('["Bad"]\nresearch = "lots"\n', encoding="utf-8")
        self.ld.DATA_DIR = tmp
        problems = self.ld.reload()
        self.assertTrue(any("research must be a whole number" in p for p in problems))
        self.assertIn("1x Wood", self.ld.fmt_craft(*self.ld.find_crafting("ak")))
        self.ld.DATA_DIR = ROOT / "data"
        self.ld.reload()


if __name__ == "__main__":
    unittest.main()
