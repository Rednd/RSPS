"""Per-user configuration stored as JSON."""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

from . import protocol as P

# Studio's local-server flags are undocumented and have changed over time.
# These templates are what the launcher passes to Studio; edit them in the
# config file (or the GUI Settings tab) if a Studio update changes the flags.
# Run `python rsps.py capture-args` while Studio's own Test > "Start" (Clients
# and Servers) session is running to see the flags Studio currently uses.
# Verified against Studio 0.750 (Dec 2026) by capturing the command lines of
# Studio's own Test > Clients and Servers windows. The client has no
# -rbxTransport* flags, so Studio falls back from RbxTransport to RakNet,
# which is what the RSPS tunnel carries.
DEFAULT_SERVER_ARGS = [
    "-task", "StartServer",
    "-localProjectFile", "{place}",
    "-placeId", "0", "-universeId", "0",
    "-port", "{port}",
    "-creatorId", "0", "-creatorType", "0",
    "-placeVersion", "0",
    "-numTestServerPlayersUponStartup", "0",
]
DEFAULT_CLIENT_ARGS = [
    "-task", "StartClient",
    "-placeId", "0", "-universeId", "0",
    "-server", "{server}",
    "-port", "{port}",
]

DEFAULTS = {
    "master_url": "https://rbx.rednd.xyz",
    "player_name": "Noob",
    # Full command prefix used to start Studio, e.g. ["C:/.../RobloxStudioBeta.exe"]
    # or ["flatpak", "run", "org.vinegarhq.Vinegar"]. null = auto-detect.
    "studio_command": None,
    # "native" (pass host paths) or "wine" (convert to Z:\ paths). null = auto.
    "studio_path_style": None,
    "server_args": DEFAULT_SERVER_ARGS,
    "client_args": DEFAULT_CLIENT_ARGS,
    "studio_port": P.STUDIO_PORT,
    "tunnel_port": P.TUNNEL_PORT,
    "client_local_port": P.CLIENT_LOCAL_PORT,
    "lan_port": P.LAN_PORT,
    "companion_port": 53643,   # TCP, 127.0.0.1 only: host API for the RSPS Studio plugin
    # the GUI's Host tab as last used to start hosting (place, name, password, checkboxes, ...)
    "host_last": {},
    # voice chat (experimental, rsps/voice.py)
    "voice_chat": True,        # join voice chat when the host has it on
    "voice_join_muted": True,  # start every join with the mic muted
    "voice_threshold": 400,    # mic level that counts as speech (higher = less sensitive)
    "voice_volume": 100,       # other players' voices, in percent (0-200)
    "voice_mic_volume": 100,   # how loud you are to others, in percent (0-200)
    "voice_range": 80,         # host: studs at which voice fades out completely
}


def config_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "rsps"


def config_path() -> Path:
    return config_dir() / "config.json"


def _migrate_legacy():
    """Carry settings over from the project's old name (rsp -> rsps)."""
    new = config_path()
    old = config_dir().parent / "rsp" / "config.json"
    if not new.exists() and old.exists():
        new.parent.mkdir(parents=True, exist_ok=True)
        new.write_text(old.read_text("utf-8"), "utf-8")


def load() -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    try:
        _migrate_legacy()
    except OSError:
        pass
    path = config_path()
    if path.exists():
        try:
            data = json.loads(path.read_text("utf-8"))
            if isinstance(data, dict):
                cfg.update({k: v for k, v in data.items() if k in DEFAULTS})
        except (OSError, ValueError) as e:
            print(f"warning: ignoring unreadable config {path}: {e}", file=sys.stderr)
    if not cfg["player_name"]:
        cfg["player_name"] = DEFAULTS["player_name"]
    return cfg


def save(cfg: dict) -> Path:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({k: cfg[k] for k in DEFAULTS if k in cfg}, indent=2), "utf-8")
    return path


def parse_value(key: str, raw: str):
    """Parse a CLI `config --set key=value` value according to the default's type."""
    default = DEFAULTS[key]
    if raw.lower() in ("null", "none", ""):
        return None if default is None or isinstance(default, list) else default
    if isinstance(default, bool):
        if raw.lower() in ("1", "true", "yes", "on"):
            return True
        if raw.lower() in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"{key} must be true or false")
    if isinstance(default, int):
        return int(raw)
    if isinstance(default, dict):
        val = json.loads(raw)
        if not isinstance(val, dict):
            raise ValueError(f"{key} must be a JSON object")
        return val
    if isinstance(default, list) or key == "studio_command":
        val = json.loads(raw)
        if not (isinstance(val, list) and all(isinstance(x, str) for x in val)):
            raise ValueError(f"{key} must be a JSON list of strings")
        return val
    return raw
