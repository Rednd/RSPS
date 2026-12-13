"""Central master server.

* HTTP API: hosts advertise themselves (register + heartbeat); clients list them.
* UDP rendezvous: introduces a client and a host to each other for NAT hole
  punching (peer-to-peer).
* UDP relay (optional): forwards tunnel frames between client and host when
  hole punching fails.
* Moderation (optional, --moderation FILE): blocked names, and admin addresses
  that may use them and join any server without its password.

Run with:  python rsps.py master --http-port 8780 --udp-port 8781
"""

from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import logging
import secrets
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from . import protocol as P

log = logging.getLogger("rsps.master")

MAX_BODY = 16 * 1024
MAX_SERVERS = 2000
MAX_SERVERS_PER_IP = 10
MAX_SESSIONS = 5000
RELAY_SESSION_IDLE = 120.0
PUBLIC_IP_REFRESH = 300.0


def is_lan(ip) -> bool:
    """True for addresses that aren't reachable from the internet (LAN, loopback, CGNAT, ...)."""
    try:
        return not ipaddress.ip_address(str(ip).split("%")[0]).is_global
    except ValueError:
        return False


def _clip(value, n, default=""):
    if not isinstance(value, str):
        return default
    return value.strip()[:n]


def _int(value, lo, hi, default):
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


class Moderation:
    """The master's moderation file (JSON), re-read whenever it changes:

        {"blocked_names": ["Rednd", "*admin*"],      # nobody but admins may use these
         "admins": ["203.0.113.7", "192.168.1.0/24"]} # addresses/ranges as the master sees them
    """

    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.blocked: list[str] = []
        self.admins: list = []
        self._stamp = None
        self.reload()

    def reload(self):
        if not self.path:
            return
        try:
            st = self.path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            stamp = "missing"
        if stamp == self._stamp:
            return
        self._stamp = stamp
        if stamp == "missing":
            if self.blocked or self.admins:
                log.warning("moderation file %s is gone; no names blocked, no admins", self.path)
            else:
                log.info("no moderation file at %s (create it to block names or add admins)", self.path)
            self.blocked, self.admins = [], []
            return
        try:
            data = json.loads(self.path.read_text("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("the file must hold a JSON object")
        except (OSError, ValueError) as e:
            log.warning("can't read moderation file %s: %s (keeping the previous settings)", self.path, e)
            return
        blocked = [P.name_key(n) for n in data.get("blocked_names") or [] if isinstance(n, str)]
        admins = []
        for a in data.get("admins") or []:
            try:
                admins.append(ipaddress.ip_network(str(a).strip(), strict=False))
            except ValueError:
                log.warning("moderation: %r isn't an IP address or range; ignored", a)
        self.blocked = sorted({b for b in blocked if b.replace("*", "")})
        self.admins = admins
        log.info("moderation: %d blocked name(s), %d admin address(es)", len(self.blocked), len(self.admins))

    def is_admin(self, ip) -> bool:
        try:
            addr = ipaddress.ip_address(str(ip).split("%")[0])
        except ValueError:
            return False
        return any(addr.version == n.version and addr in n for n in self.admins)

    def name_blocked(self, name) -> bool:
        return P.name_blocked(name, self.blocked)


class MasterState:
    def __init__(self, relay_enabled=True, public_udp_port=None, udp_port=P.MASTER_UDP_PORT, public_ip=None,
                 moderation=None):
        self.lock = threading.Lock()
        self.mod = Moderation(moderation)
        # The master's own public address (IP or hostname). Hosts on the master's LAN are
        # only seen by their LAN address; outside players get this address for them instead.
        self.public_ip_spec = public_ip or None
        self.public_ip = None
        self._public_ip_at = 0.0
        self.refresh_public_ip()
        self.servers: dict[str, dict] = {}
        self.sessions: dict[bytes, dict] = {}
        self.relay_enabled = relay_enabled
        self.udp_port = public_udp_port or udp_port

    # ---------- HTTP side ----------
    def register(self, body: dict, ip: str) -> tuple[int, dict]:
        with self.lock:
            if len(self.servers) >= MAX_SERVERS:
                return 503, {"error": "master is full"}
            if sum(1 for s in self.servers.values() if s["public_ip"] == ip) >= MAX_SERVERS_PER_IP:
                return 429, {"error": "too many servers from this address"}
            host_name = _clip(body.get("host_name"), 32)
            if self.mod.name_blocked(host_name) and not self.mod.is_admin(ip):
                return 403, {"error": f"the name {host_name!r} is reserved on this master server; "
                                      "change your name (player_name) and host again"}
            sid = secrets.token_hex(4)
            while sid in self.servers:
                sid = secrets.token_hex(4)
            modes = body.get("modes")
            if not isinstance(modes, list):
                modes = ["p2p", "relay"]
            modes = [m for m in modes if m in ("direct", "tunnel", "p2p", "relay")]
            now = time.time()
            srv = {
                "id": sid,
                "secret": secrets.token_hex(16),
                "name": _clip(body.get("name"), 64, "Unnamed server") or "Unnamed server",
                "description": _clip(body.get("description"), 256),
                "place": _clip(body.get("place"), 128),
                "host_name": host_name,
                "max_players": _int(body.get("max_players"), 1, 200, 8),
                "players": 0,
                "password": bool(body.get("password")),
                "modes": modes,
                "studio_port": _int(body.get("studio_port"), 1, 65535, P.STUDIO_PORT),
                "tunnel_port": _int(body.get("tunnel_port"), 1, 65535, P.TUNNEL_PORT),
                "public_ip": ip,
                "advertise_ip": _clip(body.get("advertise_ip"), 255),
                "created": now,
                "last_seen": now,
                "udp_ep": None,
                "local_eps": [],
            }
            self.servers[sid] = srv
        log.info("registered %s %r from %s", sid, srv["name"], ip)
        return 200, {
            "id": sid,
            "secret": srv["secret"],
            "your_ip": ip,
            "udp_port": self.udp_port,
            "relay": self.relay_enabled,
            "heartbeat_interval": P.HEARTBEAT_INTERVAL,
            "blocked_names": self.mod.blocked,
        }

    def _auth(self, sid, body):
        srv = self.servers.get(sid)
        if not srv or not secrets.compare_digest(srv["secret"], str(body.get("secret", ""))):
            return None
        return srv

    def heartbeat(self, sid: str, body: dict) -> tuple[int, dict]:
        with self.lock:
            srv = self._auth(sid, body)
            if not srv:
                return 404, {"error": "unknown server (re-register)"}
            srv["last_seen"] = time.time()
            if "players" in body:
                srv["players"] = _int(body.get("players"), 0, 1000, srv["players"])
        return 200, {"ok": True, "blocked_names": self.mod.blocked}

    def admin_ticket(self, sid: str, body: dict, ip: str) -> tuple[int, dict]:
        """A ticket that lets an admin's session past one server's password and checks."""
        if not self.mod.is_admin(ip):
            return 403, {"error": "not an admin on this master"}
        session = str(body.get("session", ""))
        try:
            if len(bytes.fromhex(session)) != P.SESSION_LEN:
                raise ValueError
        except ValueError:
            return 400, {"error": "bad session"}
        with self.lock:
            srv = self.servers.get(sid)
            if not srv:
                return 404, {"error": "server not found"}
            ticket = P.admin_ticket(srv["secret"], session)
        log.info("admin ticket for %s on server %s", ip, sid)
        return 200, ticket

    def unregister(self, sid: str, body: dict) -> tuple[int, dict]:
        with self.lock:
            if not self._auth(sid, body):
                return 404, {"error": "unknown server"}
            del self.servers[sid]
        log.info("unregistered %s", sid)
        return 200, {"ok": True}

    def refresh_public_ip(self, force=False):
        if not self.public_ip_spec or (not force and time.time() - self._public_ip_at < PUBLIC_IP_REFRESH):
            return
        self._public_ip_at = time.time()
        try:
            ip = socket.getaddrinfo(self.public_ip_spec, None, socket.AF_INET)[0][4][0]
        except OSError as e:
            log.warning("can't resolve --public-ip %s: %s", self.public_ip_spec, e)
            return
        if is_lan(ip):
            log.warning("--public-ip %s resolves to %s, which isn't a public internet address "
                        "(a LAN DNS or hosts-file entry?); give the public IP itself instead",
                        self.public_ip_spec, ip)
            return
        if ip != self.public_ip:
            log.info("public address for LAN hosts and players: %s", ip)
        self.public_ip = ip

    def outside_view(self, ip: str, viewer_ip: str | None) -> str:
        """How `ip` should be shown to `viewer_ip`: a LAN address seen by an outsider becomes
        the master's public address, since they share the master's network and public IP."""
        if self.public_ip and viewer_ip and is_lan(ip) and not is_lan(viewer_ip):
            return self.public_ip
        return ip

    def public_view(self, srv: dict, viewer_ip: str | None = None) -> dict:
        return {
            "id": srv["id"],
            "name": srv["name"],
            "description": srv["description"],
            "place": srv["place"],
            "host_name": srv["host_name"],
            "players": srv["players"],
            "max_players": srv["max_players"],
            "password": srv["password"],
            "modes": srv["modes"],
            "address": srv["advertise_ip"] or self.outside_view(srv["public_ip"], viewer_ip),
            "studio_port": srv["studio_port"],
            "tunnel_port": srv["tunnel_port"],
            "p2p_ready": srv["udp_ep"] is not None,
            "uptime": int(time.time() - srv["created"]),
            "admin": bool(viewer_ip) and self.mod.is_admin(viewer_ip),
        }

    def list_servers(self, viewer_ip: str | None = None) -> list[dict]:
        with self.lock:
            return [self.public_view(s, viewer_ip) for s in self.servers.values()]

    def get_server(self, sid, viewer_ip: str | None = None):
        with self.lock:
            srv = self.servers.get(sid)
            return self.public_view(srv, viewer_ip) if srv else None

    def cleanup(self):
        self.refresh_public_ip()
        self.mod.reload()
        now = time.time()
        with self.lock:
            for sid in [k for k, s in self.servers.items() if now - s["last_seen"] > P.SERVER_TTL]:
                log.info("expired %s", sid)
                del self.servers[sid]
            for key in [k for k, s in self.sessions.items() if now - s["last"] > RELAY_SESSION_IDLE]:
                del self.sessions[key]


class _Handler(BaseHTTPRequestHandler):
    state: MasterState = None  # set by factory
    trust_proxy = False
    server_version = "rsps-master"

    def log_message(self, fmt, *args):
        log.debug("%s - %s", self.client_ip(), fmt % args)

    def client_ip(self):
        if self.trust_proxy:
            fwd = self.headers.get("X-Forwarded-For")
            if fwd:
                return fwd.split(",")[0].strip()
        return self.client_address[0]

    def _send(self, code, obj, ctype="application/json"):
        data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            return None
        try:
            obj = json.loads(self.rfile.read(n) or b"{}")
            return obj if isinstance(obj, dict) else None
        except ValueError:
            return None

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/")
        if path == "/api/health":
            return self._send(200, {"ok": True,
                                    "servers": len(self.state.servers),
                                    "relay": self.state.relay_enabled,
                                    "udp_port": self.state.udp_port})
        if path == "/api/servers":
            return self._send(200, {"servers": self.state.list_servers(self.client_ip()),
                                    "udp_port": self.state.udp_port,
                                    "relay": self.state.relay_enabled})
        if path.startswith("/api/servers/"):
            srv = self.state.get_server(path.split("/")[3], self.client_ip())
            return self._send(200, srv) if srv else self._send(404, {"error": "not found"})
        if path == "":
            return self._send(200, self._html().encode(), "text/html; charset=utf-8")
        self._send(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        body = self._body()
        if body is None:
            return self._send(400, {"error": "bad json"})
        parts = path.split("/")
        if path == "/api/servers":
            return self._send(*self.state.register(body, self.client_ip()))
        if len(parts) == 5 and parts[1:3] == ["api", "servers"]:
            if parts[4] == "heartbeat":
                return self._send(*self.state.heartbeat(parts[3], body))
            if parts[4] == "unregister":
                return self._send(*self.state.unregister(parts[3], body))
            if parts[4] == "admin":
                return self._send(*self.state.admin_ticket(parts[3], body, self.client_ip()))
        self._send(404, {"error": "not found"})

    def _html(self):
        rows = "".join(
            f"<tr><td>{html.escape(s['name'])}</td><td>{html.escape(s['place'])}</td>"
            f"<td>{s['players']}/{s['max_players']}</td><td>{'yes' if s['password'] else 'no'}</td>"
            f"<td>{html.escape(', '.join(s['modes']))}</td><td><code>{s['id']}</code></td></tr>"
            for s in self.state.list_servers())
        return ("<!DOCTYPE html><html><head><meta charset='utf-8'><title>RSPS master</title>"
                "<style>body{font-family:system-ui,sans-serif;margin:2rem;}td,th{padding:.3rem .8rem;"
                "text-align:left;border-bottom:1px solid #ddd}</style></head><body>"
                f"<h1>RSPS master server</h1><p>{len(self.state.servers)} server(s) online. "
                "Join with <code>python rsps.py join &lt;id&gt;</code></p><table><tr><th>Name</th>"
                "<th>Place</th><th>Players</th><th>Password</th><th>Modes</th><th>ID</th></tr>"
                f"{rows}</table></body></html>")


class MasterUDP(asyncio.DatagramProtocol):
    def __init__(self, state: MasterState):
        self.state = state
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def send(self, obj, addr):
        self.transport.sendto(P.master_msg(obj), addr)

    def datagram_received(self, data, addr):
        if data[:1] == P.T_MASTER:
            msg = P.parse_master(data)
            if msg is not None:
                self.handle_control(msg, addr)
            return
        self.handle_relay(data, addr)

    def handle_control(self, msg, addr):
        t = msg.get("t")
        st = self.state
        if t == "host_hello":
            with st.lock:
                srv = st._auth(str(msg.get("id")), msg)
                if not srv:
                    return self.send({"t": "error", "msg": "unknown server (re-register)"}, addr)
                srv["udp_ep"] = addr
                srv["local_eps"] = [e for e in (P.to_ep(x) for x in msg.get("local", [])[:8]) if e]
            return self.send({"t": "host_ack", "ep": list(addr)}, addr)

        if t == "connect":
            mode = msg.get("mode")
            try:
                session = bytes.fromhex(str(msg.get("session")))
            except ValueError:
                return
            if len(session) != P.SESSION_LEN or mode not in ("p2p", "relay"):
                return self.send({"t": "error", "msg": "bad connect request"}, addr)
            with st.lock:
                srv = st.servers.get(str(msg.get("id")))
                if not srv:
                    return self.send({"t": "error", "msg": "server not found"}, addr)
                if not srv["udp_ep"]:
                    return self.send({"t": "error", "msg": "host is not reachable over UDP yet"}, addr)
                if mode == "relay" and not st.relay_enabled:
                    return self.send({"t": "error", "msg": "relay disabled on this master"}, addr)
                if mode not in srv["modes"]:
                    return self.send({"t": "error", "msg": f"host does not allow {mode}"}, addr)
                existing = st.sessions.get(session)
                if existing and existing["client_ep"] != addr:
                    # someone else's session id: refuse rather than hijack it
                    return self.send({"t": "error", "msg": "session collision"}, addr)
                if not existing and len(st.sessions) >= MAX_SESSIONS:
                    return self.send({"t": "error", "msg": "master is busy"}, addr)
                st.sessions[session] = {
                    "host_ep": srv["udp_ep"], "client_ep": addr,
                    "relay": mode == "relay", "last": time.time(),
                }
                host_ep, host_local = srv["udp_ep"], srv["local_eps"]
            client_local = [list(e) for e in (P.to_ep(x) for x in msg.get("local", [])[:8]) if e]
            # A peer on the master's LAN is only known by its LAN address; an outside peer
            # needs the shared public address instead (its LAN address stays in "local").
            client_seen = [st.outside_view(addr[0], host_ep[0]), addr[1]]
            host_seen = [st.outside_view(host_ep[0], addr[0]), host_ep[1]]
            self.send({"t": "incoming", "session": session.hex(), "mode": mode,
                       "peer": client_seen, "local": client_local}, host_ep)
            self.send({"t": "peer", "session": session.hex(), "mode": mode,
                       "peer": host_seen, "local": [list(e) for e in host_local]}, addr)
            return

    def handle_relay(self, data, addr):
        parsed = P.parse_frame(data)
        if not parsed:
            return
        st = self.state
        sess = st.sessions.get(parsed[1])
        if not sess or not sess["relay"]:
            return
        if addr == sess["client_ep"]:
            dest = sess["host_ep"]
        elif addr == sess["host_ep"]:
            dest = sess["client_ep"]
        else:
            return
        sess["last"] = time.time()
        self.transport.sendto(data, dest)


async def run_master(bind="0.0.0.0", http_port=P.MASTER_HTTP_PORT, udp_port=P.MASTER_UDP_PORT,
                     relay=True, trust_proxy=False, public_udp_port=None, public_ip=None, moderation=None):
    state = MasterState(relay_enabled=relay, public_udp_port=public_udp_port, udp_port=udp_port,
                        public_ip=public_ip, moderation=moderation)
    handler = type("Handler", (_Handler,), {"state": state, "trust_proxy": trust_proxy})
    httpd = ThreadingHTTPServer((bind, http_port), handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(lambda: MasterUDP(state), local_addr=(bind, udp_port))
    log.info("master listening: http %s:%d, udp %s:%d, relay=%s", bind, http_port, bind, udp_port, relay)
    try:
        while True:
            await asyncio.sleep(5)
            state.cleanup()
    finally:
        transport.close()
        await asyncio.to_thread(httpd.shutdown)
        httpd.server_close()
