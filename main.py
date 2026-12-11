"""Obsidian Sync: keep an archive vault, a live vault and a USB copy in step."""

import ctypes
import logging
import os
import queue
import threading
import time
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

import config
import theme as t
from logger import LOG_DIR, setup_logging
from manifest import read_manifest
from sync_engine import (KEEP_ARCHIVE, KEEP_BOTH, KEEP_COPY, Plan, SyncError,
                         archive_vault_id, find_usb, make_plan, obsidian_running, run_plan,
                         removable_drives, vault_folders)

APP_NAME = "Obsidian Sync"
APP_ID = "Obsidian Sync.App"        # same as SHORTCUT_APP_ID in setup_wizard.py
USB_POLL_MS = 3000
FOCUS_REFRESH_SECONDS = 5
ICON = Path(__file__).resolve().parent / "assets" / "app.ico"

log = logging.getLogger("obsidian-sync")


def set_icon(window):
    """customtkinter puts its own icon on every window after ~200 ms; replace it after that."""
    if ICON.exists():
        window.after(300, lambda: window.winfo_exists() and window.iconbitmap(str(ICON)))


# ---------------------------------------------------------------- background work

class Worker:
    """Runs one job at a time off the UI thread; results come back through a queue."""

    def __init__(self, app: ctk.CTk):
        self.app = app
        self.events: queue.Queue = queue.Queue()
        self.running = 0            # jobs started and not yet finished
        app.after(100, self._pump)

    @property
    def busy(self) -> bool:
        return self.running > 0

    def start(self, job, on_done, on_error=None):
        self.running += 1

        def run():
            try:
                self.events.put(("done", on_done, job()))
            except Exception as exc:
                if not isinstance(exc, SyncError):
                    log.exception("Background job failed")
                self.events.put(("error", on_error, exc))

        threading.Thread(target=run, daemon=True).start()

    def progress(self, n, total, text):
        self.events.put(("progress", n, total, text))

    def _pump(self):
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "progress":
                    self.app.show_progress(*event[1:])
                elif event[0] == "log":
                    self.app.append_log(event[1])
                else:
                    kind, callback, value = event
                    self.running -= 1
                    if kind == "error" and callback is None:
                        self.app.show_error(value)
                    elif callback:
                        callback(value)
        except queue.Empty:
            pass
        self.app.after(100, self._pump)


class QueueLogHandler(logging.Handler):
    """Mirrors log lines into the activity panel (via the worker queue)."""

    def __init__(self, events: queue.Queue):
        super().__init__(logging.INFO)
        self.events = events
        self.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))

    def emit(self, record):
        if record.name.startswith(("obsidian-sync", "sync_engine")):
            self.events.put(("log", self.format(record)))


# ---------------------------------------------------------------- widgets

def label(master, text="", size=13, color=t.TEXT, bold=False, **kw):
    return ctk.CTkLabel(master, text=text, text_color=color, anchor="w", justify="left",
                        font=ctk.CTkFont(t.FONT, size, "bold" if bold else "normal"), **kw)


class VaultCard(ctk.CTkFrame):
    def __init__(self, master, title: str, subtitle: str):
        super().__init__(master, fg_color=t.SURFACE, border_color=t.BORDER, border_width=1, corner_radius=10)
        self.grid_columnconfigure(0, weight=1)
        head = ctk.CTkFrame(self, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 0))
        head.grid_columnconfigure(0, weight=1)
        label(head, title, 18, bold=True).grid(row=0, column=0, sticky="w")
        self.open_btn = ctk.CTkButton(head, text="Open folder", width=90, height=24,
                                      font=ctk.CTkFont(t.FONT, 11), **t.dark_button())
        self.open_btn.grid(row=0, column=1, sticky="e")
        label(self, subtitle, 11, t.TEXT_MUTED).grid(row=1, column=0, sticky="ew", padx=16)
        self.path = label(self, "", 11, t.TEXT_MUTED, wraplength=260)
        self.path.grid(row=2, column=0, sticky="ew", padx=16, pady=(8, 0))
        self.status = label(self, "", 15, bold=True, wraplength=260)
        self.status.grid(row=3, column=0, sticky="ew", padx=16, pady=(12, 0))
        self.detail = label(self, "", 12, t.TEXT_MUTED, wraplength=260)
        self.detail.grid(row=4, column=0, sticky="ew", padx=16, pady=(2, 0))
        self.grid_rowconfigure(5, weight=1)
        self.buttons = ctk.CTkFrame(self, fg_color="transparent")
        self.buttons.grid(row=6, column=0, sticky="ew", padx=16, pady=16)
        self.buttons.grid_columnconfigure(0, weight=1)
        self.folder: Path | None = None
        self.open_btn.configure(command=self._open)

    def _open(self):
        if self.folder and self.folder.is_dir():
            os.startfile(self.folder)

    def set(self, path, status, detail="", tone="muted"):
        self.folder = Path(path) if path else None
        self.path.configure(text=str(path) if path else "Not set")
        color = {"ok": t.OK, "action": t.ACCENT_HOVER, "error": t.DANGER, "muted": t.TEXT_MUTED}[tone]
        prefix = {"ok": "✓  ", "error": "!  "}.get(tone, "")
        self.status.configure(text=prefix + status, text_color=color)
        self.detail.configure(text=detail)
        self.open_btn.configure(state="normal" if self.folder and self.folder.is_dir() else "disabled")

    def add_button(self, text, command, primary=True):
        style = t.primary_button() if primary else t.dark_button()
        b = ctk.CTkButton(self.buttons, text=text, height=36, command=command,
                          font=ctk.CTkFont(t.FONT, 13, "bold" if primary else "normal"), **style)
        b.grid(row=len(self.buttons.winfo_children()), column=0, sticky="ew", pady=(0, 8))
        return b


def describe(items) -> str:
    counts = {}
    for i in items:
        if not i.is_dir or i.kind != "changed":
            counts[i.kind] = counts.get(i.kind, 0) + 1
    order = ["changed", "new", "deleted"]
    return ", ".join(f"{counts[k]} {k}" for k in order if k in counts) or "folders only"


# ---------------------------------------------------------------- dialogs

class PreviewDialog(ctk.CTkToplevel):
    """Shows every change a sync will make; conflicts need a choice before Sync is allowed."""

    MAX_CONFLICT_ROWS = 200

    def __init__(self, app, plan: Plan, title: str, on_confirm):
        super().__init__(app, fg_color=t.BG)
        set_icon(self)
        self.plan, self.on_confirm = plan, on_confirm
        self.title(title)
        self.geometry("760x620")
        self.minsize(620, 460)
        self.transient(app)
        self.grid_columnconfigure(0, weight=1)
        name = plan.name
        row = 0

        label(self, title, 20, bold=True).grid(row=row, column=0, sticky="ew", padx=20, pady=(18, 2))
        row += 1
        summary = []
        if plan.to_archive:
            summary.append(f"Into Archive from {name}: {describe(plan.to_archive)}")
        if plan.to_copy:
            summary.append(f"Into {name} from Archive: {describe(plan.to_copy)}")
        if plan.conflicts:
            summary.append(f"Conflicts: {len(plan.conflicts)} (changed on both sides, choose below)")
        if plan.first_sync and not plan.items:
            summary.append(f"{name} already matches the archive; this just links them.")
        label(self, "\n".join(summary), 13, t.TEXT_MUTED).grid(row=row, column=0, sticky="ew", padx=20)
        row += 1

        if obsidian_running() and plan.role == "live" and (plan.to_copy or plan.conflicts):
            label(self, "!  Obsidian is open. That's fine, but don't edit notes until the sync finishes.",
                  12, t.DANGER).grid(row=row, column=0, sticky="ew", padx=20, pady=(8, 0))
            row += 1

        self.choices: list[tuple] = []
        if plan.conflicts:
            row = self._conflicts(row)

        box = ctk.CTkTextbox(self, fg_color=t.SURFACE, text_color=t.TEXT, border_color=t.BORDER,
                             border_width=1, font=ctk.CTkFont("Consolas", 12), wrap="none")
        box.grid(row=row, column=0, sticky="nsew", padx=20, pady=(12, 0))
        self.grid_rowconfigure(row, weight=1)
        row += 1
        box.insert("end", self._listing())
        box.configure(state="disabled")

        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=row, column=0, sticky="ew", padx=20, pady=16)
        bar.grid_columnconfigure(0, weight=1)
        ctk.CTkButton(bar, text="Cancel", width=110, command=self.destroy, **t.dark_button()).grid(
            row=0, column=1, padx=(0, 10))
        self.ok = ctk.CTkButton(bar, text="Sync", width=140, command=self._confirm,
                                font=ctk.CTkFont(t.FONT, 13, "bold"), **t.primary_button())
        self.ok.grid(row=0, column=2)
        self._update_ok()
        self.after(50, self._modal)

    def _modal(self):
        self.lift()
        self.focus_force()
        self.grab_set()

    def _conflicts(self, row):
        name = self.plan.name
        frame = ctk.CTkFrame(self, fg_color=t.SURFACE, border_color=t.ACCENT, border_width=1, corner_radius=8)
        frame.grid(row=row, column=0, sticky="ew", padx=20, pady=(12, 0))
        frame.grid_columnconfigure(0, weight=1)
        top = ctk.CTkFrame(frame, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 4))
        top.grid_columnconfigure(0, weight=1)
        label(top, "Conflicts: pick which version to keep", 14, bold=True).grid(row=0, column=0, sticky="w")
        for col, (text, value) in enumerate([(f"All: {name}", KEEP_COPY), ("All: Archive", KEEP_ARCHIVE),
                                             ("All: keep both", KEEP_BOTH)], 1):
            ctk.CTkButton(top, text=text, width=96, height=24, font=ctk.CTkFont(t.FONT, 11),
                          command=lambda v=value: self._set_all(v), **t.dark_button()).grid(
                row=0, column=col, padx=(6, 0))

        rows = ctk.CTkScrollableFrame(frame, fg_color="transparent", height=min(46 * len(self.plan.conflicts), 190))
        rows.grid(row=1, column=0, sticky="ew", padx=6, pady=(0, 8))
        rows.grid_columnconfigure(0, weight=1)
        labels = {KEEP_COPY: f"Keep {name}", KEEP_ARCHIVE: "Keep Archive", KEEP_BOTH: "Keep both"}
        for n, item in enumerate(self.plan.conflicts[: self.MAX_CONFLICT_ROWS]):
            options = [KEEP_COPY, KEEP_ARCHIVE]
            if item.copy_entry and item.archive_entry and not item.is_dir:
                options.append(KEEP_BOTH)
            label(rows, f"{item.path}\n{item.kind.replace('copy', name).replace('archive', 'Archive')}",
                  12, wraplength=380).grid(row=n, column=0, sticky="ew", padx=6, pady=4)
            seg = ctk.CTkSegmentedButton(rows, values=[labels[o] for o in options],
                                         selected_color=t.ACCENT, selected_hover_color=t.ACCENT_HOVER,
                                         unselected_color=t.SURFACE_HI, unselected_hover_color=t.BORDER,
                                         fg_color=t.SURFACE_HI, text_color=t.TEXT,
                                         command=lambda v, i=item: self._choose(i, v))
            seg.grid(row=n, column=1, sticky="e", padx=6)
            self.choices.append((item, seg, labels, options))
        hidden = len(self.plan.conflicts) - self.MAX_CONFLICT_ROWS
        if hidden > 0:
            label(frame, f"…and {hidden} more. Use the 'All' buttons to decide them.", 11, t.TEXT_MUTED).grid(
                row=2, column=0, sticky="ew", padx=12, pady=(0, 8))
        return row + 1

    def _choose(self, item, text):
        for it, seg, labels, options in self.choices:
            if it is item:
                item.resolution = next(o for o in options if labels[o] == text)
        self._update_ok()

    def _set_all(self, value):
        for item in self.plan.conflicts:
            ok = value != KEEP_BOTH or (item.copy_entry and item.archive_entry and not item.is_dir)
            # Keep both isn't possible when one side deleted the file: keep the side that
            # still has it, so "keep both" never deletes an edited note.
            item.resolution = value if ok else (KEEP_COPY if item.archive_entry is None else KEEP_ARCHIVE)
        for item, seg, labels, options in self.choices:
            seg.set(labels[item.resolution])
        self._update_ok()

    def _update_ok(self):
        missing = sum(1 for c in self.plan.conflicts if c.resolution is None)
        self.ok.configure(state="disabled" if missing else "normal",
                          fg_color=t.SURFACE_HI if missing else t.ACCENT,
                          text=f"{missing} to decide" if missing else "Sync")

    def _listing(self) -> str:
        name = self.plan.name
        marks = {"new": "+", "changed": "~", "deleted": "-"}
        lines = []
        for title, items in ((f"Into Archive  (from {name})", self.plan.to_archive),
                             (f"Into {name}  (from Archive)", self.plan.to_copy)):
            if items:
                lines.append(f"{title}: {len(items)}")
                for i in items:
                    lines.append(f"  {marks[i.kind]} {i.path}{'/' if i.is_dir else ''}")
                lines.append("")
        if self.plan.conflicts:
            lines.append(f"Conflicts: {len(self.plan.conflicts)}")
            lines += [f"  ! {i.path}" for i in self.plan.conflicts]
        lines.append("")
        lines.append("+ new   ~ changed   - deleted")
        return "\n".join(lines)

    def _confirm(self):
        self.grab_release()
        self.destroy()
        self.on_confirm(self.plan)


class SettingsDialog(ctk.CTkToplevel):
    def __init__(self, app, settings: config.Settings, on_save):
        super().__init__(app, fg_color=t.BG)
        set_icon(self)
        self.on_save = on_save
        self.title("Settings")
        self.geometry("680x470")
        self.transient(app)
        self.grid_columnconfigure(1, weight=1)
        label(self, "Settings", 20, bold=True).grid(row=0, column=0, columnspan=3, sticky="ew", padx=20, pady=(18, 10))

        self.archive = self._row(1, "Archive vault", settings.archive_dir,
                                 "Your existing vault. Only this app writes to it; don't open it in Obsidian.", True)
        self.live = self._row(3, "Live vault", settings.live_dir,
                              "The folder you open in Obsidian. Created from the archive if it doesn't exist.", True)
        self.usb = self._row(5, "USB folder", settings.usb_vault_path,
                             "Vault folder on the USB drive, without the drive letter (e.g. ObsidianVault).", False)
        self.exclude = self._row(7, "Never sync", ";".join(settings.exclude),
                                 'Separated by ";". Ending in "/" means a folder.', False)
        self.error = label(self, "", 12, t.DANGER, wraplength=620)
        self.error.grid(row=9, column=0, columnspan=3, sticky="ew", padx=20, pady=(6, 0))
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=10, column=0, columnspan=3, sticky="e", padx=20, pady=16)
        ctk.CTkButton(bar, text="Cancel", width=110, command=self.destroy, **t.dark_button()).grid(row=0, column=0, padx=(0, 10))
        ctk.CTkButton(bar, text="Save", width=120, command=self._save, **t.primary_button()).grid(row=0, column=1)
        self.after(50, lambda: (self.lift(), self.focus_force(), self.grab_set()))

    def _row(self, row, title, value, hint, browse):
        label(self, title, 13, bold=True).grid(row=row, column=0, sticky="w", padx=(20, 10))
        entry = ctk.CTkEntry(self, fg_color=t.SURFACE, border_color=t.BORDER, text_color=t.TEXT, height=32)
        entry.insert(0, value)
        entry.grid(row=row, column=1, sticky="ew", columnspan=1 if browse else 2, padx=(0, 20 if not browse else 8))
        if browse:
            ctk.CTkButton(self, text="Browse…", width=80, command=lambda: self._browse(entry),
                          **t.dark_button()).grid(row=row, column=2, padx=(0, 20))
        label(self, hint, 11, t.TEXT_MUTED).grid(row=row + 1, column=1, columnspan=2, sticky="ew", pady=(2, 10))
        return entry

    def _browse(self, entry):
        folder = filedialog.askdirectory(parent=self, initialdir=entry.get() or str(Path.home()))
        if folder:
            entry.delete(0, "end")
            entry.insert(0, str(Path(folder)))

    def _save(self):
        s = config.Settings(self.archive.get().strip(), self.live.get().strip(),
                            self.usb.get().strip() or config.DEFAULT_USB_PATH,
                            config.split_patterns(self.exclude.get()))
        issues = config.problems(s)
        if issues:
            self.error.configure(text="!  " + "\n!  ".join(issues))
            return
        config.save(s)
        self.grab_release()
        self.destroy()
        self.on_save(s)


# ---------------------------------------------------------------- main window

class App(ctk.CTk):
    def __init__(self):
        super().__init__(fg_color=t.BG)
        set_icon(self)
        self.title(APP_NAME)
        self.geometry("1000x700")
        self.minsize(900, 600)
        self.settings = config.load()
        self.worker = Worker(self)
        logging.getLogger().addHandler(QueueLogHandler(self.worker.events))
        self.live_plan: Plan | None = None
        self.usb_plan: Plan | None = None
        self.usb_root: Path | None = None
        self.drive_mask = None
        self.last_refresh = 0.0
        self._build()
        self.after(300, self._startup)
        self.after(USB_POLL_MS, self._poll_drives)
        self.bind("<FocusIn>", self._on_focus)

    # ---- layout

    def _build(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        head = ctk.CTkFrame(self, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=24, pady=(20, 4))
        head.grid_columnconfigure(1, weight=1)
        ctk.CTkFrame(head, fg_color=t.ACCENT, width=6, height=34, corner_radius=3).grid(row=0, column=0, padx=(0, 12))
        label(head, APP_NAME, 24, bold=True).grid(row=0, column=1, sticky="w")
        self.refresh_btn = ctk.CTkButton(head, text="Refresh", width=90, command=self.refresh, **t.dark_button())
        self.refresh_btn.grid(row=0, column=2, padx=(0, 8))
        ctk.CTkButton(head, text="Settings", width=90, command=self.open_settings, **t.dark_button()).grid(
            row=0, column=3, padx=(0, 8))
        ctk.CTkButton(head, text="Logs", width=70, command=lambda: os.startfile(LOG_DIR), **t.dark_button()).grid(
            row=0, column=4)

        cards = ctk.CTkFrame(self, fg_color="transparent")
        cards.grid(row=1, column=0, sticky="ew", padx=18, pady=(10, 0))
        for i in range(3):
            cards.grid_columnconfigure(i, weight=1, uniform="card")
        self.archive_card = VaultCard(cards, "Archive", "Master copy, written only by this app")
        self.live_card = VaultCard(cards, "Live", "The vault you open in Obsidian")
        self.usb_card = VaultCard(cards, "USB", "Portable copy")
        for i, card in enumerate((self.archive_card, self.live_card, self.usb_card)):
            card.grid(row=0, column=i, sticky="nsew", padx=6)
            card.configure(height=300)

        self.live_btn = self.live_card.add_button("Save Live → Archive", self.sync_live)
        self.send_btn = self.usb_card.add_button("Send Archive → USB", lambda: self.sync_usb("send"))
        self.pull_btn = self.usb_card.add_button("Update Archive from USB", lambda: self.sync_usb("pull"))
        self.setup_usb_btn = self.usb_card.add_button("Choose USB folder…", self.choose_usb, primary=False)

        bottom = ctk.CTkFrame(self, fg_color=t.SURFACE, border_color=t.BORDER, border_width=1, corner_radius=10)
        bottom.grid(row=2, column=0, sticky="nsew", padx=24, pady=16)
        bottom.grid_columnconfigure(0, weight=1)
        bottom.grid_rowconfigure(2, weight=1)
        self.progress_text = label(bottom, "Activity", 13, bold=True)
        self.progress_text.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 4))
        self.progress = ctk.CTkProgressBar(bottom, progress_color=t.ACCENT, fg_color=t.BORDER, height=6)
        self.progress.grid(row=1, column=0, sticky="ew", padx=14)
        self.progress.set(0)
        self.activity = ctk.CTkTextbox(bottom, fg_color=t.BG, text_color=t.TEXT_MUTED, border_width=0,
                                       font=ctk.CTkFont("Consolas", 12))
        self.activity.grid(row=2, column=0, sticky="nsew", padx=10, pady=10)
        self.activity.configure(state="disabled")

    def append_log(self, line):
        self.activity.configure(state="normal")
        self.activity.insert("end", line + "\n")
        self.activity.see("end")
        self.activity.configure(state="disabled")

    def show_progress(self, n, total, text):
        self.progress.set(n / max(total, 1))
        self.progress_text.configure(text=f"Syncing {n}/{total}: {text}")

    def show_error(self, exc):
        log.error("%s", exc)
        self.progress_text.configure(text="Activity")
        messagebox.showerror(APP_NAME, str(exc), parent=self)
        self._set_buttons()

    # ---- state

    def _startup(self):
        log.info("%s started", APP_NAME)
        if config.problems(self.settings):
            self.archive_card.set(self.settings.archive_dir, "Not set up", "Open Settings to choose your folders.", "action")
            self._set_buttons()             # nothing to sync yet: disable the sync buttons
            self.open_settings()
        else:
            self.refresh()

    def _on_focus(self, event):
        if event.widget is self and time.time() - self.last_refresh > FOCUS_REFRESH_SECONDS:
            self.refresh()

    def _poll_drives(self):
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        if self.drive_mask is not None and mask != self.drive_mask:
            log.info("Drives changed, checking for the USB vault")
            self.refresh()
        self.drive_mask = mask
        self.after(USB_POLL_MS, self._poll_drives)

    def refresh(self):
        if self.worker.busy or config.problems(self.settings):
            return
        self.last_refresh = time.time()
        self.progress_text.configure(text="Checking for changes…")
        s = self.settings

        def job():
            out = {"live": None, "live_error": None, "usb": None, "usb_error": None, "usb_root": None,
                   "archive_error": None}
            # The archive's own status, so a problem with the live folder doesn't mark it unreadable.
            if not s.archive.is_dir():
                out["archive_error"] = f"The archive folder doesn't exist: {s.archive}"
            else:
                try:
                    m = read_manifest(s.archive)
                    if m and m.role != "archive":
                        out["archive_error"] = f"{s.archive} is a {m.role} copy, not an archive."
                except (OSError, ValueError) as exc:
                    out["archive_error"] = str(exc)
            try:
                out["live"] = make_plan(s.archive, s.live, "live", s.exclude)
            except (SyncError, OSError) as exc:
                out["live_error"] = str(exc)
            out["vaults"] = vault_folders(s.archive)
            vault_id = archive_vault_id(s.archive)
            root = find_usb(s.usb_relative, vault_id, [s.archive, s.live])
            out["removable"] = removable_drives()
            out["usb_root"] = root
            if root:
                try:
                    out["usb"] = make_plan(s.archive, root, "usb", s.exclude)
                except (SyncError, OSError) as exc:
                    out["usb_error"] = str(exc)
            return out

        self.worker.start(job, self._show_state)

    def _show_state(self, out):
        self.progress_text.configure(text="Activity")
        self.live_plan, self.usb_plan, self.usb_root = out["live"], out["usb"], out["usb_root"]
        s = self.settings
        lp, up = self.live_plan, self.usb_plan

        if out.get("archive_error"):
            self.archive_card.set(s.archive_dir, "Can't read", out["archive_error"], "error")
        else:
            scanned = lp or up
            files = sum(1 for e in (scanned.archive_scan.values() if scanned else []) if not e.is_dir)
            self.archive_card.set(s.archive_dir, "Ready", f"{files} files" if scanned else "", "muted")

        if out["live_error"]:
            self.live_card.set(s.live_dir, "Problem", out["live_error"], "error")
        elif lp.first_sync and not lp.copy_scan:
            self.live_card.set(s.live_dir, "Not created yet", "Make the live vault from the archive.", "action")
        elif lp.in_sync:
            self.live_card.set(s.live_dir, "Up to date", "Matches the archive.", "ok")
        else:
            parts = []
            if lp.to_archive:
                parts.append(f"{len(lp.to_archive)} unsaved change(s): {describe(lp.to_archive)}")
            if lp.to_copy:
                parts.append(f"{len(lp.to_copy)} update(s) waiting from the archive")
            if lp.conflicts:
                parts.append(f"{len(lp.conflicts)} conflict(s)")
            if lp.first_sync and lp.copy_scan:
                parts.append("Folder has files but was never synced; you'll review the merge.")
            self.live_card.set(s.live_dir, "Unsaved changes" if lp.to_archive or lp.conflicts else "Updates waiting",
                               "\n".join(parts), "action")

        # The archive may hold the vault in a subfolder (e.g. Archive\General_V). Obsidian must
        # then open that same subfolder of the live copy, not the live folder itself.
        vaults = out.get("vaults") or []
        if vaults and "" not in vaults:
            where = "\n".join(str(s.live / v) for v in vaults)
            hint = f"Open this in Obsidian (not the folder above):\n{where}"
            current = self.live_card.detail.cget("text")
            self.live_card.detail.configure(text=f"{current}\n\n{hint}" if current else hint)

        usb_path = self.usb_root or f"?:\\{s.usb_relative}"
        if out["usb_error"]:
            self.usb_card.set(usb_path, "Problem", out["usb_error"], "error")
        elif not up:
            drives = ", ".join(d.rstrip("\\") for d in out.get("removable") or [])
            if drives:
                self.usb_card.set(None, "No vault folder on the USB",
                                  f"Found drive {drives}, but no {s.usb_relative} folder on it. "
                                  "Press 'Choose USB folder…' to pick or create one.", "action")
            else:
                self.usb_card.set(None, "Not connected",
                                  f"Plug in the USB drive, or choose its folder (looks for {s.usb_relative}).", "muted")
        elif up.in_sync:
            self.usb_card.set(usb_path, "Up to date", "Matches the archive.", "ok")
        else:
            parts = []
            if up.to_archive:
                parts.append(f"USB has {len(up.to_archive)} newer change(s): {describe(up.to_archive)}")
            if up.to_copy:
                parts.append(f"{len(up.to_copy)} change(s) to send to the USB")
            if up.conflicts:
                parts.append(f"{len(up.conflicts)} conflict(s)")
            self.usb_card.set(usb_path, "USB has newer notes" if up.to_archive else "Out of date",
                              "\n".join(parts), "action")
        self._set_buttons()

    def _set_buttons(self):
        busy = self.worker.busy
        lp, up = self.live_plan, self.usb_plan
        en = lambda cond: "disabled" if busy or not cond else "normal"

        if lp and lp.first_sync and not lp.copy_scan:
            text = "Create Live from Archive"
        elif lp and lp.to_copy and not lp.to_archive and not lp.conflicts:
            text = "Update Live from Archive"
        else:
            text = "Save Live → Archive"
        self.live_btn.configure(text=text)
        for btn, cond in ((self.live_btn, lp and not lp.in_sync),
                          (self.send_btn, up and (up.to_copy or up.conflicts or up.first_sync)),
                          (self.pull_btn, up and (up.to_archive or up.conflicts))):
            state = en(cond)
            btn.configure(state=state, fg_color=t.ACCENT if state == "normal" else t.SURFACE_HI)
        self.setup_usb_btn.configure(state=en(not config.problems(self.settings)))
        self.refresh_btn.configure(state=en(True))

    # ---- actions

    def open_settings(self):
        SettingsDialog(self, self.settings, self._settings_saved)

    def _settings_saved(self, settings):
        self.settings = settings
        log.info("Settings saved")
        self.refresh()

    def sync_live(self):
        s = self.settings
        self._run(lambda: make_plan(s.archive, s.live, "live", s.exclude), self.live_btn.cget("text"))

    def sync_usb(self, intent):
        s = self.settings
        root = self.usb_root
        title = "Send Archive → USB" if intent == "send" else "Update Archive from USB"
        self._run(lambda: make_plan(s.archive, root, "usb", s.exclude), title)

    def choose_usb(self):
        folder = filedialog.askdirectory(parent=self, title="Choose the vault folder on the USB drive (or the drive itself)")
        if not folder:
            return
        path = Path(folder)
        if path == Path(path.anchor):                     # picked the drive root
            path = path / self.settings.usb_relative
        s = self.settings
        for other in (s.archive, s.live):
            o = other.resolve()
            if path.resolve() == o or o in path.resolve().parents or path.resolve() in o.parents:
                messagebox.showerror(APP_NAME, f"{path} overlaps the {'archive' if other == s.archive else 'live'} "
                                               "folder. Choose a folder on the USB drive.", parent=self)
                return
        rel = str(path)[len(path.anchor):]
        if rel != s.usb_relative:
            s.usb_vault_path = rel
            config.save(s)
            log.info("USB folder set to %s", rel)
        self._run(lambda: make_plan(s.archive, path, "usb", s.exclude), "Send Archive → USB")

    def _run(self, plan_job, title):
        """Plan fresh, preview, then sync on confirm."""
        if self.worker.busy:
            return
        self.progress_text.configure(text="Checking for changes…")
        self._set_buttons()

        def planned(plan):
            self.progress_text.configure(text="Activity")
            self._set_buttons()
            if plan.in_sync:
                messagebox.showinfo(APP_NAME, f"{plan.name} already matches the archive.", parent=self)
                self.refresh()
                return
            PreviewDialog(self, plan, title, self._execute)

        self.worker.start(plan_job, planned)
        self._set_buttons()

    def _execute(self, plan: Plan):
        s = self.settings
        log.info("%s: %d into archive, %d into %s, %d conflict(s)", plan.name,
                 len(plan.to_archive), len(plan.to_copy), plan.name, len(plan.conflicts))

        def job():
            result = run_plan(plan, self.worker.progress)
            messages = []
            if plan.role == "usb" and result.archive_changed:
                # The archive got newer notes from the USB: bring them into live right away,
                # unless live has its own unsaved work (then Save merges them).
                try:
                    live = make_plan(s.archive, s.live, "live", s.exclude)
                except (SyncError, OSError) as exc:
                    # The USB sync is done; report the live problem without losing its result.
                    result.errors.append(f"Live vault wasn't updated: {exc}")
                    return result, messages
                if live.to_copy and not live.to_archive and not live.conflicts and not live.first_sync:
                    r = run_plan(live, self.worker.progress)
                    messages.append(f"Live vault updated with the new notes ({r.copied} copied, {r.deleted} deleted).")
                    result.errors += r.errors
                elif live.first_sync and not live.copy_scan:
                    messages.append("The live vault hasn't been created yet. "
                                    "Press 'Create Live from Archive' to make it.")
                elif live.items:
                    messages.append("Live has unsaved changes, so it wasn't updated automatically. "
                                    "Press 'Save Live → Archive' to merge.")
            return result, messages

        def done(value):
            result, messages = value
            self.progress.set(1)
            log.info("%s sync finished: %d copied, %d deleted", plan.name, result.copied, result.deleted)
            for m in messages:
                log.info(m)
            for e in result.errors:
                log.warning(e)
            if result.errors:
                messagebox.showwarning(APP_NAME, f"Finished with {len(result.errors)} problem(s):\n\n"
                                       + "\n".join(result.errors[:10]), parent=self)
            self.refresh()

        self.worker.start(job, done)
        self._set_buttons()


def main():
    setup_logging(heartbeat=False)
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    ctk.set_appearance_mode("dark")
    try:
        App().mainloop()
    except Exception:
        log.critical("Crashed:\n%s", traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
