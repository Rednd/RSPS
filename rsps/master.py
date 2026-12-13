"""Central master server.

* HTTP API: hosts advertise themselves (register + heartbeat); clients list them.
* UDP rendezvous: introduces a client and a host to each other for NAT hole
  punching (peer-to-peer).
* UDP relay (optional): forwards tunnel frames between client and host when
  hole punching fails.
* Moderation (optional, --moderation FILE): blocked names, and admin addresses
  that may use them and join any server without its password. Admins can ban
  addresses from hosting and joining (bans.json, next to the moderation file).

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


class _ListFile:
    """A list the master keeps in a JSON file ({KEY: [...]}): saved whenever it changes, and
    re-read when the file is edited by hand. Without a path, it lasts until a restart."""

    KEY = ""
    WHAT = ""

    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.entries: list[dict] = []
        self._stamp = None
        self.reload()

    def _file_stamp(self):
        try:
            st = self.path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return "missing"

    def _clean(self, entry) -> dict | None:
        """A valid entry read from the file, or None to skip it."""
        raise NotImplementedError

    def reload(self):
        if not self.path:
            return
        stamp = self._file_stamp()
        if stamp == self._stamp:
            return
        self._stamp = stamp
        if stamp == "missing":
            self.entries = []
            return
        try:
            data = json.loads(self.path.read_text("utf-8"))
            entries = data.get(self.KEY) if isinstance(data, dict) else None
            if not isinstance(entries, list):
                raise ValueError(f'expected {{"{self.KEY}": [...]}}')
        except (OSError, ValueError) as e:
            log.warning("can't read %s: %s (keeping the previous %s)", self.path, e, self.WHAT)
            return
        good = []
        for e in entries:
            clean = self._clean(e) if isinstance(e, dict) else None
            if clean:
                good.append(clean)
            else:
                log.warning("%s: %r isn't valid; ignored", self.path.name, e)
        self.entries = good
        log.info("%s: %d entr%s", self.WHAT, len(good), "y" if len(good) == 1 else "ies")

    def _save(self):
        if not self.path:
            return
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            tmp.write_text(json.dumps({self.KEY: self.entries}, indent=2) + "\n", "utf-8")
            tmp.replace(self.path)
            self._stamp = self._file_stamp()
        except OSError as e:
            log.warning("can't save %s to %s: %s (they apply until the master restarts)", self.WHAT, self.path, e)

    def _put(self, match, entry=None) -> bool:
        """Replace the entries `match` accepts with `entry` (or just remove them)."""
        before = len(self.entries)
        self.entries = [e for e in self.entries if not match(e)] + ([entry] if entry else [])
        changed = entry is not None or len(self.entries) != before
        if changed:
            self._save()
        return changed


class Bans(_ListFile):
    """IP bans (bans.json, next to the moderation file):

        {"bans": [{"ip": "198.51.100.20", "reason": "griefing", "name": "Someone",
                   "by": "192.168.1.246", "at": "2026-12-13 02:10"}]}
    """

    KEY, WHAT = "bans", "bans"

    def _clean(self, b):
        try:
            ipaddress.ip_network(str(b["ip"]).strip(), strict=False)
        except (KeyError, ValueError):
            return None
        return {k: str(v)[:200] for k, v in b.items() if k in ("ip", "reason", "name", "by", "at")}

    def find(self, ip):
        return P.find_ban(ip, self.entries)

    def add(self, spec: str, reason: str, by: str, name: str = "") -> dict:
        """Ban an address or range; banning it again replaces its message."""
        spec = str(ipaddress.ip_network(spec.strip(), strict=False))
        if spec.endswith("/32") or spec.endswith("/128"):
            spec = spec.rsplit("/", 1)[0]
        entry = {"ip": spec, "reason": reason.strip()[:200], "name": name.strip()[:32], "by": by,
                 "at": time.strftime("%Y-%m-%d %H:%M")}
        self._put(lambda b: b["ip"] == spec, entry)
        return entry

    def remove(self, spec: str) -> bool:
        return self._put(lambda b: b["ip"] == spec.strip())


class NameColors(_ListFile):
    """Custom name colors set by admins (name_colors.json, next to the moderation file):

        {"name_colors": [{"name": "Rednd", "color": "#FF4040"}, {"name": "Sky", "color": "rainbow"}]}

    Matched like reserved names: case, spaces and symbols are ignored.
    """

    KEY, WHAT = "name_colors", "name colors"

    def _clean(self, e):
        name, color = str(e.get("name", "")).strip()[:32], P.clean_color(e.get("color"))
        return {"name": name, "color": color} if P.name_key(name) and color else None

    def set(self, name: str, color: str) -> dict:
        key = P.name_key(name)
        entry = {"name": name.strip()[:32], "color": P.clean_color(color)}
        self._put(lambda e: P.name_key(e["name"]) == key, entry)
        return entry

    def remove(self, name: str) -> bool:
        key = P.name_key(name)
        return self._put(lambda e: P.name_key(e["name"]) == key)


class MasterState:
    def __init__(self, relay_enabled=True, public_udp_port=None, udp_port=P.MASTER_UDP_PORT, public_ip=None,
                 moderation=None):
        self.lock = threading.Lock()
        self.mod = Moderation(moderation)
        self.bans = Bans(Path(moderation).with_name("bans.json") if moderation else None)
        self.colors = NameColors(Path(moderation).with_name("name_colors.json") if moderation else None)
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
            ban = self.bans.find(ip)
            if ban and not self.mod.is_admin(ip):
                return 403, {"error": P.ban_message(ban)}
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
                "roster": [],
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
            if isinstance(body.get("roster"), list):
                srv["roster"] = self._roster(srv, body["roster"][:200])
            kick = [{"s": p["s"], "reason": P.ban_message(ban)} for p in srv["roster"]
                    if p["ip"] and (ban := self.bans.find(p["ip"])) and not self.mod.is_admin(p["ip"])]
        return 200, {"ok": True, "blocked_names": self.mod.blocked,
                     "banned": [{"ip": b["ip"], "reason": b.get("reason", "")} for b in self.bans.entries],
                     "kick": kick, "name_colors": self.colors.entries}

    def _roster(self, srv, roster) -> list[dict]:
        """The host's players, each with the address the master would ban: for P2P and relay
        players the master's own view of them; otherwise the address the host reports."""
        out = []
        for p in roster:
            if not isinstance(p, dict):
                continue
            s = str(p.get("s", ""))[:16]
            try:
                sess = self.sessions.get(bytes.fromhex(s))
            except ValueError:
                sess = None
            ip = sess["client_ep"][0] if sess else _clip(p.get("ip"), 64)
            if ip and not sess and is_lan(ip) and not is_lan(srv["public_ip"]):
                ip = ""                 # a player on the host's own LAN: no address the master can ban
            out.append({"s": s, "name": _clip(p.get("name"), 32), "ip": ip,
                        "via": "relay" if sess and sess["relay"] else "p2p" if sess else _clip(p.get("via"), 8)})
        return out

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

    # ---------- admin
    def admin_view(self, ip) -> tuple[int, dict]:
        if not self.mod.is_admin(ip):
            return 403, {"error": "not an admin on this master"}
        with self.lock:
            servers = [{"id": s["id"], "name": s["name"], "host_name": s["host_name"], "host_ip": s["public_ip"],
                        "players": [dict(p) for p in s["roster"]]} for s in self.servers.values()]
        return 200, {"servers": servers, "bans": list(self.bans.entries), "name_colors": list(self.colors.entries),
                     "you": ip}

    def ban(self, body: dict, ip) -> tuple[int, dict]:
        if not self.mod.is_admin(ip):
            return 403, {"error": "not an admin on this master"}
        spec = _clip(body.get("ip"), 64)
        try:
            net = ipaddress.ip_network(spec, strict=False)
        except ValueError:
            return 400, {"error": f"{spec!r} isn't an IP address or range"}
        if any(net.overlaps(a) for a in self.mod.admins if a.version == net.version):
            return 400, {"error": f"{spec} includes an admin address; remove it from admins first"}
        with self.lock:
            entry = self.bans.add(spec, _clip(body.get("reason"), 200), ip, _clip(body.get("name"), 32))
            gone = [sid for sid, s in self.servers.items() if P.ip_matches(s["public_ip"], entry["ip"])]
            for sid in gone:
                del self.servers[sid]
            for key in [k for k, s in self.sessions.items() if P.ip_matches(s["client_ep"][0], entry["ip"])]:
                del self.sessions[key]
        log.info("%s banned %s (%s); removed %d server(s)", ip, entry["ip"], entry["reason"] or "no reason", len(gone))
        return 200, {"ok": True, "ban": entry, "servers_removed": len(gone)}

    def unban(self, body: dict, ip) -> tuple[int, dict]:
        if not self.mod.is_admin(ip):
            return 403, {"error": "not an admin on this master"}
        spec = _clip(body.get("ip"), 64)
        with self.lock:
            removed = self.bans.remove(spec)
        if not removed:
            return 404, {"error": f"{spec} isn't banned"}
        log.info("%s unbanned %s", ip, spec)
        return 200, {"ok": True}

    def set_color(self, body: dict, ip) -> tuple[int, dict]:
        """Give a name a color ("#RRGGBB" or "rainbow"), or take it away (color "")."""
        if not self.mod.is_admin(ip):
            return 403, {"error": "not an admin on this master"}
        name, color = _clip(body.get("name"), 32), _clip(body.get("color"), 16)
        if not P.name_key(name):
            return 400, {"error": "give a name"}
        with self.lock:
            if not color:
                if not self.colors.remove(name):
                    return 404, {"error": f"{name} has no custom color"}
                log.info("%s removed the color of %s", ip, name)
                return 200, {"ok": True}
            if not P.clean_color(color):
                return 400, {"error": f"{color!r} isn't a color: use #RRGGBB or rainbow"}
            entry = self.colors.set(name, color)
        log.info("%s set the color of %s to %s", ip, entry["name"], entry["color"])
        return 200, {"ok": True, "name_color": entry}

    def banned(self, ip):
        """The ban covering this viewer, unless they're an admin."""
        ban = self.bans.find(ip)
        return ban if ban and not self.mod.is_admin(ip) else None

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
        self.bans.reload()
        self.colors.reload()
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
        if path.startswith("/api/servers") and (ban := self.state.banned(self.client_ip())):
            return self._send(403, {"error": P.ban_message(ban)})
        if path == "/api/admin":
            return self._send(*self.state.admin_view(self.client_ip()))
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
        if path == "/api/admin/ban":
            return self._send(*self.state.ban(body, self.client_ip()))
        if path == "/api/admin/unban":
            return self._send(*self.state.unban(body, self.client_ip()))
        if path == "/api/admin/color":
            return self._send(*self.state.set_color(body, self.client_ip()))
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
            ban = st.banned(addr[0])
            if ban:
                return self.send({"t": "error", "msg": P.ban_message(ban)}, addr)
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
