import os
import sys
from unittest.mock import patch

import pytest

from typer.testing import CliRunner

from steerholm.main import app
from steerholm.updater import ReleaseInfo, UpdateError

# The system install's CLI (see the fixture).
pytestmark = pytest.mark.usefixtures("system_install")

runner = CliRunner()


@pytest.fixture(autouse=True)
def _exit_without_ending_the_test_run(monkeypatch):
    # `holm update` leaves with os._exit once the installer has run.
    def exit_(code):
        raise SystemExit(code)
    monkeypatch.setattr(os, "_exit", exit_)


def test_version_command():
    from steerholm import __version__

    result = runner.invoke(app, ["version"])

    assert result.exit_code == 0
    assert __version__ in result.output


@pytest.mark.parametrize("args", [["version"], ["--version"]])
def test_the_version_is_printed_plain_even_with_colour_forced(args):
    # The install scripts read it: coloured, they could not tell an older
    # release from the installed one.
    import subprocess
    import sys
    from pathlib import Path
    from steerholm import __version__
    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "FORCE_COLOR": "1", "TTY_COMPATIBLE": "1", "PYTHONPATH": str(root)}
    result = subprocess.run([sys.executable, "-c", f"from steerholm.main import app; app({args!r})"],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.stdout == __version__ + "\n", result.stderr


def test_package_version_matches_distribution_metadata():
    # __init__.py is the single source; pyproject derives from it. Guard the two
    # against drifting apart on a future bump.
    # Compared as versions, not strings: the metadata is PEP 440-normalised, so
    # a pre-release written 0.2.0-rc.1 is recorded as 0.2.0rc1.
    import importlib.metadata

    from packaging.version import Version

    from steerholm import __version__

    assert Version(importlib.metadata.version("steerholm")) == Version(__version__)


def test_update_check_reports_available_update():
    info = ReleaseInfo(
        tag="v9.9.9",
        update_available=True,
    )

    with patch("steerholm.main.find_release", return_value=info) as update:
        result = runner.invoke(app, ["update", "--check"])

    assert result.exit_code == 0
    assert "Update available" in result.output
    update.assert_called_once_with(tag=None)


def test_update_reports_up_to_date():
    info = ReleaseInfo(
        tag="v0.1.1",
        update_available=False,
    )

    with patch("steerholm.main.find_release", return_value=info) as update:
        result = runner.invoke(app, ["update"])

    assert result.exit_code == 0
    assert "already up to date" in result.output
    update.assert_called_once_with(tag=None)


def test_update_installs_after_confirmation():
    info = ReleaseInfo(
        tag="v9.9.9",
        update_available=True,
    )

    with patch("steerholm.main.find_release", return_value=info) as check, \
         patch("steerholm.main.run_update_installer") as installer:
        result = runner.invoke(app, ["update"], input="y\n")

    assert result.exit_code == 0
    assert "Updated Steerholm to v9.9.9" in result.output
    check.assert_called_once_with(tag=None)
    installer.assert_called_once_with("v9.9.9")


def test_update_yes_skips_confirmation():
    info = ReleaseInfo(
        tag="v9.9.9",
        update_available=True,
    )

    with patch("steerholm.main.find_release", return_value=info), \
         patch("steerholm.main.run_update_installer") as installer:
        result = runner.invoke(app, ["update", "--yes"])

    assert result.exit_code == 0
    installer.assert_called_once_with("v9.9.9")


@pytest.mark.parametrize("tag", ["v0.1.2", "0.1.2", "v9.9.8", "v9.9.9-rc.1"])
def test_update_refuses_an_older_version(monkeypatch, tag):
    # Its stored data may be in a newer format than the older one can read.
    monkeypatch.setattr("steerholm.main.__version__", "9.9.9")
    info = ReleaseInfo(tag="v" + tag.lstrip("v"), update_available=False)
    with patch("steerholm.main.find_release", return_value=info), \
         patch("steerholm.main.run_update_installer") as installer:
        result = runner.invoke(app, ["update", "--tag", tag, "--yes"])
    assert result.exit_code == 1
    assert "does not go back to an older version" in " ".join(result.output.split())
    installer.assert_not_called()


def test_update_with_a_newer_pre_release_installed_is_up_to_date(monkeypatch):
    # A pre-release installed, the latest release older than it.
    monkeypatch.setattr("steerholm.main.__version__", "9.9.9-rc.1")
    info = ReleaseInfo(tag="v9.9.8", update_available=False)
    with patch("steerholm.main.find_release", return_value=info), \
         patch("steerholm.main.run_update_installer") as installer:
        result = runner.invoke(app, ["update", "--yes"])
    assert result.exit_code == 0 and "already up to date" in result.output
    installer.assert_not_called()


@pytest.mark.parametrize("installed", ["9.9.9", "9.9.9-rc.1"])
def test_update_reinstall_reinstalls_the_installed_version(monkeypatch, installed):
    # Whatever the latest is: with a pre-release installed it can be older.
    monkeypatch.setattr("steerholm.main.__version__", installed)
    info = ReleaseInfo(tag=f"v{installed}", update_available=False)
    with patch("steerholm.main.find_release", return_value=info) as find, \
         patch("steerholm.main.run_update_installer") as installer:
        result = runner.invoke(app, ["update", "--reinstall", "--yes"])
    assert result.exit_code == 0
    find.assert_called_once_with(tag=f"v{installed}")
    installer.assert_called_once_with(f"v{installed}")


@pytest.mark.parametrize("args,prompt", [
    (["update"], "Install Steerholm v9.9.9?"),
    (["update", "--reinstall"], "Reinstall Steerholm v9.9.9?"),
])
def test_update_asks_before_installing(monkeypatch, args, prompt):
    monkeypatch.setattr("steerholm.main.__version__", "9.9.8" if args == ["update"] else "9.9.9")
    info = ReleaseInfo(tag="v9.9.9", update_available=args == ["update"])
    with patch("steerholm.main.find_release", return_value=info), \
         patch("steerholm.main.run_update_installer") as installer:
        result = runner.invoke(app, args, input="n\n")
    assert prompt in result.output
    installer.assert_not_called()


@pytest.mark.parametrize("config_dir", [False, True])
@pytest.mark.parametrize("other,flag", [(["--tag", "v9.9.9"], "--tag"), (["--check"], "--check")])
def test_update_reinstall_takes_no_tag_or_check(monkeypatch, tmp_path, config_dir, other, flag):
    # Refused before anything else, STEERHOLM_CONFIG_DIR's refusal included.
    if config_dir:
        monkeypatch.setenv("STEERHOLM_CONFIG_DIR", str(tmp_path))
    with patch("steerholm.main.find_release") as find, \
         patch("steerholm.main.run_update_installer") as installer:
        result = runner.invoke(app, ["update", "--reinstall", *other, "--yes"])
    assert result.exit_code == 1
    assert f"takes no {flag}" in " ".join(result.output.split())
    find.assert_not_called()
    installer.assert_not_called()


@pytest.mark.parametrize("config_dir", [False, True])
def test_update_reinstall_refuses_a_build_that_is_no_release(monkeypatch, tmp_path, config_dir):
    if config_dir:
        monkeypatch.setenv("STEERHOLM_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr("steerholm.main.__version__", "9.9.9+dev")
    with patch("steerholm.main.find_release") as find, \
         patch("steerholm.main.run_update_installer") as installer:
        result = runner.invoke(app, ["update", "--reinstall", "--yes"])
    assert result.exit_code == 1
    assert "is not a release" in " ".join(result.output.split())
    find.assert_not_called()
    installer.assert_not_called()


def test_update_reinstalls_the_installed_version_when_named(monkeypatch):
    monkeypatch.setattr("steerholm.main.__version__", "9.9.9")
    info = ReleaseInfo(tag="v9.9.9", update_available=False)
    with patch("steerholm.main.find_release", return_value=info), \
         patch("steerholm.main.run_update_installer") as installer:
        result = runner.invoke(app, ["update", "--tag", "v9.9.9", "--yes"])
    assert result.exit_code == 0
    installer.assert_called_once_with("v9.9.9")


def test_update_reports_errors():
    with patch("steerholm.main.find_release", side_effect=UpdateError("not a release binary")):
        result = runner.invoke(app, ["update"])

    assert result.exit_code == 1
    assert "not a release binary" in result.output


def test_update_handles_installer_failure():
    info = ReleaseInfo(
        tag="v9.9.9",
        update_available=True,
    )

    with patch("steerholm.main.find_release", return_value=info), \
         patch("steerholm.main.run_update_installer", side_effect=UpdateError("installer exploded")):
        result = runner.invoke(app, ["update", "--yes"])

    assert result.exit_code == 1
    assert "installer exploded" in result.output


class _RefuseImports:
    """Fails any import of a module not loaded yet — what a frozen build does
    once its file has been replaced underneath it."""

    def find_spec(self, name, path=None, target=None):
        raise AssertionError(f"imported {name} after the installer replaced the binary")


@pytest.mark.parametrize("outcome", ["installed", "failed"])
def test_update_loads_nothing_once_the_installer_has_run(monkeypatch, outcome):
    # A successful update ended in a zlib.error traceback and exit code 1: the
    # final message's markup imported a module from the replaced binary.
    info = ReleaseInfo(
        tag="v9.9.9",
        update_available=True,
    )
    refuse = _RefuseImports()

    def installer(tag):
        sys.meta_path.insert(0, refuse)
        if outcome == "failed":
            raise UpdateError("installer exploded")

    def exit_(code):
        sys.meta_path.remove(refuse)     # reached without importing anything
        raise SystemExit(code)

    monkeypatch.setattr(os, "_exit", exit_)
    try:
        with patch("steerholm.main.find_release", return_value=info), \
             patch("steerholm.main.run_update_installer", side_effect=installer):
            result = runner.invoke(app, ["update", "--yes"])
    finally:
        if refuse in sys.meta_path:
            sys.meta_path.remove(refuse)

    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    if outcome == "installed":
        assert result.exit_code == 0
        assert "Updated Steerholm to v9.9.9." in result.output
    else:
        assert result.exit_code == 1
        assert "installer exploded" in result.output


# ─── Update-available hint ──────────────────────────────────────────


def test_update_hint_shown_when_newer_available(tmp_path, monkeypatch):
    import steerholm.main as m
    from steerholm import __version__, config
    from unittest.mock import MagicMock

    monkeypatch.delenv("STEERHOLM_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr("steerholm.updater.fetch_latest_tag", lambda timeout=2.0: "v9.9.9")
    mock_console = MagicMock()
    monkeypatch.setattr(m, "err_console", mock_console)

    m._maybe_notify_update()

    assert mock_console.print.called
    assert "9.9.9" in mock_console.print.call_args[0][0]
    assert __version__ in mock_console.print.call_args[0][0]


def test_no_hint_when_up_to_date(tmp_path, monkeypatch):
    import steerholm.main as m
    from steerholm import __version__, config
    from unittest.mock import MagicMock

    monkeypatch.delenv("STEERHOLM_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr("steerholm.updater.fetch_latest_tag", lambda timeout=2.0: f"v{__version__}")
    mock_console = MagicMock()
    monkeypatch.setattr(m, "err_console", mock_console)

    m._maybe_notify_update()

    assert not mock_console.print.called


def test_update_check_is_throttled(tmp_path, monkeypatch):
    import json
    import time
    import steerholm.main as m
    from steerholm import __version__, config
    from unittest.mock import MagicMock

    monkeypatch.delenv("STEERHOLM_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(m, "_update_cache_path", lambda: tmp_path / "update-check.json")
    (tmp_path / "update-check.json").write_text(
        json.dumps({"checked_at": time.time(), "latest": __version__})
    )

    def _boom(timeout=2.0):
        raise AssertionError("network check must not run within the interval")

    monkeypatch.setattr("steerholm.updater.fetch_latest_tag", _boom)
    monkeypatch.setattr(m, "err_console", MagicMock())

    m._maybe_notify_update()  # reads the fresh cache; no network call


def test_update_check_disabled_by_env(tmp_path, monkeypatch):
    import steerholm.main as m
    from steerholm import config
    from unittest.mock import MagicMock

    monkeypatch.setenv("STEERHOLM_NO_UPDATE_CHECK", "1")
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)

    def _boom(timeout=2.0):
        raise AssertionError("check must not run when disabled")

    monkeypatch.setattr("steerholm.updater.fetch_latest_tag", _boom)
    mock_console = MagicMock()
    monkeypatch.setattr(m, "err_console", mock_console)

    m._maybe_notify_update()

    assert not mock_console.print.called


def test_the_update_check_is_cached_per_user(monkeypatch, tmp_path):
    # Not in the state directory: in the system install that is the daemon's alone.
    import sys
    import steerholm.main as m
    from steerholm import config
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "home")
    directory = m._user_cache_dir()
    assert directory != config.CONFIG_DIR and config.CONFIG_DIR not in directory.parents
    expected = {"win32": tmp_path / "local" / "steerholm",
                "darwin": tmp_path / "home" / "Library" / "Caches" / "Steerholm"}
    assert directory == expected.get(sys.platform, tmp_path / "cache" / "steerholm")


@pytest.mark.asyncio
async def test_a_daemon_run_as_a_person_has_a_spawner_of_its_own(monkeypatch):
    from steerholm import process_manager, spawner
    daemon = process_manager.SteerholmDaemon()
    await daemon.open_spawner()
    try:
        assert daemon.spawner not in (getattr(spawner, "DEFAULT_SOCKET", None),
                                      r"\\.\pipe\steerholm-spawner")
        from steerholm.config import own_identity
        assert daemon.account == own_identity()
        assert daemon.privileged is (own_identity() in ("uid:0", "S-1-5-18"))
    finally:
        await daemon.close_spawner()


@pytest.mark.asyncio
async def test_a_daemon_run_as_a_system_account_uses_the_privileged_spawner(monkeypatch):
    # And nothing else: such an account must never run a server itself.
    from steerholm import config, process_manager, spawner
    monkeypatch.setattr(config, "is_steerholm_service", lambda identity: True)
    daemon = process_manager.SteerholmDaemon()
    await daemon.open_spawner()
    expected = r"\\.\pipe\steerholm-spawner" if os.name == "nt" else spawner.DEFAULT_SOCKET
    assert daemon.spawner == expected and daemon._own_spawner is None and daemon.privileged
    await daemon.close_spawner()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="the Unix in-process spawner")
async def test_a_spawner_that_does_not_start_says_so_and_leaves_nothing(monkeypatch):
    import glob
    from steerholm import process_manager, spawner

    async def broken(*args, **kwargs):
        raise OSError("no socket here")
    monkeypatch.setattr(spawner, "run_spawner", broken)
    before = set(glob.glob("/tmp/holm*"))
    daemon = process_manager.SteerholmDaemon()
    with pytest.raises(RuntimeError, match="own spawner did not start"):
        await daemon.open_spawner()
    assert set(glob.glob("/tmp/holm*")) == before
