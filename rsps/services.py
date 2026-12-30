"""High-level host / join flows used by both the CLI and the GUI."""

from __future__ import annotations

import asyncio
import json
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from . import companion
from . import config as C
from . import lan
from . import protocol as P
from . import studio
from .tunnel import ClientTunnel, HostTunnel, TunnelError, resolve_udp


# --------------------------------------------------------------------------- master API

class MasterError(Exception):
    pass


def _http(method: str, url: str, body: dict | None = None, timeout=8.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "rsps"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw or b"{}")
            except ValueError:
                raise MasterError(_not_json(url, r.status, r.headers.get("Content-Type"), raw)) from None
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw or b"{}")
        except ValueError:
            return e.code, {"error": _not_json(url, e.code, e.headers.get("Content-Type"), raw)}
    except (urllib.error.URLError, OSError) as e:
        raise MasterError(f"cannot reach master {url}: {e}")


def _not_json(url, status, ctype, raw: bytes) -> str:
    """Explain a response that isn't the master's JSON (usually a proxy or default web page)."""
    snippet = " ".join(raw[:120].decode("utf-8", "replace").split())
    hint = ""
    if url.startswith("http://"):
        hint = " If the master is served over HTTPS, set the master URL to https://..."
    return (f"{url} answered with HTTP {status} ({ctype or 'no content type'}), not the RSPS master API: "
            f"{snippet!r}. Check the master URL, or the web server/proxy in front of the master.{hint}")


class MasterAPI:
    def __init__(self, url: str):
        self.url = url.rstrip("/")
        if "://" not in self.url:
            self.url = "http://" + self.url
        self.host = urlparse(self.url).hostname

    def list(self) -> list[dict]:
        code, data = _http("GET", f"{self.url}/api/servers")
        if code != 200:
            raise MasterError(data.get("error", f"HTTP {code}"))
        return data.get("servers", [])

    def get(self, sid: str) -> dict:
        code, data = _http("GET", f"{self.url}/api/servers/{sid}")
        if code != 200:
            raise MasterError(f"server {sid!r} not found on master")
        return data

    def health(self) -> dict:
        code, data = _http("GET", f"{self.url}/api/health")
        if code != 200:
            raise MasterError(f"HTTP {code}")
        return data

    def register(self, info: dict) -> dict:
        code, data = _http("POST", f"{self.url}/api/servers", info)
        if code != 200:
            raise MasterError(data.get("error", f"HTTP {code}"))
        return data

    def heartbeat(self, sid, secret, players, roster=None) -> dict | None:
        """The master's answer, or None if it forgot this server."""
        body = {"secret": secret, "players": players, "roster": roster or []}
        code, data = _http("POST", f"{self.url}/api/servers/{sid}/heartbeat", body)
        return data if code == 200 else None

    # admins only (the master checks the address asking)
    def admin_view(self) -> dict:
        code, data = _http("GET", f"{self.url}/api/admin")
        if code != 200:
            raise MasterError(data.get("error", f"HTTP {code}"))
        return data

    def ban(self, ip, reason="", name="") -> dict:
        code, data = _http("POST", f"{self.url}/api/admin/ban", {"ip": ip, "reason": reason, "name": name})
        if code != 200:
            raise MasterError(data.get("error", f"HTTP {code}"))
        return data

    def set_color(self, name, color):
        """Give a name a color ("#RRGGBB" or "rainbow"); an empty color removes it."""
        code, data = _http("POST", f"{self.url}/api/admin/color", {"name": name, "color": color})
        if code != 200:
            raise MasterError(data.get("error", f"HTTP {code}"))

    def unban(self, ip):
        code, data = _http("POST", f"{self.url}/api/admin/unban", {"ip": ip})
        if code != 200:
            raise MasterError(data.get("error", f"HTTP {code}"))

    def admin_ticket(self, sid, session_hex) -> dict | None:
        """A ticket past the server's password and checks, if this master lists us as an admin."""
        try:
            code, data = _http("POST", f"{self.url}/api/servers/{sid}/admin", {"session": session_hex})
        except MasterError:
            return None
        return data if code == 200 else None

    def unregister(self, sid, secret):
        try:
            _http("POST", f"{self.url}/api/servers/{sid}/unregister", {"secret": secret}, timeout=4)
        except MasterError:
            pass


# --------------------------------------------------------------------------- hosting

@dataclass
class HostOptions:
    place: str | None                 # .rbxl/.rbxlx; None = don't launch Studio (already running)
    name: str = "My server"
    description: str = ""
    password: str = ""
    max_players: int = 8
    studio_port: int = P.STUDIO_PORT
    tunnel_port: int = P.TUNNEL_PORT
    use_master: bool = True
    master_url: str = ""
    use_lan: bool = True
    allow_p2p: bool = True
    allow_relay: bool = True
    port_forwarded: bool = False      # host forwarded the UDP tunnel port; advertise tunnel joins
    advertise_ip: str = ""            # override public address shown to clients
    motd: str = ""
    companion: bool = True            # RSPS Studio plugin: chat relay + player names
    studio_output: bool = False       # mirror Studio server/client Output into the host log
    voice: bool = True                # forward players' voice chat (experimental)
    voice_range: float = 80.0         # studs; voice fades out completely at this distance
    save_data: bool = True            # keep players' DataStore saves on this PC (needs the companion)


async def run_host(opts: HostOptions, cfg: dict, log=print, stop_event: asyncio.Event | None = None):
    stop_event = stop_event or asyncio.Event()
    proc = None
    tunnel = HostTunnel(opts.studio_port, opts.tunnel_port, opts.password, max_sessions=max(opts.max_players, 1),
                        log=log, motd=opts.motd, voice=opts.voice,
                        voice_near=min(15.0, opts.voice_range / 2), voice_range=opts.voice_range)
    tasks: list[asyncio.Task] = []
    reg = None
    api = MasterAPI(opts.master_url or cfg["master_url"]) if opts.use_master else None
    place_name = Path(opts.place).stem if opts.place else "external"

    api_server = None
    try:
        cport = cfg["companion_port"]
        if opts.companion:
            tunnel.companion = True
            installed = companion.install(cport)
            for path, changed in installed:
                if changed:
                    log(f"installed RSPS Studio plugin: {path}")
            if not installed:
                log("companion: no Studio plugin folder found; chat/names need the companion added to the place")
        api_server = companion.CompanionAPI(tunnel, opts.studio_port, opts.companion, log, cport,
                                            debug=opts.studio_output)
        try:
            await api_server.start()
        except OSError as e:
            log(f"companion API unavailable on 127.0.0.1:{cport} ({e}); names won't be applied")
            api_server = None
        if opts.place:
            install = studio.detect(cfg)
            cmd = studio.build_server_cmd(install, cfg, opts.place, opts.studio_port)
            transform = _player_data_setup(opts, cfg, tunnel, log) if opts.save_data and opts.companion else None
            staged = studio.stage_server_place(opts.place, transform)
            if staged:
                log(f"loaded {Path(opts.place).name} as Studio's server place ({len(staged)} location"
                    f"{'s' if len(staged) != 1 else ''})")
            else:
                log("warning: no Studio Roblox folder found; the server may load the last place "
                    "you play-tested in Studio instead of the one you chose")
            log("starting Studio server: " + " ".join(cmd))
            logf = C.config_dir() / "studio-server.log"
            logf.parent.mkdir(parents=True, exist_ok=True)
            started = time.time()
            proc = await _start_studio_server(cmd, logf, opts.studio_port, log, stop_event)
            if proc is None:
                return
        else:
            log(f"not launching Studio; expecting a Studio server on 127.0.0.1:{opts.studio_port}")

        await tunnel.start()

        modes = []
        if opts.port_forwarded:
            modes += ["tunnel", "direct"]
        if opts.allow_p2p:
            modes.append("p2p")
        if opts.allow_relay:
            modes.append("relay")

        info_ref = {}
        if opts.use_lan:
            info_ref = {"name": opts.name, "place": place_name, "password": bool(opts.password),
                        "studio_port": opts.studio_port, "tunnel_port": opts.tunnel_port,
                        "max_players": opts.max_players, "host_name": cfg["player_name"]}
            tasks.append(asyncio.create_task(lan.broadcast_loop(info_ref, cfg["lan_port"])))
            log(f"broadcasting on LAN (UDP {cfg['lan_port']})")

        async def register():
            info = {"name": opts.name, "description": opts.description, "place": place_name,
                    "host_name": cfg["player_name"], "max_players": opts.max_players,
                    "password": bool(opts.password), "modes": modes, "studio_port": opts.studio_port,
                    "tunnel_port": opts.tunnel_port, "advertise_ip": opts.advertise_ip}
            r = await asyncio.to_thread(api.register, info)
            master_ep = await asyncio.to_thread(resolve_udp, api.host, int(r["udp_port"]))
            tunnel.set_master(master_ep, r["id"], r["secret"])
            tunnel.blocked_names = r.get("blocked_names") or []
            # LAN players look this id up on the master, so its admins can join from the LAN list too
            info_ref["server_id"] = r["id"]
            log(f"advertised on master as id {r['id']} (public IP {r['your_ip']}); "
                f"players can run: rsps join {r['id']}")
            return r

        async def master_loop():
            nonlocal reg
            while True:
                try:
                    if reg is None:
                        reg = await register()
                    else:
                        hb = await asyncio.to_thread(api.heartbeat, reg["id"], reg["secret"], tunnel.player_count,
                                                     tunnel.roster())
                        if hb is None:
                            log("master forgot this server; re-registering")
                            reg = None
                            continue
                        tunnel.blocked_names = hb.get("blocked_names") or []
                        tunnel.banned = hb.get("banned") or []
                        tunnel.name_colors = hb.get("name_colors") or []
                        for k in hb.get("kick") or []:
                            tunnel.kick(k.get("s"), k.get("reason") or "banned from this master server")
                except MasterError as e:
                    log(f"master: {e} (retrying)")
                    reg = None
                await asyncio.sleep(P.HEARTBEAT_INTERVAL)

        if api:
            tasks.append(asyncio.create_task(master_loop()))

        log("hosting. Press Ctrl+C (or Stop) to shut down.")

        async def plugin_watchdog():
            await asyncio.sleep(30)
            if api_server and not api_server.plugin_seen:
                log("warning: the RSPS Studio plugin didn't check in, so chat and names won't work this session. "
                    "Restart hosting; if it keeps happening, run `rsps companion install` and check the plugin "
                    "is enabled in Studio's Plugins > Manage Plugins.")
        if opts.place and (opts.companion or opts.studio_output):
            tasks.append(asyncio.create_task(plugin_watchdog()))
        while not stop_event.is_set():
            _flush_saves(tunnel, log)
            if proc and not proc.alive():
                log("Studio server closed; shutting down")
                for line in studio.studio_log_summary(started):
                    log("studio log: " + line)
                break
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
    finally:
        for t in tasks:
            t.cancel()
        if api_server and tunnel.saves is not None and (proc is None or proc.alive()):
            await save_before_stop(api_server, tunnel, log)
        if api_server:
            api_server.close()
        tunnel.close()
        _flush_saves(tunnel, log, force=True)
        if tunnel.saves is not None:
            tunnel.saves.close()   # lets the next host of this place have its saves
            tunnel.saves = None
        if api and reg:
            await asyncio.to_thread(api.unregister, reg["id"], reg["secret"])
        studio.stop(proc)
        log("host stopped")


def _player_data_setup(opts: HostOptions, cfg: dict, tunnel: HostTunnel, log):
    """Player data: open this place's save file and return the place rewrite for staging,
    or None (player data off) if the save file can't be read."""
    from . import place as PL
    from . import playerdata as PD
    path = C.config_dir() / "playerdata" / PD.place_file_name(opts.place)
    try:
        saves = PD.SaveStore(path)
    except PD.StoreError as e:
        log(f"player data off: {e}")
        return None
    tunnel.saves = saves
    tunnel.save_id = cfg.get("save_id") or C.load_identity()["save_id"]

    def transform(data: bytes) -> bytes:
        try:
            new, n = PL.rewrite_place(data)
        except PL.PlaceError as e:
            log(f"player data off: {e}")
            saves.close()
            tunnel.saves = None
            tunnel.save_id = ""
            return data
        keys = saves.key_count()
        if n:
            log(f"player data: {n} script{'s use' if n != 1 else ' uses'} DataStores; saves are kept on this PC in "
                f"{path} ({keys} saved key{'s' if keys != 1 else ''} so far)")
        else:
            log("player data: this place doesn't use DataStores")
        return new
    return transform


SAVE_QUIET = 3.0       # stopping: the game is done saving once it's been quiet this long
SAVE_LIMIT = 20.0      # ... but don't wait longer than this
SAVE_NO_PLUGIN = 5.0   # ... or this, if the plugin doesn't answer


async def save_before_stop(api_server, tunnel: HostTunnel, log):
    """Before closing Studio: have the plugin remove every player, so the game's own leave-saves
    run (closing Studio outright would lose progress since its last save), and wait until the
    saves stop coming in."""
    players = sum(1 for s in tunnel.sessions.values() if s.authed)
    if not players or not api_server.plugin_seen:
        return
    log(f"saving player data: letting the game save {players} player{'s' if players != 1 else ''} before stopping...")
    api_server.shutdown = True
    start = time.time()
    while True:
        await asyncio.sleep(0.25)
        now = time.time()
        ack = api_server.shutdown_ack
        if ack and now - max(ack, api_server.last_save) >= SAVE_QUIET:
            log(f"player data saved ({now - start:.0f}s)")
            break
        if not ack and now - start >= SAVE_NO_PLUGIN:
            log("player data: the Studio plugin didn't answer; stopping without the final saves")
            break
        if now - start >= SAVE_LIMIT:
            log(f"player data: the game was still saving after {SAVE_LIMIT:.0f}s; stopping anyway")
            break
    _flush_saves(tunnel, log, force=True)


def _flush_saves(tunnel: HostTunnel, log, force=False):
    if tunnel.saves is None:
        return
    try:
        tunnel.saves.flush(force)
    except OSError as e:
        log(f"player data: couldn't save ({e})")


def udp_port_in_use(port: int) -> bool:
    """True if something (Studio's server) already holds this UDP port."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind(("0.0.0.0", port))
        return False
    except OSError:
        return True
    finally:
        s.close()


async def _start_studio_server(cmd, logf, port, log, stop_event, timeout=180.0):
    """Launch Studio and wait until its server port is open. Retries once if the
    launcher exits without Studio ever appearing (Vinegar occasionally does this
    while a previous Wine session is still shutting down)."""
    if udp_port_in_use(port):
        raise OSError(f"UDP port {port} is already in use (another Studio server running?). "
                      f"Close it or pick another --studio-port.")
    proc = studio.StudioProcess(cmd, logf, "StartServer", port)
    retried = False
    t0 = time.time()
    while time.time() - t0 < timeout:
        if stop_event.is_set():
            proc.stop()
            return None
        if udp_port_in_use(port):
            log(f"Studio server is up on UDP {port} ({time.time() - t0:.0f}s)")
            return proc
        if proc.popen.poll() is not None and not proc.seen and time.time() - proc.started > 25:
            proc.alive()  # refreshes `seen`
            if not proc.seen:
                if retried:
                    raise RuntimeError("Studio did not start (launcher exited twice without opening Studio); "
                                       "check the Vinegar/Studio logs")
                log("Studio did not start; launching it again")
                retried = True
                proc = studio.StudioProcess(cmd, logf, "StartServer", port)
                continue
        if proc.seen and not proc.alive():
            raise RuntimeError("Studio server closed before it was ready (see studio log lines above)")
        await asyncio.sleep(1)
    proc.stop()
    raise RuntimeError(f"Studio server did not open UDP {port} within {timeout:.0f}s")


# --------------------------------------------------------------------------- joining

@dataclass
class JoinTarget:
    address: str                       # host IP / hostname
    studio_port: int = P.STUDIO_PORT
    tunnel_port: int = P.TUNNEL_PORT
    server_id: str | None = None       # set when found via master
    modes: list = field(default_factory=lambda: ["tunnel", "direct"])
    name: str = ""
    password_required: bool = False
    admin: bool = False                # the master lists us as an admin: no password needed

    @classmethod
    def from_master(cls, info: dict) -> "JoinTarget":
        """A server as the master lists it."""
        admin = bool(info.get("admin"))
        return cls(info["address"], info["studio_port"], info["tunnel_port"], info["id"], info["modes"],
                   info["name"], info["password"] and not admin, admin)


def resolve_target(target: str, cfg: dict, master_url: str | None = None) -> JoinTarget:
    """Accept a master server id, or host[:tunnel_port] for direct / LAN joins."""
    if target.startswith("lan:"):
        target = target[4:]
    elif not ("." in target or ":" in target or target == "localhost"):
        return JoinTarget.from_master(MasterAPI(master_url or cfg["master_url"]).get(target))
    host, port = target, ""
    if target.count(":") == 1:
        host, port = target.split(":")
    return JoinTarget(host, cfg["studio_port"], int(port) if port else cfg["tunnel_port"])


def plan_modes(target: JoinTarget, requested: str) -> list[str]:
    if requested != "auto":
        return [requested]
    if target.server_id is None:
        return ["tunnel"]
    order = []
    if "tunnel" in target.modes:
        order.append("tunnel")
    order += [m for m in ("p2p", "relay") if m in target.modes]
    # host allows neither P2P nor relay: its tunnel may still be reachable (same machine / LAN)
    return order or ["tunnel"]


async def run_join(target: JoinTarget, cfg: dict, mode="auto", password="", log=print,
                   launch_studio=True, master_url: str | None = None,
                   stop_event: asyncio.Event | None = None, local_port: int | None = None,
                   player_name: str | None = None, rejoin_event: asyncio.Event | None = None,
                   auto_rejoin: bool = True, voice_control=None):
    """Join a server and run its Studio client until it closes or `stop_event` is set.
    Setting `rejoin_event` restarts just the Studio window (Rejoin), keeping the RSPS
    connection, name and voice chat. With `auto_rejoin`, that also happens by itself
    when Roblox's in-game menu fails to load, on hosts running the RSPS plugin.
    voice_control: a voice.VoiceControl to join voice chat with, or None for no voice."""
    stop_event = stop_event or asyncio.Event()
    rejoin_event = rejoin_event or asyncio.Event()
    modes = plan_modes(target, mode)
    proc = None
    tunnel = None
    engine = None
    try:
        if modes == ["direct"]:
            server, port = target.address, target.studio_port
            log(f"direct mode: Studio connects straight to {server}:{port} (host must forward UDP {port}); "
                "your RSPS name and the server password are not used in this mode")
            if voice_control is not None:
                log("voice chat needs an RSPS connection; it's off in direct mode")
        else:
            tunnel = ClientTunnel(local_port or cfg["client_local_port"], password,
                                  player_name or cfg["player_name"], log, voice=voice_control is not None,
                                  player_key=cfg.get("player_key", ""))
            if target.admin:
                api = MasterAPI(master_url or cfg["master_url"])
                tunnel.admin_ticket = await asyncio.to_thread(api.admin_ticket, target.server_id,
                                                              tunnel.session.hex())
                if tunnel.admin_ticket:
                    log("you're an admin on this master: the password, reserved names and player limit "
                        "don't apply to you")
            await tunnel.open()
            last = None
            for m in modes:
                try:
                    if m == "tunnel":
                        await tunnel.connect_direct(target.address, target.tunnel_port)
                    elif m in ("p2p", "relay"):
                        if not target.server_id:
                            raise TunnelError("p2p/relay need a server id from the master")
                        api = MasterAPI(master_url or cfg["master_url"])
                        udp_port = (await asyncio.to_thread(api.health)).get("udp_port", P.MASTER_UDP_PORT)
                        await tunnel.connect_via_master(api.host, udp_port, target.server_id, modes=[m])
                    else:
                        raise TunnelError(f"unknown mode {m}")
                    break
                except TunnelError as e:
                    last = e
                    if "refused" in str(e) or "banned" in str(e):
                        raise
                    log(f"{m}: {e}")
            if not tunnel.connected:
                raise last or TunnelError("could not connect")
            server, port = "127.0.0.1", tunnel.local_port
            if voice_control is not None:
                engine = _start_voice(tunnel, voice_control, log)

        if launch_studio:
            install = studio.detect(cfg)
            cmd = studio.build_client_cmd(install, cfg, server, port)
            log("starting Studio client: " + " ".join(cmd))
            logf = C.config_dir() / "studio-client.log"
            logf.parent.mkdir(parents=True, exist_ok=True)
            started = time.time()
            proc = studio.StudioProcess(cmd, logf, "StartClient", port)
            watch = studio.ClientLogWatch(port, started)
        else:
            log(f"not launching Studio; point a Studio client at {server}:{port}")

        async def rejoin(why: str):
            nonlocal proc, started, watch
            log(f"rejoining: {why}; restarting the Studio window (you stay connected)")
            if tunnel and not await tunnel.request_rejoin():
                log("rejoin: the host didn't answer (it may run an older RSPS); restarting Studio anyway")
            await asyncio.to_thread(studio.stop, proc)
            started = time.time()
            proc = studio.StudioProcess(cmd, logf, "StartClient", port)
            watch = studio.ClientLogWatch(port, started)

        auto_in_a_row = 0
        next_stats = time.time() + 30
        while not stop_event.is_set():
            if rejoin_event.is_set():
                rejoin_event.clear()
                if proc:
                    auto_in_a_row = 0
                    await rejoin("asked to")
                else:
                    log("rejoin: RSPS didn't start this Studio client, so it can't restart it")
                continue
            if proc and time.time() - started < 120 and watch.topbar_failed():
                if not (auto_rejoin and tunnel and tunnel.host_companion):
                    log("Roblox's in-game menu didn't load this time (a Roblox startup glitch); "
                        "use Rejoin to restart the Studio window")
                elif auto_in_a_row >= 3:
                    log("Roblox's in-game menu didn't load again; not rejoining automatically any more "
                        "this session (use Rejoin to try again)")
                else:
                    auto_in_a_row += 1
                    await rejoin("Roblox's in-game menu didn't load (a Roblox startup glitch)")
                    continue
            elif proc and time.time() - started >= 120:
                auto_in_a_row = 0
            if proc and not proc.alive():
                log("Studio client closed")
                for line in studio.studio_log_summary(started):
                    log("studio log: " + line)
                break
            if tunnel and tunnel.closed.is_set():
                log(f"tunnel closed: {tunnel.close_reason}")
                break
            if tunnel and time.time() > next_stats:
                next_stats = time.time() + 30
                log(f"traffic: sent {tunnel.tx // 1024} KiB, received {tunnel.rx // 1024} KiB")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
    finally:
        if engine:
            engine.stop()
        if tunnel:
            tunnel.close("client left")
        studio.stop(proc)


def _start_voice(tunnel, control, log):
    from . import voice
    if not tunnel.host_voice:
        log("voice chat: this host has voice chat turned off")
        return None
    engine = voice.VoiceEngine(tunnel.send_voice, control, log)
    try:
        engine.start()
    except voice.VoiceUnavailable as e:
        log(f"voice chat unavailable: {e}")
        return None
    tunnel.on_voice = engine.receive
    tunnel.voice_control = control      # lets the in-game mic button (un)mute us
    return engine
