"""Voice chat: codec, packet format, proximity volume and host forwarding (no audio devices).

    python -m unittest tests.test_voice -v
"""

import array
import asyncio
import math
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rsps import voice as V  # noqa: E402
from rsps.tunnel import ClientTunnel, HostTunnel  # noqa: E402

BASE = 46000 + (os.getpid() % 400) * 10
STUDIO, TUNNEL = BASE, BASE + 1


class Codec(unittest.TestCase):
    def test_roundtrip_quality(self):
        tone = array.array("h", (int(8000 * math.sin(2 * math.pi * 440 * i / V.RATE)) for i in range(V.FRAME * 5)))
        state = [0, 0]
        decoded = array.array("h")
        for n in range(5):
            frame = tone[n * V.FRAME:(n + 1) * V.FRAME]
            seq, samples = V.decode_frame(V.encode_frame(n, frame, state))
            self.assertEqual(seq, n)
            decoded.extend(samples)
        # skip the first frame while the ADPCM step size adapts
        sig = sum(s * s for s in tone[V.FRAME:])
        err = sum((a - b) ** 2 for a, b in zip(tone[V.FRAME:], decoded[V.FRAME:]))
        self.assertGreater(10 * math.log10(sig / err), 20)

    def test_packet_size(self):
        pkt = V.encode_frame(1, array.array("h", [0] * V.FRAME), [0, 0])
        self.assertEqual(len(pkt), V.CLIENT_HEADER.size + V.FRAME // 2)

    def test_bad_packets_ignored(self):
        self.assertIsNone(V.decode_frame(b""))
        self.assertIsNone(V.decode_frame(V.CLIENT_HEADER.pack(1, 0, 200) + b"\0" * 10))
        self.assertIsNone(V.parse_forward(b"\0\1"))
        self.assertIsNone(V.parse_forward(V.FORWARD_HEADER.pack(1, 255, 40) + b"short"))

    def test_forward_roundtrip(self):
        sid, gain, name, payload = V.parse_forward(V.forward_packet(7, 0.5, "Alice", b"xyz"))
        self.assertEqual((sid, name, payload), (7, "Alice", b"xyz"))
        self.assertAlmostEqual(gain, 0.5, delta=0.01)

    def test_proximity(self):
        self.assertEqual(V.proximity_gain(None, 15, 80), 1.0)
        self.assertEqual(V.proximity_gain(10, 15, 80), 1.0)
        self.assertEqual(V.proximity_gain(80, 15, 80), 0.0)
        mid = V.proximity_gain(47.5, 15, 80)
        self.assertTrue(0 < mid < 1)
        self.assertGreater(V.proximity_gain(30, 15, 80), V.proximity_gain(60, 15, 80))


class Echo(asyncio.DatagramProtocol):
    def connection_made(self, t):
        self.t = t

    def datagram_received(self, data, addr):
        self.t.sendto(data, addr)


class Forwarding(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        loop = asyncio.get_running_loop()
        self.echo, _ = await loop.create_datagram_endpoint(Echo, local_addr=("127.0.0.1", STUDIO))
        self.host = HostTunnel(STUDIO, TUNNEL, log=lambda m: None, voice=True, voice_near=15, voice_range=80)
        await self.host.start("127.0.0.1")
        self.clients = []

    async def asyncTearDown(self):
        for c in self.clients:
            c.close()
        self.host.close()
        self.echo.close()

    async def client(self, name, port, voice=True):
        c = ClientTunnel(port, name=name, log=lambda m: None, voice=voice)
        c.got = asyncio.Queue()
        c.on_voice = c.got.put_nowait
        await c.open()
        await c.connect_direct("127.0.0.1", TUNNEL)
        self.clients.append(c)
        return c

    async def expect(self, c, timeout=1.0):
        try:
            return V.parse_forward(await asyncio.wait_for(c.got.get(), timeout))
        except asyncio.TimeoutError:
            return None

    async def test_forwarding_and_proximity(self):
        alice = await self.client("Alice", BASE + 2)
        bob = await self.client("Bob", BASE + 3)
        carol = await self.client("Carol", BASE + 4, voice=False)
        self.assertTrue(alice.host_voice)
        pkt = V.encode_frame(1, array.array("h", [1000] * V.FRAME), [0, 0])

        # no positions yet: everyone with voice hears everyone, at full volume
        alice.send_voice(pkt)
        sid, gain, name, payload = await self.expect(bob)
        self.assertEqual((name, payload, gain), ("Alice", pkt, 1.0))
        self.assertIsNone(await self.expect(alice, 0.3))   # not echoed to the speaker
        self.assertIsNone(await self.expect(carol, 0.3))   # voice off: nothing sent

        # mid range: quieter
        self.host.update_positions({alice.session.hex(): [0, 0, 0], bob.session.hex(): [50, 0, 0]})
        alice.send_voice(pkt)
        _, gain, _, _ = await self.expect(bob)
        self.assertTrue(0 < gain < 1)

        # out of range: not sent at all
        self.host.update_positions({bob.session.hex(): [500, 0, 0]})
        alice.send_voice(pkt)
        self.assertIsNone(await self.expect(bob, 0.3))

    async def wait_for(self, cond, timeout=2.0):
        end = asyncio.get_running_loop().time() + timeout
        while not cond():
            if asyncio.get_running_loop().time() > end:
                self.fail("condition not met in time")
            await asyncio.sleep(0.05)

    async def test_mute_from_game(self):
        alice = await self.client("Alice", BASE + 7)
        carol = await self.client("Carol", BASE + 8, voice=False)
        alice.voice_control = V.VoiceControl()
        token = alice.session.hex()
        session = self.host.sessions[alice.session]
        # the launcher reports its mic state; the host shows it once the player has a name
        await self.wait_for(lambda: session.voice_muted is False)
        self.assertEqual(self.host.voice_states(), {})
        session.name_claimed = True
        self.assertEqual(self.host.voice_states(), {token: False})

        # in-game button: the host asks the launcher to mute, and reports it right away
        self.assertTrue(self.host.toggle_mute(token))
        self.assertEqual(self.host.voice_states(), {token: True})
        await self.wait_for(lambda: alice.voice_control.muted and session.mute_request is None)
        self.assertIs(session.voice_muted, True)

        # unmuting in the launcher shows up on the host
        alice.voice_control.muted = False
        await self.wait_for(lambda: session.voice_muted is False)

        # the mic level the launcher measures reaches the host, for the in-game mic icon
        class Engine:
            running, mic_level = True, 60
        alice.voice_control.engine = Engine()
        await self.wait_for(lambda: session.mic_level == 60)
        self.assertEqual(self.host.mic_levels(), {token: 60})
        alice.voice_control.muted = True
        await self.wait_for(lambda: session.voice_muted is True)
        self.assertEqual(self.host.mic_levels(), {token: 0})
        alice.voice_control.muted = False

        # the in-game panel: the launcher reports its settings, and the host can change them
        alice.voice_control.threshold, alice.voice_control.volume = 400, 100
        await self.wait_for(lambda: session.voice_settings == {"sens": 6, "vol": 100, "gain": 100})
        self.assertEqual(self.host.voice_settings(), {token: [6, 100, 100]})
        changed = []
        alice.voice_control.on_change = changed.append
        self.assertEqual(self.host.set_voice_settings(token, {"sens": 8}), [8, 100, 100])
        self.assertEqual(self.host.set_voice_settings(token, {"vol": 500}), [8, 200, 100])   # pending: kept
        self.assertEqual(self.host.set_voice_settings(token, {"gain": 70}), [8, 200, 70])
        self.assertEqual(self.host.voice_settings(), {token: [8, 200, 70]})
        await self.wait_for(lambda: session.settings_request is None)
        ctl = alice.voice_control
        self.assertEqual((ctl.threshold, ctl.volume, ctl.mic_volume), (200, 200, 70))
        self.assertEqual(session.voice_settings, {"sens": 8, "vol": 200, "gain": 70})
        self.assertTrue(changed)
        # a change in the launcher shows up on the host too
        alice.voice_control.volume = 50
        await self.wait_for(lambda: session.voice_settings == {"sens": 8, "vol": 50, "gain": 70})
        self.assertIsNone(self.host.set_voice_settings(token, {}))
        self.assertIsNone(self.host.set_voice_settings(token, {"sens": "loud"}))

        # players without voice chat, and unknown players, have no button
        self.assertIsNone(self.host.toggle_mute(carol.session.hex()))
        self.assertIsNone(self.host.toggle_mute("00" * 8))
        self.assertIsNone(self.host.set_voice_settings(carol.session.hex(), {"sens": 3}))

    async def test_mute_someone_for_yourself(self):
        alice = await self.client("Alice", BASE + 9)
        bob = await self.client("Bob", BASE + 10)
        carol = await self.client("Carol", BASE + 11)
        dave = await self.client("Dave", BASE + 12, voice=False)
        pkt = V.encode_frame(1, array.array("h", [1000] * V.FRAME), [0, 0])
        a, b = alice.session.hex(), bob.session.hex()
        # Bob clicks Alice's icon: he stops hearing her, Carol still does
        self.assertIs(self.host.block_voice(b, a, True), True)
        alice.send_voice(pkt)
        self.assertIsNotNone(await self.expect(carol))
        self.assertIsNone(await self.expect(bob, 0.3))
        # only that way round: Alice still hears Bob
        bob.send_voice(pkt)
        self.assertEqual((await self.expect(alice))[2], "Bob")
        # clicking again unmutes her
        self.assertIs(self.host.block_voice(b, a, False), False)
        alice.send_voice(pkt)
        self.assertEqual((await self.expect(bob))[2], "Alice")
        # not yourself, not players without voice chat, not unknown players
        self.assertIsNone(self.host.block_voice(b, b, True))
        self.assertIsNone(self.host.block_voice(b, dave.session.hex(), True))
        self.assertIsNone(self.host.block_voice(b, "00" * 8, True))
        self.host.voice = False
        self.assertIsNone(self.host.block_voice(b, a, True))

    async def test_only_players_in_the_game(self):
        alice = await self.client("Alice", BASE + 13)
        bob = await self.client("Bob", BASE + 14)
        pkt = V.encode_frame(1, array.array("h", [1000] * V.FRAME), [0, 0])
        a, b = alice.session.hex(), bob.session.hex()
        # the plugin says both are in the game
        self.host.update_present([a, b])
        alice.send_voice(pkt)
        self.assertIsNotNone(await self.expect(bob))
        # Bob was kicked (his Studio window still open): he neither hears nor is heard
        self.host.update_present([a])
        alice.send_voice(pkt)
        self.assertIsNone(await self.expect(bob, 0.3))
        bob.send_voice(pkt)
        self.assertIsNone(await self.expect(alice, 0.3))
        # no word from the plugin for a while (it isn't running): voice works as before
        self.host.present_at -= 10
        alice.send_voice(pkt)
        self.assertIsNotNone(await self.expect(bob))

    async def test_host_voice_off(self):
        self.host.voice = False
        alice = await self.client("Alice", BASE + 5)
        bob = await self.client("Bob", BASE + 6)
        self.assertFalse(alice.host_voice)
        alice.send_voice(V.encode_frame(1, array.array("h", [0] * V.FRAME), [0, 0]))
        self.assertIsNone(await self.expect(bob, 0.3))


class Engine(unittest.TestCase):
    """VoiceEngine's send/receive logic, driven without sound devices."""

    def test_mic_meter(self):
        e = V.VoiceEngine(lambda b: None, V.VoiceControl(threshold=400))

        def feed(amp, n):
            frame = array.array("h", [amp if i % 2 else -amp for i in range(V.FRAME)]).tobytes()
            levels = []
            for _ in range(n):
                e._on_input(frame, V.FRAME, None, None)
                levels.append(e.mic_level)
            return levels

        self.assertEqual(feed(100, 5), [0] * 5)              # below the threshold: nothing sent
        self.assertEqual(feed(500, 3)[-1], 20)              # just above it
        self.assertEqual(feed(9000, 3)[-1], 100)            # loud
        falling = feed(0, 40)
        self.assertEqual(falling, sorted(falling, reverse=True))   # falls back smoothly...
        self.assertEqual(falling[-1], 0)                    # ...to nothing
        e.control.muted = True
        self.assertEqual(feed(9000, 3)[-1], 0)              # muted: nothing

    def test_vad_mute_and_mixing(self):
        sent = []
        ctl = V.VoiceControl(threshold=400)
        e = V.VoiceEngine(sent.append, ctl, log=lambda m: None)
        loud = array.array("h", [3000, -3000] * (V.FRAME // 2)).tobytes()
        quiet = bytes(2 * V.FRAME)
        e._on_input(quiet, V.FRAME, None, None)
        self.assertEqual(sent, [])
        e._on_input(loud, V.FRAME, None, None)
        self.assertEqual(len(sent), 1)
        for _ in range(V.HANGOVER_FRAMES + 2):     # keeps sending briefly after speech stops
            e._on_input(quiet, V.FRAME, None, None)
        self.assertEqual(len(sent), V.HANGOVER_FRAMES)
        ctl.muted = True
        e._on_input(loud, V.FRAME, None, None)
        self.assertEqual(len(sent), V.HANGOVER_FRAMES)

        # two received frames prime playback; output is the decoded audio at half volume
        for n in range(2):
            e.receive(V.forward_packet(3, 0.5, "Bob", sent[n]))
        self.assertEqual(e.talking(), ["Bob"])
        out = bytearray(2 * V.FRAME)
        e._on_output(memoryview(out), V.FRAME, None, None)
        mixed = array.array("h", bytes(out))
        self.assertGreater(max(abs(s) for s in mixed), 500)
        self.assertLess(max(abs(s) for s in mixed), 3000)

        # the voice volume setting scales everyone: 0% is silent
        ctl.volume = 0
        e.receive(V.forward_packet(3, 0.5, "Bob", sent[2]))
        e._on_output(memoryview(out), V.FRAME, None, None)
        self.assertEqual(max(abs(s) for s in array.array("h", bytes(out))), 0)

    def test_settings(self):
        self.assertEqual(V.sensitivity_level(400), 6)            # the default threshold
        self.assertEqual(V.sensitivity_level(10_000), 1)
        self.assertEqual(V.sensitivity_level(1), 10)
        self.assertEqual([V.sensitivity_level(V.threshold_for(n)) for n in range(1, 11)], list(range(1, 11)))
        self.assertEqual((V.clean_volume(-5), V.clean_volume(999), V.clean_volume(149.6)), (0, 200, 150))
        changes = []
        ctl = V.VoiceControl(threshold=450, volume=80, mic_volume=120)
        ctl.on_change = changes.append
        self.assertEqual(ctl.settings(), {"sens": 6, "vol": 80, "gain": 120})
        self.assertFalse(ctl.apply({"sens": 6, "vol": 80}))      # no change: threshold 450 kept
        self.assertEqual((ctl.threshold, changes), (450, []))
        self.assertTrue(ctl.apply({"sens": 8, "vol": 300, "gain": 50, "bogus": 1}))
        self.assertEqual((ctl.threshold, ctl.volume, ctl.mic_volume, len(changes)), (200, 200, 50, 1))
        self.assertFalse(ctl.apply({"sens": "8", "vol": True, "gain": None}))   # wrong types are ignored

    def test_mic_volume(self):
        sent = []
        ctl = V.VoiceControl(threshold=400)
        e = V.VoiceEngine(sent.append, ctl, log=lambda m: None)
        speech = array.array("h", [2000, -2000] * (V.FRAME // 2)).tobytes()

        def peak(mic_volume):
            ctl.mic_volume = mic_volume
            e._state = [0, 0]
            e._on_input(speech, V.FRAME, None, None)
            return max(abs(x) for x in V.decode_frame(sent[-1])[1][V.FRAME // 2:])

        normal, loud, quiet = peak(100), peak(200), peak(50)
        self.assertAlmostEqual(loud / normal, 2, delta=0.15)
        self.assertAlmostEqual(quiet / normal, 0.5, delta=0.1)
        ctl.mic_volume, n = 0, len(sent)
        e._state = [0, 0]
        e._on_input(speech, V.FRAME, None, None)     # 0%: still detected as speech, but silent
        self.assertEqual(max(abs(x) for x in V.decode_frame(sent[n])[1]), 0)


if __name__ == "__main__":
    unittest.main()
