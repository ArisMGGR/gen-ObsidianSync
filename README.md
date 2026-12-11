# Obsidian Sync

A small Windows desktop app that keeps three copies of an Obsidian vault in step:

| Copy | What it is |
|---|---|
| **Archive** | Your existing vault, the master copy. Only this app writes to it, and Obsidian never opens it. |
| **Live** | The working copy you open and edit in Obsidian. |
| **USB** | A portable copy on a USB drive, for use on other PCs. |

## Buttons

- **Create Live from Archive**: first run. Copies the archive into the live folder.
- **Save Live → Archive**: saves your edits into the archive.
- **Send Archive → USB**: copies the archive onto the USB drive.
- **Update Archive from USB**: when the USB has newer notes (edited on another PC), brings them
  into the archive. The live vault is then updated right away, unless it has unsaved edits of its
  own. In that case, press **Save Live → Archive** to merge both.
- **Choose USB folder…**: first time with a USB drive, or a new one.

**Send Archive → USB** and **Update Archive from USB** both sync in both directions: each one
also brings over any changes waiting on the other side. They differ only in which one is
enabled for the current state. The preview lists both directions.

Each button first shows a preview of every file that will be added, changed or deleted.
Nothing is written until you press **Sync**.

## How it decides what's newer

Each copy has a small `.vaultsync.json` file in its root. For live and USB, this file records
what the folder looked like the last time it matched the archive. Comparing both sides against
that record shows, file by file, which side changed:

- **Only one side changed:** that change is copied over (new, edited and deleted notes alike).
- **Both sides changed the same file:** this is a **conflict**. You choose *keep Live/USB*,
  *keep Archive*, or *keep both*. Keep both saves the second version beside the first as
  `Note (conflict Live 2026-12-03 1530).md`. Nothing is overwritten silently.

The USB drive is found by its folder (`USB_VAULT_PATH`) and `.vaultsync.json`, so it still works
when Windows gives it a different drive letter. A USB folder that belongs to a different archive
is refused.

Files listed in `EXCLUDE` never sync and are never deleted. By default, this covers Obsidian's
per-device window layout (`.obsidian/workspace.json`), `.trash/` and Windows junk files.

## Install

Windows: double-click `Install.bat`. It finds Python 3.11–3.14, creates `venv`, installs the
requirements, asks for your folders (saved in `conf.env`), and creates an
`Obsidian Sync.lnk` shortcut in this folder. Copy the shortcut to your Desktop or Start menu.

To remove the shortcut: `Install.bat --uninstall`.

Manual setup, if you prefer:

```powershell
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

On first start without a `conf.env`, the app opens **Settings** so you can choose your folders.

## First use

1. In **Settings**, set **Archive** to your existing vault and **Live** to a new, empty folder.
2. Press **Create Live from Archive**.
3. In Obsidian, choose *Open folder as vault* and pick the **live** folder. Stop opening the
   archive in Obsidian.
4. Plug in the USB drive, press **Choose USB folder…**, and pick the drive (or a folder on it).

## Settings (`conf.env`)

| Key | Meaning |
|---|---|
| `ARCHIVE_DIR` | Your existing vault (the master copy) |
| `LIVE_DIR` | The folder Obsidian opens |
| `USB_VAULT_PATH` | Vault folder on the USB drive, without a drive letter (default `ObsidianVault`) |
| `EXCLUDE` | Patterns never synced, separated by `;`. Ending in `/` means a folder. |

Edit them in the app (**Settings**), by running `Install.bat` again, or by hand.
See `conf.env.example`.

## Logs

Every sync is logged to `logs/YYYY-MM-DD.log`. The **Logs** button opens the folder.

## Tests

```powershell
venv\Scripts\pip install -r requirements-dev.txt
venv\Scripts\python -m pytest tests
```

## Limitations

- Windows only.
- There is a single archive with no history: a deleted or replaced note is gone from the archive
  after a sync. The preview before each sync is the safety net, so read it.
- Empty folders are synced, but a folder is only deleted on the other side once it's empty
  there too.
- Notes are copied without encryption. Protect the USB drive yourself (e.g. BitLocker To Go)
  if needed.
- Avoid editing notes while a sync is running. Files that change mid-sync are skipped and show
  up again next time.

## License

MIT, see [LICENSE](LICENSE).
