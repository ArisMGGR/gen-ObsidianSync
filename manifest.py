"""Scanning a vault folder, and its .vaultsync.json manifest.

Each copy (archive, live, USB) keeps a manifest in its root. For live and USB
it records what the folder looked like the last time it matched the archive,
which is how the sync engine tells "changed here" from "changed there".
"""

import hashlib
import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatchcase
from pathlib import Path

MANIFEST_NAME = ".vaultsync.json"
TMP_SUFFIX = ".vstmp"
DIR_HASH = "<dir>"
ALWAYS_EXCLUDED = [MANIFEST_NAME, MANIFEST_NAME + TMP_SUFFIX, "*" + TMP_SUFFIX]
FORMAT_VERSION = 1


@dataclass(frozen=True)
class Entry:
    path: str       # relative, "/" separators, real letter case
    size: int
    mtime_ns: int
    hash: str       # sha256 hex, or DIR_HASH for a folder

    @property
    def is_dir(self) -> bool:
        return self.hash == DIR_HASH


def key_of(rel: str) -> str:
    """Windows paths ignore case, so entries are matched case-insensitively."""
    return rel.casefold()


def same(a: Entry | None, b: Entry | None) -> bool:
    """Same content and same spelling (a rename that only changes letter case counts)."""
    if a is None or b is None:
        return a is b
    return a.hash == b.hash and a.path == b.path


class Excluder:
    """Decides which paths are left out of syncing."""

    def __init__(self, patterns: list[str]):
        self.folders, self.names, self.paths = [], [], []
        for p in list(patterns) + ALWAYS_EXCLUDED:
            p = p.strip().replace("\\", "/").casefold()
            if not p:
                continue
            if p.endswith("/"):
                self.folders.append(p.strip("/"))
            elif "/" in p:
                self.paths.append(p.strip("/"))
            else:
                self.names.append(p)

    def __call__(self, rel: str) -> bool:
        rel = rel.casefold()
        name = rel.rsplit("/", 1)[-1]
        # Folder and path patterns match at any depth, so a vault kept in a
        # subfolder (e.g. Archive/General_V/.obsidian/...) is covered too.
        parts = rel.split("/")
        tails = ["/".join(parts[i:]) for i in range(len(parts))]
        for pattern in self.folders + self.paths:
            for tail in tails:
                if fnmatchcase(tail, pattern) or tail.startswith(pattern + "/"):
                    return True
        return any(fnmatchcase(name, n) for n in self.names)


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def scan(root: Path, excluder: Excluder, cache: dict[str, Entry] | None = None) -> dict[str, Entry]:
    """List every file and folder under root, keyed by key_of(path).

    A file whose size and modified time match the cache keeps its cached hash,
    so only new or changed files are read.
    """
    cache = cache or {}
    found: dict[str, Entry] = {}
    if not root.is_dir():
        return found
    def unreadable(exc: OSError):
        # A folder that can't be listed must stop the scan; skipping it would
        # make its files look deleted and the sync would delete them elsewhere.
        raise exc

    for dirpath, dirnames, filenames in os.walk(root, onerror=unreadable):
        base = Path(dirpath)
        rel_base = base.relative_to(root).as_posix()
        rel_base = "" if rel_base == "." else rel_base + "/"
        kept = []
        for d in dirnames:
            rel = rel_base + d
            if excluder(rel) or (base / d).is_symlink():
                continue
            kept.append(d)
            found[key_of(rel)] = Entry(rel, 0, 0, DIR_HASH)
        dirnames[:] = kept
        for name in filenames:
            rel = rel_base + name
            if excluder(rel):
                continue
            path = base / name
            st = path.stat()
            old = cache.get(key_of(rel))
            if old and not old.is_dir and old.size == st.st_size and old.mtime_ns == st.st_mtime_ns:
                digest = old.hash
            else:
                digest = file_hash(path)
            found[key_of(rel)] = Entry(rel, st.st_size, st.st_mtime_ns, digest)
    return found


@dataclass
class Manifest:
    role: str                   # "archive", "live" or "usb"
    vault_id: str               # shared by an archive and every copy made from it
    updated: str
    entries: dict[str, Entry]

    @staticmethod
    def new(role: str, vault_id: str | None = None) -> "Manifest":
        return Manifest(role, vault_id or uuid.uuid4().hex, "", {})


def read_manifest(root: Path) -> Manifest | None:
    path = root / MANIFEST_NAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        entries = {}
        for e in data.get("entries", []):
            entry = Entry(e["path"], e["size"], e["mtime_ns"], e["hash"])
            entries[key_of(entry.path)] = entry
        return Manifest(data["role"], data["vault_id"], data.get("updated", ""), entries)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"{path} is damaged ({type(exc).__name__}: {exc}). "
                         "Delete it to sync this folder again as a new copy.") from exc


def write_manifest(root: Path, manifest: Manifest) -> None:
    manifest.updated = datetime.now().isoformat(timespec="seconds")
    data = {
        "format": FORMAT_VERSION,
        "role": manifest.role,
        "vault_id": manifest.vault_id,
        "updated": manifest.updated,
        "entries": [
            {"path": e.path, "size": e.size, "mtime_ns": e.mtime_ns, "hash": e.hash}
            for e in sorted(manifest.entries.values(), key=lambda e: e.path.casefold())
        ],
    }
    path = root / MANIFEST_NAME
    tmp = path.with_name(path.name + TMP_SUFFIX)
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)
