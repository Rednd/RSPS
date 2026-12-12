"""Master: showing hosts/players on the master's own LAN to outsiders (--public-ip).

    python -m unittest tests.test_master -v
"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rsps import protocol as P  # noqa: E402
from rsps.master import MasterState, MasterUDP, is_lan  # noqa: E402

PUBLIC = "52.10.20.30"          # stands in for the public IP of the master's network
LAN_HOST = ("192.168.1.246", 53641)
OUTSIDER = ("8.8.4.4", 40000)
LAN_PLAYER = ("192.168.1.50", 40001)


class FakeTransport:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr):
        self.sent.append((P.parse_master(data), addr))


def make_state(public_ip=PUBLIC):
    st = MasterState(public_ip=public_ip)
    if public_ip:
        assert st.public_ip == public_ip
    return st


class IsLan(unittest.TestCase):
    def test_ranges(self):
        for ip in ("192.168.1.2", "10.0.0.1", "172.16.5.5", "127.0.0.1", "100.64.1.1", "fe80::1"):
            self.assertTrue(is_lan(ip), ip)
        for ip in ("8.8.8.8", "1.1.1.1", "2606:4700::1111"):
            self.assertFalse(is_lan(ip), ip)


class ServerList(unittest.TestCase):
    def setUp(self):
        self.st = make_state()
        code, reg = self.st.register({"name": "LAN server", "modes": ["p2p", "relay"]}, LAN_HOST[0])
        self.assertEqual(code, 200)
        self.sid = reg["id"]

    def test_outsider_sees_public_ip(self):
        self.assertEqual(self.st.list_servers(OUTSIDER[0])[0]["address"], PUBLIC)
        self.assertEqual(self.st.get_server(self.sid, OUTSIDER[0])["address"], PUBLIC)

    def test_lan_player_sees_lan_ip(self):
        self.assertEqual(self.st.list_servers(LAN_PLAYER[0])[0]["address"], LAN_HOST[0])

    def test_off_by_default(self):
        st = make_state(None)
        st.register({"name": "x"}, LAN_HOST[0])
        self.assertEqual(st.list_servers(OUTSIDER[0])[0]["address"], LAN_HOST[0])

    def test_public_host_unchanged(self):
        self.st.register({"name": "remote"}, "9.9.9.9")
        addrs = {s["name"]: s["address"] for s in self.st.list_servers(OUTSIDER[0])}
        self.assertEqual(addrs["remote"], "9.9.9.9")


class Introductions(unittest.TestCase):
    def setUp(self):
        self.st = make_state()
        self.udp = MasterUDP(self.st)
        self.udp.transport = FakeTransport()

    def register_host(self, ep):
        _, reg = self.st.register({"name": "s", "modes": ["p2p", "relay"]}, ep[0])
        self.udp.handle_control({"t": "host_hello", "id": reg["id"], "secret": reg["secret"],
                                 "local": [[ep[0], ep[1]]]}, ep)
        self.udp.transport.sent.clear()
        return reg["id"]

    def connect(self, sid, client_ep):
        self.udp.handle_control({"t": "connect", "id": sid, "session": os.urandom(8).hex(), "mode": "p2p",
                                 "local": []}, client_ep)
        sent = {addr: msg for msg, addr in self.udp.transport.sent}
        self.udp.transport.sent.clear()
        return sent

    def test_outsider_joins_lan_host(self):
        sid = self.register_host(LAN_HOST)
        sent = self.connect(sid, OUTSIDER)
        self.assertEqual(sent[OUTSIDER]["peer"], [PUBLIC, LAN_HOST[1]])           # host via public IP
        self.assertEqual(sent[OUTSIDER]["local"], [list(LAN_HOST)])              # LAN address still offered
        self.assertEqual(sent[LAN_HOST]["peer"], list(OUTSIDER))                 # host punches the real outsider

    def test_lan_player_joins_lan_host(self):
        sid = self.register_host(LAN_HOST)
        sent = self.connect(sid, LAN_PLAYER)
        self.assertEqual(sent[LAN_PLAYER]["peer"], list(LAN_HOST))
        self.assertEqual(sent[LAN_HOST]["peer"], list(LAN_PLAYER))

    def test_lan_player_joins_outside_host(self):
        remote = ("9.9.9.9", 53641)
        sid = self.register_host(remote)
        sent = self.connect(sid, LAN_PLAYER)
        self.assertEqual(sent[LAN_PLAYER]["peer"], list(remote))
        self.assertEqual(sent[remote]["peer"], [PUBLIC, LAN_PLAYER[1]])          # outside host punches our public IP


if __name__ == "__main__":
    unittest.main()
