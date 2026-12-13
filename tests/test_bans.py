"""Master IP bans, managed by admins.

    python -m unittest tests.test_bans -v
"""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rsps import protocol as P  # noqa: E402
from rsps import companion  # noqa: E402
from rsps.master import Bans, MasterState, NameColors, run_master  # noqa: E402
from rsps.services import MasterAPI, MasterError  # noqa: E402
from rsps.tunnel import HostSession, HostTunnel  # noqa: E402

from test_moderation import FakeTransport  # noqa: E402

BASE = 57000 + (os.getpid() % 500) * 10
ADMIN, PLAYER, OTHER = "203.0.113.7", "198.51.100.20", "192.0.2.50"


class TempDir(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name)
        (self.path / "moderation.json").write_text(json.dumps({"admins": [ADMIN]}))

    def tearDown(self):
        self.dir.cleanup()


class BansFile(TempDir):
    def test_add_replace_remove_and_persist(self):
        b = Bans(self.path / "bans.json")
        b.add(PLAYER + "/32", "griefing", ADMIN, "Someone")
        b.add(PLAYER, "griefing, again", ADMIN)          # same address: replaces the message
        self.assertEqual([(e["ip"], e["reason"]) for e in b.entries], [(PLAYER, "griefing, again")])
        b.add("10.1.0.0/16", "", ADMIN)
        again = Bans(self.path / "bans.json")
        self.assertEqual(len(again.entries), 2)
        self.assertTrue(again.find("10.1.2.3"))
        self.assertIsNone(again.find(OTHER))
        self.assertTrue(again.remove(PLAYER))
        self.assertFalse(again.remove(PLAYER))
        self.assertIsNone(Bans(self.path / "bans.json").find(PLAYER))

    def test_hand_edits_are_reloaded(self):
        b = Bans(self.path / "bans.json")
        (self.path / "bans.json").write_text(json.dumps({"bans": [{"ip": OTHER, "reason": "x"}, {"ip": "nope"}]}))
        b.reload()
        self.assertEqual([e["ip"] for e in b.entries], [OTHER])

    def test_message(self):
        self.assertEqual(P.ban_message({"reason": "spam"}), "banned from this master server: spam")
        self.assertEqual(P.ban_message({"reason": ""}), "banned from this master server")


class Master(TempDir):
    def setUp(self):
        super().setUp()
        self.st = MasterState(moderation=self.path / "moderation.json")

    def test_only_admins_ban(self):
        self.assertEqual(self.st.ban({"ip": PLAYER}, PLAYER)[0], 403)
        self.assertEqual(self.st.unban({"ip": PLAYER}, PLAYER)[0], 403)
        self.assertEqual(self.st.admin_view(PLAYER)[0], 403)
        self.assertEqual(self.st.ban({"ip": "not an ip"}, ADMIN)[0], 400)
        self.assertEqual(self.st.ban({"ip": "203.0.113.0/24"}, ADMIN)[0], 400)   # covers the admin
        self.assertEqual(self.st.ban({"ip": PLAYER, "reason": "spam"}, ADMIN)[0], 200)
        self.assertEqual(self.st.unban({"ip": OTHER}, ADMIN)[0], 404)

    def test_banned_host(self):
        _, reg = self.st.register({"name": "x"}, PLAYER)
        code, r = self.st.ban({"ip": PLAYER, "reason": "spam"}, ADMIN)
        self.assertEqual(r["servers_removed"], 1)
        self.assertEqual(self.st.heartbeat(reg["id"], {"secret": reg["secret"]})[0], 404)
        code, r = self.st.register({"name": "x"}, PLAYER)
        self.assertEqual((code, r["error"]), (403, "banned from this master server: spam"))
        self.assertTrue(self.st.banned(PLAYER))
        self.assertFalse(self.st.banned(OTHER))
        self.st.unban({"ip": PLAYER}, ADMIN)
        self.assertEqual(self.st.register({"name": "x"}, PLAYER)[0], 200)

    def test_admin_view_and_kick(self):
        _, reg = self.st.register({"name": "Fun", "host_name": "Hosty"}, OTHER)
        roster = [{"s": "aa" * 8, "name": "Bad", "ip": PLAYER, "via": "tunnel"},
                  {"s": "bb" * 8, "name": "Good", "ip": "8.8.8.8", "via": "tunnel"}]
        _, hb = self.st.heartbeat(reg["id"], {"secret": reg["secret"], "roster": roster})
        self.assertEqual(hb["kick"], [])
        _, view = self.st.admin_view(ADMIN)
        self.assertEqual(view["servers"][0]["host_ip"], OTHER)
        self.assertEqual([p["name"] for p in view["servers"][0]["players"]], ["Bad", "Good"])
        self.st.ban({"ip": PLAYER, "reason": "cheating"}, ADMIN)
        _, hb = self.st.heartbeat(reg["id"], {"secret": reg["secret"], "roster": roster})
        self.assertEqual(hb["kick"], [{"s": "aa" * 8, "reason": "banned from this master server: cheating"}])
        self.assertEqual(hb["banned"], [{"ip": PLAYER, "reason": "cheating"}])


class Colors(TempDir):
    def setUp(self):
        super().setUp()
        self.st = MasterState(moderation=self.path / "moderation.json")

    def test_rules(self):
        self.assertEqual(self.st.set_color({"name": "Rednd", "color": "#FF0000"}, PLAYER)[0], 403)
        self.assertEqual(self.st.set_color({"name": "Rednd", "color": "red"}, ADMIN)[0], 400)
        self.assertEqual(self.st.set_color({"name": "", "color": "#FF0000"}, ADMIN)[0], 400)
        self.assertEqual(self.st.set_color({"name": "Rednd", "color": ""}, ADMIN)[0], 404)

    def test_set_replace_remove_persist(self):
        self.st.set_color({"name": "Rednd", "color": "#ff4040"}, ADMIN)
        self.st.set_color({"name": "r e d n d", "color": "Rainbow"}, ADMIN)    # same name: replaced
        self.st.set_color({"name": "Sky", "color": "#38f"}, ADMIN)
        _, reg = self.st.register({"name": "x"}, OTHER)
        _, hb = self.st.heartbeat(reg["id"], {"secret": reg["secret"]})
        self.assertEqual(hb["name_colors"], [{"name": "r e d n d", "color": "rainbow"},
                                             {"name": "Sky", "color": "#3388FF"}])
        self.assertEqual(self.st.admin_view(ADMIN)[1]["name_colors"], hb["name_colors"])
        self.assertEqual(len(NameColors(self.path / "name_colors.json").entries), 2)
        self.assertEqual(self.st.set_color({"name": "SKY", "color": ""}, ADMIN)[0], 200)
        self.assertEqual([c["name"] for c in NameColors(self.path / "name_colors.json").entries], ["r e d n d"])

    def test_plugin_gets_colors_by_name_key(self):
        class Tunnel:
            name_colors = [{"name": "Red Nd", "color": "#FF4040"}, {"name": "Sky", "color": "rainbow"}]
        api = companion.CompanionAPI(Tunnel(), 53640, True, lambda m: None)
        self.assertEqual(api._route("GET", "/rsps/colors", b""),
                         (200, {"colors": [["rednd", "#FF4040"], ["sky", "rainbow"]]}))


class Host(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.t = HostTunnel(studio_port=1)
        self.t.transport = FakeTransport()
        self.t.master_ep = ("192.0.2.1", 8781)
        self.t.banned = [{"ip": PLAYER, "reason": "spam"}]

    async def asyncTearDown(self):
        await asyncio.sleep(0.05)
        self.t.close()

    def hello(self, addr, s=None):
        sid = s.session if s else os.urandom(P.SESSION_LEN)
        self.t._on_hello(sid, s, json.dumps({"name": "x"}).encode(), addr)
        return [P.jpayload(f[2]).get("reason") for f, _ in self.t.transport.sent if f and f[1] == sid
                and f[0] == P.T_REJECT]

    async def test_banned_address_refused(self):
        self.assertEqual(self.hello((PLAYER, 5000)), ["banned from this master server: spam"])
        self.assertEqual(self.hello(("8.8.8.8", 5000)), [])

    async def test_kick(self):
        s = HostSession(os.urandom(P.SESSION_LEN), "tunnel")
        s.authed, s.reply_addr, s.name = True, (PLAYER, 5000), "Bad"
        self.t.sessions[s.session] = s
        self.assertEqual(self.t.roster(), [{"s": s.session.hex(), "name": "Bad", "via": "tunnel", "ip": PLAYER}])
        self.t.kick(s.session.hex(), "banned from this master server: spam")
        self.assertNotIn(s.session, self.t.sessions)
        self.assertEqual(P.jpayload(self.t.transport.sent[-1][0][2])["reason"], "banned from this master server: spam")


class Http(unittest.IsolatedAsyncioTestCase):
    """The admin API over HTTP, as the launcher uses it (everything here comes from 127.0.0.1)."""

    async def start(self, admins, bans=()):
        self.dir = tempfile.TemporaryDirectory()
        path = Path(self.dir.name)
        (path / "moderation.json").write_text(json.dumps({"admins": admins}))
        (path / "bans.json").write_text(json.dumps({"bans": list(bans)}))
        self.master = asyncio.create_task(run_master("127.0.0.1", BASE, BASE + 1, moderation=path / "moderation.json"))
        await asyncio.sleep(0.3)
        self.api = MasterAPI(f"http://127.0.0.1:{BASE}")
        self.bans_file = path / "bans.json"

    async def asyncTearDown(self):
        self.master.cancel()
        try:
            await self.master
        except (asyncio.CancelledError, Exception):
            pass
        self.dir.cleanup()

    async def test_admin(self):
        await self.start(["127.0.0.1"])
        view = await asyncio.to_thread(self.api.admin_view)
        self.assertEqual(view["you"], "127.0.0.1")
        await asyncio.to_thread(self.api.ban, PLAYER, "spam", "Someone")
        self.assertEqual(json.loads(self.bans_file.read_text())["bans"][0]["name"], "Someone")
        with self.assertRaisesRegex(MasterError, "admin address"):
            await asyncio.to_thread(self.api.ban, "127.0.0.1", "")
        await asyncio.to_thread(self.api.unban, PLAYER)
        self.assertEqual((await asyncio.to_thread(self.api.admin_view))["bans"], [])
        await asyncio.to_thread(self.api.set_color, "Rednd", "#ff4040")
        self.assertEqual((await asyncio.to_thread(self.api.admin_view))["name_colors"],
                         [{"name": "Rednd", "color": "#FF4040"}])
        with self.assertRaisesRegex(MasterError, "isn't a color"):
            await asyncio.to_thread(self.api.set_color, "Rednd", "blue")

    async def test_not_admin(self):
        await self.start([])
        with self.assertRaisesRegex(MasterError, "not an admin"):
            await asyncio.to_thread(self.api.admin_view)
        with self.assertRaisesRegex(MasterError, "not an admin"):
            await asyncio.to_thread(self.api.ban, PLAYER, "")
        with self.assertRaisesRegex(MasterError, "not an admin"):
            await asyncio.to_thread(self.api.set_color, "Rednd", "#FF0000")

    async def test_banned_viewer(self):
        await self.start([], [{"ip": "127.0.0.1", "reason": "go away"}])
        with self.assertRaisesRegex(MasterError, "banned from this master server: go away"):
            await asyncio.to_thread(self.api.list)
        with self.assertRaisesRegex(MasterError, "banned"):
            await asyncio.to_thread(self.api.register, {"name": "x"})


if __name__ == "__main__":
    unittest.main()
