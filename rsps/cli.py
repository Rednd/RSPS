"""Command-line interface:  python rsps.py <command> ..."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
import time

from . import config as C
from . import lan
from . import protocol as P
from . import studio
from .services import HostOptions, MasterAPI, MasterError, resolve_target, run_host, run_join
from .tunnel import TunnelError


def _log(msg):
    print(time.strftime("[%H:%M:%S] ") + msg, flush=True)


def _run(coro_factory):
    """Run an async flow, turning Ctrl+C into a clean stop."""
    async def main():
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        try:
            loop.add_signal_handler(signal.SIGINT, stop.set)
            loop.add_signal_handler(signal.SIGTERM, stop.set)
        except (NotImplementedError, RuntimeError):
            pass  # Windows: KeyboardInterrupt path below
        await coro_factory(stop)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass


def cmd_master(a, cfg):
    from .master import run_master
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(run_master(a.bind, a.http_port, a.udp_port, relay=not a.no_relay,
                               trust_proxy=a.trust_proxy, public_udp_port=a.public_udp_port,
                               public_ip=a.public_ip, moderation=a.moderation))
    except KeyboardInterrupt:
        pass


def cmd_host(a, cfg):
    if not a.place and not a.no_studio:
        sys.exit("give a place file (.rbxl / .rbxlx), or --no-studio if a Studio server is already running")
    opts = HostOptions(
        place=None if a.no_studio else a.place, name=a.name, description=a.description,
        password=a.password or "", max_players=a.max_players,
        studio_port=a.studio_port or cfg["studio_port"], tunnel_port=a.tunnel_port or cfg["tunnel_port"],
        use_master=not a.no_master, master_url=a.master or cfg["master_url"], use_lan=not a.no_lan,
        allow_p2p=not a.no_p2p, allow_relay=not a.no_relay, port_forwarded=a.port_forwarded,
        advertise_ip=a.advertise_ip or "", motd=a.motd or "", companion=not a.no_companion,
        studio_output=a.studio_output, voice=not a.no_voice, save_data=not a.no_save_data,
        voice_range=a.voice_range if a.voice_range is not None else float(cfg["voice_range"]))
    try:
        _run(lambda stop: run_host(opts, cfg, _log, stop))
    except (studio.StudioNotFound, FileNotFoundError, OSError, RuntimeError) as e:
        sys.exit(f"error: {e}")


def _remember_voice_settings(ctl):
    # changed from the in-game voice panel: keep them for next time
    saved = C.load()
    saved["voice_threshold"], saved["voice_volume"] = int(ctl.threshold), ctl.volume
    saved["voice_mic_volume"] = ctl.mic_volume
    C.save(saved)


def cmd_voice_setup(a, cfg):
    from . import voice
    if not voice.install_deps(_log):
        sys.exit(1)


def cmd_list(a, cfg):
    rows = []
    if not a.lan_only:
        try:
            for s in MasterAPI(a.master or cfg["master_url"]).list():
                rows.append((s["id"], s["name"], s["place"], f"{s['players']}/{s['max_players']}",
                             "yes" if s["password"] else "", ",".join(s["modes"]), s["address"]))
        except MasterError as e:
            print(f"master: {e}", file=sys.stderr)
    if not a.master_only:
        try:
            for s in lan.scan(a.lan_timeout, cfg["lan_port"]):
                rows.append((f"lan:{s['address']}:{s.get('tunnel_port', P.TUNNEL_PORT)}", s.get("name", "?"),
                             s.get("place", ""), f"?/{s.get('max_players', '?')}",
                             "yes" if s.get("password") else "", "lan", s["address"]))
        except OSError as e:
            print(f"lan: {e}", file=sys.stderr)
    if not rows:
        print("no servers found")
        return
    head = ("ID", "NAME", "PLACE", "PLAYERS", "PASS", "MODES", "ADDRESS")
    widths = [max(len(str(r[i])) for r in rows + [head]) for i in range(len(head))]
    for r in [head] + rows:
        print("  ".join(str(c).ljust(w) for c, w in zip(r, widths)))


def cmd_join(a, cfg):
    try:
        target = resolve_target(a.target, cfg, a.master)
    except MasterError as e:
        sys.exit(f"error: {e}")
    mode = a.mode
    if a.target.startswith("lan:") and mode == "auto":
        mode = "tunnel"  # carries your name/password; 'direct' bypasses RSPS entirely
    if target.password_required and not a.password:
        sys.exit("this server needs a password: add --password ...")
    if target.name:
        _log(f"joining {target.name!r} ({target.address})")
    try:
        voice_control = None
        if cfg["voice_chat"] and not a.no_voice:
            from .voice import VoiceControl
            muted = a.mute or (cfg["voice_join_muted"] and not a.unmute)
            voice_control = VoiceControl(muted=muted, threshold=float(cfg["voice_threshold"]),
                                         volume=cfg["voice_volume"], mic_volume=cfg["voice_mic_volume"])
            voice_control.on_change = _remember_voice_settings
        _run(lambda stop: run_join(target, cfg, mode, a.password or "", _log, not a.no_studio,
                                   a.master, stop, a.local_port, a.as_name, voice_control))
    except (TunnelError, MasterError, studio.StudioNotFound) as e:
        sys.exit(f"error: {e}")


def cmd_detect(a, cfg):
    try:
        inst = studio.detect(cfg)
    except studio.StudioNotFound as e:
        sys.exit(str(e))
    print(inst.describe())
    for n in inst.notes:
        print("  note:", n)
    print("server command:", " ".join(inst.command + studio.fill_args(cfg["server_args"], port=cfg["studio_port"],
                                                                     place="<place>")))
    print("client command:", " ".join(studio.build_client_cmd(inst, cfg, "<ip>", cfg["studio_port"])))


def cmd_capture(a, cfg):
    lines = studio.running_studio_cmdlines()
    if not lines:
        print("No running Studio processes found. Open a place in Studio, go to Test > Clients and Servers,\n"
              "press Start, then run this command again to see the exact flags Studio uses.")
        return
    for l in lines:
        print(l)
        print()


def cmd_config(a, cfg):
    if a.set:
        for item in a.set:
            key, _, raw = item.partition("=")
            if key not in C.DEFAULTS:
                sys.exit(f"unknown key {key!r}; keys: {', '.join(C.DEFAULTS)}")
            try:
                cfg[key] = C.parse_value(key, raw)
            except ValueError as e:
                sys.exit(f"bad value for {key}: {e}")
        print("saved", C.save(cfg))
    if a.reset:
        cfg = C.load()
        cfg.update({k: C.DEFAULTS[k] for k in ("server_args", "client_args")})
        print("saved", C.save(cfg))
    import json
    print(f"# {C.config_path()}")
    print(json.dumps(cfg, indent=2))


def cmd_companion(a, cfg):
    from . import companion
    if a.action == "install":
        done = companion.install(cfg["companion_port"])
        if not done:
            sys.exit("no Roblox Studio plugin folder found on this machine")
        for path, changed in done:
            print(("installed " if changed else "up to date ") + str(path))
    elif a.action == "remove":
        removed = companion.uninstall()
        print("\n".join(f"removed {p}" for p in removed) or "plugin was not installed")
    elif a.action == "export":
        out = a.path or "RSPSCompanion.rbxmx"
        with open(out, "w", encoding="utf-8") as f:
            f.write(companion.build_model())
        print(f"wrote {out}: insert it into ServerScriptService (right-click > Insert from File)")


def cmd_gui(a, cfg):
    from .gui import main
    main()


def build_parser():
    p = argparse.ArgumentParser(prog="rsps", description="Private servers for Roblox Studio local servers.")
    sub = p.add_subparsers(dest="cmd")

    m = sub.add_parser("master", help="run the central master / rendezvous / relay server")
    m.add_argument("--bind", default="0.0.0.0")
    m.add_argument("--http-port", type=int, default=P.MASTER_HTTP_PORT)
    m.add_argument("--udp-port", type=int, default=P.MASTER_UDP_PORT)
    m.add_argument("--public-udp-port", type=int, help="UDP port clients should use, if NAT/docker remaps it")
    m.add_argument("--no-relay", action="store_true", help="disable the traffic relay fallback")
    m.add_argument("--trust-proxy", action="store_true", help="use X-Forwarded-For (behind a reverse proxy)")
    m.add_argument("--public-ip", metavar="IP_OR_HOST",
                   help="this network's public IP (or a hostname resolving to it). Hosts on the master's "
                        "own LAN are shown to outside players at this address instead of their LAN IP")
    m.add_argument("--moderation", metavar="FILE",
                   help="JSON file of blocked names and admin addresses (re-read when it changes; "
                        "see master-data/moderation.example.json)")
    m.add_argument("-v", "--verbose", action="store_true")
    m.set_defaults(fn=cmd_master)

    h = sub.add_parser("host", help="start a Studio server and advertise it")
    h.add_argument("place", nargs="?", help=".rbxl / .rbxlx place file")
    h.add_argument("--name", default="My server")
    h.add_argument("--description", default="")
    h.add_argument("--password")
    h.add_argument("--max-players", type=int, default=8)
    h.add_argument("--motd", help="message shown to joining players' launchers")
    h.add_argument("--studio-port", type=int)
    h.add_argument("--tunnel-port", type=int)
    h.add_argument("--master", help="master URL (default from config)")
    h.add_argument("--no-master", action="store_true", help="don't advertise on the master server")
    h.add_argument("--no-lan", action="store_true", help="don't broadcast on the LAN")
    h.add_argument("--no-p2p", action="store_true")
    h.add_argument("--no-relay", action="store_true")
    h.add_argument("--port-forwarded", action="store_true",
                   help="you forwarded the UDP tunnel port; advertise tunnel joins. Forward the tunnel "
                        "port, not Studio's port: Studio's port has no password check")
    h.add_argument("--advertise-ip", help="public IP/hostname to show instead of the one the master sees")
    h.add_argument("--no-studio", action="store_true", help="don't launch Studio; tunnel to one already running")
    h.add_argument("--no-companion", action="store_true",
                   help="don't use the RSPS Studio plugin (chat relay + player names)")
    h.add_argument("--no-save-data", action="store_true",
                   help="don't keep players' DataStore saves (player data needs the RSPS Studio plugin)")
    h.add_argument("--studio-output", action="store_true",
                   help="show the Studio server's and players' Output (prints, errors) in this log")
    h.add_argument("--no-voice", action="store_true", help="turn off voice chat for this server")
    h.add_argument("--voice-range", type=float, help="studs at which voice fades out (default from config)")
    h.set_defaults(fn=cmd_host)

    l = sub.add_parser("list", help="list servers from the master and the LAN")
    l.add_argument("--master")
    l.add_argument("--lan-only", action="store_true")
    l.add_argument("--master-only", action="store_true")
    l.add_argument("--lan-timeout", type=float, default=3.5)
    l.set_defaults(fn=cmd_list)

    j = sub.add_parser("join", help="join a server by master id, lan:IP, or IP[:tunnel_port]")
    j.add_argument("target")
    j.add_argument("--mode", default="auto", choices=["auto", "direct", "tunnel", "p2p", "relay"],
                   help="direct = Studio straight to host's Studio port; tunnel = via host's forwarded "
                        "tunnel port; p2p = NAT hole punching via master; relay = through master")
    j.add_argument("--password")
    j.add_argument("--master")
    j.add_argument("--local-port", type=int, help="local UDP port Studio connects to")
    j.add_argument("--no-studio", action="store_true", help="only run the tunnel")
    j.add_argument("--as", dest="as_name", metavar="NAME", help="display name for this join (default from config)")
    j.add_argument("--no-voice", action="store_true", help="don't join voice chat")
    j.add_argument("--mute", action="store_true", help="join voice chat with your mic muted (the default)")
    j.add_argument("--unmute", action="store_true", help="join voice chat with your mic on")
    j.set_defaults(fn=cmd_join)

    vs = sub.add_parser("voice-setup", help="install the audio package voice chat needs (into ./vendor)")
    vs.set_defaults(fn=cmd_voice_setup)

    d = sub.add_parser("detect", help="show which Studio install will be used")
    d.set_defaults(fn=cmd_detect)

    c = sub.add_parser("capture-args", help="print command lines of running Studio processes")
    c.set_defaults(fn=cmd_capture)

    cf = sub.add_parser("config", help="show or change settings")
    cf.add_argument("--set", action="append", metavar="KEY=VALUE")
    cf.add_argument("--reset", action="store_true", help="restore default Studio argument templates")
    cf.set_defaults(fn=cmd_config)

    cp = sub.add_parser("companion", help="manage the companion chat/names Studio plugin")
    cp.add_argument("action", choices=["install", "remove", "export"],
                    help="install/remove the RSPS Studio plugin, or export a model to add to a place by hand")
    cp.add_argument("path", nargs="?", help="output file for export")
    cp.set_defaults(fn=cmd_companion)

    g = sub.add_parser("gui", help="open the graphical launcher (default)")
    g.set_defaults(fn=cmd_gui)
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    cfg = C.load()
    if not getattr(a, "fn", None):
        return cmd_gui(a, cfg)
    a.fn(a, cfg)
