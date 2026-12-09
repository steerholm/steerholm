"""PyInstaller entry point for the windowless Steerholm daemon (Windows).

Built with --windowed so the per-user logon Scheduled Task runs the daemon with
no console window. It serves the same gateway as `holm serve`, but as a
background process: since no console is attached, all output goes to a log file.

Run by the per-user logon task today, and by the Windows service in the
system install.
"""
import logging

# daemon.log beside the state it serves, set up before anything writes output.
from steerholm.config import CONFIG_DIR
from steerholm.daemonlog import to_file

to_file(str(CONFIG_DIR))

import asyncio

from steerholm.gateway import run_daemon
from steerholm.config import DEFAULT_HOST, DEFAULT_PORT

if __name__ == "__main__":
    logging.info("Starting Steerholm daemon on http://%s:%s/mcp", DEFAULT_HOST, DEFAULT_PORT)
    asyncio.run(run_daemon(DEFAULT_HOST, DEFAULT_PORT))
