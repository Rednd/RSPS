"""Wire protocol shared by the master server, host tunnel and client tunnel.

All tunnel traffic is UDP. Two kinds of datagrams exist:

* Master control:  b"M" + JSON           (client/host <-> master)
* Peer frames:     type(1) + session(8) + payload
      H  hello      client -> host   payload: JSON {auth, name, admin?}
      A  accept     host   -> client payload: JSON {motd}
      X  reject     either           payload: JSON {reason}
      D  data       either           payload: raw Studio (RakNet) datagram
      K  keepalive  either           payload: empty
      P  punch      either           payload: empty (NAT hole punching probe)

Peer frames travel either directly between the two launchers (direct tunnel /
P2P) or through the master's relay, which forwards frames by session id.

Moderation: the master sends hosts its blocked names (in register and heartbeat
responses), and gives players on its admin list a ticket for one session:
{exp, mac}, an HMAC of the session keyed with the host's master secret. A host
that verifies the ticket skips its password, blocked-name and server-full checks.
"""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import ipaddress
import json
import socket
import time

PROTOCOL_VERSION = 1

# Default ports
STUDIO_PORT = 53640        # Roblox Studio local server (RakNet, UDP)
TUNNEL_PORT = 53641        # host launcher tunnel socket (UDP)
LAN_PORT = 53642           # LAN discovery broadcast (UDP)
CLIENT_LOCAL_PORT = 53650  # client launcher's local port that Studio connects to
MASTER_HTTP_PORT = 8780
MASTER_UDP_PORT = 8781

SESSION_LEN = 8
HEADER_LEN = 1 + SESSION_LEN

T_MASTER = b"M"
T_HELLO = b"H"
T_ACCEPT = b"A"
T_REJECT = b"X"
T_DATA = b"D"
T_KEEPALIVE = b"K"
T_PUNCH = b"P"
T_VOICE = b"V"   # voice chat audio (rsps/voice.py)
PEER_TYPES = {T_HELLO, T_ACCEPT, T_REJECT, T_DATA, T_KEEPALIVE, T_PUNCH, T_VOICE}

HOST_HELLO_INTERVAL = 10.0     # host -> master UDP registration refresh
HEARTBEAT_INTERVAL = 15.0      # host -> master HTTP heartbeat
SERVER_TTL = 45.0              # master drops servers without heartbeat
KEEPALIVE_INTERVAL = 5.0
SESSION_IDLE_TIMEOUT = 60.0


def frame(ftype: bytes, session: bytes, payload: bytes = b"") -> bytes:
    return ftype + session + payload


def parse_frame(data: bytes):
    """Return (type, session, payload) or None if this isn't a peer frame."""
    if len(data) < HEADER_LEN:
        return None
    ftype = data[:1]
    if ftype not in PEER_TYPES:
        return None
    return ftype, data[1:HEADER_LEN], data[HEADER_LEN:]


def jframe(ftype: bytes, session: bytes, obj: dict) -> bytes:
    return frame(ftype, session, json.dumps(obj, separators=(",", ":")).encode())


def jpayload(payload: bytes) -> dict:
    try:
        obj = json.loads(payload.decode("utf-8")) if payload else {}
        return obj if isinstance(obj, dict) else {}
    except (ValueError, UnicodeDecodeError):
        return {}


def master_msg(obj: dict) -> bytes:
    return T_MASTER + json.dumps(obj, separators=(",", ":")).encode()


def parse_master(data: bytes):
    if not data.startswith(T_MASTER):
        return None
    try:
        obj = json.loads(data[1:].decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def auth_token(password: str, session: bytes) -> str:
    """Proof of password knowledge bound to this session (password never sent)."""
    return hmac.new(password.encode("utf-8"), session, hashlib.sha256).hexdigest()


def check_auth(password: str, session: bytes, token) -> bool:
    if not password:
        return True
    if not isinstance(token, str):
        return False
    return hmac.compare_digest(auth_token(password, session), token)


def admin_mac(secret: str, session_hex: str, exp: int) -> str:
    msg = f"rsps-admin|{session_hex}|{exp}".encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def admin_ticket(secret: str, session_hex: str, lifetime=3600) -> dict:
    """Master: an admin ticket for one session on the server with this secret."""
    exp = int(time.time() + lifetime)
    return {"exp": exp, "mac": admin_mac(secret, session_hex, exp)}


def check_admin_ticket(secret, session: bytes, ticket) -> bool:
    """Host: did the master issue this ticket for this session on this server?"""
    if not secret or not isinstance(ticket, dict):
        return False
    exp, mac = ticket.get("exp"), ticket.get("mac")
    if not isinstance(exp, int) or not isinstance(mac, str) or exp < time.time():
        return False
    return hmac.compare_digest(admin_mac(secret, session.hex(), exp), mac)


def name_key(name: str) -> str:
    """A name as moderation compares it: case, spaces and symbols ignored (* kept for patterns)."""
    return "".join(c for c in str(name).casefold() if c.isalnum() or c == "*")


def name_blocked(name: str, patterns) -> bool:
    """True if `name` matches a blocked-name pattern (patterns in name_key form)."""
    key = name_key(name).replace("*", "")
    return bool(key) and any(fnmatch.fnmatchcase(key, p) for p in patterns if isinstance(p, str) and p)


def ip_matches(ip, spec) -> bool:
    """Is address `ip` the address, or inside the range (CIDR), `spec`?"""
    try:
        a = ipaddress.ip_address(str(ip).split("%")[0])
        n = ipaddress.ip_network(str(spec).strip(), strict=False)
    except ValueError:
        return False
    return a.version == n.version and a in n


def find_ban(ip, bans):
    """The first ban (a dict with "ip" and "reason") covering `ip`, or None."""
    return next((b for b in bans if isinstance(b, dict) and ip_matches(ip, b.get("ip"))), None)


def ban_message(ban) -> str:
    reason = str((ban or {}).get("reason") or "").strip()
    return "banned from this master server" + (f": {reason}" if reason else "")


def clean_color(value) -> str:
    """A name color as "#RRGGBB" (upper case) or "rainbow", or "" if it isn't one."""
    v = str(value or "").strip()
    if v.lower() == "rainbow":
        return "rainbow"
    if len(v) == 6 and not v.startswith("#"):
        v = "#" + v
    if len(v) == 4 and v.startswith("#"):          # #RGB shorthand
        v = "#" + "".join(c * 2 for c in v[1:])
    if len(v) == 7 and v.startswith("#") and all(c in "0123456789abcdefABCDEF" for c in v[1:]):
        return v.upper()
    return ""


def player_id(player_key: str, save_id: str) -> str:
    """A player's id on one host, for player data: derived from the player's secret key
    and that host's save id, so a host can't use it to pose as the player elsewhere."""
    return hmac.new(str(player_key).encode(), b"rsps-player|" + str(save_id).encode(),
                    hashlib.sha256).hexdigest()[:32]


def clean_player_id(value) -> str | None:
    v = str(value or "")
    return v if len(v) == 32 and all(c in "0123456789abcdef" for c in v) else None


def is_home_lan(ip) -> bool:
    """A private-network address (192.168.x, 10.x, 172.16-31.x, fe80::). Not loopback, and not
    CGNAT (100.64.0.0/10), which is shared with strangers on the same ISP."""
    try:
        a = ipaddress.ip_address(str(ip).split("%")[0])
    except ValueError:
        return False
    if a.version == 4 and a in ipaddress.ip_network("100.64.0.0/10"):
        return False
    return (a.is_private or a.is_link_local) and not a.is_loopback


def local_ips() -> list[str]:
    """Best-effort list of this machine's non-loopback IPv4 addresses."""
    ips: list[str] = []
    try:  # primary outbound interface; connect() on UDP sends nothing
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return [ip for ip in ips if not ip.startswith("127.")]


def to_ep(value):
    """Convert a JSON [ip, port] pair into a socket address tuple, or None."""
    if (isinstance(value, (list, tuple)) and len(value) == 2
            and isinstance(value[0], str) and isinstance(value[1], int)
            and 0 < value[1] < 65536):
        return (value[0], value[1])
    return None
