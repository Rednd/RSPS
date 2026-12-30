"""Rejoin: restarting a player's Studio window while they stay connected."""

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from rsps import studio  # noqa: E402
from rsps.tunnel import ClientTunnel, HostTunnel  # noqa: E402
from test_e2e import Echo  # noqa: E402

BASE = 61000 + (os.getpid() % 500) * 6


class Got(asyncio.DatagramProtocol):
    """A stand-in Studio client: keeps what comes back to it."""

    def __init__(self):
        self.got = asyncio.Queue()

    def datagram_received(self, data, addr):
        self.got.put_nowait(data)


class Rejoin(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        loop = asyncio.get_running_loop()
        self.echo_t, _ = await loop.create_datagram_endpoint(Echo, local_addr=("127.0.0.1", BASE))
        self.host = HostTunnel(BASE, BASE + 1, log=lambda m: None)
        await self.host.start("127.0.0.1")
        self.closing = []

    async def asyncTearDown(self):
        for c in self.closing:
            c.close()
        self.host.close()
        self.echo_t.close()

    async def join(self, port):
        c = ClientTunnel(port, "", "Alice", log=lambda m: None)
        await c.open()
        await c.connect_direct("127.0.0.1", BASE + 1)
        self.closing.append(c)
        return c

    async def studio_window(self, c):
        """A Studio client talking to the player's launcher; returns (transport, protocol)."""
        loop = asyncio.get_running_loop()
        t, proto = await loop.create_datagram_endpoint(Got, remote_addr=("127.0.0.1", c.local_port))
        self.closing.append(t)
        return t, proto

    async def roundtrip(self, t, proto, data):
        t.sendto(data)
        return await asyncio.wait_for(proto.got.get(), 2)

    async def test_rejoin(self):
        self.host.companion = True
        c = await self.join(BASE + 2)
        self.assertTrue(c.host_companion)            # the host told us its plugin runs
        s = self.host.sessions[c.session]
        token = c.session.hex()

        t, proto = await self.studio_window(c)
        self.assertEqual(await self.roundtrip(t, proto, b"hello"), b"echo:hello")
        self.assertEqual(self.host.claim(), ("Alice", token))
        old_port = s.upstream.get_extra_info("sockname")[1]

        # Rejoin: the host drops the old in-game player and reconnects to Studio afresh
        self.assertTrue(await c.request_rejoin())
        self.assertIn(token, self.host.take_departed())
        self.assertFalse(s.name_claimed)
        self.assertIsNotNone(s.upstream)
        self.assertNotEqual(s.upstream.get_extra_info("sockname")[1], old_port)
        self.assertIs(self.host.sessions[c.session], s)   # still the same connection

        # the new Studio window (a new local port) gets through, and gets the name again
        t.close()
        t2, proto2 = await self.studio_window(c)
        self.assertEqual(await self.roundtrip(t2, proto2, b"again"), b"echo:again")
        self.assertEqual(self.host.claim(), ("Alice", token))

        # repeated keepalives carrying the same rejoin don't restart it again
        port = s.upstream.get_extra_info("sockname")[1]
        c._send_keepalive()
        await asyncio.sleep(0.2)
        self.assertEqual(s.upstream.get_extra_info("sockname")[1], port)
        self.assertTrue(s.name_claimed)

    async def test_host_without_the_plugin(self):
        c = await self.join(BASE + 3)
        self.assertFalse(c.host_companion)          # so no automatic rejoins
        self.assertTrue(await c.request_rejoin())   # the Rejoin button still works


class LogWatch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def log(self, name, task, port):
        f = self.dir / f"0.751.0_{name}_Studio_last.log"
        f.write_bytes(f"2026-12-30T00:00:00Z,0.0,0,6 Z:\\Studio.exe -task {task} -placeId 0 -universeId 0 "
                      f"-server 127.0.0.1 -port {port}\n".encode())
        return f

    def add(self, f, text):
        with open(f, "ab") as fh:
            fh.write(text.encode())

    def test_finds_its_own_client(self):
        w = studio.ClientLogWatch(53670, time.time(), [self.dir])
        mine = self.log("a", "StartClient", 53670)
        other = self.log("b", "StartClient", 536701)     # a port that merely starts the same
        server = self.log("c", "StartServer", 53670)
        self.assertFalse(w.topbar_failed())
        self.assertEqual(w.path, mine)
        self.add(other, f"Warning: {studio.TOPBAR_FAILED}.\n")
        self.add(server, f"Warning: {studio.TOPBAR_FAILED}.\n")
        self.assertFalse(w.topbar_failed())
        # half a line isn't read until it's finished
        self.add(mine, "Error: Invalid value for enum CreatorType\nWarning: Failure to Start Core")
        self.assertFalse(w.topbar_failed())
        self.add(mine, "Script module TopBar.\n")
        self.assertTrue(w.topbar_failed())
        self.assertFalse(w.topbar_failed())             # once per failure

    def test_earlier_windows_ignored(self):
        # the window just restarted: its log is as fresh as can be, same port, and failed
        old = self.log("a", "StartClient", 53670)
        self.add(old, f"Warning: {studio.TOPBAR_FAILED}.\n")
        w = studio.ClientLogWatch(53670, time.time(), [self.dir])
        self.add(old, "more lines as it closes\n")
        self.assertFalse(w.topbar_failed())
        self.assertIsNone(w.path)
        new = self.log("b", "StartClient", 53670)       # the new window's log
        self.assertFalse(w.topbar_failed())
        self.assertEqual(w.path, new)


if __name__ == "__main__":
    unittest.main()
