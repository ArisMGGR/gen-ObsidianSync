"""
Daily-file logging with a 30-minute "All good" heartbeat.

- logs go to <project>/logs/YYYY-MM-DD.log (a new file each day, switched
  automatically at midnight) and to the console.
- If nothing is logged for 30 minutes, "All good" is written.
- Uncaught exceptions (main thread and other threads) are logged.

Usage (once, at startup):

    from logger import setup_logging
    log = setup_logging()
    log.info("Service started")

Anywhere else:

    import logging
    log = logging.getLogger(__name__)
"""

import logging
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

LOG_DIR = Path(__file__).resolve().parent / "logs"
HEARTBEAT_SECONDS = 30 * 60
LOG_FORMAT = "%(asctime)s | %(levelname)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


class DailyFileHandler(logging.Handler):
    """Writes to logs/YYYY-MM-DD.log, opening a new file when the date changes."""

    def __init__(self, log_dir: Path):
        super().__init__()
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._current_date = None
        self._stream = None

    def _ensure_file(self):
        today = datetime.now().strftime("%Y-%m-%d")
        if today != self._current_date:
            if self._stream:
                self._stream.close()
            self._stream = open(self.log_dir / f"{today}.log", "a", encoding="utf-8")
            self._current_date = today

    def emit(self, record):
        try:
            msg = self.format(record)
            with self.lock:
                self._ensure_file()
                self._stream.write(msg + "\n")
                self._stream.flush()
        except Exception:
            self.handleError(record)

    def close(self):
        with self.lock:
            if self._stream:
                self._stream.close()
                self._stream = None
        super().close()


class ActivityTracker(logging.Handler):
    """Records the time of the last log line so the heartbeat knows when to fire."""

    def __init__(self):
        super().__init__()
        self.last_activity = time.monotonic()

    def emit(self, record):
        self.last_activity = time.monotonic()


def _start_heartbeat(logger: logging.Logger, tracker: ActivityTracker):
    def run():
        while True:
            idle = time.monotonic() - tracker.last_activity
            if idle >= HEARTBEAT_SECONDS:
                logger.info("All good")  # also resets the timer via the tracker
                continue
            time.sleep(min(60, HEARTBEAT_SECONDS - idle))

    threading.Thread(target=run, name="log-heartbeat", daemon=True).start()


def _install_exception_hooks(logger: logging.Logger):
    def handle(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        logger.critical("Uncaught exception", exc_info=(exc_type, exc, tb))

    sys.excepthook = handle
    threading.excepthook = lambda args: handle(args.exc_type, args.exc_value, args.exc_traceback)


def setup_logging(level: int = logging.INFO, heartbeat: bool = True) -> logging.Logger:
    """Configure the root logger. Call once at program start.

    heartbeat=False skips the 30-minute "All good" line (for desktop apps,
    which aren't long-running services).
    """
    root = logging.getLogger()
    if getattr(root, "_aris_configured", False):
        return root

    root.setLevel(level)
    formatter = logging.Formatter(LOG_FORMAT, DATE_FORMAT)

    file_handler = DailyFileHandler(LOG_DIR)
    file_handler.setFormatter(formatter)

    tracker = ActivityTracker()
    handlers = [file_handler, tracker]

    # pythonw.exe (GUI shortcut) has no console: sys.__stdout__ is None there.
    has_console = sys.__stdout__ is not None
    if has_console:
        # Windows consoles often use a code page (e.g. cp1253) that can't show every
        # character; replace those instead of raising, which would loop via stderr.
        try:
            sys.__stdout__.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
        console_handler = logging.StreamHandler(sys.__stdout__)
        console_handler.setFormatter(formatter)
        handlers.append(console_handler)

    for h in handlers:
        root.addHandler(h)

    # Route print() output and stray stderr writes into the log as well.
    sys.stdout = _StreamToLogger(root, logging.INFO, sys.__stdout__)
    sys.stderr = _StreamToLogger(root, logging.ERROR, sys.__stderr__)

    _install_exception_hooks(root)
    if heartbeat:
        _start_heartbeat(root, tracker)

    root._aris_configured = True
    return root


class _StreamToLogger:
    """File-like object that sends print()/stderr text to the logger."""

    def __init__(self, logger, level, original):
        self.logger = logger
        self.level = level
        self.original = original
        self._buffer = ""
        self._local = threading.local()

    def write(self, text):
        if getattr(self._local, "busy", False):
            # A handler failed while logging and is reporting it here (logging's
            # handleError writes to sys.stderr): send it to the real stream instead
            # of logging it again, which would loop until RecursionError.
            if self.original is not None:
                try:
                    self.original.write(text)
                except (OSError, ValueError):
                    pass
            return
        self._local.busy = True
        try:
            self._buffer += text
            while "\n" in self._buffer:
                line, self._buffer = self._buffer.split("\n", 1)
                if line.strip():
                    self.logger.log(self.level, line.rstrip())
        finally:
            self._local.busy = False

    def flush(self):
        if self._buffer.strip():
            self.logger.log(self.level, self._buffer.rstrip())
        self._buffer = ""

    def isatty(self):
        return False

    def fileno(self):
        if self.original is None:
            raise OSError("no console stream")
        return self.original.fileno()
