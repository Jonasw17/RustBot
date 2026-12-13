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



AK, SCRAP, HQM, FRAGS, WB1, WB3 = 1545779598, -932201673, 317398316, 69511070, 1524187186, -1607980696


def sell(item, qty, currency, cost, stock=5, bp=False):
    return types.SimpleNamespace(item_id=item, quantity=qty, currency_id=currency, cost_per_item=cost,
                                 amount_in_stock=stock, item_is_blueprint=bp, currency_is_blueprint=False)


def shop(mid, name, x, y, *orders):
    return types.SimpleNamespace(id=mid, type=3, x=x, y=y, name=name, sell_orders=list(orders))


class VendingTests(unittest.TestCase):
    def setUp(self):
        import game_data
        import vending
        self.v = vending
        game_data._data["items"] = {str(i): {"name": n, "shortname": s} for i, n, s in [
            (AK, "Assault Rifle", "rifle.ak"), (SCRAP, "Scrap", "scrap"), (HQM, "High Quality Metal", "metal.refined"),
            (FRAGS, "Metal Fragments", "metal.fragments"), (WB1, "Workbench Level 1", "workbench1"),
            (WB3, "Workbench Level 3", "workbench3")]}
        game_data._index()
        Path("vend_watches.json").unlink(missing_ok=True)
        self.store = vending.VendWatchStore()
        vending.vend_store = self.store
        self.markers = [
            shop(10, "Guns", 100, 3900, sell(AK, 1, SCRAP, 300), sell(HQM, 10, SCRAP, 50, stock=0)),
            shop(11, "Cheap", 3000, 3000, sell(AK, 1, SCRAP, 250, stock=2), sell(AK, 1, FRAGS, 900, bp=True)),
            shop(12, "Buyer", 2000, 2000, sell(SCRAP, 100, AK, 1)),
            marker(1, 8, 1000, 1000),
        ]

    def test_search_cheapest_first_and_buyers(self):
        out = self.v.cmd_vend("ak", self.markers, 4000, "srv", "Test", "1")
        self.assertLess(out.index("250 Scrap"), out.index("300 Scrap"))
        self.assertIn("A0 \"Guns\"", out)
        self.assertIn("BP 1x for 900 Metal Fragments", out)
        self.assertIn("100x Scrap for 1 Assault Rifle", out)  # someone buys AKs
        self.assertIn("No vending machine", self.v.cmd_vend("hqm", self.markers, 4000, "srv", "Test", "1"))  # out of stock

    def test_watch_parsing_keeps_numbers_in_names(self):
        self.assertEqual(self.v._split_max("hqm 10"), ("hqm", 10))
        self.assertEqual(self.v._split_max("workbench level 3"), ("workbench level 3", None))
        self.assertEqual(self.v._split_max("workbench level 3 500"), ("workbench level 3", 500))

    def test_watch_alerts_only_new_offers(self):
        out = self.v.cmd_vend("watch ak 280", self.markers, 4000, "srv", "Test", "1")
        self.assertIn("280 scrap", out)
        self.assertIn("250 Scrap", out)   # already for sale -> shown now
        tracker = self.v.VendTracker()
        self.assertEqual(tracker.update("srv", self.markers, 4000, self.store), [])  # seeds silently
        self.assertEqual(tracker.update("srv", self.markers, 4000, self.store), [])
        self.markers.append(shop(13, "New", 50, 50, sell(AK, 1, SCRAP, 200), sell(AK, 1, SCRAP, 400)))
        alerts = tracker.update("srv", self.markers, 4000, self.store)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0][0], "1")
        self.assertIn("200 Scrap", alerts[0][1])
        self.assertNotIn("400 Scrap", alerts[0][1])  # above max
        self.assertIn("**Assault Rifle** (<= 280 scrap each)", self.v.cmd_vend("watches", [], 4000, "srv", "Test", "1"))
        self.assertIn("Stopped watching **Assault Rifle**", self.v.cmd_vend("unwatch ak", [], 4000, "srv", "Test", "1"))
        self.assertEqual(list(self.store.watches_on("srv")), [])

    def test_ingame_cannot_set_watches(self):
        self.assertIn("from Discord", asyncio.run(commands.handle_query(
            "vend watch ak", None, None, ctx=None, discord_id="1", source="ingame")))


class UpkeepTests(unittest.TestCase):
    def test_levels_warn_once_and_rearm_with_margin(self):
        from storage_monitor import next_upkeep_level, _parse_warn_hours
        stages = _parse_warn_hours("1, 24,6, x")
        self.assertEqual(stages, [86400, 21600, 3600])
        h = 3600
        self.assertEqual(next_upkeep_level(0, 30 * h, stages), (0, False))
        self.assertEqual(next_upkeep_level(0, 20 * h, stages), (1, True))
        self.assertEqual(next_upkeep_level(1, 19 * h, stages), (1, False))
        self.assertEqual(next_upkeep_level(1, 5 * h, stages), (2, True))
        self.assertEqual(next_upkeep_level(2, 6 * h + 60, stages), (2, False))   # jitter: not re-armed
        self.assertEqual(next_upkeep_level(2, 6 * h + 1200, stages), (1, False))  # topped up: re-armed
        self.assertEqual(next_upkeep_level(3, 0, stages), (4, True))              # decaying
        self.assertEqual(next_upkeep_level(4, 48 * h, stages), (0, False))


class ServerWatchTests(unittest.TestCase):
    def setUp(self):
        import server_watch
        self.sw = server_watch
        for f in ("wipes.json", "pop_history.json", "queue_alerts.json"):
            Path(f).unlink(missing_ok=True)

    def test_wipe_detected_only_on_change(self):
        w = self.sw.WipeWatch()
        self.assertFalse(w.check("srv", 1000))   # first look just records
        self.assertFalse(w.check("srv", 1000))
        self.assertTrue(self.sw.WipeWatch().check("srv", 2000))   # survives a restart
        self.assertFalse(w.check("srv", 0))

    def test_devices_cleared_per_server(self):
        ds = DeviceStore(Path("devices-wipe.json"))
        ds.add("1", "srv", "gate", 1, "switch")
        ds.add("2", "srv", "loot", 2, "storage")
        ds.add("1", "other", "door", 3, "switch")
        self.assertEqual(ds.clear_server("srv"), {"1": ["gate"], "2": ["loot"]})
        self.assertEqual([d["name"] for d in ds.list("1")], ["door"])

    def test_pop_history_peak_and_coverage(self):
        h = self.sw.PopHistory()
        t0 = time.mktime((2026, 12, 13, 18, 0, 0, 0, 0, -1))
        h.record("srv", 100, 200, 0, now=t0)
        h.record("srv", 180, 200, 34, now=t0 + 30)
        h.record("srv", 150, 200, 5, now=t0 + 60)
        h.record("srv", 150, 200, 5, now=t0 + 4000)    # gap: bot was offline, not counted
        (day, d), = h.days("srv", 14)
        self.assertEqual((day, d["peak"], d["queue"], d["samples"], d["covered"]), ("2026-12-13", 180, 34, 4, 60))
        out = self.sw.format_peak(self.sw.PopHistory(), "srv", "Test")   # reloaded from disk
        self.assertIn("180/200 at 18:00", out)
        self.assertIn("queue  34", out)
        self.assertIn("0h data", out)

    def test_queue_alert_fires_once_when_dropping_below(self):
        q = self.sw.QueueAlerts()
        q.set("1", "srv", 20, current_queue=5)          # already below -> not armed
        t = time.time()
        self.assertEqual(q.update("srv", 3, now=t), [])
        self.assertEqual(q.update("srv", 40, now=t + 10), [])
        self.assertEqual(q.update("srv", 19, now=t + 20), [("1", 20)])
        self.assertEqual(q.update("srv", 10, now=t + 30), [])
        self.assertEqual(q.update("srv", 25, now=t + 40), [])
        self.assertEqual(q.update("srv", 15, now=t + 50), [])   # cooldown
        self.assertEqual(q.update("srv", 15, now=t + 50 + 31 * 60), [("1", 20)])
        q.set("1", "srv", None)
        self.assertIsNone(q.get("1", "srv"))


class StockAlertTests(unittest.TestCase):
    def test_check_fires_once_and_rearms(self):
        from storage_monitor import check_stock_alerts
        alerts = {str(HQM): {"name": "High Quality Metal", "below": 100, "low": False}}
        self.assertEqual(check_stock_alerts(alerts, {HQM: 150}), [])
        self.assertEqual(check_stock_alerts(alerts, {HQM: 80}), [("High Quality Metal", 80, 100)])
        self.assertEqual(check_stock_alerts(alerts, {}), [])
        self.assertEqual(check_stock_alerts(alerts, {HQM: 120}), [])
        self.assertEqual(check_stock_alerts(alerts, {}), [("High Quality Metal", 0, 100)])

    def test_command(self):
        VendingTests.setUp(self)   # loads the small item table
        self.assertEqual([commands._parse_amount(x) for x in ("5000", "5,000", "5k", "1.5k", "x", "0")],
                         [5000, 5000, 5000, 1500, None, None])
        active = {"key": "stock-srv", "name": "Test"}
        commands.device_store.add("1", "stock-srv", "tc", 9, "storage")
        self.assertIn("below **2,000**", commands.cmd_stockalert("tc metal fragments 2k", "1", active))
        self.assertIn("Metal Fragments < 2,000", commands.cmd_stockalert("", "1", active))
        self.assertIn("removed", commands.cmd_stockalert("tc frags off", "1", active))
        self.assertIn("No stock alerts", commands.cmd_stockalert("list", "1", active))


class AutomationTests(unittest.TestCase):
    def setUp(self):
        import automations
        self.a = automations
        automations.CONFIRM_DELAY = 0
        self.socket = FakeSocket([])
        self.reports = []
        self.ds = commands.device_store
        for name in [d["name"] for d in self.ds.list("7", "auto-srv")]:
            self.ds.remove("7", "auto-srv", name)
        self.ds.add("7", "auto-srv", "turrets", 101, "switch")
        self.ds.add("7", "auto-srv", "lights", 102, "switch")
        self.ds.add("7", "auto-srv", "gate", 103, "switch")
        self.active = {"key": "auto-srv", "name": "Test"}

        async def get_socket(uid, skey):
            return self.socket if skey == "auto-srv" else None

        async def report(uid, text):
            self.reports.append(text)
        automations.runner.configure(get_socket, report)

    def auto(self, args):
        return asyncio.run(self.a.cmd_auto(args, "7", self.active, "Test"))

    def test_parse_rule(self):
        p = self.a.parse_rule
        self.assertEqual(p(["on"])[0], {"state": True, "alarm": None, "revert": None})
        self.assertEqual(p("off alarm front door for 30m".split())[0],
                         {"state": False, "alarm": "front door", "revert": 1800})
        self.assertIsNone(p(["maybe"])[0])
        self.assertIn("isn't a duration", p("on for soon".split())[1])

    def test_rules_run_on_matching_alarm_only(self):
        self.assertIn("ON when any", self.auto("turrets on"))
        self.assertIn('alarm "front"', self.auto("lights on alarm front"))
        self.assertIn("No Smart Switch", self.auto("nope on"))
        self.assertIn("**lights**", self.auto(""))

        result = asyncio.run(self.a.runner.on_alarm("7", "auto-srv", "Back wall"))
        self.assertIn("**turrets** ON", result)
        self.assertNotIn("lights", result)               # filtered: alarm name doesn't match
        self.assertEqual(self.socket.entity_values, {101: True})

        result = asyncio.run(self.a.runner.on_alarm("7", "auto-srv", "FRONT door sensor"))
        self.assertIn("**lights** ON", result)
        self.assertIsNone(asyncio.run(self.a.runner.on_alarm("8", "auto-srv", "x")))   # other user: no rules
        self.ds.add("7", "elsewhere", "door", 104, "switch")
        self.ds.update("7", "elsewhere", "door", on_alarm={"state": True, "alarm": None, "revert": None})
        self.assertIn("not connected", asyncio.run(self.a.runner.on_alarm("7", "elsewhere", "x")))
        self.assertNotIn(104, self.socket.entity_values)
        self.assertIn("removed", self.auto("lights clear"))
        self.assertNotIn("lights", self.auto("list"))

    def test_unreachable_switch_and_timed_revert(self):
        from rustplus import RustError
        self.auto("turrets on for 1s")
        self.auto("gate off")
        real = self.socket.get_entity_info

        async def info(eid):
            return RustError("get_entity_info", "not_found") if eid == 103 else await real(eid)
        self.socket.get_entity_info = info

        async def run():
            result = await self.a.runner.on_alarm("7", "auto-srv", "Alarm")
            self.assertIn("**turrets** ON (back OFF in 1s)", result)
            self.assertIn("**gate**: unreachable", result)
            await asyncio.sleep(1.3)
        asyncio.run(run())
        self.assertFalse(self.socket.entity_values[101])
        self.assertEqual(self.reports, ["[Auto] Timer done: **turrets** OFF"])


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
