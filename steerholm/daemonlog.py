"""The log of a daemon with no console (holmd.exe, built --windowed).

Without a console, sys.stdout and sys.stderr are None, and on Windows no
journal or service manager keeps or rotates a process's output. So everything
goes to a log file rotated here, and what is written to stdout / stderr (a
stray print, a traceback) becomes log lines in it rather than holding a file of
its own open.
"""
import logging
import os
import sys
from logging.handlers import RotatingFileHandler

LOG_BYTES = 10 * 1024 * 1024
LOG_BACKUPS = 3


class _ToLog:
    def write(self, text):
        for line in text.rstrip().splitlines():
            logging.getLogger("steerholm").info("%s", line)
        return len(text)

    def flush(self):
        pass

    def isatty(self):
        # Asked by uvicorn's log formatter, to decide on colours: not a terminal.
        return False


def to_file(folder: str) -> None:
    """Send everything to `folder`/daemon.log, rotated."""
    try:
        os.makedirs(folder, exist_ok=True)
        handler = RotatingFileHandler(os.path.join(folder, "daemon.log"), maxBytes=LOG_BYTES,
                                      backupCount=LOG_BACKUPS, encoding="utf-8")
    except OSError:
        handler = logging.NullHandler()
    # A failing write is otherwise reported on sys.stderr — the log itself.
    logging.raiseExceptions = False
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True,
                        format="%(asctime)s %(levelname)s %(message)s")
    sys.stdout = sys.stderr = _ToLog()
