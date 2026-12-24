import hashlib
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from steerholm.updater import (
    ReleaseAsset,
    ReleaseInfo,
    UpdateError,
    fetch_installer_asset,
    fetch_release_info,
    installer_asset_name,
    is_newer,
    normalize_tag,
    parse_checksums,
    platform_asset_name,
    run_installer,
    run_update_installer,
    update_binary,
    verify_checksum,
)


def test_normalize_tag():
    assert normalize_tag("0.1.1") == "v0.1.1"
    assert normalize_tag("v0.1.1") == "v0.1.1"


def test_is_newer():
    assert is_newer("v0.1.2", "0.1.1") is True
    assert is_newer("v0.1.1", "0.1.1") is False
    assert is_newer("v0.1.0", "0.1.1") is False


@pytest.mark.parametrize(
    ("system", "machine", "asset_name"),
    [
        ("Linux", "x86_64", "steerholm-linux-x64.tar.gz"),
        ("Darwin", "arm64", "steerholm-darwin-arm64.tar.gz"),
        ("Darwin", "x86_64", "steerholm-darwin-arm64.tar.gz"),
        ("Windows", "AMD64", "steerholm-windows-x64.zip"),
    ],
)
def test_platform_asset_name(system, machine, asset_name):
    assert platform_asset_name(system, machine) == asset_name


def test_platform_asset_name_unsupported():
    with pytest.raises(UpdateError, match="Unsupported platform"):
        platform_asset_name("Linux", "arm64")


@pytest.mark.parametrize(
    ("system", "asset_name"),
    [("Linux", "install.sh"), ("Darwin", "install.sh"), ("Windows", "install.ps1")],
)
def test_installer_asset_name(system, asset_name):
    assert installer_asset_name(system) == asset_name


def test_fetch_release_info_selects_platform_asset():
    release = {
        "tag_name": "v0.1.2",
        "assets": [
            {"name": "steerholm-linux-x64.tar.gz", "browser_download_url": "https://example.com/linux"},
            {"name": "steerholm-windows-x64.zip", "browser_download_url": "https://example.com/windows"},
        ],
    }

    with patch("steerholm.updater._github_json", return_value=release):
        info = fetch_release_info(current_version="0.1.1", system="Linux", machine="x86_64")

    assert info.tag == "v0.1.2"
    assert info.update_available is True
    assert info.asset == ReleaseAsset("steerholm-linux-x64.tar.gz", "https://example.com/linux")


def test_fetch_release_info_missing_asset():
    release = {"tag_name": "v0.1.2", "assets": []}

    with patch("steerholm.updater._github_json", return_value=release):
        with pytest.raises(UpdateError, match="does not include asset"):
            fetch_release_info(current_version="0.1.1", system="Linux", machine="x86_64")


def test_fetch_installer_asset_selects_platform_installer():
    release = {
        "tag_name": "v0.1.2",
        "assets": [
            {"name": "install.sh", "browser_download_url": "https://example.com/install.sh"},
            {"name": "install.ps1", "browser_download_url": "https://example.com/install.ps1"},
        ],
    }

    with patch("steerholm.updater._github_json", return_value=release):
        asset = fetch_installer_asset("v0.1.2", system="Linux")

    assert asset == ReleaseAsset("install.sh", "https://example.com/install.sh")


def test_parse_checksums_supports_common_formats():
    text = "abc123  steerholm-linux-x64.tar.gz\ndef456 *install.sh\n"

    assert parse_checksums(text) == {
        "steerholm-linux-x64.tar.gz": "abc123",
        "install.sh": "def456",
    }


def test_verify_checksum_success(tmp_path):
    installer = tmp_path / "install.sh"
    installer.write_text("hello")
    checksums = "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824  install.sh\n"

    verify_checksum(installer, checksums)


def test_verify_checksum_failure(tmp_path):
    installer = tmp_path / "install.sh"
    installer.write_text("hello")
    checksums = "bad  install.sh\n"

    with pytest.raises(UpdateError, match="Checksum verification failed"):
        verify_checksum(installer, checksums)


def test_update_binary_check_only_does_not_run_installer():
    info = ReleaseInfo(
        tag="v0.1.2",
        asset=ReleaseAsset("steerholm-linux-x64.tar.gz", "https://example.com/release.tar.gz"),
        update_available=True,
    )
    release = {"tag_name": "v0.1.2", "assets": []}
    with patch("steerholm.updater._fetch_release", return_value=release), \
         patch("steerholm.updater.fetch_release_info", return_value=info), \
         patch("steerholm.updater.run_update_installer") as installer:
        result = update_binary(check_only=True)

    assert result is info
    installer.assert_not_called()


def test_update_binary_runs_installer_when_update_available():
    info = ReleaseInfo(
        tag="v0.1.2",
        asset=ReleaseAsset("steerholm-linux-x64.tar.gz", "https://example.com/release.tar.gz"),
        update_available=True,
    )
    release = {
        "tag_name": "v0.1.2",
        "assets": [
            {"name": "install.sh", "browser_download_url": "https://example.com/install.sh"},
        ],
    }
    with patch("steerholm.updater._fetch_release", return_value=release), \
         patch("steerholm.updater.fetch_release_info", return_value=info), \
         patch("steerholm.updater.run_update_installer") as installer:
        result = update_binary()

    assert result is info
    installer.assert_called_once_with("v0.1.2", release=release)


def test_run_update_installer_downloads_verifies_and_runs():
    release = {
        "tag_name": "v0.1.2",
        "assets": [
            {"name": "install.sh", "browser_download_url": "https://example.com/install.sh"},
        ],
    }
    installer_bytes = b"echo hi\n"
    expected_sha = hashlib.sha256(installer_bytes).hexdigest()
    checksums_text = f"{expected_sha}  install.sh\n"

    def fake_download(url, dest):
        # write_bytes (not write_text) so the on-disk content matches the hash
        # exactly — write_text translates \n -> \r\n on Windows.
        dest.write_bytes(installer_bytes)

    with patch("steerholm.updater._download", side_effect=fake_download), \
         patch("steerholm.updater.download_text", return_value=checksums_text), \
         patch("steerholm.updater.run_installer") as installer:
        run_update_installer("v0.1.2", system="Linux", release=release)

    installer.assert_called_once()
    args, kwargs = installer.call_args
    assert args[0].name == "install.sh"
    assert args[1] == "Linux"
    assert kwargs["version"] == "v0.1.2"


def test_run_installer_passes_version_env():
    captured = {}

    def fake_run(command, check, env):
        captured["command"] = command
        captured["env"] = env

    with patch("steerholm.updater.subprocess.run", side_effect=fake_run), \
         patch("pathlib.Path.chmod"):
        run_installer(Path("/tmp/install.sh"), system="Linux", version="v0.1.2")

    assert captured["env"]["STEERHOLM_VERSION"] == "v0.1.2"
    assert captured["command"][0] == "bash"


def test_run_installer_gives_the_installer_the_users_environment(monkeypatch):
    # Not the frozen binary's: its bundled OpenSSL made the installer's curl
    # fail on Ubuntu 26.04.
    import sys
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEI12345")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    captured = {}

    def fake_run(command, check, env):
        captured["env"] = env

    with patch("steerholm.updater.subprocess.run", side_effect=fake_run), \
         patch("pathlib.Path.chmod"):
        run_installer(Path("/tmp/install.sh"), system="Linux")

    assert "LD_LIBRARY_PATH" not in captured["env"]
    assert "STEERHOLM_VERSION" not in captured["env"]


def test_run_update_installer_aborts_on_bad_checksum():
    release = {
        "tag_name": "v0.1.2",
        "assets": [
            {"name": "install.sh", "browser_download_url": "https://example.com/install.sh"},
        ],
    }

    def fake_download(url, dest):
        dest.write_text("echo hi\n")

    with patch("steerholm.updater._download", side_effect=fake_download), \
         patch("steerholm.updater.download_text", return_value="deadbeef  install.sh\n"), \
         patch("steerholm.updater.run_installer") as installer:
        with pytest.raises(UpdateError, match="Checksum verification failed"):
            run_update_installer("v0.1.2", system="Linux", release=release)

    installer.assert_not_called()


def test_run_installer_translates_subprocess_failure(tmp_path):
    installer_path = tmp_path / "install.sh"
    installer_path.write_text("#!/bin/sh\nexit 7\n")

    with patch(
        "steerholm.updater.subprocess.run",
        side_effect=subprocess.CalledProcessError(7, ["bash"]),
    ):
        with pytest.raises(UpdateError, match="Installer exited with status 7"):
            run_installer(installer_path, system="Linux")


# ─── coverage: error paths, platform branches, network primitives ───

import urllib.error as _urlerr
from unittest.mock import MagicMock as _MM

import pytest as _pytest

from steerholm import updater as _u
from steerholm import __version__ as _VER


def _cm(read_bytes):
    resp = _MM()
    resp.read.return_value = read_bytes
    cm = _MM()
    cm.__enter__ = lambda s: resp
    cm.__exit__ = lambda s, *a: False
    return cm


def test_a_prerelease_sorts_before_its_release():
    # Otherwise a tester on the release candidate is never offered the release.
    assert _u.is_newer("v0.2.0", "0.2.0-rc.1") is True
    assert _u.is_newer("v0.2.0", "0.2.0rc1") is True
    assert _u.is_newer("v0.2.0-rc.1", "0.2.0") is False
    assert _u.is_newer("v0.2.0-rc.2", "0.2.0-rc.1") is True
    assert _u.is_newer("v0.2.0-rc.10", "0.2.0-rc.9") is True   # numerically
    assert _u.is_newer("v0.2.0-rc.1", "0.2.0-beta.3") is True
    assert _u.is_newer("v0.2.0-rc.1", "0.1.5") is True
    assert _u.is_newer("v0.2.0beta", "0.1.5") is True


def test_installer_asset_name_unsupported():
    with _pytest.raises(_u.UpdateError):
        _u.installer_asset_name(system="Plan9")


def test_github_json_parses_response(monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _cm(b'{"tag_name":"v1.2.3"}'))
    assert _u._github_json("http://x")["tag_name"] == "v1.2.3"


def test_download_writes_destination(tmp_path, monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _cm(b""))
    monkeypatch.setattr("shutil.copyfileobj", lambda *a, **k: None)
    dest = tmp_path / "f.bin"
    _u._download("http://x", dest)
    assert dest.exists()


def test_download_text_decodes(monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _cm(b"hello"))
    assert _u.download_text("http://x") == "hello"


def test_fetch_release_missing_tag(monkeypatch):
    monkeypatch.setattr(_u, "_github_json", lambda url: {})
    with _pytest.raises(_u.UpdateError, match="did not include a tag"):
        _u._fetch_release(None)


def test_fetch_latest_tag_missing(monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _cm(b"{}"))
    with _pytest.raises(_u.UpdateError, match="no tag_name"):
        _u.fetch_latest_tag()


def test_verify_checksum_missing_entry(tmp_path):
    f = tmp_path / "asset.zip"
    f.write_bytes(b"data")
    with _pytest.raises(_u.UpdateError, match="does not include"):
        _u.verify_checksum(f, "deadbeef  other-file.zip")


def test_download_installer_refuses_without_checksums(tmp_path, monkeypatch):
    # Every release publishes checksums.txt; missing means its download failed or
    # was blocked, which is exactly when the installer must not run unverified.
    monkeypatch.setattr(_u, "fetch_installer_asset",
                        lambda tag, system=None, release=None: _u.ReleaseAsset("install.sh", "http://x"))
    monkeypatch.setattr(_u, "_download", lambda url, dest: dest.write_text("#!/bin/sh"))
    monkeypatch.setattr(_u, "download_text", _MM(side_effect=_u.UpdateError("404")))
    with _pytest.raises(_u.UpdateError, match="cannot be verified. Nothing was installed"):
        _u.download_installer("v0.1.3", tmp_path, system="Linux")


# ─── an unreachable or refusing release server ──────────────────────


def _refuse(e):
    def urlopen(*a, **k):
        raise e
    return urlopen


@_pytest.mark.parametrize("error, expected", [
    (_urlerr.HTTPError("u", 403, "rate limit exceeded", {}, None),
     "The release server answered 403 rate limit exceeded"),
    (_urlerr.URLError("[Errno -2] Name or service not known"),
     "Could not reach the release server"),
    (TimeoutError("timed out"), "Could not reach the release server"),
    (ConnectionResetError("reset"), "Could not reach the release server"),
])
def test_update_says_plainly_when_the_release_server_fails(monkeypatch, error, expected):
    # Unhandled, these ended `holm update` in a traceback.
    from typer.testing import CliRunner
    from steerholm.main import app
    monkeypatch.setattr("urllib.request.urlopen", _refuse(error))
    result = CliRunner().invoke(app, ["update", "--check"])
    assert result.exit_code == 1
    assert expected in " ".join(result.output.split())
    assert not isinstance(result.exception, Exception) or isinstance(result.exception, SystemExit)


def test_an_unreadable_answer_is_reported_not_raised(monkeypatch):
    # A captive portal or proxy answering with HTML.
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _cm(b"<html>sign in</html>"))
    with _pytest.raises(_u.UpdateError, match="could not be read"):
        _u._fetch_release(None)


def test_a_local_write_failure_is_not_blamed_on_the_server(tmp_path, monkeypatch):
    # Disk full while saving is this machine's failure; it must not read as
    # "could not reach the release server".
    import errno

    class Full:
        def write(self, _):
            raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _cm(b"data"))
    monkeypatch.setattr("shutil.copyfileobj", lambda src, dst: Full().write(src.read()))
    with _pytest.raises(OSError) as raised:
        _u._download("http://x/asset", tmp_path / "asset")
    assert not isinstance(raised.value, _u.UpdateError)


def test_update_refuses_when_checksums_cannot_be_downloaded(system_install, monkeypatch):
    # End to end through the command: nothing is run, and it says why.
    from typer.testing import CliRunner
    from steerholm.main import app
    info = _u.ReleaseInfo(tag="v0.1.3", asset=_u.ReleaseAsset("a", "b"), update_available=True)
    monkeypatch.setattr("steerholm.main.update_binary", lambda **k: info)
    monkeypatch.setattr(_u, "fetch_installer_asset",
                        lambda tag, system=None, release=None: _u.ReleaseAsset("install.sh", "http://x"))
    monkeypatch.setattr(_u, "_download", lambda url, dest: dest.write_text("#!/bin/sh"))
    monkeypatch.setattr("urllib.request.urlopen",
                        _refuse(_urlerr.HTTPError("u", 403, "rate limit exceeded", {}, None)))
    ran = _MM()
    monkeypatch.setattr(_u.subprocess, "run", ran)

    def exit_(code):
        raise SystemExit(code)
    monkeypatch.setattr("os._exit", exit_)
    result = CliRunner().invoke(app, ["update", "--yes"])
    assert result.exit_code == 1
    assert "cannot be verified. Nothing was installed" in " ".join(result.output.split())
    ran.assert_not_called()


def test_run_installer_windows_command(tmp_path, monkeypatch):
    run = _MM()
    monkeypatch.setattr("subprocess.run", run)
    p = tmp_path / "install.ps1"
    p.write_text("x")
    _u.run_installer(p, system="Windows", version="v0.1.3")
    cmd = run.call_args[0][0]
    assert cmd[0] == "powershell" and str(p) in cmd
    assert run.call_args.kwargs["env"]["STEERHOLM_VERSION"] == "v0.1.3"


def test_run_installer_unsupported(tmp_path):
    with _pytest.raises(_u.UpdateError):
        _u.run_installer(tmp_path / "x", system="Plan9")


def test_update_binary_up_to_date_returns_without_installing(monkeypatch):
    monkeypatch.setattr(_u, "_fetch_release", lambda tag: {"tag_name": f"v{_VER}"})
    info = _u.ReleaseInfo(tag=f"v{_VER}", asset=_u.ReleaseAsset("a", "b"), update_available=False)
    monkeypatch.setattr(_u, "fetch_release_info", lambda **k: info)
    installer = _MM()
    monkeypatch.setattr(_u, "run_update_installer", installer)
    result = _u.update_binary()
    assert result.update_available is False
    installer.assert_not_called()


def test_fetch_latest_tag_success(monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _cm(b'{"tag_name":"v0.1.5"}'))
    assert _u.fetch_latest_tag() == "v0.1.5"
