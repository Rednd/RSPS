"""Companion plugin build, host API and join-order name claiming (no Roblox needed).

    python -m unittest tests.test_companion -v
"""

import asyncio
import socket
import json
import os
import sys
import unittest
import xml.dom.minidom

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rsps import companion  # noqa: E402
from rsps.tunnel import HostSession, HostTunnel  # noqa: E402

PORT = 46000 + os.getpid() % 1000


def session(sid: bytes, name: str, first_data: float, authed=True):
    s = HostSession(sid, "p2p")
    s.authed, s.name, s.first_data = authed, name, first_data
    return s


class Build(unittest.TestCase):
    def test_plugin_xml(self):
        doc = xml.dom.minidom.parseString(companion.build_plugin(12345))
        items = doc.getElementsByTagName("Item")
        self.assertEqual([i.getAttribute("class") for i in items], ["Script", "StringValue", "StringValue", "StringValue", "StringValue"])
        src = doc.getElementsByTagName("ProtectedString")[0].firstChild.data
        self.assertIn("http://localhost:12345/rsps", src)   # Studio 0.751+ refuses 127.0.0.1
        self.assertNotIn("127.0.0.1", src.split("local BASE")[1].split("\n")[0])
        values = {v.parentNode.getElementsByTagName("string")[0].firstChild.data: v.firstChild.data
                  for v in doc.getElementsByTagName("string") if v.getAttribute("name") == "Value"}
        self.assertIn("RSPSCompanion", values["ServerSource"])
        self.assertIn("SendingMessage", values["ClientSource"])
        self.assertIn("RSPSVoiceMute", values["VoiceButtonSource"])
        self.assertIn("RSPSVoiceSettings", values["VoiceButtonSource"])
        self.assertIn("RSPSDataStoreBridge", values["DataStoreSource"])

    def test_model_xml(self):
        doc = xml.dom.minidom.parseString(companion.build_model())
        classes = [i.getAttribute("class") for i in doc.getElementsByTagName("Item")]
        self.assertEqual(classes, ["Script", "LocalScript"])


class Claims(unittest.TestCase):
    def test_join_order(self):
        t = HostTunnel(log=lambda m: None)
        t.sessions = {b"b" * 8: session(b"b" * 8, "Bob", 20.0),
                      b"a" * 8: session(b"a" * 8, "Alice", 10.0),
                      b"c" * 8: session(b"c" * 8, "Carol", 0.0),          # no Studio traffic yet
                      b"d" * 8: session(b"d" * 8, "Dan", 5.0, authed=False)}
        self.assertEqual(t.claim()[0], "Alice")
        self.assertEqual(t.claim()[0], "Bob")
        self.assertIsNone(t.claim())


class API(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.logs = []
        self.tunnel = HostTunnel(log=lambda m: None)
        self.tunnel.sessions = {b"a" * 8: session(b"a" * 8, "Alice", 1.0)}
        self.api = companion.CompanionAPI(self.tunnel, 53640, True, self.logs.append, PORT)
        await self.api.start()

    async def asyncTearDown(self):
        self.api.close()

    async def req(self, method, path, body=None, host="127.0.0.1"):
        r, w = await asyncio.open_connection(host, PORT)
        data = json.dumps(body).encode() if body is not None else b""
        w.write(f"{method} {path} HTTP/1.1\r\nHost: x\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data)
        raw = await r.read()
        w.close()
        head, _, payload = raw.partition(b"\r\n\r\n")
        return int(head.split()[1]), json.loads(payload)

    async def test_localhost(self):
        # the plugin asks for "localhost", which may mean 127.0.0.1 or ::1
        self.assertEqual((await self.req("GET", "/rsps/hello", host="localhost"))[0], 200)
        try:
            socket.create_connection(("::1", PORT), timeout=2).close()
        except OSError:
            self.skipTest("no IPv6 loopback on this machine")
        self.assertEqual((await self.req("GET", "/rsps/hello", host="::1"))[0], 200)

    async def test_routes(self):
        self.assertEqual(await self.req("GET", "/rsps/hello"),
                         (200, {"rsps": 1, "studio_port": 53640, "companion": True, "debug": False, "voice": False,
                                "voice_range": 80.0, "saves": False}))
        self.assertEqual(await self.req("GET", "/rsps/claim?player=Player1"),
                         (200, {"name": "Alice", "token": (b"a" * 8).hex(), "save": None,
                                "guest": companion.save_number((b"a" * 8).hex())}))
        self.assertEqual(await self.req("GET", "/rsps/claim?player=Player2"),
                         (200, {"name": None, "token": None, "save": None, "guest": None}))
        self.assertEqual(await self.req("GET", "/rsps/departed"), (200, {"tokens": []}))
        self.tunnel._close_session(self.tunnel.sessions[b"a" * 8], "client disconnected")
        self.assertEqual(await self.req("GET", "/rsps/departed"), (200, {"tokens": [(b"a" * 8).hex()]}))
        self.assertEqual(await self.req("GET", "/rsps/departed"), (200, {"tokens": []}))
        # positions are posted 4 times a second; the answer carries mic states and levels
        self.assertEqual(await self.req("POST", "/rsps/positions", {"p": {}}),
                         (200, {"ok": True, "voice": {}, "mic": {}, "settings": {}}))
        # with them, who's in the game (voice reaches only those players)
        await self.req("POST", "/rsps/positions", {"p": {}, "present": ["ab" * 8]})
        self.assertEqual(self.tunnel.present, {"ab" * 8})
        # the voice panel: Alice isn't in voice chat, so nothing changes
        self.assertEqual(await self.req("POST", "/rsps/voice_settings", {"token": (b"a" * 8).hex(), "sens": 3}),
                         (200, {"settings": None}))
        # Alice isn't in voice chat, so the mic button does nothing
        self.assertEqual(await self.req("POST", "/rsps/mute", {"token": (b"a" * 8).hex()}), (200, {"muted": None}))
        self.assertEqual(await self.req("POST", "/rsps/voice_block", {"token": (b"a" * 8).hex(), "target": "00" * 8,
                                                                     "blocked": True}), (200, {"blocked": None}))
        self.assertEqual((await self.req("POST", "/rsps/voice_block", {"token": "x", "blocked": "yes"}))[0], 400)
        await self.req("POST", "/rsps/log", {"name": "Alice", "text": "hello"})
        self.assertIn("chat <Alice> hello", self.logs)
        self.assertEqual((await self.req("GET", "/nope"))[0], 404)


if __name__ == "__main__":
    unittest.main()
