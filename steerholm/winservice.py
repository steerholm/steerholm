"""The system install's two Windows services, both run by holmd.exe:
`holmd.exe service spawner` (LocalSystem) and `holmd.exe service daemon`
(NT SERVICE\\Steerholm), defined by `holm setup` (machine_windows).

Each logs to its own folder under the system install's logs, rotated by
itself: no journal keeps a service's output. A service that fails ends its
process with an error, so that Windows restarts it (its recovery actions); one
stopped ends cleanly.
"""
import asyncio
import logging
import os
from pathlib import Path

import servicemanager
import win32event
import win32service
import win32serviceutil

from .config import DAEMON_SERVICE, DAEMON_SID, DEFAULT_HOST, DEFAULT_PORT, system_logs
from .daemonlog import to_file

logger = logging.getLogger("steerholm")


def read_environment(path: Path) -> None:
    """The daemon's environment file into its environment: KEY=VALUE lines,
    `#` comments. A line that is neither is said in the log and skipped."""
    try:
        text = path.read_text(encoding="utf-8-sig")     # Notepad may add a BOM
    except FileNotFoundError:
        return
    except OSError as e:
        logger.warning("Not read: %s (%s)", path, e)
        return
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, equals, value = line.partition("=")
        if not equals or not key.strip():
            logger.warning("%s, line %d: not KEY=VALUE, not used", path, number)
            continue
        os.environ[key.strip()] = value.strip()


class _Service(win32serviceutil.ServiceFramework):
    """Stopped at shutdown as when asked to stop: as systemd and launchd stop
    theirs, the daemon closing its servers rather than having them killed.
    Windows tells all services of a shutdown at once, whatever they depend
    on: the daemon is told before (preshutdown), so that it has closed its
    servers before the spawner, ending, kills what is left."""

    def GetAcceptedControls(self):
        return super().GetAcceptedControls() | win32service.SERVICE_ACCEPT_SHUTDOWN

    def SvcShutdown(self):
        self.SvcStop()


class DaemonService(_Service):
    _svc_name_ = DAEMON_SERVICE
    _svc_display_name_ = "Steerholm"

    def __init__(self, args):
        super().__init__(args)
        self._loop = self._main = None

    def SvcRun(self):
        from .gateway import run_daemon
        from .machine_windows import ENVIRONMENT
        to_file(str(system_logs() / "daemon"))
        read_environment(ENVIRONMENT)
        self._loop = asyncio.new_event_loop()
        self._main = self._loop.create_task(run_daemon(DEFAULT_HOST, DEFAULT_PORT))
        self.ReportServiceStatus(win32service.SERVICE_RUNNING)
        try:
            self._loop.run_until_complete(self._main)
        except asyncio.CancelledError:
            pass                                        # stopped
        except BaseException:
            logger.exception("The daemon ended")
            os._exit(1)
        finally:
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            self._loop.close()
        self.ReportServiceStatus(win32service.SERVICE_STOPPED)

    def GetAcceptedControls(self):
        return super().GetAcceptedControls() | win32service.SERVICE_ACCEPT_PRESHUTDOWN

    def SvcOtherEx(self, control, event_type, data):
        if control == win32service.SERVICE_CONTROL_PRESHUTDOWN:
            self.SvcStop()

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        self._loop.call_soon_threadsafe(self._main.cancel)


class SpawnerService(_Service):
    _svc_name_ = "SteerholmSpawner"
    _svc_display_name_ = "Steerholm spawner"

    def __init__(self, args):
        super().__init__(args)
        self._stopped = win32event.CreateEvent(None, True, False, None)

    def SvcRun(self):
        from .spawner_win import WindowsSpawner
        to_file(str(system_logs() / "spawner"), "spawner.log")
        try:
            spawner = WindowsSpawner(DAEMON_SID).start()
        except BaseException:
            logger.exception("The spawner did not start")
            os._exit(1)
        # Running once its pipe is there: the daemon's service starts after.
        self.ReportServiceStatus(win32service.SERVICE_RUNNING)
        win32event.WaitForSingleObject(self._stopped, win32event.INFINITE)
        spawner.close()
        self.ReportServiceStatus(win32service.SERVICE_STOPPED)

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        win32event.SetEvent(self._stopped)


SERVICES = {"daemon": DaemonService, "spawner": SpawnerService}


def main(args) -> int:
    """`service daemon|spawner`, as the service manager runs it."""
    if len(args) != 2 or args[0] != "service" or args[1] not in SERVICES:
        return 2
    servicemanager.Initialize()
    servicemanager.PrepareToHostSingle(SERVICES[args[1]])
    servicemanager.StartServiceCtrlDispatcher()
    return 0
