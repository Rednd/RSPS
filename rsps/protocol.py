"""Wire protocol shared by the master server, host tunnel and client tunnel.

All tunnel traffic is UDP. Two kinds of datagrams exist:

* Master control:  b"M" + JSON           (client/host <-> master)
* Peer frames:     type(1) + session(8) + payload
      H  hello      client -> host   payload: JSON {auth, name, version}
      A  accept     host   -> client payload: JSON {motd}
      X  reject     either           payload: JSON {reason}
      D  data       either           payload: raw Studio (RakNet) datagram
      K  keepalive  either           payload: empty
      P  punch      either           payload: empty (NAT hole punching probe)

Peer frames travel either directly between the two launchers (direct tunnel /
P2P) or through the master's relay, which forwards frames by session id.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import socket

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
