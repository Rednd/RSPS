"""Player data: the place rewrite, the host's save store, player ids over the tunnel,
and the companion's save routes."""

import asyncio
import json
import os
import struct
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from rsps import companion  # noqa: E402
from rsps import place as PL  # noqa: E402
from rsps import playerdata as PD  # noqa: E402
from rsps import protocol as P  # noqa: E402
from rsps.tunnel import ClientTunnel, HostSession, HostTunnel  # noqa: E402

from test_e2e import Echo  # noqa: E402

BASE = 58000 + (os.getpid() % 300) * 6

SAVE_SCRIPT = 'local DSS = game:GetService("DataStoreService")\nlocal s = DSS:GetDataStore("Saves")\n'


# --------------------------------------------------------------------------- place rewrite

def xml_place(*scripts):
    items = "".join(f'<Item class="{cls}" referent="R{i}"><Properties><string name="Name">S{i}</string>'
                    f'<ProtectedString name="Source"><![CDATA[{src}]]></ProtectedString></Properties></Item>'
                    for i, (cls, src) in enumerate(scripts))
    return f'<roblox version="4"><Item class="ServerScriptService" referent="X">{items}</Item></roblox>'.encode()


def lz4_literals(data: bytes) -> bytes:
    """An LZ4 block holding `data` as one literal run (valid LZ4, no compression)."""
    n = len(data)
    if n < 15:
        return bytes([n << 4]) + data
    rest, ext = n - 15, bytearray()
    while rest >= 255:
        ext.append(255)
        rest -= 255
    ext.append(rest)
    return bytes([0xF0]) + bytes(ext) + data


def chunk(name: bytes, data: bytes, compress=None) -> bytes:
    if compress == "lz4":
        packed = lz4_literals(data)
        return struct.pack("<4sIII", name, len(packed), len(data), 0) + packed
    if compress == "zstd":
        from compression import zstd
        packed = zstd.compress(data)
        return struct.pack("<4sIII", name, len(packed), len(data), 0) + packed
    return struct.pack("<4sIII", name, 0, len(data), 0) + data


def binary_place(classes, compress=None):
    """classes: [(class name, [sources])] -> a minimal binary place with INST and Source PROP chunks."""
    out = [b"<roblox!\x89\xff\r\n\x1a\n" + struct.pack("<Hii", 0, len(classes), sum(len(s) for _, s in classes))
           + b"\0" * 8]
    for cid, (cls, sources) in enumerate(classes):
        name = cls.encode()
        out.append(chunk(b"INST", struct.pack("<II", cid, len(name)) + name + b"\0"
                         + struct.pack("<I", len(sources)) + b"\0" * 4 * len(sources), compress))
    for cid, (cls, sources) in enumerate(classes):
        body = b"".join(struct.pack("<I", len(s.encode())) + s.encode() for s in sources)
        out.append(chunk(b"PROP", struct.pack("<II", cid, 6) + b"Source\x01" + body, compress))
    out.append(chunk(b"END\0", b"</roblox>"))
    return b"".join(out)


def binary_sources(data: bytes) -> dict[str, list[str]]:
    """Read back each class's sources from a binary place (any compression)."""
    pos, classes, out = PL.HEADER_LEN, {}, {}
    while pos < len(data):
        name, clen, ulen, _ = PL.CHUNK_HEADER.unpack_from(data, pos)
        raw = data[pos + 16:pos + 16 + (clen or ulen)]
        pos += 16 + (clen or ulen)
        body = PL._chunk_data(raw, clen, ulen)
        if name == b"INST":
            cid, n = struct.unpack_from("<II", body, 0)
            classes[cid] = (body[8:8 + n].decode(), struct.unpack_from("<I", body, 9 + n)[0])
        elif name == b"PROP":
            cid, n = struct.unpack_from("<II", body, 0)
            strs = PL._read_strings(body[8 + n + 1:], classes[cid][1])
            out[classes[cid][0]] = [s.decode() for s in strs]
        if name == b"END\0":
            break
    return out


class Rewrite(unittest.TestCase):
    def test_source(self):
        for src in ('game:GetService("DataStoreService")', "game:GetService('DataStoreService')",
                    'game : GetService ( "DataStoreService" )', 'game:FindService("DataStoreService")',
                    "game.DataStoreService"):
            new, n = PL.rewrite_source(f"local d = {src}\nprint(d)")
            self.assertEqual(n, 1, src)
            self.assertIn("RSPSDataStore", new)
            self.assertEqual(new.count("\n"), 1)                  # line numbers don't move
            self.assertEqual(PL.rewrite_source(new), (new, 0))    # and it doesn't match itself
        self.assertEqual(PL.rewrite_source('game:GetService("Players")'), ('game:GetService("Players")', 0))

    def test_xml_place(self):
        data = xml_place(("Script", SAVE_SCRIPT), ("LocalScript", SAVE_SCRIPT), ("ModuleScript", SAVE_SCRIPT),
                         ("Script", "print('no saves')"))
        new, n = PL.rewrite_place(data)
        self.assertEqual(n, 2)                                    # Script + ModuleScript, not the LocalScript
        sources = [p.text for p in ET.fromstring(new).iter("ProtectedString")]
        self.assertIn("RSPSDataStore", sources[0])
        self.assertNotIn("RSPSDataStore", sources[1])
        self.assertIn("RSPSDataStore", sources[2])
        self.assertEqual(sources[3], "print('no saves')")
        plain = xml_place(("Script", "print(1)"))
        self.assertEqual(PL.rewrite_place(plain), (plain, 0))     # untouched when nothing uses DataStores

    def check_binary(self, compress):
        data = binary_place([("Script", [SAVE_SCRIPT, "print('x')"]), ("LocalScript", [SAVE_SCRIPT]),
                             ("ModuleScript", ["return 1", SAVE_SCRIPT])], compress)
        new, n = PL.rewrite_place(data)
        self.assertEqual(n, 2)
        self.assertEqual(new[:PL.HEADER_LEN], data[:PL.HEADER_LEN])
        src = binary_sources(new)
        self.assertIn("RSPSDataStore", src["Script"][0])
        self.assertEqual(src["Script"][1], "print('x')")
        self.assertEqual(src["LocalScript"], [SAVE_SCRIPT])
        self.assertEqual(src["ModuleScript"][0], "return 1")
        self.assertIn("RSPSDataStore", src["ModuleScript"][1])
        self.assertEqual(PL.rewrite_place(new), (new, 0))

    def test_binary_uncompressed(self):
        self.check_binary(None)

    def test_binary_lz4(self):
        self.check_binary("lz4")
        # also real LZ4 back-references: "abc", then copy 33 bytes from 3 back (overlapping)
        long = b"abc" * 12
        packed = bytes([0x3F]) + b"abc" + struct.pack("<H", 3) + bytes([33 - 15 - 4]) + bytes([0x00])
        self.assertEqual(PL._lz4_decompress(packed, len(long)), long)

    @unittest.skipIf(sys.version_info < (3, 14), "zstd needs Python 3.14")
    def test_binary_zstd(self):
        self.check_binary("zstd")

    def test_not_a_place(self):
        with self.assertRaises(PL.PlaceError):
            PL.rewrite_place(b"hello")


# --------------------------------------------------------------------------- save store

class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "playerdata" / "Game.json"
        self.s = PD.SaveStore(self.path)

    def tearDown(self):
        self.s.close()
        self.tmp.cleanup()

    def call(self, **req):
        req.setdefault("store", "Saves")
        return self.s.handle(req)

    def test_get_set_update_remove(self):
        self.assertEqual(self.call(op="get", key="k"), {"ok": True, "value": None, "info": None})
        r = self.call(op="set", key="k", value={"coins": 5}, userids=[1, "x"], metadata={"a": 1})
        self.assertEqual(r["info"]["version"], 1)
        got = self.call(op="get", key="k")
        self.assertEqual(got["value"], {"coins": 5})
        self.assertEqual((got["info"]["userids"], got["info"]["metadata"]), ([1], {"a": 1}))
        # UpdateAsync: a write based on an old version is refused, the current one goes through
        self.assertEqual(self.call(op="set", key="k", value={"coins": 6}, if_version=0), {"ok": True, "conflict": True})
        self.assertEqual(self.call(op="set", key="k", value={"coins": 6}, if_version=1)["info"]["version"], 2)
        self.assertEqual(self.call(op="set", key="new", value=1, if_version=0)["info"]["version"], 1)
        # scopes and stores are separate
        self.assertIsNone(self.call(op="get", key="k", scope="other")["value"])
        self.assertIsNone(self.call(op="get", key="k", store="Other")["value"])
        self.assertEqual(self.call(op="remove", key="k")["value"], {"coins": 6})
        self.assertIsNone(self.call(op="get", key="k")["value"])

    def test_increment_and_errors(self):
        self.assertEqual(self.call(op="increment", key="n", delta=3)["value"], 3)
        self.assertEqual(self.call(op="increment", key="n", delta=-1)["value"], 2)
        self.call(op="set", key="t", value="text")
        self.assertIn("error", self.call(op="increment", key="t"))
        self.assertIn("error", self.call(op="set", key="", value=1))
        self.assertIn("error", self.call(op="set", key="x" * 51, value=1))
        self.assertIn("error", self.call(op="set", key="k", value=None))
        self.assertIn("error", self.call(op="get", key="k", store=""))
        self.assertIn("error", self.call(op="set", key="k", value="x" * (PD.MAX_VALUE + 1)))
        self.assertIn("error", self.call(op="nope", key="k"))

    def test_ordered(self):
        for k, v in (("a", 5), ("b", 50), ("c", 20), ("d", 1)):
            self.call(op="set", kind="ordered", store="Top", key=k, value=v)
        self.assertIn("error", self.call(op="set", kind="ordered", store="Top", key="e", value="x"))
        top = self.call(op="sorted", kind="ordered", store="Top", ascending=False, size=2)
        self.assertEqual(top["items"], [{"key": "b", "value": 50}, {"key": "c", "value": 20}])
        self.assertFalse(top["finished"])
        page2 = self.call(op="sorted", kind="ordered", store="Top", ascending=False, size=2, page=1)
        self.assertEqual([i["key"] for i in page2["items"]], ["a", "d"])
        self.assertTrue(page2["finished"])
        ranged = self.call(op="sorted", kind="ordered", store="Top", ascending=True, size=10, min=2, max=20)
        self.assertEqual([i["key"] for i in ranged["items"]], ["a", "c"])
        # an ordered store and a normal one with the same name are separate
        self.assertIsNone(self.call(op="get", store="Top", key="a")["value"])

    def test_list_keys(self):
        for k in ("p_1", "p_2", "q_1"):
            self.call(op="set", key=k, value=1)
        self.assertEqual(self.call(op="list", prefix="p_")["keys"], ["p_1", "p_2"])

    def test_saved_to_disk(self):
        self.call(op="set", key="k", value=[1, 2])
        self.s.flush()                                   # too soon: waits for SAVE_DELAY
        self.assertFalse(self.path.exists())
        self.s.flush(force=True)
        self.s.close()
        again = PD.SaveStore(self.path)
        self.assertEqual(again.handle({"op": "get", "store": "Saves", "key": "k"})["value"], [1, 2])
        again.close()
        self.assertFalse(self.path.with_name("Game.json.tmp").exists())
        self.path.write_text("{broken")
        with self.assertRaises(PD.StoreError):
            PD.SaveStore(self.path)
        PD.SaveStore(self.path.with_name("Other.json")).close()   # a broken file doesn't leave its lock held

    def test_one_host_per_place(self):
        # a second host of the same place on this PC gets no saves while the first has them
        with self.assertRaises(PD.SaveLocked):
            PD.SaveStore(self.path)
        other = PD.SaveStore(self.path.with_name("Other.json"))   # another place is fine
        other.close()
        self.call(op="set", key="k", value=1)
        self.s.flush(force=True)
        self.s.close()                                   # the first host stops: now it's free
        second = PD.SaveStore(self.path)
        self.assertEqual(second.handle({"op": "get", "store": "Saves", "key": "k"})["value"], 1)
        second.close()
        self.s = PD.SaveStore(self.path)                 # for tearDown

    def test_lock_released_when_a_host_dies(self):
        # a host killed outright (crash, power cut) doesn't leave the place locked
        import subprocess
        self.s.close()
        code = ("import sys, time; sys.path.insert(0, sys.argv[1]); from pathlib import Path; "
                "from rsps import playerdata as PD; s = PD.SaveStore(Path(sys.argv[2])); print('locked', flush=True); "
                "time.sleep(60)")
        child = subprocess.Popen([sys.executable, "-c", code, str(Path(__file__).resolve().parent.parent),
                                  str(self.path)], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "locked")
            with self.assertRaises(PD.SaveLocked):
                PD.SaveStore(self.path)
            child.kill()
            child.wait(10)
        finally:
            if child.poll() is None:
                child.kill()
            child.stdout.close()
        self.s = PD.SaveStore(self.path)                 # free again

    def test_file_names(self):
        self.assertEqual(PD.place_file_name("/x/Twisted Murderer.rbxl"), "Twisted_Murderer.json")
        self.assertEqual(PD.place_file_name("C:\\games\\a.b.rbxlx".replace("\\", "/")), "a.b.json")


# --------------------------------------------------------------------------- player ids

class Identity(unittest.TestCase):
    """player_key and save_id live in identity.json, apart from config.json."""

    def setUp(self):
        import contextlib, io
        from rsps import config as C
        self.C = C
        self.tmp = tempfile.TemporaryDirectory()
        self.old_env = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = self.tmp.name
        self.dir = Path(self.tmp.name) / "rsps"
        self.dir.mkdir()
        self.quiet = contextlib.redirect_stderr(io.StringIO())
        self.quiet.__enter__()

    def tearDown(self):
        self.quiet.__exit__(None, None, None)
        if self.old_env is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self.old_env
        self.tmp.cleanup()

    def file(self, name):
        return json.loads((self.dir / name).read_text())

    def test_fresh_install(self):
        cfg = self.C.load()
        self.assertEqual((len(cfg["player_key"]), len(cfg["save_id"])), (32, 32))
        self.assertEqual(self.file("identity.json")["player_key"], cfg["player_key"])
        self.assertIn("Keep this file", self.file("identity.json")["_note"])
        self.assertEqual(self.C.load()["player_key"], cfg["player_key"])      # the same next time

    def test_settings_never_hold_it(self):
        cfg = self.C.load()
        self.C.save(cfg)
        self.assertFalse(set(self.C.IDENTITY_KEYS) & set(self.file("config.json")))
        (self.dir / "config.json").unlink()                                  # settings reset
        self.assertEqual(self.C.load()["player_key"], cfg["player_key"])     # saves still yours

    def test_moved_from_an_older_config(self):
        (self.dir / "config.json").write_text(json.dumps({"player_name": "Rednd", "player_key": "K", "save_id": "S"}))
        cfg = self.C.load()
        self.assertEqual((cfg["player_key"], cfg["save_id"], cfg["player_name"]), ("K", "S", "Rednd"))
        self.assertEqual((self.file("identity.json")["player_key"], self.file("identity.json")["save_id"]), ("K", "S"))
        self.assertFalse(set(self.C.IDENTITY_KEYS) & set(self.file("config.json")))
        self.assertEqual(self.file("config.json")["player_name"], "Rednd")

    def test_damaged_file_is_never_overwritten(self):
        (self.dir / "identity.json").write_text("{broken")
        (self.dir / "config.json").write_text(json.dumps({"player_key": "K", "save_id": "S"}))
        cfg = self.C.load()
        self.assertEqual(cfg["player_key"], "K")                  # the old copy still works this session
        self.assertEqual((self.dir / "identity.json").read_text(), "{broken")
        self.assertEqual(self.file("config.json")["player_key"], "K")   # and isn't removed from config.json
        (self.dir / "config.json").unlink()
        temp = self.C.load()["player_key"]                        # nothing to fall back on: temporary only
        self.assertNotEqual(temp, "K")
        self.assertEqual((self.dir / "identity.json").read_text(), "{broken")


class Ids(unittest.TestCase):
    def test_player_id(self):
        a = P.player_id("key1", "hostA")
        self.assertEqual(a, P.player_id("key1", "hostA"))       # the same every visit
        self.assertNotEqual(a, P.player_id("key1", "hostB"))    # but different on each host
        self.assertNotEqual(a, P.player_id("key2", "hostA"))
        self.assertEqual(P.clean_player_id(a), a)
        for bad in (None, "", "xyz", a.upper(), a + "0"):
            self.assertIsNone(P.clean_player_id(bad))

    def test_save_number(self):
        for pid in ("0" * 32, "f" * 32, P.player_id("k", "h")):
            n = companion.save_number(pid)
            self.assertEqual(len(n), 16)
            self.assertLess(int(n), 2 ** 53)                     # exact in a Luau number


class Tunnel(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        loop = asyncio.get_running_loop()
        self.echo_t, _ = await loop.create_datagram_endpoint(Echo, local_addr=("127.0.0.1", BASE))
        self.host = HostTunnel(BASE, BASE + 1, log=lambda m: None)
        await self.host.start("127.0.0.1")
        self.clients = []

    async def asyncTearDown(self):
        for c in self.clients:
            c.close()
        self.host.close()
        self.echo_t.close()

    async def join(self, port, key):
        c = ClientTunnel(port, "", "Alice", log=lambda m: None, player_key=key)
        await c.open()
        await c.connect_direct("127.0.0.1", BASE + 1)
        self.clients.append(c)
        return c

    async def session_of(self, c, want_id=True):
        s = self.host.sessions[c.session]
        for _ in range(40):
            if s.player_id or not want_id:
                break
            await asyncio.sleep(0.05)
        return s

    async def test_ids_reach_the_host(self):
        self.host.save_id = "hostsaveid"
        c = await self.join(BASE + 2, "secret-key")
        s = await self.session_of(c)
        self.assertEqual(s.player_id, P.player_id("secret-key", "hostsaveid"))
        self.assertEqual(self.host.player_id(c.session.hex()), s.player_id)
        self.assertIsNone(self.host.player_id("00" * 8))
        # an older launcher (no key): no id, so the plugin files its saves as a guest
        old = await self.join(BASE + 3, "")
        self.assertIsNone((await self.session_of(old, want_id=False)).player_id)

    async def test_no_ids_when_player_data_is_off(self):
        c = await self.join(BASE + 4, "secret-key")
        await asyncio.sleep(0.3)
        self.assertIsNone(c.player_id)
        self.assertIsNone(self.host.sessions[c.session].player_id)


# --------------------------------------------------------------------------- companion routes

class Routes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tunnel = HostTunnel(log=lambda m: None)
        s = HostSession(b"a" * 8, "p2p")
        s.authed, s.name, s.first_data, s.player_id = True, "Alice", 1.0, P.player_id("k", "h")
        self.tunnel.sessions = {s.session: s}
        self.tunnel.saves = PD.SaveStore(Path(self.tmp.name) / "Game.json")
        self.port = BASE + 5
        self.api = companion.CompanionAPI(self.tunnel, 53640, True, lambda m: None, self.port)
        await self.api.start()

    async def asyncTearDown(self):
        self.api.close()
        if self.tunnel.saves:
            self.tunnel.saves.close()
        self.tmp.cleanup()

    async def req(self, method, path, body=None):
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        data = json.dumps(body).encode() if body is not None else b""
        w.write(f"{method} {path} HTTP/1.1\r\nHost: x\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data)
        raw = await r.read()
        w.close()
        head, _, payload = raw.partition(b"\r\n\r\n")
        return int(head.split()[1]), json.loads(payload)

    async def test_routes(self):
        self.assertTrue((await self.req("GET", "/rsps/hello"))[1]["saves"])
        token = (b"a" * 8).hex()
        claim = (await self.req("GET", "/rsps/claim?player=Player1"))[1]
        self.assertEqual(claim["save"], companion.save_number(P.player_id("k", "h")))
        self.assertEqual((await self.req("GET", f"/rsps/player_id?token={token}"))[1]["save"], claim["save"])
        key = claim["save"] + "_data"
        self.assertEqual((await self.req("POST", "/rsps/datastore",
                                         {"op": "set", "store": "Saves", "key": key, "value": {"lvl": 3}}))[0], 200)
        got = (await self.req("POST", "/rsps/datastore", {"op": "get", "store": "Saves", "key": key}))[1]
        self.assertEqual(got["value"], {"lvl": 3})
        big = {"op": "set", "store": "Saves", "key": "big", "value": "x" * 100_000}   # bigger than 8 KB
        self.assertTrue((await self.req("POST", "/rsps/datastore", big))[1]["ok"])
        self.tunnel.saves = None
        self.assertIn("error", (await self.req("POST", "/rsps/datastore", {"op": "get"}))[1])

    async def test_shutdown_flag(self):
        self.assertNotIn("shutdown", (await self.req("GET", "/rsps/departed"))[1])
        self.api.shutdown = True
        self.assertTrue((await self.req("GET", "/rsps/departed"))[1]["shutdown"])
        await self.req("POST", "/rsps/log", {"event": "shutdown", "players": 1})
        self.assertGreater(self.api.shutdown_ack, 0)
        # reads don't count as saving; writes do
        await self.req("POST", "/rsps/datastore", {"op": "get", "store": "S", "key": "k"})
        self.assertEqual(self.api.last_save, 0)
        await self.req("POST", "/rsps/datastore", {"op": "set", "store": "S", "key": "k", "value": 1})
        self.assertGreater(self.api.last_save, 0)


class SaveBeforeStop(unittest.IsolatedAsyncioTestCase):
    """Stopping the host lets the game save everyone first."""

    async def asyncSetUp(self):
        from rsps import services
        self.services = services
        self.old = (services.SAVE_QUIET, services.SAVE_LIMIT, services.SAVE_NO_PLUGIN)
        services.SAVE_QUIET, services.SAVE_LIMIT, services.SAVE_NO_PLUGIN = 0.4, 2.0, 0.8
        self.tmp = tempfile.TemporaryDirectory()
        self.tunnel = HostTunnel(log=lambda m: None)
        s = HostSession(b"a" * 8, "p2p")
        s.authed = True
        self.tunnel.sessions = {s.session: s}
        self.tunnel.saves = PD.SaveStore(Path(self.tmp.name) / "Game.json")
        self.api = companion.CompanionAPI(self.tunnel, 53640, True, lambda m: None, BASE + 5)
        self.api.plugin_seen = True
        self.logs = []

    async def asyncTearDown(self):
        self.services.SAVE_QUIET, self.services.SAVE_LIMIT, self.services.SAVE_NO_PLUGIN = self.old
        if self.tunnel.saves:
            self.tunnel.saves.close()
        self.tmp.cleanup()

    async def run_stop(self, plugin):
        task = asyncio.create_task(plugin())
        t0 = asyncio.get_running_loop().time()
        await self.services.save_before_stop(self.api, self.tunnel, self.logs.append)
        task.cancel()
        return asyncio.get_running_loop().time() - t0

    async def test_waits_for_the_games_saves(self):
        async def plugin():
            while not self.api.shutdown:
                await asyncio.sleep(0.05)
            self.api.shutdown_ack = time.time()     # players removed
            for i in range(3):                                      # the game saves them, a bit at a time
                await asyncio.sleep(0.2)
                self.tunnel.saves.handle({"op": "set", "store": "S", "key": f"k{i}", "value": i})
                self.api.last_save = time.time()
        took = await self.run_stop(plugin)
        self.assertGreaterEqual(took, 0.6 + 0.4)                    # waited out the saves, then the quiet time
        self.assertIn("player data saved", self.logs[-1])
        self.assertEqual(self.tunnel.saves.key_count(), 3)
        self.assertTrue(self.tunnel.saves.path.exists())            # and wrote them

    async def test_plugin_never_answers(self):
        async def plugin():
            pass
        took = await self.run_stop(plugin)
        self.assertLess(took, 1.5)
        self.assertIn("didn't answer", self.logs[-1])

    async def test_game_keeps_saving(self):
        async def plugin():
            self.api.shutdown_ack = time.time()
            while True:
                await asyncio.sleep(0.1)
                self.api.last_save = time.time()
        took = await self.run_stop(plugin)
        self.assertLess(took, 2.5)
        self.assertIn("still saving", self.logs[-1])

    async def test_nobody_playing(self):
        self.tunnel.sessions = {}
        self.assertLess(await self.run_stop(lambda: asyncio.sleep(0)), 0.1)
        self.assertEqual(self.logs, [])
        self.assertFalse(self.api.shutdown)


if __name__ == "__main__":
    unittest.main()
