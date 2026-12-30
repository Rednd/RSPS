"""Locating and launching Roblox Studio on Windows, macOS and Linux (Vinegar)."""

from __future__ import annotations

import glob
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

VINEGAR_FLATPAK = "org.vinegarhq.Vinegar"
# the flatpak's data folder; the sandbox can always read it, so place files are staged here
FLATPAK_DATA = Path.home() / ".var" / "app" / VINEGAR_FLATPAK / "data"


@dataclass
class StudioInstall:
    kind: str                      # windows | mac | vinegar-flatpak | vinegar | custom
    command: list[str]             # prefix; Studio args are appended
    path_style: str = "native"     # native | wine
    staging_dir: Path | None = None  # where place files are copied so Studio can read them
    notes: list[str] = field(default_factory=list)

    def describe(self) -> str:
        s = f"{self.kind}: {' '.join(self.command)}"
        if self.path_style == "wine":
            s += "  (paths converted to Wine Z:\\ form)"
        return s


class StudioNotFound(Exception):
    pass


def _windows_candidates():
    roots = [os.environ.get("LOCALAPPDATA"), os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")]
    found = []
    for root in filter(None, roots):
        found += glob.glob(os.path.join(root, "Roblox", "Versions", "*", "RobloxStudioBeta.exe"))
        found += glob.glob(os.path.join(root, "Roblox", "Versions", "RobloxStudioBeta.exe"))
    try:  # the roblox-studio: protocol handler points at the current install
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\roblox-studio\shell\open\command") as k:
            cmd = winreg.QueryValue(k, None)
        exe = cmd.split('"')[1] if cmd.startswith('"') else cmd.split(" ")[0]
        sibling = os.path.join(os.path.dirname(exe), "RobloxStudioBeta.exe")
        if os.path.isfile(sibling):
            found.append(sibling)
    except Exception:
        pass
    # newest install first
    return sorted(set(found), key=lambda p: os.path.getmtime(p), reverse=True)


def _mac_candidates():
    apps = ["/Applications/RobloxStudio.app", str(Path.home() / "Applications" / "RobloxStudio.app")]
    return [a + "/Contents/MacOS/RobloxStudio" for a in apps if os.path.isfile(a + "/Contents/MacOS/RobloxStudio")]


def _flatpak_has_vinegar():
    if not shutil.which("flatpak"):
        return False
    try:
        r = subprocess.run(["flatpak", "info", VINEGAR_FLATPAK], capture_output=True, timeout=10)
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def detect(cfg: dict) -> StudioInstall:
    override = cfg.get("studio_command")
    if override:
        style = cfg.get("studio_path_style") or ("wine" if sys.platform.startswith("linux") else "native")
        staging = FLATPAK_DATA / "rsps" if any(VINEGAR_FLATPAK in c for c in override) else None
        return StudioInstall("custom", list(override), style, staging)

    if sys.platform == "win32":
        c = _windows_candidates()
        if c:
            return StudioInstall("windows", [c[0]])
        raise StudioNotFound("RobloxStudioBeta.exe not found under %LOCALAPPDATA%\\Roblox\\Versions. "
                             "Install Studio, or set studio_command in the config.")
    if sys.platform == "darwin":
        c = _mac_candidates()
        if c:
            return StudioInstall("mac", [c[0]])
        raise StudioNotFound("RobloxStudio.app not found in /Applications. Install Studio, or set studio_command.")

    # Linux: Vinegar
    if _flatpak_has_vinegar():
        return StudioInstall("vinegar-flatpak", ["flatpak", "run", VINEGAR_FLATPAK], "wine", FLATPAK_DATA / "rsps",
                             ["Vinegar forwards arguments straight to RobloxStudioBeta.exe."])
    if shutil.which("vinegar"):
        return StudioInstall("vinegar", ["vinegar", "run"], "wine")
    raise StudioNotFound("Vinegar not found. Install it (flatpak install flathub org.vinegarhq.Vinegar) "
                         "or set studio_command in the config.")


def to_studio_path(install: StudioInstall, path: str) -> str:
    """Make a place-file path that Studio can open, staging it if needed."""
    src = Path(path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"place file not found: {src}")
    if install.staging_dir:
        install.staging_dir.mkdir(parents=True, exist_ok=True)
        dst = install.staging_dir / src.name
        shutil.copy2(src, dst)
        src = dst
    if install.path_style == "wine":
        return "Z:" + str(src)  # Studio itself passes Z:/forward/slash paths
    return str(src)


def fill_args(template: list[str], **values) -> list[str]:
    return [arg.format(**values) for arg in template]


def build_server_cmd(install: StudioInstall, cfg: dict, place: str, port: int) -> list[str]:
    return install.command + fill_args(cfg["server_args"], port=port, place=to_studio_path(install, place))


def build_client_cmd(install: StudioInstall, cfg: dict, server: str, port: int) -> list[str]:
    return install.command + fill_args(cfg["client_args"], port=port, server=server)


def launch(cmd: list[str], log_file: Path | None = None) -> subprocess.Popen:
    out = open(log_file, "ab") if log_file else subprocess.DEVNULL
    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **kwargs)


def running_studio_processes() -> list[tuple[int, str]]:
    """(pid, command line) of running Studio processes."""
    procs: list[tuple[int, str]] = []
    if sys.platform == "win32":
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='RobloxStudioBeta.exe'\" | "
              "ForEach-Object { \"$($_.ProcessId) $($_.CommandLine)\" }")
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                               timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            lines = r.stdout.splitlines()
        except (OSError, subprocess.TimeoutExpired):
            lines = []
    elif sys.platform == "darwin":
        r = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True)
        lines = [l for l in r.stdout.splitlines() if "RobloxStudio.app/Contents/MacOS/RobloxStudio" in l]
    else:
        lines = []
        for d in glob.glob("/proc/[0-9]*/cmdline"):
            try:
                raw = Path(d).read_bytes()
            except OSError:
                continue
            if b"RobloxStudioBeta.exe" in raw and b"msedgewebview2" not in raw and not raw.startswith(b"flatpak"):
                lines.append(d.split("/")[2] + " " + raw.replace(b"\0", b" ").decode(errors="replace").strip())
    for line in lines:
        pid, _, cmd = line.strip().partition(" ")
        if pid.isdigit() and cmd:
            procs.append((int(pid), cmd))
    return procs


def running_studio_cmdlines() -> list[str]:
    """Command lines of running Studio processes (to discover current flags)."""
    return [c for _, c in running_studio_processes()]


class StudioProcess:
    """A Studio instance started by RSPS.

    The process we spawn isn't always Studio itself: `flatpak run` hands the
    launch to an already-running Vinegar sandbox and exits at once. So once the
    spawned process is gone, Studio is tracked by matching its command line
    (task + port), which is unique per RSPS-launched instance.
    """
    GRACE = 90.0  # seconds to wait for Studio to appear after the launcher exits

    def __init__(self, cmd: list[str], log_file: Path | None, task: str, port: int):
        self.match = (f"-task {task} ", f"-port {port} ")
        self.started = time.time()
        self.seen = False
        self._cache = (0.0, [])
        self.popen = launch(cmd, log_file)

    def _pids(self, fresh=False):
        now = time.time()
        if fresh or now - self._cache[0] > 3:
            pids = [pid for pid, c in running_studio_processes() if all(m in c + " " for m in self.match)]
            self._cache = (now, pids)
        return self._cache[1]

    def alive(self) -> bool:
        if self.popen.poll() is None:
            return True
        if self._pids():
            self.seen = True
            return True
        return not self.seen and time.time() - self.started < self.GRACE

    def stop(self):
        if self.popen.poll() is None:
            self.popen.terminate()
            try:
                self.popen.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.popen.kill()
        for pid in self._pids(fresh=True):
            try:
                if sys.platform == "win32":
                    subprocess.run(["taskkill", "/PID", str(pid)], capture_output=True)
                else:
                    os.kill(pid, signal.SIGTERM)
            except OSError:
                pass


def stop(proc: "StudioProcess | None"):
    if proc:
        proc.stop()


_LOG_PATTERNS = ("Open Place failure", "Invalid Launch Intent", "player-hosted", "Error connecting to server",
                 "PlaceSessionConfiguration] soundnessCheckError", "Launch Intent is")


def roblox_data_dirs() -> list[Path]:
    """Studio's per-user Roblox folders on this machine (existing ones only)."""
    if sys.platform == "win32":
        roots = [Path(os.environ.get("LOCALAPPDATA", "")) / "Roblox"]
    elif sys.platform == "darwin":
        roots = [Path.home() / "Documents" / "Roblox",
                 Path.home() / "Library" / "Application Support" / "Roblox"]
    else:
        # Vinegar's Wine prefixes, flatpak and native installs
        native = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
        roots = [Path(p) for base in (FLATPAK_DATA, native)
                 for p in glob.glob(str(base / "vinegar" / "prefixes" / "*" / "drive_c" / "users" / "*"
                                        / "AppData" / "Local" / "Roblox"))]
    return [r for r in roots if r.is_dir()]


SERVER_PLACE_FILE = "server.rbxl"


def stage_server_place(place: str, transform=None) -> list[Path]:
    """Copy `place` to where a Studio server actually loads its place from.
    `transform(bytes) -> bytes` edits the copy (player data: see rsps/place.py).

    `-task StartServer` ignores the place given on its command line and always
    opens server.rbxl in Studio's Roblox folder, the scratch copy that Studio's
    own Test > Clients and Servers writes. Without this, a hosted server runs
    whatever place was last play-tested in Studio.
    """
    src = Path(place).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"place file not found: {src}")
    data = transform(src.read_bytes()) if transform else None
    written = []
    for d in roblox_data_dirs():
        dst = d / SERVER_PLACE_FILE
        if data is None:
            shutil.copyfile(src, dst)
        else:
            dst.write_bytes(data)
        written.append(dst)
    return written


def studio_log_dirs() -> list[Path]:
    if sys.platform == "darwin":
        return [Path.home() / "Library" / "Logs" / "Roblox"]
    return [d / "logs" for d in roblox_data_dirs()]


# Roblox's own in-game menu (the topbar: menu button, chat and player list buttons) can
# fail to start in a Studio client, when its startup reads game.CreatorType before the
# server has sent it ("Invalid value for enum CreatorType"). Nothing in the game can
# restart it; restarting the Studio window does.
TOPBAR_FAILED = "Failure to Start CoreScript module TopBar"


class ClientLogWatch:
    """Watches the log of the Studio client started at `since` that connects to `port`
    (found by the -port in the command line Studio writes at its top), for TOPBAR_FAILED.
    Make it just before or after starting that client: logs that already exist then
    belong to earlier windows (a restarted one's log looks just as fresh) and are skipped."""

    def __init__(self, port: int, since: float, dirs: list[Path] | None = None):
        self.port = int(port)
        self.since = since
        self.dirs = dirs if dirs is not None else studio_log_dirs()
        self.path: Path | None = None
        self.offset = 0
        self._skipped: set[str] = {f for d in self.dirs for f in glob.glob(str(d / "*Studio*.log"))}

    def _find(self):
        import re
        want = re.compile(rf"-task StartClient\b.*-port {self.port}(\s|$)")
        for d in self.dirs:
            for f in glob.glob(str(d / "*Studio*.log")):
                if f in self._skipped:
                    continue
                try:
                    with open(f, encoding="utf-8", errors="replace") as fh:
                        head = fh.read(16384)
                except OSError:
                    continue
                if want.search(head):
                    return Path(f)
                if len(head) >= 16384 or "-task " in head:
                    self._skipped.add(f)   # another Studio's log: don't read it again
        return None

    def topbar_failed(self) -> bool:
        """True once (per watch) when the topbar failed to start in this client."""
        if self.path is None:
            self.path = self._find()
            if self.path is None:
                return False
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self.offset)
                chunk = fh.read()
        except OSError:
            return False
        # only whole lines; a half-written one is read again next time
        end = chunk.rfind(b"\n") + 1
        self.offset += end
        return TOPBAR_FAILED.encode() in chunk[:end]


def studio_log_summary(since: float) -> list[str]:
    """Interesting lines from Studio logs written after `since` (epoch seconds)."""
    out = []
    for d in studio_log_dirs():
        for f in glob.glob(str(d / "*Studio*.log")):
            try:
                if os.path.getmtime(f) < since:
                    continue
                with open(f, encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if any(p in line for p in _LOG_PATTERNS):
                            msg = line.split(",", 4)[-1].strip()
                            if msg not in out:
                                out.append(msg[:300])
            except OSError:
                continue
    return out
