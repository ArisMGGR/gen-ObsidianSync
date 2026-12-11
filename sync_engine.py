"""Planning and running syncs between the archive and one copy (live or USB).

The archive is the hub. A copy's manifest records the state it was in the last
time it matched the archive (the common ancestor). Comparing the copy and the
archive against that ancestor, per file:

    only the copy changed     -> bring the change into the archive
    only the archive changed  -> bring the change into the copy
    both changed differently  -> conflict, the user decides
    both the same             -> nothing to do

So no button ever silently overwrites newer work on the other side; the
preview shows every change in both directions before anything is written.
"""

import ctypes
import logging
import os
import shutil
import string
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from manifest import (TMP_SUFFIX, Entry, Excluder, Manifest, read_manifest, same, scan,
                      write_manifest)

log = logging.getLogger(__name__)

TO_ARCHIVE = "to_archive"
TO_COPY = "to_copy"
CONFLICT = "conflict"

KEEP_COPY = "copy"         # conflict resolutions
KEEP_ARCHIVE = "archive"
KEEP_BOTH = "both"

ROLE_NAMES = {"live": "Live", "usb": "USB", "archive": "Archive"}


class SyncError(Exception):
    """A problem the user needs to fix before syncing (shown as a message)."""


@dataclass
class Item:
    path: str
    direction: str                 # TO_ARCHIVE, TO_COPY or CONFLICT
    copy_entry: Entry | None       # the file as it is in the copy now
    archive_entry: Entry | None    # the file as it is in the archive now
    resolution: str | None = None  # conflicts only

    @property
    def kind(self) -> str:
        """new / changed / deleted, from the point of view of the side being updated."""
        if self.direction == CONFLICT:
            if self.copy_entry is None:
                return "deleted in copy, changed in archive"
            if self.archive_entry is None:
                return "changed in copy, deleted in archive"
            return "changed in both"
        src, dst = ((self.copy_entry, self.archive_entry) if self.direction == TO_ARCHIVE
                    else (self.archive_entry, self.copy_entry))
        if src is None:
            return "deleted"
        return "new" if dst is None else "changed"

    @property
    def is_dir(self) -> bool:
        e = self.copy_entry or self.archive_entry
        return bool(e and e.is_dir)


@dataclass
class Plan:
    role: str
    copy_root: Path
    archive_root: Path
    vault_id: str
    first_sync: bool
    items: list[Item]
    copy_scan: dict[str, Entry]
    archive_scan: dict[str, Entry]
    excluder: Excluder

    @property
    def name(self) -> str:
        return ROLE_NAMES[self.role]

    def of(self, direction: str) -> list[Item]:
        return [i for i in self.items if i.direction == direction]

    @property
    def to_archive(self) -> list[Item]:
        return self.of(TO_ARCHIVE)

    @property
    def to_copy(self) -> list[Item]:
        return self.of(TO_COPY)

    @property
    def conflicts(self) -> list[Item]:
        return self.of(CONFLICT)

    @property
    def in_sync(self) -> bool:
        return not self.items and not self.first_sync


@dataclass
class Result:
    copied: int = 0
    deleted: int = 0
    archive_changed: bool = False
    copy_changed: bool = False
    errors: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- planning

def make_plan(archive_root: Path, copy_root: Path, role: str, exclude: list[str]) -> Plan:
    if not archive_root.is_dir():
        raise SyncError(f"The archive folder doesn't exist: {archive_root}")
    excluder = Excluder(exclude)

    try:
        archive_manifest = read_manifest(archive_root)
        copy_manifest = read_manifest(copy_root) if copy_root.is_dir() else None
    except ValueError as exc:               # damaged .vaultsync.json
        raise SyncError(str(exc)) from exc
    archive_existed = archive_manifest is not None
    if archive_manifest is None:
        archive_manifest = Manifest.new("archive")
    elif archive_manifest.role != "archive":
        raise SyncError(f"{archive_root} is a {archive_manifest.role} copy, not an archive. "
                        "Check ARCHIVE_DIR in the settings.")

    if copy_manifest is not None:
        if copy_manifest.role != role:
            raise SyncError(f"{copy_root} is set up as the {ROLE_NAMES.get(copy_manifest.role, '?')} "
                            f"copy, not the {ROLE_NAMES[role]} copy. Check the settings.")
        if archive_existed and copy_manifest.vault_id != archive_manifest.vault_id:
            raise SyncError(f"{copy_root} belongs to a different archive. "
                            "Choose another folder, or delete its .vaultsync.json to merge it in.")
        if not archive_existed:
            raise SyncError(f"{copy_root} was synced with an archive, but {archive_root} has never "
                            "been used as one. Check ARCHIVE_DIR in the settings.")

    ancestor = copy_manifest.entries if copy_manifest else {}
    archive_now = scan(archive_root, excluder, archive_manifest.entries)
    copy_now = scan(copy_root, excluder, ancestor)

    items = []
    for key in sorted(set(ancestor) | set(archive_now) | set(copy_now)):
        a, c, r = ancestor.get(key), copy_now.get(key), archive_now.get(key)
        if same(c, r):
            continue
        copy_changed, archive_changed = not same(c, a), not same(r, a)
        if copy_changed and not archive_changed:
            direction = TO_ARCHIVE
        elif archive_changed and not copy_changed:
            direction = TO_COPY
        else:
            direction = CONFLICT
        path = (c or r or a).path
        items.append(Item(path, direction, c, r))

    return Plan(role, copy_root, archive_root, archive_manifest.vault_id,
                copy_manifest is None, items, copy_now, archive_now, excluder)


# ---------------------------------------------------------------- running

def _unchanged_since_plan(path: Path, planned: Entry | None) -> bool:
    """True if path still looks the way it did when the plan was made."""
    if planned is None:
        return not path.exists()
    if planned.is_dir:
        return path.is_dir()
    try:
        st = path.stat()
    except FileNotFoundError:
        return False
    return st.st_size == planned.size and st.st_mtime_ns == planned.mtime_ns


def _real_name(path: Path) -> str | None:
    """The on-disk spelling of path's name (Windows ignores case), or None."""
    try:
        for name in os.listdir(path.parent):
            if name.casefold() == path.name.casefold():
                return name
    except FileNotFoundError:
        pass
    return None


def _copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + TMP_SUFFIX)
    shutil.copy2(src, tmp)
    existing = _real_name(dst)
    if existing is not None:
        old = dst.with_name(existing)
        if old.is_dir():
            raise SyncError(f"a folder is in the way: {old}")
        os.chmod(old, 0o666)               # clear read-only
        if existing != dst.name:           # only the letter case changed
            os.remove(old)
    os.replace(tmp, dst)


def _transfer(item: Item, src_root: Path, dst_root: Path, src_entry: Entry | None,
              dst_entry: Entry | None, to_archive: bool, result: Result) -> None:
    """Make dst look like src for one path: copy, create the folder, or delete."""
    src, dst = src_root / item.path, dst_root / item.path
    if not _unchanged_since_plan(dst, dst_entry):
        result.errors.append(f"Skipped {item.path}: it changed in {dst_root} during the sync.")
        return
    if src_entry is None:
        if dst_entry is None:
            return
        if dst_entry.is_dir:
            return                          # folders are removed last, once empty
        os.chmod(dst, 0o666)
        os.remove(dst)
        result.deleted += 1
    elif src_entry.is_dir:
        if dst_entry is not None and not dst_entry.is_dir:  # a file became a folder
            os.chmod(dst, 0o666)
            os.remove(dst)
        existing = _real_name(dst)
        if existing is not None and existing != dst.name:   # folder renamed by letter case
            os.rename(dst.with_name(existing), dst)
        dst.mkdir(parents=True, exist_ok=True)
        result.copied += 1
    else:
        if not _unchanged_since_plan(src, src_entry):
            result.errors.append(f"Skipped {item.path}: it changed in {src_root} during the sync.")
            return
        _copy_file(src, dst)
        result.copied += 1
    if to_archive:
        result.archive_changed = True
    else:
        result.copy_changed = True


def _conflict_name(path: str, role: str, *roots: Path) -> str:
    """A side name for a conflict copy that doesn't exist yet under any of roots."""
    stamp = datetime.now().strftime("%Y-%m-%d %H%M")
    folder, _, name = path.rpartition("/")
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    n = 1
    while True:
        tag = f"{stamp}" if n == 1 else f"{stamp} {n}"
        new = f"{stem} (conflict {ROLE_NAMES[role]} {tag})" + (f".{ext}" if ext else "")
        rel = f"{folder}/{new}" if folder else new
        if not any((root / rel).exists() for root in roots):
            return rel
        n += 1


def _remove_empty_dirs(plan: Plan, deleted_dirs: list[tuple[Path, str]], result: Result) -> None:
    for root, rel in sorted(deleted_dirs, key=lambda d: d[1].count("/"), reverse=True):
        path = root / rel
        try:
            path.rmdir()
            result.deleted += 1
            if root == plan.archive_root:
                result.archive_changed = True
            else:
                result.copy_changed = True
        except FileNotFoundError:
            pass
        except OSError:
            result.errors.append(f"Kept folder {rel} in {root}: it isn't empty.")


def run_plan(plan: Plan, progress: Callable[[int, int, str], None] | None = None) -> Result:
    """Apply a plan. Every conflict must have a resolution."""
    unresolved = [i.path for i in plan.conflicts if i.resolution is None]
    if unresolved:
        raise SyncError(f"{len(unresolved)} conflict(s) still need a decision.")

    result = Result()
    plan.copy_root.mkdir(parents=True, exist_ok=True)
    deleted_dirs: list[tuple[Path, str]] = []
    replaced_dirs: list[tuple] = []       # a folder that became a file: done last
    # Files and folders first (parents before children), deletions after.
    order = sorted(plan.items, key=lambda i: (i.path.count("/"), i.path.casefold()))
    total = len(order)

    for n, item in enumerate(order, 1):
        if progress:
            progress(n, total, item.path)
        try:
            direction = item.direction
            if direction == CONFLICT and item.resolution == KEEP_BOTH:
                _keep_both(plan, item, result)
                continue
            if direction == CONFLICT:
                direction = TO_ARCHIVE if item.resolution == KEEP_COPY else TO_COPY
            if direction == TO_ARCHIVE:
                src_root, dst_root, src_e, dst_e = plan.copy_root, plan.archive_root, item.copy_entry, item.archive_entry
            else:
                src_root, dst_root, src_e, dst_e = plan.archive_root, plan.copy_root, item.archive_entry, item.copy_entry
            if src_e is not None and not src_e.is_dir and dst_e is not None and dst_e.is_dir:
                # The folder's contents are deleted by deeper items; replace it afterwards.
                replaced_dirs.append((item, src_root, dst_root, src_e, direction == TO_ARCHIVE))
                continue
            _transfer(item, src_root, dst_root, src_e, dst_e, direction == TO_ARCHIVE, result)
            if src_e is None and dst_e is not None and dst_e.is_dir:
                deleted_dirs.append((dst_root, dst_e.path))
        except Exception as exc:  # one bad file must not stop the rest
            log.exception("Failed on %s", item.path)
            result.errors.append(f"{item.path}: {exc}")

    _remove_empty_dirs(plan, deleted_dirs, result)
    for item, src_root, dst_root, src_e, to_archive in replaced_dirs:
        try:
            (dst_root / item.path).rmdir()      # fails, and is reported, if not empty
            _transfer(item, src_root, dst_root, src_e, None, to_archive, result)
        except Exception as exc:
            log.exception("Failed on %s", item.path)
            result.errors.append(f"{item.path}: {exc}")
    save_manifests(plan)
    return result


def _keep_both(plan: Plan, item: Item, result: Result) -> None:
    """Archive's version keeps the name; the copy's version is saved beside it, in both."""
    if item.is_dir or item.copy_entry is None or item.archive_entry is None:
        raise SyncError("'Keep both' only works when both sides still have the file")
    side = _conflict_name(item.path, plan.role, plan.copy_root, plan.archive_root)
    copy_src = plan.copy_root / item.path
    if not _unchanged_since_plan(copy_src, item.copy_entry):
        result.errors.append(f"Skipped {item.path}: it changed during the sync.")
        return
    _copy_file(copy_src, plan.copy_root / side)
    _copy_file(copy_src, plan.archive_root / side)
    _copy_file(plan.archive_root / item.path, plan.copy_root / item.path)
    result.copied += 3
    result.archive_changed = result.copy_changed = True


def save_manifests(plan: Plan) -> None:
    """Rescan both sides and record the new common state.

    Only paths that really match on both sides go into the copy's manifest, so
    anything skipped or failed shows up again next time instead of being lost.
    """
    archive_now = scan(plan.archive_root, plan.excluder, plan.archive_scan)  # plan's hashes = cache
    copy_now = scan(plan.copy_root, plan.excluder, plan.copy_scan)
    write_manifest(plan.archive_root, Manifest("archive", plan.vault_id, "", archive_now))
    common = {k: e for k, e in copy_now.items() if same(e, archive_now.get(k))}
    write_manifest(plan.copy_root, Manifest(plan.role, plan.vault_id, "", common))


# ---------------------------------------------------------------- USB drive

def _drive_letters() -> list[str]:
    """Drive roots that are present, skipping CD drives (no 'insert disk' popups)."""
    kernel32 = ctypes.windll.kernel32
    kernel32.SetErrorMode(0x0001 | 0x8000)  # SEM_FAILCRITICALERRORS | SEM_NOOPENFILEERRORBOX
    mask = kernel32.GetLogicalDrives()
    roots = []
    for i, letter in enumerate(string.ascii_uppercase):
        if mask & (1 << i):
            root = f"{letter}:\\"
            if kernel32.GetDriveTypeW(root) not in (0, 1, 5):  # unknown, no root, CD-ROM
                roots.append(root)
    return roots


def _drive_of(path: Path) -> str:
    return path.resolve().drive.casefold()


def find_usb(relative: str, vault_id: str | None, avoid: list[Path] = ()) -> Path | None:
    """The USB vault folder.

    First choice: a drive with <relative>\\.vaultsync.json for this vault (synced before).
    Otherwise: a drive where the <relative> folder simply exists (new USB, not synced yet),
    skipping the Windows drive and the drives the archive and live vault are on. Removable
    drives are tried first, so a same-named folder on another internal disk is only used
    when no removable drive has one (some external hard disks report as fixed disks).
    """
    roots = _drive_letters()
    for root in roots:
        candidate = Path(root) / relative
        try:
            m = read_manifest(candidate)
        except (OSError, ValueError, KeyError):
            continue
        if m and m.role == "usb" and (vault_id is None or m.vault_id == vault_id):
            return candidate
    skip = {_drive_of(Path(os.environ.get("SystemDrive", "C:") + "\\"))}
    skip |= {_drive_of(Path(p)) for p in avoid if p}
    for root in sorted(roots, key=lambda r: not _is_removable(r)):   # stable: removable first
        if _drive_of(Path(root)) in skip:
            continue
        candidate = Path(root) / relative
        try:
            if candidate.is_dir():
                return candidate     # make_plan reports it if it belongs elsewhere
        except OSError:
            continue
    return None


def _is_removable(root: str) -> bool:
    return ctypes.windll.kernel32.GetDriveTypeW(root) == 2   # DRIVE_REMOVABLE


def removable_drives() -> list[str]:
    return [r for r in _drive_letters() if _is_removable(r)]


def archive_vault_id(archive_root: Path) -> str | None:
    try:
        m = read_manifest(archive_root)
    except (OSError, ValueError, KeyError):
        return None
    return m.vault_id if m else None


# ---------------------------------------------------------------- Obsidian

def vault_folders(root: Path, depth: int = 2) -> list[str]:
    """Relative folders under root (root itself = "") that are Obsidian vaults (have .obsidian)."""
    found = []

    def walk(folder: Path, rel: str, level: int):
        if (folder / ".obsidian").is_dir():
            found.append(rel)
        if level >= depth:
            return
        try:
            children = sorted(p for p in folder.iterdir() if p.is_dir() and not p.name.startswith("."))
        except OSError:
            return
        for child in children:
            walk(child, f"{rel}\\{child.name}" if rel else child.name, level + 1)

    walk(root, "", 0)
    return found


def obsidian_running() -> bool:
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Obsidian.exe", "/NH"],
                             capture_output=True, text=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "obsidian.exe" in out.casefold()
