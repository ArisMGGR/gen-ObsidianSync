"""Sync engine tests on temporary folders. Run: venv\\Scripts\\python -m pytest tests"""

import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import DEFAULT_EXCLUDE, split_patterns  # noqa: E402
from manifest import MANIFEST_NAME, read_manifest  # noqa: E402
from sync_engine import (CONFLICT, KEEP_ARCHIVE, KEEP_BOTH, KEEP_COPY, TO_ARCHIVE,  # noqa: E402
                         TO_COPY, SyncError, make_plan, run_plan)

EXCLUDE = split_patterns(DEFAULT_EXCLUDE)


def write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    # make sure the modified time moves even on coarse clocks
    t = time.time_ns() + int(write.bump * 1e9)
    write.bump += 3
    os.utime(p, ns=(t, t))


write.bump = 0


def files(root: Path) -> dict[str, str]:
    out = {}
    for p in root.rglob("*"):
        if p.is_file() and p.name not in (MANIFEST_NAME, "workspace.json"):
            out[p.relative_to(root).as_posix()] = p.read_text(encoding="utf-8")
    return out


def sync(archive, copy, role="live", resolve=None):
    plan = make_plan(archive, copy, role, EXCLUDE)
    for c in plan.conflicts:
        c.resolution = resolve
    result = run_plan(plan)
    assert not result.errors, result.errors
    return plan, result


@pytest.fixture
def vault(tmp_path):
    archive, live, usb = tmp_path / "archive", tmp_path / "live", tmp_path / "usb"
    write(archive, "Daily/2026-12-01.md", "day one")
    write(archive, "Ideas.md", "ideas")
    write(archive, ".obsidian/app.json", "{}")
    write(archive, ".obsidian/workspace.json", "archive layout")
    (archive / "Empty Folder").mkdir()
    return archive, live, usb


def test_create_live_from_archive(vault):
    archive, live, _ = vault
    plan, _ = sync(archive, live)
    assert plan.first_sync and not plan.to_archive and not plan.conflicts
    assert files(live) == files(archive)
    assert not (live / ".obsidian/workspace.json").exists()
    assert (live / "Empty Folder").is_dir()
    assert make_plan(archive, live, "live", EXCLUDE).in_sync


def test_save_live_edits_new_and_deletes(vault):
    archive, live, _ = vault
    sync(archive, live)
    write(live, "Ideas.md", "better ideas")
    write(live, "Projects/New.md", "new")
    (live / "Daily/2026-12-01.md").unlink()
    plan = make_plan(archive, live, "live", EXCLUDE)
    kinds = {i.path: i.kind for i in plan.to_archive}
    assert kinds == {"Ideas.md": "changed", "Projects": "new", "Projects/New.md": "new",
                     "Daily/2026-12-01.md": "deleted"}
    assert not plan.to_copy
    run_plan(plan)
    assert files(archive)["Ideas.md"] == "better ideas"
    assert "Daily/2026-12-01.md" not in files(archive)
    assert make_plan(archive, live, "live", EXCLUDE).in_sync


def test_deleted_folder_is_removed(vault):
    archive, live, _ = vault
    sync(archive, live)
    (live / "Daily/2026-12-01.md").unlink()
    (live / "Daily").rmdir()
    sync(archive, live)
    assert not (archive / "Daily").exists()


def test_workspace_file_is_never_synced(vault):
    archive, live, _ = vault
    sync(archive, live)
    write(live, ".obsidian/workspace.json", "live layout")
    assert make_plan(archive, live, "live", EXCLUDE).in_sync
    assert (archive / ".obsidian/workspace.json").read_text() == "archive layout"


def test_usb_newer_flows_to_archive_then_live(vault):
    archive, live, usb = vault
    sync(archive, live)
    sync(archive, usb, "usb")
    write(usb, "Ideas.md", "edited on another PC")
    plan = make_plan(archive, usb, "usb", EXCLUDE)
    assert [i.direction for i in plan.items] == [TO_ARCHIVE]
    run_plan(plan)
    live_plan = make_plan(archive, live, "live", EXCLUDE)
    assert [i.direction for i in live_plan.items] == [TO_COPY]   # safe automatic update
    run_plan(live_plan)
    assert files(live)["Ideas.md"] == "edited on another PC"


def test_both_sides_changed_is_a_conflict(vault):
    archive, live, usb = vault
    sync(archive, live)
    sync(archive, usb, "usb")
    write(usb, "Ideas.md", "usb version")
    sync(archive, usb, "usb")
    write(live, "Ideas.md", "live version")
    plan = make_plan(archive, live, "live", EXCLUDE)
    assert [(i.path, i.direction) for i in plan.items] == [("Ideas.md", CONFLICT)]
    with pytest.raises(SyncError):
        run_plan(plan)                       # unresolved conflicts are refused


@pytest.mark.parametrize("choice,expected", [(KEEP_COPY, "live version"), (KEEP_ARCHIVE, "usb version")])
def test_conflict_resolution(vault, choice, expected):
    archive, live, usb = vault
    sync(archive, live)
    sync(archive, usb, "usb")
    write(usb, "Ideas.md", "usb version")
    sync(archive, usb, "usb")
    write(live, "Ideas.md", "live version")
    sync(archive, live, resolve=choice)
    assert files(archive)["Ideas.md"] == files(live)["Ideas.md"] == expected


def test_conflict_keep_both(vault):
    archive, live, usb = vault
    sync(archive, live)
    sync(archive, usb, "usb")
    write(usb, "Ideas.md", "usb version")
    sync(archive, usb, "usb")
    write(live, "Ideas.md", "live version")
    sync(archive, live, resolve=KEEP_BOTH)
    a, l = files(archive), files(live)
    assert a == l
    assert a["Ideas.md"] == "usb version"
    side = [k for k in a if k.startswith("Ideas (conflict Live")]
    assert len(side) == 1 and a[side[0]] == "live version"
    assert make_plan(archive, live, "live", EXCLUDE).in_sync


def test_same_change_on_both_sides_is_not_a_conflict(vault):
    archive, live, usb = vault
    sync(archive, live)
    sync(archive, usb, "usb")
    write(usb, "Ideas.md", "same")
    sync(archive, usb, "usb")
    write(live, "Ideas.md", "same")
    assert not make_plan(archive, live, "live", EXCLUDE).items


def test_rename_only_letter_case(vault):
    archive, live, _ = vault
    sync(archive, live)
    os.rename(live / "Ideas.md", live / "ideas_tmp.md")
    os.rename(live / "ideas_tmp.md", live / "IDEAS.md")
    sync(archive, live)
    names = os.listdir(archive)
    assert "IDEAS.md" in names and "Ideas.md" not in names


def test_rename_folder_letter_case(vault):
    archive, live, _ = vault
    sync(archive, live)
    os.rename(live / "Daily", live / "daily_tmp")
    os.rename(live / "daily_tmp", live / "DAILY")
    sync(archive, live)
    assert "DAILY" in os.listdir(archive)
    assert (archive / "DAILY" / "2026-12-01.md").read_text() == "day one"
    assert make_plan(archive, live, "live", EXCLUDE).in_sync


def test_existing_folder_without_manifest_is_merged(vault):
    archive, live, _ = vault
    write(live, "Ideas.md", "different")
    write(live, "Only Here.md", "x")
    plan = make_plan(archive, live, "live", EXCLUDE)
    by_path = {i.path: i.direction for i in plan.items}
    assert by_path["Ideas.md"] == CONFLICT     # never overwritten silently
    assert by_path["Only Here.md"] == TO_ARCHIVE


def test_file_changed_during_sync_is_skipped(vault):
    archive, live, usb = vault
    sync(archive, live)
    sync(archive, usb, "usb")
    write(usb, "Ideas.md", "from usb")
    sync(archive, usb, "usb")
    plan = make_plan(archive, live, "live", EXCLUDE)
    write(live, "Ideas.md", "typed while syncing")   # after the plan was made
    result = run_plan(plan)
    assert result.errors and files(live)["Ideas.md"] == "typed while syncing"
    # it comes back as a conflict next time instead of being lost
    assert [i.direction for i in make_plan(archive, live, "live", EXCLUDE).items] == [CONFLICT]


def test_wrong_folder_roles_are_refused(vault):
    archive, live, usb = vault
    sync(archive, live)
    with pytest.raises(SyncError):
        make_plan(archive, live, "usb", EXCLUDE)    # live folder picked as the USB
    with pytest.raises(SyncError):
        make_plan(live, archive, "live", EXCLUDE)   # folders swapped


def test_copy_from_another_archive_is_refused(vault, tmp_path):
    archive, live, _ = vault
    sync(archive, live)
    other = tmp_path / "other"
    write(other, "x.md", "x")
    sync(other, tmp_path / "other_live")
    with pytest.raises(SyncError):
        make_plan(archive, tmp_path / "other_live", "live", EXCLUDE)
    assert read_manifest(archive).vault_id != read_manifest(other).vault_id


def test_find_usb_new_and_synced_folders(vault, tmp_path, monkeypatch):
    import sync_engine
    archive, live, _ = vault
    usb_drive, pc_drive = tmp_path / "usbdrive", tmp_path / "pcdrive"
    (usb_drive / "OBS_EXT").mkdir(parents=True)
    (pc_drive / "OBS_EXT").mkdir(parents=True)
    monkeypatch.setattr(sync_engine, "_drive_letters", lambda: [str(pc_drive), str(usb_drive)])
    # pretend each temp folder is its own drive
    monkeypatch.setattr(sync_engine, "_drive_of", lambda path: (
        "p:" if str(path).startswith(str(pc_drive)) else
        "u:" if str(path).startswith(str(usb_drive)) else "c:"))
    # a fresh, never-synced folder is found, but not the one on the PC's own drive
    assert sync_engine.find_usb("OBS_EXT", None, [pc_drive / "x"]) == usb_drive / "OBS_EXT"
    # once synced, the marker wins on any drive
    sync(archive, pc_drive / "OBS_EXT", "usb")
    vid = sync_engine.archive_vault_id(archive)
    assert sync_engine.find_usb("OBS_EXT", vid, []) == pc_drive / "OBS_EXT"
