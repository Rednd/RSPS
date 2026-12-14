"""Player data for hosted places: the host's stand-in for Roblox DataStores.

A hosted place has no Roblox place id, so its scripts can't use DataStoreService.
RSPS points them at a stand-in (rsps/companion/datastore.luau, see rsps/place.py),
which asks the RSPS plugin, which asks this store through the companion API.

One JSON file per place, in the RSPS config folder under playerdata/. Saved a moment
after each change and when hosting stops, by writing a new file and swapping it in,
so a crash can't leave half a save.

While a place is hosted its save file is locked (an OS lock on <file>.lock, released
when hosting stops or the process dies, even in a crash), so two hosts on one PC can't
both keep the same place's saves and overwrite each other's changes.

Layout: {"stores": {"<kind>|<name>|<scope>": {"<key>": {"v": value, "ver": n,
"c": created_ms, "u": updated_ms, "uids": [...], "meta": {...}}}}}
where kind is "s" (DataStore) or "o" (OrderedDataStore).
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

MAX_VALUE = 4 * 1024 * 1024      # Roblox's limit for one key's value (JSON characters)
MAX_KEY = 50
MAX_NAME = 50
SAVE_DELAY = 2.0                 # seconds between a change and writing the file


class StoreError(Exception):
    pass


def place_file_name(place: str) -> str:
    """Save file name for a place: its file name, made safe."""
    stem = Path(place).stem or "place"
    return re.sub(r"[^\w.-]+", "_", stem)[:80] + ".json"


class SaveLocked(StoreError):
    pass


def _lock(path: Path):
    """Hold an OS lock on `path` (made if missing) -> open file, or raise SaveLocked."""
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise SaveLocked("this place is already being hosted by another RSPS on this PC, which keeps its "
                         "saves; stop that one first") from None
    return f


class SaveStore:
    def __init__(self, path: Path | None):
        self.path = path
        self.stores: dict[str, dict[str, dict]] = {}
        self.dirty_since = 0.0
        self._lock = None
        if path is None:
            return
        # locked before reading, so a host that starts as another finishes reads its last saves
        self._lock = _lock(path.with_name(path.name + ".lock"))
        if path.exists():
            try:
                data = json.loads(path.read_text("utf-8"))
                if isinstance(data, dict) and isinstance(data.get("stores"), dict):
                    self.stores = {k: v for k, v in data["stores"].items() if isinstance(v, dict)}
            except (OSError, ValueError) as e:
                # keep the unreadable file for the host to look at; start empty
                self.close()
                raise StoreError(f"can't read player data {path}: {e}") from None

    def close(self):
        """Release the lock (after the last flush). The store can't be written after this."""
        if self._lock:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    self._lock.seek(0)
                    msvcrt.locking(self._lock.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            self._lock.close()     # closing also drops a flock
            self._lock = None
        self.path = None

    # ------------------------------------------------------------------ persistence
    def flush(self, force=False):
        """Write the file if something changed (SAVE_DELAY after the first change, or now)."""
        if not self.dirty_since or not self.path:
            return
        if not force and time.time() - self.dirty_since < SAVE_DELAY:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({"stores": self.stores}, separators=(",", ":")), "utf-8")
        tmp.replace(self.path)
        self.dirty_since = 0.0

    def _changed(self):
        if not self.dirty_since:
            self.dirty_since = time.time()

    def key_count(self) -> int:
        return sum(len(s) for s in self.stores.values())

    # ------------------------------------------------------------------ requests
    def handle(self, req: dict) -> dict:
        """One request from the plugin. -> {"ok": True, ...} or {"error": "..."}."""
        try:
            return {"ok": True, **self._handle(req)}
        except StoreError as e:
            return {"error": str(e)}

    def _store(self, req: dict, create: bool) -> dict | None:
        kind = "o" if req.get("kind") == "ordered" else "s"
        name = str(req.get("store", ""))
        scope = str(req.get("scope") or "global")
        if not name or len(name) > MAX_NAME or len(scope) > MAX_NAME:
            raise StoreError("DataStore name and scope must be 1 to 50 characters")
        sid = f"{kind}|{name}|{scope}"
        if sid not in self.stores and create:
            self.stores[sid] = {}
        return self.stores.get(sid)

    @staticmethod
    def _key(req: dict) -> str:
        key = req.get("key")
        if not isinstance(key, str) or not key or len(key) > MAX_KEY:
            raise StoreError("key must be 1 to 50 characters")
        return key

    @staticmethod
    def _info(e: dict | None) -> dict | None:
        if not e:
            return None
        return {"version": e["ver"], "created": e["c"], "updated": e["u"],
                "userids": e.get("uids") or [], "metadata": e.get("meta") or {}}

    def _check_value(self, req: dict, value):
        if req.get("kind") == "ordered":
            if not isinstance(value, int) or isinstance(value, bool):
                if isinstance(value, float) and value.is_integer():
                    return int(value)
                raise StoreError("OrderedDataStore values must be integers")
            return value
        if len(json.dumps(value, separators=(",", ":"))) > MAX_VALUE:
            raise StoreError("value is over the 4 MB limit")
        return value

    def _put(self, store: dict, key: str, value, req: dict) -> dict:
        now = int(time.time() * 1000)
        old = store.get(key)
        e = {"v": value, "ver": (old["ver"] + 1) if old else 1, "c": old["c"] if old else now, "u": now}
        uids = req.get("userids")
        if isinstance(uids, list):
            e["uids"] = [u for u in uids if isinstance(u, int) and not isinstance(u, bool)][:4]
        elif old and old.get("uids"):
            e["uids"] = old["uids"]
        meta = req.get("metadata")
        if isinstance(meta, dict) and meta:
            e["meta"] = meta
        store[key] = e
        self._changed()
        return e

    def _handle(self, req: dict) -> dict:
        op = req.get("op")
        if op == "get":
            store = self._store(req, False)
            e = store.get(self._key(req)) if store is not None else None
            return {"value": e["v"] if e else None, "info": self._info(e)}
        if op == "set":
            store = self._store(req, True)
            key = self._key(req)
            value = self._check_value(req, req.get("value"))
            want = req.get("if_version")      # UpdateAsync: only if nobody changed it meanwhile
            if want is not None:
                cur = store.get(key)
                if (cur["ver"] if cur else 0) != want:
                    return {"conflict": True}
            if value is None:
                raise StoreError("can't save nil; use RemoveAsync")
            return {"info": self._info(self._put(store, key, value, req))}
        if op == "increment":
            store = self._store(req, True)
            key = self._key(req)
            delta = req.get("delta", 1)
            if not isinstance(delta, (int, float)) or isinstance(delta, bool):
                raise StoreError("IncrementAsync's delta must be a number")
            cur = store.get(key)
            base = cur["v"] if cur else 0
            if not isinstance(base, (int, float)) or isinstance(base, bool):
                raise StoreError("IncrementAsync on a value that isn't a number")
            value = self._check_value(req, int(base + delta))
            e = self._put(store, key, value, req)
            return {"value": e["v"], "info": self._info(e)}
        if op == "remove":
            store = self._store(req, False)
            key = self._key(req)
            e = store.pop(key, None) if store is not None else None
            if e:
                self._changed()
            return {"value": e["v"] if e else None, "info": self._info(e)}
        if op == "sorted":
            store = self._store(req, False) or {}
            items = [(k, e["v"]) for k, e in store.items() if isinstance(e["v"], (int, float))]
            lo, hi = req.get("min"), req.get("max")
            if isinstance(lo, (int, float)):
                items = [i for i in items if i[1] >= lo]
            if isinstance(hi, (int, float)):
                items = [i for i in items if i[1] <= hi]
            items.sort(key=lambda i: (i[1], i[0]), reverse=not req.get("ascending"))
            size = max(1, min(100, int(req.get("size") or 50)))
            start = max(0, int(req.get("page") or 0)) * size
            page = items[start:start + size]
            return {"items": [{"key": k, "value": v} for k, v in page], "finished": start + size >= len(items)}
        if op == "list":
            prefix = str(req.get("prefix") or "")
            store = self._store(req, False) or {}
            keys = sorted(k for k in store if k.startswith(prefix))
            size = max(1, min(100, int(req.get("size") or 50)))
            start = max(0, int(req.get("page") or 0)) * size
            return {"keys": keys[start:start + size], "finished": start + size >= len(keys)}
        raise StoreError(f"unknown request {op!r}")
