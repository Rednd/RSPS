"""LAN discovery: hosts broadcast a small JSON beacon, clients listen for it."""

from __future__ import annotations

import asyncio
import json
import socket
import time

from . import __version__
from . import protocol as P

BEACON_INTERVAL = 3.0


async def broadcast_loop(info: dict, port: int = P.LAN_PORT, log=print):
    """Periodically broadcast `info` (a dict, read fresh each time) on the LAN."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.setblocking(False)
    try:
        while True:
            beacon = json.dumps({"rsps": P.PROTOCOL_VERSION, "version": __version__, **info}).encode()
            for dest in ("255.255.255.255", "<broadcast>"):
                try:
                    sock.sendto(beacon, (dest, port))
                    break
                except OSError:
                    continue
            await asyncio.sleep(BEACON_INTERVAL)
    finally:
        sock.close()


def scan(timeout: float = 3.5, port: int = P.LAN_PORT) -> list[dict]:
    """Listen for host beacons for `timeout` seconds (blocking)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    found: dict[tuple, dict] = {}
    try:
        sock.bind(("", port))
    except OSError as e:
        sock.close()
        raise OSError(f"cannot listen on LAN discovery port {port}: {e}")
    end = time.time() + timeout
    try:
        while (remaining := end - time.time()) > 0:
            sock.settimeout(remaining)
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                break
            try:
                info = json.loads(data)
            except ValueError:
                continue
            if not isinstance(info, dict) or info.get("rsps") != P.PROTOCOL_VERSION:
                continue
            info["address"] = addr[0]
            found[(addr[0], info.get("tunnel_port"))] = info
    finally:
        sock.close()
    return list(found.values())
