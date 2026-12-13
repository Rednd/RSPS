"""Experimental proximity voice chat for RSPS players.

Voice travels over the same connection as the game (tunnel, P2P or relay): each
player's launcher sends its mic audio to the host, and the host forwards it to the
other players. When the RSPS Studio plugin reports character positions, the host
scales each forwarded packet's volume by distance, so voice fades out with range.

Audio I/O uses the `sounddevice` package (PortAudio). It isn't part of Python, so
`rsps voice-setup` installs it into this project's vendor/ folder (nothing
system-wide). On Linux, PortAudio itself comes from the distro (libportaudio2 /
portaudio).

Audio format: 24 kHz mono, 20 ms frames, IMA ADPCM (4 bits/sample, about 110 kbit/s
on the wire while talking; nothing is sent while silent).
"""

from __future__ import annotations

import array
import collections
import importlib
import math
import platform
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

RATE = 24000
FRAME = 480                     # samples per 20 ms frame
HANGOVER_FRAMES = 15            # keep sending 300 ms after speech drops below the threshold
LEVEL_FALL = 4.0                # mic meter: how fast it falls back, per 20 ms frame (0-100 scale)
MAX_BUFFERED = 8                # per speaker; older audio is dropped to keep latency low
PRIME_FRAMES = 2                # buffer this many frames before playing a new burst
TALKING_HOLD = 0.35             # seconds a speaker counts as "talking" after their last packet

CLIENT_HEADER = struct.Struct("!HhB")    # seq, ADPCM predictor, ADPCM step index
FORWARD_HEADER = struct.Struct("!HBB")   # speaker id, gain (0-255), name length


class VoiceUnavailable(Exception):
    pass


# --------------------------------------------------------------------------- deps

def vendor_dir() -> Path:
    """Project-local package folder, per Python version and platform (compiled code)."""
    tag = f"py{sys.version_info[0]}{sys.version_info[1]}-{sys.platform}-{platform.machine().lower()}"
    return Path(__file__).resolve().parent.parent / "vendor" / tag


def load_sounddevice():
    d = vendor_dir()
    if d.is_dir() and str(d) not in sys.path:
        sys.path.insert(0, str(d))
    try:
        return importlib.import_module("sounddevice")
    except ImportError:
        raise VoiceUnavailable("the sounddevice package isn't installed; run `rsps voice-setup` "
                               "(GUI: the Install voice button)") from None
    except OSError as e:  # PortAudio missing (Linux)
        raise VoiceUnavailable(f"PortAudio isn't available ({e}); install your distro's PortAudio "
                               "package, e.g. `sudo apt install libportaudio2` or `sudo pacman -S portaudio`") from None


def install_deps(log=print) -> bool:
    """pip-install sounddevice into vendor_dir(). Returns True on success."""
    d = vendor_dir()
    d.mkdir(parents=True, exist_ok=True)
    log(f"installing sounddevice into {d} ...")
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
                            "--upgrade", "--target", str(d), "sounddevice"],
                           capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"voice setup failed: {e}")
        return False
    if r.returncode != 0:
        tail = (r.stderr or r.stdout).strip().splitlines()[-3:]
        if "No module named pip" in (r.stderr or ""):
            log("voice setup failed: this Python has no pip. Use the run-* launcher's portable Python, "
                "or install your distro's python-sounddevice / python3-sounddevice package.")
        else:
            log("voice setup failed: " + " | ".join(tail))
        return False
    importlib.invalidate_caches()
    try:
        load_sounddevice()
    except VoiceUnavailable as e:
        log(f"installed, but voice still can't start: {e}")
        return False
    log("voice chat is ready")
    return True


# --------------------------------------------------------------------------- codec

_STEPS = [7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66,
          73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408,
          449, 494, 544, 598, 658, 724, 796, 876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066,
          2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630,
          9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767]
_INDEX_ADJ = [-1, -1, -1, -1, 2, 4, 6, 8] * 2


def adpcm_encode(samples, pred: int, index: int):
    """IMA ADPCM: 16-bit samples -> 4-bit codes. Returns (bytes, pred, index)."""
    out = bytearray((len(samples) + 1) // 2)
    for i, s in enumerate(samples):
        step = _STEPS[index]
        diff = s - pred
        code = 0
        if diff < 0:
            code = 8
            diff = -diff
        delta = step >> 3
        if diff >= step:
            code |= 4
            diff -= step
            delta += step
        step >>= 1
        if diff >= step:
            code |= 2
            diff -= step
            delta += step
        step >>= 1
        if diff >= step:
            code |= 1
            delta += step
        pred = pred - delta if code & 8 else pred + delta
        pred = -32768 if pred < -32768 else 32767 if pred > 32767 else pred
        index += _INDEX_ADJ[code]
        index = 0 if index < 0 else 88 if index > 88 else index
        if i & 1:
            out[i >> 1] |= code << 4
        else:
            out[i >> 1] = code
    return bytes(out), pred, index


def adpcm_decode(data: bytes, pred: int, index: int, count: int) -> array.array:
    out = array.array("h", bytes(2 * count))
    for i in range(count):
        code = (data[i >> 1] >> 4) if i & 1 else (data[i >> 1] & 15)
        step = _STEPS[index]
        delta = step >> 3
        if code & 4:
            delta += step
        if code & 2:
            delta += step >> 1
        if code & 1:
            delta += step >> 2
        pred = pred - delta if code & 8 else pred + delta
        pred = -32768 if pred < -32768 else 32767 if pred > 32767 else pred
        index += _INDEX_ADJ[code]
        index = 0 if index < 0 else 88 if index > 88 else index
        out[i] = pred
    return out


def encode_frame(seq: int, samples, state: list) -> bytes:
    """One client voice packet. `state` is [pred, index], updated in place."""
    pred, index = state
    data, state[0], state[1] = adpcm_encode(samples, pred, index)
    return CLIENT_HEADER.pack(seq & 0xFFFF, pred, index) + data


def decode_frame(payload: bytes):
    """-> (seq, samples) or None."""
    if len(payload) < CLIENT_HEADER.size + 1:
        return None
    seq, pred, index = CLIENT_HEADER.unpack_from(payload)
    if not 0 <= index <= 88:
        return None
    data = payload[CLIENT_HEADER.size:]
    return seq, adpcm_decode(data, pred, index, min(FRAME, 2 * len(data)))


def forward_packet(speaker_id: int, gain: float, name: str, payload: bytes) -> bytes:
    """Host -> listener: who is talking, how loud for this listener, then their packet."""
    n = name.encode("utf-8")[:32]
    g = max(0, min(255, int(round(gain * 255))))
    return FORWARD_HEADER.pack(speaker_id & 0xFFFF, g, len(n)) + n + payload


def parse_forward(data: bytes):
    """-> (speaker_id, gain 0..1, name, client payload) or None."""
    if len(data) < FORWARD_HEADER.size:
        return None
    sid, g, n = FORWARD_HEADER.unpack_from(data)
    end = FORWARD_HEADER.size + n
    if len(data) < end:
        return None
    return sid, g / 255.0, data[FORWARD_HEADER.size:end].decode("utf-8", "replace"), data[end:]


def proximity_gain(distance: float | None, near: float, far: float) -> float:
    """Full volume within `near` studs, silent beyond `far`, smooth in between."""
    if distance is None:
        return 1.0                      # positions unknown (no plugin): everyone hears everyone
    if distance <= near:
        return 1.0
    if distance >= far:
        return 0.0
    t = (distance - near) / (far - near)
    return (1.0 - t) ** 2


def rms(samples) -> float:
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


# --------------------------------------------------------------------------- settings

# Mic sensitivity as players see it, 1 (least sensitive) to 10, and the speech level
# (voice_threshold) each step stands for. The default threshold, 400, is step 6.
SENSITIVITY = (2400, 1700, 1200, 850, 600, 400, 280, 200, 140, 100)
VOLUME_MAX = 200                # voice volume, in percent of normal
VOLUME_STEP = 10


def sensitivity_level(threshold: float) -> int:
    """The sensitivity step (1-10) closest to a speech threshold."""
    t = max(float(threshold), 1.0)
    return min(range(len(SENSITIVITY)), key=lambda i: abs(math.log(SENSITIVITY[i] / t))) + 1


def threshold_for(level: int) -> int:
    return SENSITIVITY[max(1, min(len(SENSITIVITY), int(level))) - 1]


def clean_volume(percent) -> int:
    return max(0, min(VOLUME_MAX, int(round(float(percent)))))


# --------------------------------------------------------------------------- engine

class VoiceControl:
    """Settings shared between the GUI/CLI and a running VoiceEngine (thread-safe enough:
    plain attribute reads/writes)."""

    def __init__(self, muted=False, threshold=400.0, volume=100, mic_volume=100):
        self.muted = muted
        self.threshold = threshold      # mic level (RMS of 16-bit samples) that counts as speech
        self.volume = clean_volume(volume)   # everyone else's voices, in percent of normal
        self.mic_volume = clean_volume(mic_volume)   # how loud you are to others, in percent
        self.engine: VoiceEngine | None = None
        # called (from the network thread) after the in-game panel changes threshold or volume
        self.on_change = None

    def settings(self) -> dict:
        """Sensitivity step, voice volume and mic volume, as the in-game panel shows them."""
        return {"sens": sensitivity_level(self.threshold), "vol": self.volume, "gain": self.mic_volume}

    def apply(self, wanted: dict) -> bool:
        """Apply {"sens": 1-10, "vol": percent, "gain": percent} from the in-game panel.
        True if anything changed."""
        changed = False
        sens = wanted.get("sens")
        if isinstance(sens, int) and not isinstance(sens, bool) and sens != sensitivity_level(self.threshold):
            self.threshold = float(threshold_for(sens))
            changed = True
        vol = wanted.get("vol")
        if isinstance(vol, (int, float)) and not isinstance(vol, bool) and clean_volume(vol) != self.volume:
            self.volume = clean_volume(vol)
            changed = True
        gain = wanted.get("gain")
        if isinstance(gain, (int, float)) and not isinstance(gain, bool) and clean_volume(gain) != self.mic_volume:
            self.mic_volume = clean_volume(gain)
            changed = True
        if changed and self.on_change:
            try:
                self.on_change(self)
            except Exception:
                pass
        return changed

    def status(self) -> str:
        e = self.engine
        if not e or not e.running:
            return ""
        parts = ["mic muted" if self.muted else ("sending" if e.sending else "mic on")]
        talking = e.talking()
        if talking:
            parts.append("talking: " + ", ".join(talking))
        return " | ".join(parts)


class _Speaker:
    __slots__ = ("name", "buf", "gain", "last", "primed")

    def __init__(self, name):
        self.name = name
        self.buf = collections.deque()
        self.gain = 1.0
        self.last = 0.0
        self.primed = False


class VoiceEngine:
    def __init__(self, send, control: VoiceControl, log=print):
        self.send = send                # callable(bytes); must be safe to call from an audio thread
        self.control = control
        self.log = log
        self.speakers: dict[int, _Speaker] = {}
        self.lock = threading.Lock()
        self.running = False
        self.sending = False
        self.mic_level = 0              # what the in-game mic icon shows: 0, 20, ... 100
        self._level = 0.0
        self._seq = 0
        self._state = [0, 0]
        self._hang = 0
        self._streams = []

    def start(self):
        sd = load_sounddevice()
        try:
            inp = sd.RawInputStream(samplerate=RATE, blocksize=FRAME, channels=1, dtype="int16",
                                    callback=self._on_input)
            out = sd.RawOutputStream(samplerate=RATE, blocksize=FRAME, channels=1, dtype="int16",
                                     callback=self._on_output)
        except Exception as e:
            raise VoiceUnavailable(f"couldn't open the microphone/speakers at {RATE} Hz: {e}") from None
        self._streams = [inp, out]
        for s in self._streams:
            s.start()
        self.running = True
        self.control.engine = self
        self.log("voice chat on (use headphones to avoid echo)")

    def stop(self):
        self.running = False
        for s in self._streams:
            try:
                s.stop()
                s.close()
            except Exception:
                pass
        self._streams = []
        if self.control.engine is self:
            self.control.engine = None

    # audio threads -------------------------------------------------------------
    def _on_input(self, indata, frames, _time, _status):
        if self.control.muted:
            self._hang = 0
            self.sending = False
            self._meter(0.0)
            return
        samples = array.array("h", bytes(indata))
        level = rms(samples)
        if level >= self.control.threshold:
            self._hang = HANGOVER_FRAMES
        elif self._hang > 0:
            self._hang -= 1
        self._meter(level if self._hang > 0 else 0.0)
        if self._hang <= 0:
            if self.sending:            # reset the codec between bursts
                self._state = [0, 0]
            self.sending = False
            return
        self.sending = True
        self._seq += 1
        g = self.control.mic_volume / 100       # your mic volume (speech detection uses the raw level)
        if g != 1:
            samples = array.array("h", (32767 if v > 32767 else -32768 if v < -32768 else v
                                        for v in (int(x * g) for x in samples)))
        self.send(encode_frame(self._seq, samples, self._state))

    def _meter(self, level: float):
        """Update mic_level for the in-game mic icon, from the level of audio being sent (0 when
        nothing is): 20 at the threshold, up to 100 at 20 times louder. It falls back smoothly so
        the icon doesn't flicker."""
        target = 0.0
        if level > 0:
            ratio = max(level / max(self.control.threshold, 1.0), 1.0)
            target = 20 + 80 * min(math.log(ratio) / math.log(20), 1.0)
        self._level = max(target, self._level - LEVEL_FALL)
        self.mic_level = int(round(self._level / 20)) * 20

    def _on_output(self, outdata, frames, _time, _status):
        mix = [0] * frames
        with self.lock:
            for sp in self.speakers.values():
                if not sp.primed:
                    if len(sp.buf) >= PRIME_FRAMES:
                        sp.primed = True
                    else:
                        continue
                if not sp.buf:
                    sp.primed = False
                    continue
                samples = sp.buf.popleft()
                g = sp.gain * self.control.volume / 100
                if g <= 0:
                    continue
                for i in range(min(frames, len(samples))):
                    mix[i] += samples[i] * g
        out = array.array("h", (32767 if v > 32767 else -32768 if v < -32768 else int(v) for v in mix))
        outdata[:] = out.tobytes()

    # network thread ------------------------------------------------------------
    def receive(self, data: bytes):
        f = parse_forward(data)
        if not f:
            return
        sid, gain, name, payload = f
        d = decode_frame(payload)
        if not d:
            return
        _seq, samples = d
        with self.lock:
            sp = self.speakers.get(sid)
            if sp is None:
                sp = self.speakers[sid] = _Speaker(name)
            sp.name = name or sp.name
            sp.gain = gain
            sp.last = time.time()
            sp.buf.append(samples)
            while len(sp.buf) > MAX_BUFFERED:
                sp.buf.popleft()

    def talking(self) -> list[str]:
        now = time.time()
        with self.lock:
            return sorted(sp.name or "?" for sp in self.speakers.values()
                          if now - sp.last < TALKING_HOLD and sp.gain > 0)
