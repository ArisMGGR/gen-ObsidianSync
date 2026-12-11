#!/usr/bin/env python3
"""
Setup wizard for Obsidian Sync.

Run it from the project folder as your normal user (not with sudo).
Usually started by Install.bat:

    python setup_wizard.py                 # full setup
    python setup_wizard.py --uninstall     # remove the service / shortcut
    python setup_wizard.py --help          # all options

What it does, in order:
  1. checks the Python version
  2. creates ./venv (if missing) and installs requirements.txt into it
  3. asks for each setting (Enter keeps the current value), writes
     conf.env (the previous file is kept as conf.env.bak) and checks
     the settings with check_settings()
  4. depending on APP_KIND:
       service  -> Linux: installs and (re)starts a systemd service
       desktop  -> Windows: creates a shortcut in the project folder
       cli      -> nothing more

Safe to run again at any time to change a setting or update dependencies.
Only the Python standard library is used, so it runs before the venv exists.
"""

import argparse
import codecs
import getpass
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# ============================================================================
# PROJECT SETTINGS: edit this block for each project
# ============================================================================

APP_NAME = "Obsidian Sync"          # shown to the user, used for the shortcut name
SERVICE_NAME = "obsidian-sync"      # systemd unit name (lowercase-with-dashes), APP_KIND "service"
ENTRY = "main.py"                   # script started by the service / shortcut, e.g. "main.py"
APP_KIND = "desktop"                 # "service" (Linux systemd), "desktop" (Windows shortcut) or "cli"
MIN_PYTHON = (3, 11)
MAX_PYTHON = (3, 14)                 # newest tested version; keep Install.bat VERSIONS in sync

# Desktop shortcut only (APP_KIND "desktop"):
SHORTCUT_ICON = "assets/app.ico"     # relative to the project; ignored if the file doesn't exist
SHORTCUT_GUI = True                  # True: pythonw.exe (no console window); False: python.exe
SHORTCUT_APP_ID = "Obsidian Sync.App" # same AppUserModelID the app sets at startup, if any

# Every setting written to conf.env. Fields:
#   key       name in conf.env
#   prompt    question shown to the user
#   default   value offered when conf.env has none ("" for no default)
#   secret    True: typed hidden, shown masked (last 4 characters only)
#   required  True: can't be left empty
#   comment   optional line written above the key in conf.env
SETTINGS = [
    {"key": "ARCHIVE_DIR", "prompt": "Archive vault folder (your existing vault)", "required": True,
     "comment": "Your existing vault: the master copy. Obsidian should NOT open this folder."},
    {"key": "LIVE_DIR", "prompt": "Live vault folder (the one Obsidian will open)", "required": True,
     "comment": "Working copy that you open in Obsidian. Created from the archive if missing."},
    {"key": "USB_VAULT_PATH", "prompt": "Vault folder on the USB drive, without drive letter",
     "default": "ObsidianVault",
     "comment": "Vault folder on the USB drive, without the drive letter (the letter can change)."},
    {"key": "EXCLUDE", "prompt": "Never sync (separated by ;)",
     "default": (".obsidian/workspace.json;.obsidian/workspace-mobile.json;"
                 ".obsidian/cache;.trash/;Thumbs.db;desktop.ini;.DS_Store"),
     "comment": 'Never synced or deleted, separated by ";". Ending in "/" = folder.'},
]


def check_settings(values):
    """Check the archive exists and the two folders don't overlap."""
    archive = Path(values["ARCHIVE_DIR"]).expanduser()
    live = Path(values["LIVE_DIR"]).expanduser()
    if not archive.is_dir():
        return f"The archive folder doesn't exist: {archive}"
    a, l = archive.resolve(), live.resolve()
    if a == l:
        return "The archive and live folders must be different."
    if a in l.parents or l in a.parents:
        return "The archive and live folders can't be inside each other."
    return None

# ============================================================================
# Everything below is the same in every project.
# ============================================================================

HERE = Path(__file__).resolve().parent
VENV = HERE / "venv"
CONF = HERE / "conf.env"
EXAMPLE = HERE / "conf.env.example"
REQUIREMENTS = HERE / "requirements.txt"
IS_WINDOWS = os.name == "nt"
INTERACTIVE = sys.stdin.isatty()
UNIT_PATH = Path("/etc/systemd/system") / f"{SERVICE_NAME}.service"


# ---------------------------------------------------------------- output

def say(msg=""):
    print(msg, flush=True)


def step(n, total, title):
    say(f"\n[{n}/{total}] {title}")


def die(msg):
    say(f"\nError: {msg}")
    sys.exit(1)


def ask(prompt, default="", secret=False):
    if not INTERACTIVE:
        return default
    shown = mask(default) if secret else default
    suffix = f" [{shown}]" if default else ""
    try:
        if secret:
            answer = getpass.getpass(f"  {prompt}{suffix}: ").strip()
        else:
            answer = input(f"  {prompt}{suffix}: ").strip()
    except EOFError:
        say()
        answer = ""
    return answer or default


def ask_yes_no(prompt, default=True):
    if not INTERACTIVE:
        return default
    hint = "Y/n" if default else "y/N"
    while True:
        try:
            answer = input(f"  {prompt} [{hint}]: ").strip().lower()
        except EOFError:
            return default
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False


def mask(value):
    return "****" + value[-4:] if len(value) > 4 else "****"


def run(cmd, **kw):
    """Run a command, showing it; return True on success."""
    return subprocess.run(cmd, **kw).returncode == 0


# ---------------------------------------------------------------- python + venv

def check_python():
    v = sys.version_info[:2]
    if not (MIN_PYTHON <= v <= MAX_PYTHON):
        lo = ".".join(map(str, MIN_PYTHON))
        hi = ".".join(map(str, MAX_PYTHON))
        hint = ("Install it from https://www.python.org/downloads/ and tick "
                '"Add python.exe to PATH".' if IS_WINDOWS else
                f"e.g. sudo apt install python{lo} python{lo}-venv")
        die(f"Python {lo} to {hi} is needed, this is {v[0]}.{v[1]}. {hint}")
    say(f"  Python {v[0]}.{v[1]}: OK")


def venv_python(gui=False):
    if IS_WINDOWS:
        return VENV / "Scripts" / ("pythonw.exe" if gui else "python.exe")
    return VENV / "bin" / "python"


def ensure_venv():
    py = venv_python()
    if py.exists():
        say("  Reusing venv/")
    else:
        say("  Creating venv/ ...")
        if not run([sys.executable, "-m", "venv", str(VENV)]):
            shutil.rmtree(VENV, ignore_errors=True)
            pkg = f"python{sys.version_info[0]}.{sys.version_info[1]}-venv"
            if (not IS_WINDOWS and INTERACTIVE and shutil.which("apt-get")
                    and ask_yes_no(f"Python's venv module is missing. Install {pkg} with apt?")):
                run(["sudo", "apt-get", "install", "-y", pkg]) or die(f"could not install {pkg}.")
                run([sys.executable, "-m", "venv", str(VENV)]) or die("still could not create venv/.")
            else:
                die("could not create venv/." + ("" if IS_WINDOWS else f" Install {pkg} and run again."))
    say("  Updating pip ...")
    run([str(py), "-m", "pip", "install", "-q", "--upgrade", "pip"])
    if REQUIREMENTS.exists():
        say("  Installing requirements.txt (can take a few minutes the first time) ...")
        if not run([str(py), "-m", "pip", "install", "-q", "--upgrade", "-r", str(REQUIREMENTS)]):
            die("installing the requirements failed; see the messages above.")
    else:
        say("  No requirements.txt, nothing to install.")


# ---------------------------------------------------------------- conf.env

def read_conf(path):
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


def quote_value(value):
    """Single-quote a conf.env value only when it contains "#", so other readers
    (e.g. python-dotenv) don't take it for a comment. Same rule as quote() in config.py."""
    if "#" not in value:
        return value
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def conf_text(values, extras, placeholders=False):
    lines = [f"# {APP_NAME} configuration. Written by setup_wizard.py;",
             "# run it again to change a setting, or edit this file by hand.", ""]
    for s in SETTINGS:
        if s.get("comment"):
            lines.append(f"# {s['comment']}")
        value = values.get(s["key"], "")
        if placeholders:
            value = "" if s.get("secret") else s.get("default", "")
        lines.append(f"{s['key']}={quote_value(value)}")
        lines.append("")
    if extras:
        lines.append("# --- Other settings (kept from your previous conf.env) ---")
        lines += [f"{k}={quote_value(v)}" for k, v in extras.items()]
    return "\n".join(lines).rstrip() + "\n"


def collect_settings():
    current = read_conf(CONF)
    if not current and EXAMPLE.exists():
        current = {k: v for k, v in read_conf(EXAMPLE).items() if v}
    known = {s["key"] for s in SETTINGS}
    extras = {k: v for k, v in current.items() if k not in known}

    values = {}
    for s in SETTINGS:
        # A key already in conf.env keeps its value, even an empty one (e.g. EXCLUDE=
        # meaning "exclude nothing"); only a missing key gets the default.
        default = current[s["key"]] if s["key"] in current else s.get("default", "")
        while True:
            value = ask(s["prompt"], default, s.get("secret", False))
            if value or not s.get("required"):
                break
            if not INTERACTIVE:
                die(f"{s['key']} is required; set it in conf.env or run this in a terminal.")
            say("    This one is required.")
        values[s["key"]] = value
    return values, extras


def write_conf(values, extras):
    if CONF.exists():
        shutil.copy2(CONF, CONF.with_name("conf.env.bak"))
    CONF.write_text(conf_text(values, extras), encoding="utf-8")
    if not IS_WINDOWS:
        os.chmod(CONF, 0o600)
        bak = CONF.with_name("conf.env.bak")
        if bak.exists():
            os.chmod(bak, 0o600)
    say(f"  Wrote {CONF.name}" + (" (old one kept as conf.env.bak)" if CONF.with_name("conf.env.bak").exists() else ""))


# ---------------------------------------------------------------- Linux service

def service_user():
    """The service runs as the owner of the project folder."""
    try:
        import pwd
        return pwd.getpwuid(HERE.stat().st_uid).pw_name
    except (ImportError, KeyError):  # Windows (for --print-service), or an unnamed owner
        return getpass.getuser()


def systemd_quote(path):
    return '"' + str(path).replace("%", "%%").replace('"', '\\"') + '"'


def service_unit():
    return f"""# Written by setup_wizard.py; run it again to update.
[Unit]
Description={APP_NAME}
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={service_user()}
WorkingDirectory={str(HERE).replace('%', '%%')}
EnvironmentFile=-{str(CONF).replace('%', '%%')}
ExecStart={systemd_quote(venv_python())} -u {systemd_quote(HERE / ENTRY)}
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
"""


def has_systemd():
    return shutil.which("systemctl") is not None and Path("/run/systemd/system").is_dir()


def sudo(*cmd):
    prefix = [] if os.geteuid() == 0 else ["sudo"]
    return run(prefix + list(cmd))


def install_service():
    if not has_systemd():
        say("  No systemd on this machine; start it by hand with:")
        say(f"    {venv_python()} {ENTRY}")
        return
    if not ask_yes_no(f"Install {APP_NAME} as a background service that starts on boot?"):
        say(f"  Skipped. Start it by hand with: {venv_python()} {ENTRY}")
        return
    with tempfile.NamedTemporaryFile("w", suffix=".service", delete=False) as tmp:
        tmp.write(service_unit())
    try:
        say(f"  Installing {UNIT_PATH} (sudo may ask for your password) ...")
        ok = (sudo("install", "-m", "0644", tmp.name, str(UNIT_PATH))
              and sudo("systemctl", "daemon-reload")
              and sudo("systemctl", "enable", "--quiet", SERVICE_NAME)
              and sudo("systemctl", "restart", SERVICE_NAME))
    finally:
        os.unlink(tmp.name)
    if not ok:
        die("installing the service failed; see the messages above.")

    say("  Checking that it stays up ...")
    pid = lambda: subprocess.run(["systemctl", "show", "-p", "MainPID", "--value", SERVICE_NAME],
                                 capture_output=True, text=True).stdout.strip()
    first = pid()
    time.sleep(6)
    active = subprocess.run(["systemctl", "is-active", "--quiet", SERVICE_NAME]).returncode == 0
    if active and first == pid() and first != "0":
        say(f"  {SERVICE_NAME} is running.")
    else:
        say(f"  {SERVICE_NAME} did not stay up. Recent output:")
        subprocess.run(["systemctl", "--no-pager", "--lines=20", "status", SERVICE_NAME])
        die(f"the service keeps stopping; check logs/ and: journalctl -u {SERVICE_NAME} -e")
    say("")
    say(f"  Status:   systemctl status {SERVICE_NAME}")
    say(f"  Restart:  sudo systemctl restart {SERVICE_NAME}  (after editing conf.env)")
    say(f"  Logs:     {HERE / 'logs'}")
    say(f"  Remove:   python3 setup_wizard.py --uninstall")


def uninstall_service():
    if not UNIT_PATH.exists():
        say(f"  {SERVICE_NAME} is not installed.")
        return
    sudo("systemctl", "disable", "--now", SERVICE_NAME)
    sudo("rm", "-f", str(UNIT_PATH))
    sudo("systemctl", "daemon-reload")
    say(f"  Removed {SERVICE_NAME}. venv/, conf.env and logs/ were left in place.")


# ---------------------------------------------------------------- Windows shortcut

def shortcut_path():
    return HERE / f"{APP_NAME}.lnk"


def create_shortcut():
    script = HERE / "tools" / "make_shortcut.ps1"
    if not script.exists():
        die(f"{script} is missing.")
    icon = HERE / SHORTCUT_ICON
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
           "-LnkPath", str(shortcut_path()),
           "-Target", str(venv_python(gui=SHORTCUT_GUI)),
           "-Arguments", f'"{HERE / ENTRY}"',
           "-WorkDir", str(HERE),
           "-Description", APP_NAME,
           "-AppId", SHORTCUT_APP_ID]
    if icon.exists():
        cmd += ["-Icon", str(icon)]
    if not run(cmd):
        die("creating the shortcut failed; see the messages above.")
    say(f'  Created "{shortcut_path().name}". Double-click it to start {APP_NAME}.')
    say("  (Tip: copy or drag it to your Desktop or Start menu.)")


def uninstall_shortcut():
    if shortcut_path().exists():
        shortcut_path().unlink()
        say(f'  Removed "{shortcut_path().name}". venv/, conf.env and logs/ were left in place.')
    else:
        say("  No shortcut to remove.")


# ---------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser(description=f"Set up {APP_NAME}.")
    parser.add_argument("--uninstall", action="store_true",
                        help="remove the service or shortcut (keeps venv/, conf.env and logs/)")
    parser.add_argument("--no-venv", action="store_true", help="skip creating venv/ and installing requirements")
    parser.add_argument("--no-install", action="store_true", help="skip the service / shortcut step")
    parser.add_argument("--write-example", action="store_true",
                        help="only (re)write conf.env.example from the settings list, then exit")
    parser.add_argument("--print-service", action="store_true", help="only print the systemd unit, then exit")
    args = parser.parse_args()

    if args.write_example:
        EXAMPLE.write_text(conf_text({}, {}, placeholders=True), encoding="utf-8")
        say(f"Wrote {EXAMPLE.name}")
        return
    if args.print_service:
        print(service_unit(), end="")
        return
    if not IS_WINDOWS and os.geteuid() == 0 and os.environ.get("SUDO_USER"):
        die("run this as your normal user, without sudo; it asks for sudo itself when needed.")

    if args.uninstall:
        say(f"Uninstalling {APP_NAME}")
        if APP_KIND == "service" and not IS_WINDOWS:
            uninstall_service()
        elif APP_KIND == "desktop" and IS_WINDOWS:
            uninstall_shortcut()
        else:
            say("  Nothing is installed for this kind of app on this system.")
        return

    total = 4
    say(f"Setting up {APP_NAME} in {HERE}")
    step(1, total, "Python")
    check_python()

    step(2, total, "Virtual environment")
    if args.no_venv:
        say("  Skipped (--no-venv).")
    else:
        ensure_venv()

    step(3, total, "Settings (press Enter to keep the value in brackets)")
    values, extras = collect_settings()
    write_conf(values, extras)
    error = check_settings(values)
    if error:
        die(f"{error}\nFix it by running this again, or edit conf.env.")

    step(4, total, "Install")
    if args.no_install:
        say("  Skipped (--no-install).")
    elif APP_KIND == "service":
        if IS_WINDOWS:
            say(f"  Services are installed on Linux only. Start it here with: {venv_python()} {ENTRY}")
        else:
            install_service()
    elif APP_KIND == "desktop":
        if IS_WINDOWS:
            create_shortcut()
        else:
            say(f"  Start it with: {venv_python()} {ENTRY}")
    else:
        say(f"  Run it with: {venv_python()} {ENTRY}")

    say(f"\nDone. {APP_NAME} is set up.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        say("\nCancelled. Nothing after the last finished step was changed.")
        sys.exit(130)
