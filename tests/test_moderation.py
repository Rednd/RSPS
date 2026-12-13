"""Master moderation: blocked names and admin addresses.

    python -m unittest tests.test_moderation -v
"""

import asyncio
import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rsps import config as C  # noqa: E402
from rsps import protocol as P  # noqa: E402
from rsps.master import MasterState, Moderation, run_master  # noqa: E402
from rsps.services import HostOptions, JoinTarget, MasterAPI, run_host, run_join  # noqa: E402
from rsps.tunnel import ClientTunnel, HostSession, HostTunnel, TunnelError  # noqa: E402

from test_e2e import Echo, roundtrip  # noqa: E402

BASE = 52000 + (os.getpid() % 500) * 10
MASTER_HTTP, MASTER_UDP, STUDIO, TUNNEL = BASE, BASE + 1, BASE + 2, BASE + 3

ADMIN, PLAYER = "203.0.113.7", "198.51.100.20"


def write(path, data):
    Path(path).write_text(json.dumps(data))


class Names(unittest.TestCase):
    def test_matching(self):
        pats = [P.name_key(p) for p in ("Rednd", "*admin*", "Mod*")]
        for name in ("rednd", "R e d_n.d", "SuperAdmin1", "mod", "Moderator"):
            self.assertTrue(P.name_blocked(name, pats), name)
        for name in ("Redndd", "Noob", "", "  ", "*", "amod"):
            self.assertFalse(P.name_blocked(name, pats), name)


class File(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "moderation.json"

    def tearDown(self):
        self.dir.cleanup()

    def test_missing_file_means_no_moderation(self):
        m = Moderation(self.path)
        self.assertEqual((m.blocked, m.admins), ([], []))
        self.assertFalse(m.is_admin(ADMIN))

    def test_load_and_reload(self):
        write(self.path, {"blocked_names": ["Rednd", "", "**"], "admins": [ADMIN, "192.168.1.0/24", "nope"]})
        m = Moderation(self.path)
        self.assertEqual(m.blocked, ["rednd"])
        self.assertTrue(m.is_admin(ADMIN))
        self.assertTrue(m.is_admin("192.168.1.77"))
        self.assertFalse(m.is_admin(PLAYER))
        self.assertFalse(m.is_admin("not an ip"))
        write(self.path, {"blocked_names": ["Other"], "admins": []})
        m.reload()
        self.assertEqual(m.blocked, ["other"])
        self.assertFalse(m.is_admin(ADMIN))

    def test_broken_file_keeps_previous_settings(self):
        write(self.path, {"blocked_names": ["Rednd"], "admins": [ADMIN]})
        m = Moderation(self.path)
        self.path.write_text("{ not json")
        m.reload()
        self.assertEqual(m.blocked, ["rednd"])
        self.assertTrue(m.is_admin(ADMIN))

    def test_example_file_loads(self):
        m = Moderation(Path(__file__).parent.parent / "master-data" / "moderation.example.json")
        self.assertEqual((m.blocked, m.admins), ([], []))


class Master(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        path = Path(self.dir.name) / "moderation.json"
        write(path, {"blocked_names": ["Rednd"], "admins": [ADMIN]})
        self.st = MasterState(moderation=path)

    def tearDown(self):
        self.dir.cleanup()

    def test_blocked_host_name(self):
        code, r = self.st.register({"name": "x", "host_name": "rednd"}, PLAYER)
        self.assertEqual(code, 403)
        self.assertIn("reserved", r["error"])
        code, r = self.st.register({"name": "x", "host_name": "Rednd"}, ADMIN)
        self.assertEqual(code, 200)
        self.assertEqual(r["blocked_names"], ["rednd"])
        code, hb = self.st.heartbeat(r["id"], {"secret": r["secret"]})
        self.assertEqual(hb["blocked_names"], ["rednd"])

    def test_admin_ticket(self):
        _, r = self.st.register({"name": "x", "password": True}, PLAYER)
        session = os.urandom(P.SESSION_LEN)
        self.assertEqual(self.st.admin_ticket(r["id"], {"session": session.hex()}, PLAYER)[0], 403)
        self.assertEqual(self.st.admin_ticket(r["id"], {"session": "zz"}, ADMIN)[0], 400)
        self.assertEqual(self.st.admin_ticket("nope", {"session": session.hex()}, ADMIN)[0], 404)
        code, ticket = self.st.admin_ticket(r["id"], {"session": session.hex()}, ADMIN)
        self.assertEqual(code, 200)
        self.assertTrue(P.check_admin_ticket(r["secret"], session, ticket))
        self.assertFalse(P.check_admin_ticket(r["secret"], os.urandom(P.SESSION_LEN), ticket))
        self.assertFalse(P.check_admin_ticket("other secret", session, ticket))

    def test_listing_marks_admins(self):
        _, r = self.st.register({"name": "x", "password": True}, PLAYER)
        self.assertTrue(self.st.get_server(r["id"], ADMIN)["admin"])
        self.assertFalse(self.st.get_server(r["id"], PLAYER)["admin"])
        target = JoinTarget.from_master(self.st.get_server(r["id"], ADMIN))
        self.assertTrue(target.admin)
        self.assertFalse(target.password_required)
        self.assertTrue(JoinTarget.from_master(self.st.get_server(r["id"], PLAYER)).password_required)


class NickCheck(unittest.TestCase):
    def test_name_allowed(self):
        t = HostTunnel()
        t.blocked_names = ["rednd"]
        admin, player = HostSession(b"a" * 8, "p2p"), HostSession(b"b" * 8, "p2p")
        admin.admin = True
        t.sessions = {admin.session: admin, player.session: player}
        self.assertTrue(t.name_allowed(admin.session.hex(), "Rednd"))
        self.assertFalse(t.name_allowed(player.session.hex(), "Rednd"))
        self.assertFalse(t.name_allowed("not hex", "Rednd"))
        self.assertTrue(t.name_allowed(player.session.hex(), "Someone"))


class FakeTransport:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr):
        self.sent.append((P.parse_frame(data), addr))

    def close(self):
        pass


class LanPlayers(unittest.IsolatedAsyncioTestCase):
    """Players on the host's own network skip the password, but not reserved names."""

    MASTER = ("192.168.1.148", 8781)    # a master on the same LAN, relaying outsiders

    async def asyncSetUp(self):
        self.t = HostTunnel(password="hunter2", studio_port=1)
        self.t.transport = FakeTransport()
        self.t.blocked_names = ["rednd"]
        self.t.master_ep, self.t.secret = self.MASTER, "s"

    async def asyncTearDown(self):
        await asyncio.sleep(0.05)           # let accepted players' upstreams open, then close them
        self.t.close()

    def hello(self, name, addr, mode=None, password=""):
        sid = os.urandom(P.SESSION_LEN)
        auth = P.auth_token(password, sid) if password else ""
        s = None
        if mode:
            s = self.t.sessions[sid] = HostSession(sid, mode)
        self.t._on_hello(sid, s, json.dumps({"name": name, "auth": auth}).encode(), addr)
        rejects = [P.jpayload(f[2]).get("reason") for f, _ in self.t.transport.sent
                   if f and f[0] == P.T_REJECT and f[1] == sid]
        return rejects[0] if rejects else None

    async def test_lan_player_needs_no_password(self):
        self.assertIsNone(self.hello("Friend", ("192.168.1.50", 5000)))
        self.assertIsNone(self.hello("Friend", ("10.0.0.7", 5000), mode="p2p"))

    async def test_reserved_name_still_refused_on_lan(self):
        self.assertIn("reserved", self.hello("Rednd", ("192.168.1.50", 5000)))

    async def test_outsiders_and_relay_need_the_password(self):
        self.assertEqual(self.hello("Friend", ("8.8.8.8", 5000)), "wrong password")
        self.assertEqual(self.hello("Friend", ("100.70.1.1", 5000)), "wrong password")      # CGNAT
        self.assertEqual(self.hello("Friend", self.MASTER), "wrong password")             # relayed, early
        self.assertEqual(self.hello("Friend", self.MASTER, mode="relay"), "wrong password")
        self.assertIsNone(self.hello("Friend", ("8.8.8.8", 5000), password="hunter2"))

    async def test_admin_may_use_reserved_name_on_lan(self):
        sid = os.urandom(P.SESSION_LEN)
        hello = {"name": "Rednd", "admin": P.admin_ticket("s", sid.hex())}
        self.t._on_hello(sid, None, json.dumps(hello).encode(), ("192.168.1.50", 5000))
        self.assertFalse(self.t.transport.sent)


class Joins(unittest.IsolatedAsyncioTestCase):
    """A password-protected, one-player server on a master that lists 127.0.0.1 as an admin."""

    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory()
        path = Path(self.dir.name) / "moderation.json"
        write(path, {"blocked_names": ["Rednd"], "admins": ["127.0.0.1"]})
        self.cfg = copy.deepcopy(C.DEFAULTS)
        self.cfg.update(player_name="Rednd", master_url=f"http://127.0.0.1:{MASTER_HTTP}",
                        companion_port=BASE + 8)
        loop = asyncio.get_running_loop()
        self.master = asyncio.create_task(run_master("127.0.0.1", MASTER_HTTP, MASTER_UDP, moderation=path))
        self.echo_t, _ = await loop.create_datagram_endpoint(Echo, local_addr=("127.0.0.1", STUDIO))
        await asyncio.sleep(0.3)
        self.logs = []
        self.stop = asyncio.Event()
        opts = HostOptions(place=None, name="Locked", password="hunter2", max_players=1, studio_port=STUDIO,
                           tunnel_port=TUNNEL, master_url=self.cfg["master_url"], use_lan=False,
                           port_forwarded=True, companion=False)
        # the host's own name is blocked, but it's on an admin address
        self.host = asyncio.create_task(run_host(opts, self.cfg, self.logs.append, self.stop))
        self.api = MasterAPI(self.cfg["master_url"])
        for _ in range(50):
            servers = await asyncio.to_thread(self.api.list)
            if servers and servers[0]["p2p_ready"]:
                self.sid = servers[0]["id"]
                break
            await asyncio.sleep(0.1)
        else:
            self.fail("host never registered: " + "\n".join(self.logs))
        self.clients = []
        self.ports = iter(range(BASE + 4, BASE + 8))   # freed again when a test ends

    async def asyncTearDown(self):
        for c in self.clients:
            c.close()
        self.stop.set()
        await asyncio.wait_for(self.host, 10)
        self.master.cancel()
        self.echo_t.close()
        self.dir.cleanup()

    async def _client(self, name, password="", admin=False):
        c = ClientTunnel(next(self.ports), password, name, log=lambda m: None)
        self.clients.append(c)
        if admin:
            c.admin_ticket = await asyncio.to_thread(self.api.admin_ticket, self.sid, c.session.hex())
            self.assertIsNotNone(c.admin_ticket)
        await c.open()
        return c

    async def test_blocked_name_refused(self):
        c = await self._client("R e d n d", "hunter2")
        with self.assertRaisesRegex(TunnelError, "reserved"):
            await c.connect_direct("127.0.0.1", TUNNEL)

    async def test_admin_skips_password_and_name(self):
        c = await self._client("Rednd", admin=True)
        await c.connect_via_master("127.0.0.1", MASTER_UDP, self.sid, modes=["relay"])
        self.assertEqual(await roundtrip(c.local_port, b"hi"), b"echo:hi")
        self.assertTrue(any("master admin" in line for line in self.logs), self.logs)

    async def test_ticket_for_another_session_is_useless(self):
        c = await self._client("Someone")
        c.admin_ticket = await asyncio.to_thread(self.api.admin_ticket, self.sid, os.urandom(P.SESSION_LEN).hex())
        with self.assertRaisesRegex(TunnelError, "wrong password"):
            await c.connect_direct("127.0.0.1", TUNNEL)

    async def test_admin_lan_join(self):
        # a LAN entry (straight to the host's tunnel) matched to the master's listing by id
        target = JoinTarget("127.0.0.1", STUDIO, TUNNEL, server_id=self.sid, admin=True)
        stop, logs = asyncio.Event(), []
        job = asyncio.create_task(run_join(target, self.cfg, "tunnel", "", logs.append, launch_studio=False,
                                           stop_event=stop, local_port=next(self.ports)))
        try:
            for _ in range(50):
                if any("master admin" in line for line in self.logs):
                    break
                await asyncio.sleep(0.1)
            else:
                self.fail("admin LAN join failed: " + "\n".join(logs))
        finally:
            stop.set()
            await asyncio.wait_for(job, 10)

    async def test_admin_joins_full_server(self):
        first = await self._client("First", "hunter2")
        await first.connect_direct("127.0.0.1", TUNNEL)
        late = await self._client("Late", "hunter2")
        with self.assertRaisesRegex(TunnelError, "server full"):
            await late.connect_direct("127.0.0.1", TUNNEL)
        admin = await self._client("Boss", admin=True)
        await admin.connect_direct("127.0.0.1", TUNNEL)
        self.assertEqual(await roundtrip(admin.local_port, b"in"), b"echo:in")


if __name__ == "__main__":
    unittest.main()
