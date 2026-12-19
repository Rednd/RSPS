"""Companion chat/names: Studio plugin builder + installer, and the host's local API.

Studio's local servers never deliver TextChatService messages and always name
players Player1, Player2, ... The companion fixes both:

* rsps/companion/server.luau  - server Script: relays chat, applies names, /nick
* rsps/companion/client.luau  - LocalScript: hooks the chat bar, displays relayed chat
* rsps/companion/voice_button.luau - LocalScript: on-screen mic mute button (voice chat)
* rsps/companion/plugin.luau  - Studio plugin: on RSPS-hosted servers only, injects the
  two scripts at runtime and fetches each player's RSPS display name from the host

The host serves a tiny HTTP API on localhost:<companion_port> that the plugin uses
to recognise an RSPS-hosted server, claim player names and mirror chat to the log.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from xml.sax.saxutils import escape

from .. import protocol as P

HERE = Path(__file__).resolve().parent
PLUGIN_FILE = "RSPSCompanion.rbxmx"
LEGACY_PLUGIN_FILES = ("RSPCompanion.rbxmx",)  # from before the rename to RSPS
COMPANION_PORT = 53643


def save_number(hex_id: str) -> str:
    """A 16-digit decimal for an id, to put in DataStore keys in place of a Studio test
    player's UserId: short (keys are limited to 50 characters), and still a number for games
    that tonumber() their keys. 52 bits, so Luau numbers hold it exactly."""
    return str(int(hex_id[:13], 16) + 10 ** 15)


def _src(name: str) -> str:
    return (HERE / name).read_text("utf-8")


def _script_item(cls: str, name: str, source: str, ref: str, children: str = "") -> str:
    if "]]>" in source:
        raise ValueError("Luau source must not contain ']]>'")
    return (f'<Item class="{cls}" referent="{ref}"><Properties><string name="Name">{name}</string>'
            f'<ProtectedString name="Source"><![CDATA[{source}]]></ProtectedString></Properties>'
            f'{children}</Item>')


def _string_value(name: str, value: str, ref: str) -> str:
    return (f'<Item class="StringValue" referent="{ref}"><Properties><string name="Name">{name}</string>'
            f'<string name="Value">{escape(value)}</string></Properties></Item>')


def build_plugin(port: int = COMPANION_PORT) -> str:
    plugin_src = _src("plugin.luau").replace("{{PORT}}", str(int(port)))
    children = (_string_value("ServerSource", _src("server.luau"), "RBX1")
                + _string_value("ClientSource", _src("client.luau"), "RBX2")
                + _string_value("VoiceButtonSource", _src("voice_button.luau"), "RBX3")
                + _string_value("DataStoreSource", _src("datastore.luau"), "RBX4"))
    return ('<roblox version="4">' + _script_item("Script", "RSPSCompanionPlugin", plugin_src, "RBX0", children)
            + "</roblox>\n")


def build_model() -> str:
    """Model to add to a place by hand: put it in ServerScriptService."""
    client = _script_item("LocalScript", "RSPSCompanionClient", _src("client.luau"), "RBX1")
    return ('<roblox version="4">' + _script_item("Script", "RSPSCompanionServer", _src("server.luau"), "RBX0", client)
            + "</roblox>\n")


def plugin_dirs() -> list[Path]:
    """Studio's local plugin folders on this machine (existing Roblox installs only)."""
    from ..studio import roblox_data_dirs
    # on macOS Studio reads plugins from ~/Documents/Roblox only, not Application Support
    return [d / "Plugins" for d in roblox_data_dirs() if "Application Support" not in d.parts]


def install(port: int = COMPANION_PORT) -> list[tuple[Path, bool]]:
    """Write the plugin into every plugin folder. Returns (path, changed) pairs."""
    data = build_plugin(port)
    done = []
    for d in plugin_dirs():
        d.mkdir(parents=True, exist_ok=True)
        for legacy in LEGACY_PLUGIN_FILES:
            (d / legacy).unlink(missing_ok=True)
        f = d / PLUGIN_FILE
        changed = not f.exists() or f.read_text("utf-8", errors="replace") != data
        if changed:
            f.write_text(data, "utf-8")
        done.append((f, changed))
    return done


def uninstall() -> list[Path]:
    removed = []
    for d in plugin_dirs():
        for name in (PLUGIN_FILE,) + LEGACY_PLUGIN_FILES:
            f = d / name
            if f.exists():
                f.unlink()
                removed.append(f)
    return removed


# --------------------------------------------------------------------------- host API

class CompanionAPI:
    """Minimal HTTP/1.0 server on localhost (127.0.0.1, and ::1 where there's IPv6) for the
    Studio plugin, which asks for localhost: Studio refuses requests to 127.0.0.1 itself."""

    def __init__(self, tunnel, studio_port: int, companion: bool, log, port: int = COMPANION_PORT,
                 debug: bool = False):
        self.debug = debug
        self.tunnel = tunnel
        self.studio_port = studio_port
        self.companion = companion
        self.log = log
        self.port = port
        self.server = None
        self.plugin_seen = False
        # stopping with player data: the plugin removes everyone so the game's own leave-saves
        # run, and says so (shutdown_ack); last_save is when the game last wrote player data
        self.shutdown = False
        self.shutdown_ack = 0.0
        self.last_save = 0.0

    async def start(self):
        # localhost can resolve to ::1 first (Windows does), so answer there too when we can
        try:
            self.server = await asyncio.start_server(self._handle, ["127.0.0.1", "::1"], self.port)
        except OSError:
            self.server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)

    def close(self):
        if self.server:
            self.server.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            lines = head.decode("latin-1").split("\r\n")
            method, target = lines[0].split(" ")[:2]
            length = 0
            for line in lines[1:]:
                if line.lower().startswith("content-length:"):
                    # player data values can be up to 4 MB (Roblox's limit); this is localhost only
                    length = min(int(line.split(":", 1)[1]), 6 * 1024 * 1024)
            body = await asyncio.wait_for(reader.readexactly(length), 15) if length else b""
            code, obj = self._route(method, target, body)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError, IndexError):
            code, obj = 400, {"error": "bad request"}
        data = json.dumps(obj).encode()
        writer.write(f"HTTP/1.0 {code} OK\r\nContent-Type: application/json\r\n"
                     f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data)
        try:
            await writer.drain()
        finally:
            writer.close()

    def _save_ids(self, token):
        """The number a player's saves are filed under in DataStore keys: from their player id
        ("save"), or for players whose launcher has none, from this visit ("guest")."""
        if not token:
            return {"save": None, "guest": None}
        pid = self.tunnel.player_id(token)
        return {"save": save_number(pid) if pid else None, "guest": save_number(str(token))}

    def _route(self, method, target, body):
        url = urlparse(target)
        if url.path == "/rsps/hello":
            return 200, {"rsps": 1, "studio_port": self.studio_port, "companion": self.companion,
                         "debug": self.debug, "voice": bool(getattr(self.tunnel, "voice", False)),
                         # studs at which voice is silent, so the game can hide icons beyond it
                         "voice_range": float(getattr(self.tunnel, "voice_range", 0) or 0),
                         "saves": getattr(self.tunnel, "saves", None) is not None}
        if url.path == "/rsps/claim":
            player = parse_qs(url.query).get("player", ["?"])[0][:32]
            name, token = self.tunnel.claim() or (None, None)
            self.log(f"{player} is {name}" if name else f"{player} joined without an RSPS name (use /nick)")
            # player data: who this is across visits (None until their launcher says, or never
            # for launchers without player data; then "guest", for this visit only)
            return 200, {"name": name, "token": token, **self._save_ids(token)}
        if url.path == "/rsps/player_id":
            return 200, self._save_ids(parse_qs(url.query).get("token", [""])[0][:64])
        if url.path == "/rsps/datastore" and method == "POST":
            saves = getattr(self.tunnel, "saves", None)
            if saves is None:
                return 200, {"error": "player data is off on this server"}
            try:
                req = json.loads(body or b"{}")
            except ValueError:
                req = None
            if not isinstance(req, dict):
                return 400, {"error": "bad request"}
            result = saves.handle(req)
            if self.debug:     # --studio-output: show the game's DataStore traffic too
                self.log(f"player data: {req.get('op')} {req.get('store')}/{req.get('key')}"
                         + (f" -> {result['error']}" if "error" in result else ""))
            if req.get("op") in ("set", "increment", "remove"):
                self.last_save = time.time()
            try:
                saves.flush()
            except OSError as e:
                self.log(f"player data: couldn't save ({e})")
            return 200, result
        if url.path == "/rsps/positions" and method == "POST":
            try:
                ev = json.loads(body or b"{}")
            except ValueError:
                ev = {}
            if isinstance(ev.get("p"), dict):
                self.tunnel.update_positions(ev["p"])
            # everyone in the game (with or without a character): voice reaches only them
            if isinstance(ev.get("present"), list) and hasattr(self.tunnel, "update_present"):
                self.tunnel.update_present(str(t)[:64] for t in ev["present"][:200])
            # polled 4 times a second: each voice player's mic state and level, for their mic button
            return 200, {"ok": True, "voice": self.tunnel.voice_states(), "mic": self.tunnel.mic_levels(),
                         "settings": self.tunnel.voice_settings()}
        if url.path == "/rsps/colors":
            # custom name colors from the master's admins, by name as moderation compares names
            return 200, {"colors": [[P.name_key(c.get("name", "")), c.get("color", "")]
                                    for c in self.tunnel.name_colors if isinstance(c, dict)]}
        if url.path == "/rsps/name_ok":
            q = parse_qs(url.query)
            return 200, {"ok": self.tunnel.name_allowed(q.get("token", [""])[0], q.get("name", [""])[0][:64])}
        if url.path == "/rsps/departed":
            reply = {"tokens": self.tunnel.take_departed()}
            if self.shutdown:
                reply["shutdown"] = True    # remove everyone, so the game saves their progress
            return 200, reply
        if url.path == "/rsps/mute" and method == "POST":
            try:
                ev = json.loads(body or b"{}")
            except ValueError:
                ev = {}
            muted = self.tunnel.toggle_mute(str(ev.get("token", ""))[:64])
            return 200, {"muted": muted}
        if url.path == "/rsps/voice_block" and method == "POST":
            # clicking a player's head icon: {token, target, blocked}; mutes them for this player only
            try:
                ev = json.loads(body or b"{}")
            except ValueError:
                ev = {}
            if not isinstance(ev, dict) or not isinstance(ev.get("blocked"), bool):
                return 400, {"error": "bad request"}
            return 200, {"blocked": self.tunnel.block_voice(str(ev.get("token", ""))[:64],
                                                            str(ev.get("target", ""))[:64], ev["blocked"])}
        if url.path == "/rsps/voice_settings" and method == "POST":
            # the in-game voice panel: {token, sens?, vol?, gain?}
            try:
                ev = json.loads(body or b"{}")
            except ValueError:
                ev = {}
            if not isinstance(ev, dict):
                ev = {}
            wanted = {k: ev[k] for k in ("sens", "vol", "gain") if k in ev}
            return 200, {"settings": self.tunnel.set_voice_settings(str(ev.get("token", ""))[:64], wanted)}
        if url.path == "/rsps/log" and method == "POST":
            try:
                ev = json.loads(body or b"{}")
            except ValueError:
                ev = {}
            if ev.get("event") == "shutdown":
                self.shutdown_ack = time.time()
            elif ev.get("event") == "plugin_ready":
                self.plugin_seen = True
                self.log("RSPS plugin active in the Studio server"
                         + (" (companion chat/names injected)" if ev.get("companion") else ""))
            elif "output" in ev and isinstance(ev.get("text"), str):
                kind = str(ev.get("kind", ""))
                tag = {"MessageWarning": " warning", "MessageError": " ERROR"}.get(kind, "")
                self.log(f"[{str(ev['output'])[:32]}{tag}] {ev['text'][:500]}")
            elif isinstance(ev.get("text"), str):
                self.log(f"chat <{str(ev.get('name'))[:32]}> {ev['text'][:200]}")
            return 200, {"ok": True}
        return 404, {"error": "not found"}
