"""UDP tunnels that carry Roblox Studio (RakNet) traffic between launchers.

Host side:   [remote launcher] <-frames-> HostTunnel <-raw UDP-> Studio server (127.0.0.1:53640)
Client side: Studio client -> 127.0.0.1:53650 <-raw UDP-> ClientTunnel <-frames-> host / relay

Each remote client gets its own upstream socket on the host, so the Studio
server sees every player as a distinct UDP peer on localhost.
"""

from __future__ import annotations

import asyncio
import os
import socket
import time

from . import protocol as P


def resolve_udp(host: str, port: int):
    info = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)
    return info[0][4][:2]


class _Proto(asyncio.DatagramProtocol):
    def __init__(self, on_data):
        self.on_data = on_data

    def datagram_received(self, data, addr):
        self.on_data(data, addr)

    def error_received(self, exc):  # ICMP unreachable etc. - UDP is lossy anyway
        pass


# --------------------------------------------------------------------------- host

class HostSession:
    def __init__(self, session: bytes, mode: str):
        self.session = session
        self.mode = mode
        self.reply_addr = None
        self.authed = False
        self.opening = False
        self.upstream = None
        self.name = ""
        self.last = time.time()
        self.punch_targets: list = []
        self.punch_until = 0.0
        self.first_data = 0.0      # when Studio traffic first flowed (join order)
        self.name_claimed = False
        self.admin = False         # joined with the master's admin ticket
        self.lan = False           # joined straight from the host's own network (no password)
        self.player_id = None      # for player data: from the player's launcher (None: old launcher)
        self.rejoins = 0           # Studio window restarts the launcher asked for (Rejoin)


class HostTunnel(asyncio.DatagramProtocol):
    def __init__(self, studio_port=P.STUDIO_PORT, tunnel_port=P.TUNNEL_PORT, password="",
                 max_sessions=32, studio_host="127.0.0.1", log=print, motd=""):
        self.studio_port = studio_port
        self.tunnel_port = tunnel_port
        self.studio_host = studio_host
        self.password = password or ""
        self.max_sessions = max_sessions
        self.log = log
        self.motd = motd
        self.sessions: dict[bytes, HostSession] = {}
        # tokens of claimed players whose tunnel session ended; the Studio plugin
        # collects them and kicks those players, because a client that is killed
        # (the Leave button) never tells the Studio server it left
        self.departed: list[str] = []
        self.transport = None
        self.master_ep = None
        self.server_id = None
        self.secret = None
        self.public_ep = None
        self.blocked_names: list[str] = []   # from the master's moderation file
        self.banned: list[dict] = []          # the master's IP bans: [{"ip", "reason"}]
        self.name_colors: list[dict] = []     # admins' custom name colors: [{"name", "color"}]
        # player data: this host's save id (players derive their id for this host from it),
        # and the store the companion API reads and writes (None: player data off)
        self.save_id = ""
        self.saves = None
        self._tasks: list[asyncio.Task] = []

    # lifecycle
    async def start(self, bind="0.0.0.0"):
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(lambda: self, local_addr=(bind, self.tunnel_port))
        self._tasks = [asyncio.create_task(self._hello_loop()), asyncio.create_task(self._maint_loop())]
        self.log(f"tunnel listening on UDP {bind}:{self.tunnel_port} -> Studio {self.studio_host}:{self.studio_port}")

    def close(self):
        for t in self._tasks:
            t.cancel()
        for s in list(self.sessions.values()):
            self._close_session(s, "host shutting down")
        if self.transport:
            self.transport.close()

    companion = False   # the RSPS Studio plugin is on (told to players when they join)

    def set_master(self, master_ep, server_id, secret):
        self.master_ep, self.server_id, self.secret = master_ep, server_id, secret
        self._send_host_hello()

    def claim(self):
        """(name, token) of the earliest-joined player not yet matched to a Studio
        player, or None.

        Studio doesn't expose players' addresses, so players are matched by the
        order their Studio traffic started flowing (which is the order they join).
        The token identifies the tunnel session; it appears in `departed` when the
        session ends.
        """
        waiting = sorted((s for s in self.sessions.values()
                          if s.authed and s.first_data and not s.name_claimed),
                         key=lambda s: s.first_data)
        if not waiting:
            return None
        waiting[0].name_claimed = True
        return waiting[0].name or None, waiting[0].session.hex()

    def player_id(self, token: str) -> str | None:
        """The player data id of the player with this session token, if their launcher sent one."""
        try:
            s = self.sessions.get(bytes.fromhex(str(token)))
        except ValueError:
            s = None
        return s.player_id if s and s.authed else None

    def name_allowed(self, token: str, name: str) -> bool:
        """May the player with this session token use `name` (e.g. with /nick)?"""
        try:
            s = self.sessions.get(bytes.fromhex(str(token)))
        except ValueError:
            s = None
        return bool(s and s.admin) or not P.name_blocked(name, self.blocked_names)

    def roster(self) -> list[dict]:
        """Connected players for the master's admins: session, name, and the address they
        connect from (None when relayed: the master knows that one itself)."""
        return [{"s": s.session.hex(), "name": s.name, "via": s.mode,
                 "ip": s.reply_addr[0] if s.reply_addr and s.reply_addr != self.master_ep else None}
                for s in self.sessions.values() if s.authed]

    def kick(self, session_hex: str, reason: str):
        """Disconnect a player the master has banned."""
        try:
            s = self.sessions.get(bytes.fromhex(str(session_hex)))
        except ValueError:
            return
        if s and not s.admin:
            self._close_session(s, reason)

    def take_departed(self) -> list[str]:
        gone, self.departed = self.departed, []
        return gone

    @property
    def player_count(self):
        return sum(1 for s in self.sessions.values() if s.authed)

    # master
    def _send_host_hello(self):
        if self.master_ep and self.transport:
            local = [[ip, self.tunnel_port] for ip in P.local_ips()]
            self.transport.sendto(P.master_msg({"t": "host_hello", "id": self.server_id,
                                                "secret": self.secret, "local": local}), self.master_ep)

    async def _hello_loop(self):
        while True:
            self._send_host_hello()
            await asyncio.sleep(P.HOST_HELLO_INTERVAL)

    def _on_master(self, msg):
        t = msg.get("t")
        if t == "host_ack":
            ep = P.to_ep(msg.get("ep"))
            if ep and ep != self.public_ep:
                self.public_ep = ep
                self.log(f"master sees this host at {ep[0]}:{ep[1]} (P2P/relay ready)")
        elif t == "incoming":
            try:
                sid = bytes.fromhex(str(msg.get("session")))
            except ValueError:
                return
            if len(sid) != P.SESSION_LEN:
                return
            s = self.sessions.get(sid)
            if s is None:
                if len(self.sessions) >= self.max_sessions + 8:   # room for admins joining a full server
                    return
                s = self.sessions[sid] = HostSession(sid, msg.get("mode", "p2p"))
            s.mode = msg.get("mode", s.mode)
            if s.mode == "p2p" and not s.authed:
                targets = [P.to_ep(msg.get("peer"))] + [P.to_ep(e) for e in msg.get("local", [])[:8]]
                s.punch_targets = [t for t in targets if t]
                s.punch_until = time.time() + 15
            s.last = time.time()
        elif t == "error":
            self.log(f"master: {msg.get('msg')}")

    # maintenance: hole punching + idle cleanup
    async def _maint_loop(self):
        while True:
            await asyncio.sleep(0.25)
            now = time.time()
            for s in list(self.sessions.values()):
                if not s.authed and s.punch_until > now:
                    for ep in s.punch_targets:
                        self.transport.sendto(P.frame(P.T_PUNCH, s.session), ep)
                timeout = P.SESSION_IDLE_TIMEOUT if s.authed else 30
                if now - s.last > timeout:
                    self._close_session(s, "timed out")

    def _close_session(self, s: HostSession, reason: str):
        self.sessions.pop(s.session, None)
        if s.name_claimed:
            self.departed.append(s.session.hex())
            del self.departed[:-100]
        if s.upstream:
            s.upstream.close()
        if s.authed:
            if s.reply_addr:
                self.transport.sendto(P.jframe(P.T_REJECT, s.session, {"reason": reason}), s.reply_addr)
            self.log(f"player {s.name or '?'} left ({reason}); {self.player_count} connected")

    # traffic
    def datagram_received(self, data, addr):
        if data[:1] == P.T_MASTER:
            if addr == self.master_ep:
                msg = P.parse_master(data)
                if msg:
                    self._on_master(msg)
            return
        f = P.parse_frame(data)
        if not f:
            return
        ftype, sid, payload = f
        s = self.sessions.get(sid)
        if ftype == P.T_HELLO:
            return self._on_hello(sid, s, payload, addr)
        if s is None:
            return
        if ftype == P.T_PUNCH:
            if not s.authed:
                self.transport.sendto(P.frame(P.T_PUNCH, sid), addr)
            return
        if not s.authed or s.upstream is None:
            return
        s.last = time.time()
        if ftype == P.T_DATA:
            s.reply_addr = addr
            if not s.first_data:
                s.first_data = s.last
            s.upstream.sendto(payload)
        elif ftype == P.T_KEEPALIVE:
            s.reply_addr = addr
            report = P.jpayload(payload) if payload else {}
            rejoin = report.get("rejoin")
            if isinstance(rejoin, int) and not isinstance(rejoin, bool) and rejoin > s.rejoins:
                s.rejoins = rejoin
                self._restart_studio(s)
            # acknowledges a rejoin, so the launcher knows it can start the new Studio window
            if s.rejoins:
                self.transport.sendto(P.jframe(P.T_KEEPALIVE, sid, {"rejoined": s.rejoins}), addr)
            else:
                self.transport.sendto(P.frame(P.T_KEEPALIVE, sid), addr)
            if self.save_id:
                pid = P.clean_player_id(report.get("pid"))
                if pid and pid != s.player_id:
                    s.player_id = pid
        elif ftype == P.T_REJECT:
            s.reply_addr = None  # don't echo a reject back
            self._close_session(s, "client disconnected")

    def _on_hello(self, sid, s, payload, addr):
        hello = P.jpayload(payload)
        name = str(hello.get("name") or "")[:32]
        # the master's admins skip the password, blocked-name and server-full checks
        admin = P.check_admin_ticket(self.secret, sid, hello.get("admin"))
        lan = self._from_lan(s, addr)
        relayed = (s is not None and s.mode == "relay") or addr == self.master_ep
        ban = None if relayed else P.find_ban(addr[0], self.banned)   # the master refuses relayed ones
        reason = None
        if ban and not admin:
            reason = P.ban_message(ban)
        elif admin:
            pass
        elif not lan and not P.check_auth(self.password, sid, hello.get("auth")):
            reason = "wrong password"
        elif P.name_blocked(name, self.blocked_names):
            reason = f"the name {name!r} is reserved on this master server; pick another name"
        elif not (s and (s.authed or s.opening)) and sum(
                1 for x in self.sessions.values() if x.authed or x.opening) >= self.max_sessions:
            reason = "server full"
        if reason is None and s is None and len(self.sessions) >= self.max_sessions + 8:
            reason = "server full"
        if reason:
            self.transport.sendto(P.jframe(P.T_REJECT, sid, {"reason": reason}), addr)
            return
        if s is None:
            s = self.sessions[sid] = HostSession(sid, "tunnel")
        s.reply_addr = addr
        s.last = time.time()
        s.name = name
        s.admin = admin
        s.lan = lan and bool(self.password)
        if s.upstream is not None:
            self._send_accept(s)
        elif not s.opening:
            s.opening = True
            asyncio.create_task(self._open_upstream(s))

    def _from_lan(self, s, addr) -> bool:
        """Did this hello come straight from a player on the host's own network? Players there
        join without the password. Relayed hellos come from the master's address (which can
        itself be on the LAN), so they never count."""
        if s is not None and s.mode == "relay":
            return False
        if self.master_ep and addr[0] == self.master_ep[0]:
            return False
        return P.is_home_lan(addr[0])

    async def _open_upstream(self, s: HostSession):
        loop = asyncio.get_running_loop()

        def back(data, _addr, s=s):
            if s.reply_addr and self.transport:
                self.transport.sendto(P.frame(P.T_DATA, s.session, data), s.reply_addr)
        try:
            s.upstream, _ = await loop.create_datagram_endpoint(
                lambda: _Proto(back), remote_addr=(self.studio_host, self.studio_port))
        except OSError as e:
            self.log(f"could not open upstream to Studio: {e}")
            s.opening = False
            return
        s.authed = True
        via = "relay" if s.reply_addr == self.master_ep else f"{s.reply_addr[0]}:{s.reply_addr[1]}"
        admin = (" as a master admin (password and name checks skipped)" if s.admin
                 else " from the LAN (no password needed)" if s.lan else "")
        self.log(f"player {s.name or '?'} joined via {s.mode} ({via}){admin}; {self.player_count} connected")
        self._send_accept(s)

    def _restart_studio(self, s: HostSession):
        """The player is restarting their Studio window (Rejoin): remove their old player
        from the game (the plugin kicks departed tokens, so the game's leave code runs),
        let the new one claim their name again, and reach Studio from a fresh socket so
        the Studio server sees a new connection rather than a stray from the old one."""
        if s.name_claimed:
            self.departed.append(s.session.hex())
            del self.departed[:-100]
        s.name_claimed = False
        s.first_data = 0.0
        old, s.upstream = s.upstream, None
        if old:
            old.close()
        self.log(f"player {s.name or '?'} is rejoining (restarting their Studio window)")
        asyncio.get_running_loop().create_task(self._reopen_upstream(s))

    async def _reopen_upstream(self, s: HostSession):
        loop = asyncio.get_running_loop()

        def back(data, _addr, s=s):
            if s.reply_addr and self.transport:
                self.transport.sendto(P.frame(P.T_DATA, s.session, data), s.reply_addr)
        try:
            up, _ = await loop.create_datagram_endpoint(lambda: _Proto(back),
                                                        remote_addr=(self.studio_host, self.studio_port))
        except OSError as e:
            self.log(f"could not reopen upstream to Studio: {e}")
            return
        if self.sessions.get(s.session) is not s or s.upstream is not None:
            up.close()       # left (or restarted again) meanwhile
            return
        s.upstream = up

    def _send_accept(self, s):
        accept = {"motd": self.motd}
        if self.companion:
            accept["companion"] = True   # the RSPS plugin runs here: players may rejoin automatically
        if self.save_id:
            accept["save_id"] = self.save_id   # player data on: the player answers with their id
        self.transport.sendto(P.jframe(P.T_ACCEPT, s.session, accept), s.reply_addr)


# --------------------------------------------------------------------------- client

class TunnelError(Exception):
    pass


class ClientTunnel:
    def __init__(self, local_port=P.CLIENT_LOCAL_PORT, password="", name="", log=print, player_key=""):
        self.local_port = local_port
        self.player_key = player_key or ""   # for player data; never sent, only ids made from it
        self.player_id = None                # this player's id on the host, once it asks for one
        self.host_companion = False          # the host runs the RSPS plugin (from its accept)
        self.rejoins = 0                     # Studio window restarts asked for (Rejoin)
        self.rejoin_acked = 0                # ... and how many the host has handled
        self.password = password or ""
        self.name = name
        self.log = log
        self.session = os.urandom(P.SESSION_LEN)
        self.remote = None          # transport toward host / master
        self.local = None           # transport facing the Studio client
        self.remote_addr = None     # where data frames go once connected
        self.studio_addr = None
        self.master_ep = None
        self.connected = False
        self.mode = None
        self.closed = asyncio.Event()
        self.close_reason = ""
        self.last_rx = time.time()
        self._accept_fut = None
        self._peer_fut = None
        self._tasks: list[asyncio.Task] = []
        self.rx = self.tx = 0
        self.admin_ticket = None    # from the master, for its admins

    async def open(self):
        loop = asyncio.get_running_loop()
        self.remote, _ = await loop.create_datagram_endpoint(lambda: _Proto(self._on_remote),
                                                             local_addr=("0.0.0.0", 0))
        try:
            self.local, _ = await loop.create_datagram_endpoint(lambda: _Proto(self._on_local),
                                                                local_addr=("127.0.0.1", self.local_port))
        except OSError as e:
            self.remote.close()
            raise TunnelError(f"local port {self.local_port} is busy ({e}); pick another with --local-port")

    def close(self, reason="closed"):
        if self.closed.is_set():
            return
        if self.connected and self.remote_addr:
            self.remote.sendto(P.jframe(P.T_REJECT, self.session, {"reason": reason}), self.remote_addr)
        self.connected = False
        self.close_reason = reason
        for t in self._tasks:
            t.cancel()
        for tr in (self.remote, self.local):
            if tr:
                tr.close()
        self.closed.set()

    # ---- connection strategies
    async def connect_direct(self, host: str, port: int, timeout=8.0):
        """Tunnel straight to the host's (port-forwarded / LAN) tunnel port."""
        ep = resolve_udp(host, port)
        self.log(f"connecting to tunnel {ep[0]}:{ep[1]} ...")
        addr = await self._handshake([ep], punch=False, timeout=timeout)
        if not addr:
            raise TunnelError(f"no answer from {host}:{port} (is the tunnel port forwarded / firewall open?)")
        self._established(addr, "tunnel")

    async def connect_via_master(self, master_host: str, master_udp_port: int, server_id: str,
                                 modes=("p2p", "relay"), punch_timeout=10.0):
        self.master_ep = resolve_udp(master_host, master_udp_port)
        last_err = None
        for mode in modes:
            try:
                if mode == "p2p":
                    await self._try_p2p(server_id, punch_timeout)
                elif mode == "relay":
                    await self._try_relay(server_id)
                else:
                    continue
                return
            except TunnelError as e:
                last_err = e
                self.log(f"{mode} failed: {e}")
        raise last_err or TunnelError("no connection mode available")

    async def _ask_master(self, server_id, mode, timeout=6.0):
        loop = asyncio.get_running_loop()
        self._peer_fut = loop.create_future()
        local = [[ip, self.remote.get_extra_info("sockname")[1]] for ip in P.local_ips()]
        req = P.master_msg({"t": "connect", "id": server_id, "session": self.session.hex(),
                            "mode": mode, "local": local})
        end = loop.time() + timeout
        while not self._peer_fut.done() and loop.time() < end:
            self.remote.sendto(req, self.master_ep)
            await asyncio.wait({self._peer_fut}, timeout=1.0)
        if not self._peer_fut.done():
            raise TunnelError("master did not answer (check master address / UDP port)")
        return self._peer_fut.result()  # may raise TunnelError

    async def _try_p2p(self, server_id, timeout):
        self.log("asking master to introduce us to the host (P2P)...")
        msg = await self._ask_master(server_id, "p2p")
        targets = [P.to_ep(msg.get("peer"))] + [P.to_ep(e) for e in msg.get("local", [])[:8]]
        targets = list(dict.fromkeys(t for t in targets if t))
        self.log("hole punching toward " + ", ".join(f"{h}:{p}" for h, p in targets))
        addr = await self._handshake(targets, punch=True, timeout=timeout)
        if not addr:
            raise TunnelError("hole punching timed out (strict/symmetric NAT?)")
        self._established(addr, "p2p")

    async def _try_relay(self, server_id):
        self.log("requesting relay through master...")
        await self._ask_master(server_id, "relay")
        addr = await self._handshake([self.master_ep], punch=False, timeout=8.0)
        if not addr:
            raise TunnelError("relay handshake timed out")
        self._established(addr, "relay")

    async def _handshake(self, targets, punch, timeout):
        loop = asyncio.get_running_loop()
        self._accept_fut = loop.create_future()
        auth = P.auth_token(self.password, self.session) if self.password else ""
        hello = {"auth": auth, "name": self.name}
        if self.admin_ticket:
            hello["admin"] = self.admin_ticket
        hello = P.jframe(P.T_HELLO, self.session, hello)
        end = loop.time() + timeout
        while not self._accept_fut.done() and loop.time() < end:
            for ep in targets:
                if punch:
                    self.remote.sendto(P.frame(P.T_PUNCH, self.session), ep)
                self.remote.sendto(hello, ep)
            await asyncio.wait({self._accept_fut}, timeout=0.25)
        if not self._accept_fut.done():
            self._accept_fut.cancel()
            return None
        return self._accept_fut.result()  # raises TunnelError if rejected

    def _established(self, addr, mode):
        self.remote_addr, self.mode, self.connected = addr, mode, True
        self.last_rx = time.time()
        self.log(f"connected via {mode} ({addr[0]}:{addr[1]}); Studio should connect to 127.0.0.1:{self.local_port}")
        if self.player_id:
            self._send_keepalive()   # tell the host who we are for player data right away
        self._tasks.append(asyncio.create_task(self._keepalive_loop()))

    def _send_keepalive(self):
        # carries our player data id when the host keeps player data, and how many times
        # we've restarted Studio (Rejoin); repeated, since UDP can drop them
        report = {"pid": self.player_id} if self.player_id else {}
        if self.rejoins:
            report["rejoin"] = self.rejoins
        if report:
            self.remote.sendto(P.jframe(P.T_KEEPALIVE, self.session, report), self.remote_addr)
        else:
            self.remote.sendto(P.frame(P.T_KEEPALIVE, self.session), self.remote_addr)

    async def request_rejoin(self, timeout=3.0) -> bool:
        """Tell the host we're restarting our Studio window, and wait until it has removed
        our old player and reconnected to Studio for the new one. False if it didn't say so."""
        if not self.connected:
            return False
        self.rejoins += 1
        end = time.time() + timeout
        while time.time() < end and self.connected:
            self._send_keepalive()
            await asyncio.sleep(0.2)
            if self.rejoin_acked >= self.rejoins:
                await asyncio.sleep(0.2)   # its fresh socket to Studio opens right after
                return True
        return False

    async def _keepalive_loop(self):
        while self.connected:
            await asyncio.sleep(P.KEEPALIVE_INTERVAL)
            self._send_keepalive()
            if time.time() - self.last_rx > 30:
                self.log("lost connection to host (no traffic for 30s)")
                self.close("timeout")

    # ---- datagrams
    def _on_remote(self, data, addr):
        if data[:1] == P.T_MASTER:
            if addr != self.master_ep:
                return
            msg = P.parse_master(data)
            if not msg or not self._peer_fut or self._peer_fut.done():
                return
            if msg.get("t") == "peer" and msg.get("session") == self.session.hex():
                self._peer_fut.set_result(msg)
            elif msg.get("t") == "error":
                self._peer_fut.set_exception(TunnelError(f"master: {msg.get('msg')}"))
            return
        f = P.parse_frame(data)
        if not f or f[1] != self.session:
            return
        ftype, _, payload = f
        if ftype == P.T_ACCEPT:
            if self._accept_fut and not self._accept_fut.done():
                accept = P.jpayload(payload)
                motd = accept.get("motd")
                if motd:
                    self.log(f"host says: {motd}")
                self.host_companion = accept.get("companion") is True
                save_id = accept.get("save_id")
                if self.player_key and isinstance(save_id, str) and save_id:
                    self.player_id = P.player_id(self.player_key, save_id[:64])
                self._accept_fut.set_result(addr)
            return
        if ftype == P.T_REJECT:
            reason = P.jpayload(payload).get("reason", "rejected")
            if self._accept_fut and not self._accept_fut.done():
                self._accept_fut.set_exception(TunnelError(f"host refused: {reason}"))
            elif self.connected and addr == self.remote_addr:
                self.log(f"host closed the connection: {reason}")
                self.close(reason)
            return
        if ftype == P.T_PUNCH:
            if not self.connected:
                self.remote.sendto(P.frame(P.T_PUNCH, self.session), addr)
            return
        if not self.connected or addr != self.remote_addr:
            return
        self.last_rx = time.time()
        if ftype == P.T_KEEPALIVE and payload:
            acked = P.jpayload(payload).get("rejoined")
            if isinstance(acked, int) and acked > self.rejoin_acked:
                self.rejoin_acked = acked
        if ftype == P.T_DATA and self.studio_addr:
            self.rx += len(payload)
            self.local.sendto(payload, self.studio_addr)

    def _on_local(self, data, addr):
        self.studio_addr = addr
        if self.connected:
            self.tx += len(data)
            self.remote.sendto(P.frame(P.T_DATA, self.session, data), self.remote_addr)
