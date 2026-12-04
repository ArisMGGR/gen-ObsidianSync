"""Settings, read from and written to conf.env in the project folder."""

import codecs
import re
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONF = HERE / "conf.env"

DEFAULT_USB_PATH = "ObsidianVault"
# Device-specific or throwaway files that never sync and are never deleted.
# A pattern ending in "/" is a folder; one without "/" matches a file name anywhere.
DEFAULT_EXCLUDE = (".obsidian/workspace.json;.obsidian/workspace-mobile.json;"
                   ".obsidian/cache;.trash/;Thumbs.db;desktop.ini;.DS_Store")


@dataclass
class Settings:
    archive_dir: str = ""
    live_dir: str = ""
    usb_vault_path: str = DEFAULT_USB_PATH
    exclude: list[str] = field(default_factory=lambda: split_patterns(DEFAULT_EXCLUDE))

    @property
    def archive(self) -> Path | None:
        return Path(self.archive_dir).expanduser() if self.archive_dir else None

    @property
    def live(self) -> Path | None:
        return Path(self.live_dir).expanduser() if self.live_dir else None

    @property
    def usb_relative(self) -> str:
        """USB folder without any drive letter, e.g. "ObsidianVault" or "Notes\\Vault"."""
        rel = self.usb_vault_path.strip().replace("/", "\\")
        if len(rel) >= 2 and rel[1] == ":":
            rel = rel[2:]
        return rel.strip("\\") or DEFAULT_USB_PATH


def split_patterns(text: str) -> list[str]:
    return [p.strip() for p in text.split(";") if p.strip()]


KNOWN_KEYS = ("ARCHIVE_DIR", "LIVE_DIR", "USB_VAULT_PATH", "EXCLUDE")


def read_values(path: Path) -> dict[str, str]:
    """KEY=value lines of conf.env. Backslashes stay literal (Windows paths), so a
    quoted "C:\\notes" is not read as an escape. Same rule as read_conf() in setup_wizard.py."""
    values = {}
    if path.exists():
        data = path.read_bytes()
        # UTF-16 if it has a UTF-16 BOM (Notepad "UTF-16"), else UTF-8 with or without BOM.
        text = data.decode("utf-16" if data[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE) else "utf-8-sig")
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] == "'":
                    value = re.sub(r"\\([\\'])", r"\1", value[1:-1])
                elif len(value) >= 2 and value[0] == value[-1] == '"':
                    value = value[1:-1]
                values[key.strip()] = value
    return values


def load() -> Settings:
    values = read_values(CONF)
    exclude = values.get("EXCLUDE")
    return Settings(
        archive_dir=(values.get("ARCHIVE_DIR") or "").strip(),
        live_dir=(values.get("LIVE_DIR") or "").strip(),
        usb_vault_path=(values.get("USB_VAULT_PATH") or DEFAULT_USB_PATH).strip(),
        # A missing key means the defaults; an empty one means "exclude nothing".
        exclude=split_patterns(DEFAULT_EXCLUDE if exclude is None else exclude),
    )


def quote(value: str) -> str:
    """conf.env value; single-quoted only when it contains "#", so other readers
    (e.g. python-dotenv) don't take it for a comment. Same rule as quote_value() in setup_wizard.py."""
    if "#" not in value:
        return value
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def save(settings: Settings) -> None:
    """Write conf.env in the same layout setup_wizard.py uses."""
    text = f"""# Obsidian Sync configuration. Written by setup_wizard.py;
# run it again to change a setting, or edit this file by hand.

# Your existing vault: the master copy. Obsidian should NOT open this folder.
ARCHIVE_DIR={quote(settings.archive_dir)}

# Working copy that you open in Obsidian. Created from the archive if missing.
LIVE_DIR={quote(settings.live_dir)}

# Vault folder on the USB drive, without the drive letter (the letter can change).
USB_VAULT_PATH={quote(settings.usb_vault_path)}

# Never synced or deleted, separated by ";". Ending in "/" = folder.
EXCLUDE={quote(";".join(settings.exclude))}
"""
    if CONF.exists():
        # Keep settings this app doesn't know about, as setup_wizard.py does.
        extras = {k: v for k, v in read_values(CONF).items() if k not in KNOWN_KEYS}
        if extras:
            text += "\n# --- Other settings (kept from your previous conf.env) ---\n"
            text += "".join(f"{k}={quote(v)}\n" for k, v in extras.items())
        CONF.with_name("conf.env.bak").write_bytes(CONF.read_bytes())   # any encoding
    CONF.write_text(text, encoding="utf-8")


def problems(settings: Settings) -> list[str]:
    """Reasons the folder settings can't be used yet; empty if they're fine."""
    out = []
    if not settings.archive_dir:
        out.append("Choose the archive folder (your existing vault).")
    elif not settings.archive.is_dir():
        out.append(f"Archive folder not found: {settings.archive_dir}")
    if not settings.live_dir:
        out.append("Choose a folder for the live vault.")
    if settings.archive_dir and settings.live_dir:
        a, l = settings.archive.resolve(), settings.live.resolve()
        if a == l:
            out.append("The archive and live folders must be different.")
        elif a in l.parents or l in a.parents:
            out.append("The archive and live folders can't be inside each other.")
    return out
