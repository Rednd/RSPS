"""End-to-end test without Roblox: a UDP echo server stands in for Studio.

Runs master + host + client in one process over loopback and checks that
datagrams flow through every connection mode (tunnel, p2p, relay), that
passwords are enforced, and that multiple clients get separate upstreams.

    python -m unittest tests.test_e2e -v
"""

import asyncio
import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rsps import config as C  # noqa: E402
from rsps.master import run_master  # noqa: E402
from rsps.services import HostOptions, MasterAPI, run_host  # noqa: E402
from rsps.tunnel import ClientTunnel, TunnelError  # noqa: E402

BASE = 47000 + (os.getpid() % 500) * 10
MASTER_HTTP, MASTER_UDP, STUDIO, TUNNEL = BASE, BASE + 1, BASE + 2, BASE + 3
CLIENT_PORTS = iter(range(BASE + 4, BASE + 10))


class Echo(asyncio.DatagramProtocol):
    """Fake Studio server: echoes datagrams, prefixed by the sender's port."""
    def connection_made(self, t):
        self.t = t
        self.peers = set()

    def datagram_received(self, data, addr):
        self.peers.add(addr)
        self.t.sendto(b"echo:" + data, addr)


class StudioClient(asyncio.DatagramProtocol):
    def __init__(self):
        self.q = asyncio.Queue()

    def datagram_received(self, data, addr):
        self.q.put_nowait(data)


async def roundtrip(local_port, payload):
    loop = asyncio.get_running_loop()
    t, p = await loop.create_datagram_endpoint(StudioClient, remote_addr=("127.0.0.1", local_port))
    try:
        for _ in range(3):  # first packet teaches the tunnel the Studio address
            t.sendto(payload)
            try:
                return await asyncio.wait_for(p.q.get(), 1.0)
            except asyncio.TimeoutError:
                continue
        return None
    finally:
        t.close()


class E2E(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg = copy.deepcopy(C.DEFAULTS)
        self.cfg.update(player_name="tester", master_url=f"http://127.0.0.1:{MASTER_HTTP}", lan_port=BASE + 9,
                        companion_port=BASE + 8)
        loop = asyncio.get_running_loop()
        self.master = asyncio.create_task(run_master("127.0.0.1", MASTER_HTTP, MASTER_UDP))
        self.echo_t, self.echo = await loop.create_datagram_endpoint(Echo, local_addr=("127.0.0.1", STUDIO))
        await asyncio.sleep(0.3)
        self.logs = []
        self.stop = asyncio.Event()
        opts = HostOptions(place=None, name="Test", password="hunter2", studio_port=STUDIO, tunnel_port=TUNNEL,
                           master_url=self.cfg["master_url"], use_lan=False, port_forwarded=True,
                           companion=False)
        self.host = asyncio.create_task(run_host(opts, self.cfg, self.logs.append, self.stop))
        api = MasterAPI(self.cfg["master_url"])
        for _ in range(50):
            servers = await asyncio.to_thread(api.list)
            if servers and servers[0]["p2p_ready"]:
                self.sid = servers[0]["id"]
                break
            await asyncio.sleep(0.1)
        else:
            self.fail("host never registered: " + "\n".join(self.logs))

    async def asyncTearDown(self):
        self.stop.set()
        await asyncio.wait_for(self.host, 10)
        self.master.cancel()
        self.echo_t.close()

    async def _client(self, password="hunter2"):
        c = ClientTunnel(next(CLIENT_PORTS), password, "tester", log=lambda m: None)
        await c.open()
        return c

    async def test_tunnel_mode(self):
        c = await self._client()
        await c.connect_direct("127.0.0.1", TUNNEL)
        self.assertEqual(await roundtrip(c.local_port, b"hi"), b"echo:hi")
        c.close()

    async def test_p2p_mode(self):
        c = await self._client()
        await c.connect_via_master("127.0.0.1", MASTER_UDP, self.sid, modes=["p2p"])
        self.assertEqual(c.mode, "p2p")
        self.assertEqual(await roundtrip(c.local_port, b"p2p"), b"echo:p2p")
        c.close()

    async def test_relay_mode(self):
        c = await self._client()
        await c.connect_via_master("127.0.0.1", MASTER_UDP, self.sid, modes=["relay"])
        self.assertEqual(c.mode, "relay")
        self.assertEqual(c.remote_addr, ("127.0.0.1", MASTER_UDP))
        self.assertEqual(await roundtrip(c.local_port, b"relayed"), b"echo:relayed")
        c.close()

    async def test_wrong_password(self):
        c = await self._client("nope")
        with self.assertRaisesRegex(TunnelError, "wrong password"):
            await c.connect_direct("127.0.0.1", TUNNEL)
        c.close()

    async def test_two_clients_separate_upstreams(self):
        a, b = await self._client(), await self._client()
        await a.connect_direct("127.0.0.1", TUNNEL)
        await b.connect_via_master("127.0.0.1", MASTER_UDP, self.sid, modes=["relay"])
        self.assertEqual(await roundtrip(a.local_port, b"a"), b"echo:a")
        self.assertEqual(await roundtrip(b.local_port, b"b"), b"echo:b")
        self.assertEqual(len(self.echo.peers), 2)
        players = (await asyncio.to_thread(MasterAPI(self.cfg["master_url"]).list))[0]
        self.assertIn("password", players)
        a.close()
        b.close()


if __name__ == "__main__":
    unittest.main()
