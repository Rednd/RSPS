"""Edit a place's scripts before the host's Studio server opens it.

Player data: a place loaded from a file has no Roblox place id, so Studio refuses
DataStoreService ("You must publish this place to the web to access DataStore").
The host keeps players' data itself instead: in the copy of the place Studio
opens, every server script's

    game:GetService("DataStoreService")

becomes an expression that gives the RSPS stand-in (a ModuleScript the RSPS
plugin puts in ServerStorage) and falls back to the real service when the
plugin isn't there. It stays on one line, so error line numbers don't move.

Handles both place formats: .rbxlx (XML) and .rbxl (binary; chunks compressed
with LZ4 or zstd). In a binary place only the chunks holding changed scripts
are rewritten (zstd-compressed when available, otherwise stored uncompressed, which
the format also allows); the rest is copied byte for byte.
"""

from __future__ import annotations

import re
import struct
import xml.etree.ElementTree as ET

# server-side script classes; LocalScripts can't use DataStores anyway
SERVER_CLASSES = ("Script", "ModuleScript")

DATASTORE_CALL = re.compile(
    r"""game\s*:\s*(?:GetService|FindService)\s*\(\s*(["'])DataStoreService\1\s*\)"""
    r"""|game\s*\.\s*DataStoreService\b""")

# on one line; the server waits for the plugin's module (it starts just after game scripts)
STAND_IN = ('(game:GetService("RunService"):IsServer() and '
            'game:GetService("ServerStorage"):WaitForChild("RSPSDataStore", 20) and '
            'require(game:GetService("ServerStorage").RSPSDataStore) or '
            'game:GetService("DataStore" .. "Service"))')   # split so it isn't rewritten again


class PlaceError(Exception):
    pass


def rewrite_source(src: str) -> tuple[str, int]:
    """Point a script's DataStoreService uses at the RSPS stand-in. -> (source, uses)."""
    if "DataStoreService" not in src:
        return src, 0
    return DATASTORE_CALL.subn(STAND_IN, src)


def rewrite_place(data: bytes) -> tuple[bytes, int]:
    """-> (place, how many scripts were changed). Raises PlaceError if it can't be read."""
    if data[:8] == b"<roblox!":
        return _rewrite_binary(data)
    if data.lstrip()[:7] == b"<roblox":
        return _rewrite_xml(data)
    raise PlaceError("not a Roblox place file")


# --------------------------------------------------------------------------- XML (.rbxlx)

def _rewrite_xml(data: bytes) -> tuple[bytes, int]:
    if b"DataStoreService" not in data:
        return data, 0
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise PlaceError(f"unreadable .rbxlx: {e}") from None
    changed = 0
    for item in root.iter("Item"):
        if item.get("class") not in SERVER_CLASSES:
            continue
        props = item.find("Properties")
        if props is None:
            continue
        for prop in props:
            if prop.get("name") == "Source" and prop.text:
                new, n = rewrite_source(prop.text)
                if n:
                    prop.text = new
                    changed += 1
    if not changed:
        return data, 0
    return ET.tostring(root, encoding="utf-8"), changed


# --------------------------------------------------------------------------- binary (.rbxl)

HEADER_LEN = 32
CHUNK_HEADER = struct.Struct("<4sIII")   # name, compressed length (0 = stored), length, reserved
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
TYPE_STRING = 0x01


def _lz4_decompress(src: bytes, size: int) -> bytes:
    """LZ4 block format (no frame), as Roblox stores chunks."""
    out = bytearray()
    i, n = 0, len(src)
    while i < n:
        token = src[i]
        i += 1
        lit = token >> 4
        if lit == 15:
            while True:
                b = src[i]
                i += 1
                lit += b
                if b != 255:
                    break
        out += src[i:i + lit]
        i += lit
        if i >= n:
            break
        offset = src[i] | src[i + 1] << 8
        i += 2
        if offset == 0 or offset > len(out):
            raise PlaceError("corrupt LZ4 chunk")
        length = token & 15
        if length == 15:
            while True:
                b = src[i]
                i += 1
                length += b
                if b != 255:
                    break
        length += 4
        start = len(out) - offset
        if length <= offset:
            out += out[start:start + length]
        else:
            for k in range(length):
                out.append(out[start + k])
    if len(out) != size:
        raise PlaceError("corrupt LZ4 chunk (wrong size)")
    return bytes(out)


def _zstd_decompress(src: bytes) -> bytes:
    try:
        from compression import zstd     # Python 3.14+
        return zstd.decompress(src)
    except ImportError:
        pass
    try:
        import zstandard                 # pip install zstandard, for older Pythons
        return zstandard.ZstdDecompressor().decompress(src, max_output_size=1 << 30)
    except ImportError:
        raise PlaceError("this place is zstd-compressed, which needs Python 3.14 or newer "
                         "(or `pip install zstandard`)") from None


def _zstd_compress(data: bytes) -> bytes | None:
    """zstd-compressed, or None to store the chunk uncompressed (also valid, just bigger)."""
    try:
        from compression import zstd
        return zstd.compress(data)
    except ImportError:
        pass
    try:
        import zstandard
        return zstandard.ZstdCompressor().compress(data)
    except ImportError:
        return None


def _chunk_data(raw: bytes, clen: int, ulen: int) -> bytes:
    if clen == 0:
        return raw
    if raw[:4] == ZSTD_MAGIC:
        return _zstd_decompress(raw)
    return _lz4_decompress(raw, ulen)


def _read_strings(body: bytes, count: int) -> list[bytes] | None:
    out, p = [], 0
    for _ in range(count):
        if p + 4 > len(body):
            return None
        (n,) = struct.unpack_from("<I", body, p)
        out.append(body[p + 4:p + 4 + n])
        p += 4 + n
    return out if p == len(body) else None


def _rewrite_binary(data: bytes) -> tuple[bytes, int]:
    if len(data) < HEADER_LEN:
        raise PlaceError("truncated .rbxl")
    out = [data[:HEADER_LEN]]
    pos = HEADER_LEN
    classes: dict[int, tuple[str, int]] = {}     # class id -> (name, instance count)
    changed = 0
    while pos + CHUNK_HEADER.size <= len(data):
        name, clen, ulen, _ = CHUNK_HEADER.unpack_from(data, pos)
        start = pos
        body_at = pos + CHUNK_HEADER.size
        raw = data[body_at:body_at + (clen or ulen)]
        pos = body_at + (clen or ulen)
        if len(raw) != (clen or ulen):
            raise PlaceError("truncated .rbxl chunk")
        keep = data[start:pos]
        if name == b"INST":
            chunk = _chunk_data(raw, clen, ulen)
            cid, nlen = struct.unpack_from("<II", chunk, 0)
            cname = chunk[8:8 + nlen].decode("utf-8", "replace")
            count = struct.unpack_from("<I", chunk, 8 + nlen + 1)[0] if len(chunk) >= 13 + nlen else 0
            classes[cid] = (cname, count)
        elif name == b"PROP":
            new, n = _rewrite_prop(_chunk_data(raw, clen, ulen), classes)
            if n:
                packed = _zstd_compress(new)
                keep = (CHUNK_HEADER.pack(b"PROP", len(packed), len(new), 0) + packed if packed
                        else CHUNK_HEADER.pack(b"PROP", 0, len(new), 0) + new)
                changed += n
        out.append(keep)
        if name == b"END\x00":
            break
    if not changed:
        return data, 0
    out.append(data[pos:])
    return b"".join(out), changed


def _rewrite_prop(chunk: bytes, classes) -> tuple[bytes, int]:
    """A server scripts' Source chunk with DataStore uses rewritten -> (chunk, scripts changed)."""
    cid, nlen = struct.unpack_from("<II", chunk, 0)
    cls = classes.get(cid)
    if not cls or cls[0] not in SERVER_CLASSES or chunk[8:8 + nlen] != b"Source":
        return chunk, 0
    body = chunk[8 + nlen:]
    if not body or body[0] != TYPE_STRING or b"DataStoreService" not in body:
        return chunk, 0
    sources = _read_strings(body[1:], cls[1])
    if sources is None:
        raise PlaceError(f"unexpected Source data for {cls[0]}")
    edited, n_changed = [], 0
    for s in sources:
        if b"DataStoreService" in s:
            new, n = rewrite_source(s.decode("utf-8", "surrogateescape"))
            if n:
                s = new.encode("utf-8", "surrogateescape")
                n_changed += 1
        edited.append(s)
    if not n_changed:
        return chunk, 0
    return (chunk[:8 + nlen] + bytes([TYPE_STRING])
            + b"".join(struct.pack("<I", len(s)) + s for s in edited)), n_changed
