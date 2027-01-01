import hashlib
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from conftest import FakeRelease

from steerholm.updater import (
    ReleaseInfo,
    UpdateError,
    installer_asset_name,
    is_newer,
    normalize_tag,
    parse_checksums,
    run_installer,
    run_update_installer,
    verify_checksum,
)


def test_normalize_tag():
    assert normalize_tag("0.1.1") == "v0.1.1"
    assert normalize_tag("v0.1.1") == "v0.1.1"
    assert normalize_tag("V0.1.1") == "v0.1.1"


def test_is_newer():
    assert is_newer("v0.1.2", "0.1.1") is True
    assert is_newer("v0.1.1", "0.1.1") is False
    assert is_newer("v0.1.0", "0.1.1") is False


@pytest.mark.parametrize(
    ("system", "asset_name"),
    [("Linux", "install.sh"), ("Darwin", "install.sh"), ("Windows", "install.ps1")],
)
def test_installer_asset_name(system, asset_name):
    assert installer_asset_name(system) == asset_name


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


def test_run_update_installer_downloads_verifies_and_runs(monkeypatch, release_key):
    release = FakeRelease(monkeypatch)
    release.sign(release_key)
    with patch("steerholm.updater.run_installer") as installer:
        run_update_installer("v0.9.0", system="Linux")

    installer.assert_called_once()
    args, kwargs = installer.call_args
    assert args[0].name == "install.sh"
    assert args[1] == "Linux"
    assert kwargs["version"] == "v0.9.0"
    assert kwargs["archive"].name == release.archive_name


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


def test_the_installer_is_told_holm_update_runs_it():
    # Without it, the installer refuses to run over an installed Steerholm.
    captured = {}
    with patch("steerholm.updater.subprocess.run", side_effect=lambda command, check, env: captured.update(env=env)), \
         patch("pathlib.Path.chmod"):
        run_installer(Path("/tmp/install.sh"), system="Linux")
    assert captured["env"]["STEERHOLM_UPDATE"] == "1"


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


def test_run_update_installer_aborts_on_bad_checksum(monkeypatch, release_key):
    release = FakeRelease(monkeypatch)
    release.sign(release_key)
    release.files["install.sh"] = b"echo something else\n"
    with patch("steerholm.updater.run_installer") as installer:
        with pytest.raises(UpdateError, match="Checksum verification failed"):
            run_update_installer("v0.9.0", system="Linux")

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


def test_a_build_from_main_sorts_just_after_its_release():
    # `<release>+dev`: the release is neither offered to it nor put over it.
    assert _u.is_newer("0.1.2+dev", "v0.1.2") is True
    assert _u.is_newer("v0.1.2", "0.1.2+dev") is False
    assert _u.is_newer("v0.1.3", "0.1.2+dev") is True
    assert _u.is_newer("v0.2.0-rc.1", "0.1.2+dev") is True
    assert _u.is_newer("v0.2.0", "0.2.0-rc.1+dev") is True
    assert _u.is_newer("0.2.0-rc.1+dev", "v0.2.0-rc.1") is True


def test_installer_asset_name_unsupported():
    with _pytest.raises(_u.UpdateError):
        _u.installer_asset_name(system="Plan9")


def test_download_writes_destination(tmp_path, monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _cm(b""))
    monkeypatch.setattr("shutil.copyfileobj", lambda *a, **k: None)
    dest = tmp_path / "f.bin"
    _u._download("http://x", dest)
    assert dest.exists()


def test_download_bytes(monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _cm(b"hello"))
    assert _u.download_bytes("http://x") == b"hello"


def test_a_missing_file_is_none_only_when_that_is_fine(monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen",
                        _refuse(_urlerr.HTTPError("http://x", 404, "Not Found", {}, None)))
    assert _u.download_bytes("http://x", missing_ok=True) is None
    with _pytest.raises(_u.UpdateError, match="answered 404"):
        _u.download_bytes("http://x")


def test_verify_checksum_missing_entry(tmp_path):
    f = tmp_path / "asset.zip"
    f.write_bytes(b"data")
    with _pytest.raises(_u.UpdateError, match="does not include"):
        _u.verify_checksum(f, "deadbeef  other-file.zip")


def test_download_release_refuses_without_checksums(tmp_path, monkeypatch):
    # Every release publishes checksums.txt; missing means its download failed or
    # was blocked, which is exactly when the installer must not run unverified.
    monkeypatch.setattr(_u, "_download", lambda url, dest: dest.write_text("#!/bin/sh"))
    monkeypatch.setattr(_u, "download_bytes", _MM(side_effect=_u.UpdateError("404")))
    with _pytest.raises(_u.UpdateError, match="cannot be verified. Nothing was installed"):
        _u.download_release("v0.1.3", tmp_path, system="Linux")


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
    monkeypatch.setattr(_u._NO_REDIRECTS, "open", _refuse(error))
    result = CliRunner().invoke(app, ["update", "--check"])
    assert result.exit_code == 1
    assert expected in " ".join(result.output.split())
    assert not isinstance(result.exception, Exception) or isinstance(result.exception, SystemExit)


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
    info = _u.ReleaseInfo(tag="v0.1.3", update_available=True)
    monkeypatch.setattr("steerholm.main.find_release", lambda **k: info)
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




# ─── the lookups, against a stand-in for releases.steerholm.ai ─────


@_pytest.fixture
def site(monkeypatch):
    """A local stand-in for releases.steerholm.ai and GitHub: the latest
    checksums.txt redirects as releases.steerholm.ai -> GitHub's
    releases/latest/download -> releases/download/<tag> -> its file host do.
    Records the method and path of every request."""
    import http.server
    import threading

    seen = []
    pages = {"/download/latest/checksums.txt": (302, "/gh/releases/latest/download/checksums.txt"),
             "/gh/releases/latest/download/checksums.txt": (302, "/gh/releases/download/v0.9.0/checksums.txt"),
             "/gh/releases/download/v0.9.0/checksums.txt": (302, "/assets/checksums.txt"),
             "/assets/checksums.txt": (200, None),
             "/download/v0.9.0/checksums.txt": (200, None)}

    class Site(http.server.BaseHTTPRequestHandler):
        def _answer(self):
            seen.append((self.command, self.path))
            status, location = pages.get(self.path, (404, None))
            self.send_response(status)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_HEAD = _answer

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setattr(_u, "LATEST_URL", f"{base}/download/latest/checksums.txt")
    monkeypatch.setattr(_u, "DOWNLOADS", f"{base}/download")
    yield pages, seen
    server.shutdown()


def test_the_lookups_go_through_the_releases_host():
    assert _u.LATEST_URL == "https://releases.steerholm.ai/download/latest/checksums.txt"
    assert _u.DOWNLOADS == "https://releases.steerholm.ai/download"


def test_the_latest_tag_is_read_from_where_latest_leads(site):
    _, seen = site
    assert _u.fetch_latest_tag() == "v0.9.0"
    # HEAD, one hop at a time, and the file under the tag is never asked for.
    assert seen == [("HEAD", "/download/latest/checksums.txt"), ("HEAD", "/gh/releases/latest/download/checksums.txt")]


def test_the_file_under_the_tag_answering_badly_does_not_matter(site):
    pages, _ = site
    pages["/gh/releases/download/v0.9.0/checksums.txt"] = (429, None)
    assert _u.fetch_latest_tag() == "v0.9.0"


def test_an_address_without_a_tag_is_refused(site):
    pages, _ = site
    pages["/gh/releases/latest/download/checksums.txt"] = (302, "/gh/releases")
    pages["/gh/releases"] = (200, None)
    with _pytest.raises(_u.UpdateError, match="Could not tell the latest release"):
        _u.fetch_latest_tag()


def test_a_latest_tag_that_is_not_a_release_tag_is_refused(site):
    pages, _ = site
    pages["/gh/releases/latest/download/checksums.txt"] = (302, "/gh/releases/download/v1%2F..%2Fx/checksums.txt")
    with _pytest.raises(_u.UpdateError, match="Could not tell the latest release"):
        _u.fetch_latest_tag()


def test_a_refusal_of_the_lookup_names_the_address_that_refused(site):
    pages, _ = site
    pages["/gh/releases/latest/download/checksums.txt"] = (503, None)
    with _pytest.raises(_u.UpdateError, match=r"answered 503 .* for http://127\.0\.0\.1:\d+/gh/releases/latest/download/checksums\.txt\."):
        _u.fetch_latest_tag()


def test_a_redirect_loop_ends(site):
    pages, _ = site
    pages["/gh/releases/latest/download/checksums.txt"] = (302, "/download/latest/checksums.txt")
    with _pytest.raises(_u.UpdateError, match="Too many redirects"):
        _u.fetch_latest_tag()


@_pytest.mark.parametrize("tag", ["v1/../x", "v0.9.0?x=1", "latest", ""])
def test_only_a_release_tag_is_looked_up(site, tag):
    _, seen = site
    with _pytest.raises(_u.UpdateError, match="Not a release tag"):
        _u.find_release(tag=tag or " ")
    assert seen == []


def test_a_named_release_is_not_looked_up_as_the_latest(site):
    _, seen = site
    info = _u.find_release(tag="0.9.0", current_version="0.1.0")
    assert info == _u.ReleaseInfo(tag="v0.9.0", update_available=True)
    assert seen == [("HEAD", "/download/v0.9.0/checksums.txt")]


def test_a_release_that_does_not_exist_is_named(site):
    with _pytest.raises(_u.UpdateError, match="There is no release v0.8.0."):
        _u.find_release(tag="v0.8.0")


def test_the_latest_release_is_found(site):
    assert _u.find_release(current_version="0.1.0") == _u.ReleaseInfo(tag="v0.9.0", update_available=True)


def test_the_latest_release_is_not_an_update_when_it_is_installed(site):
    assert _u.find_release(current_version="0.9.0").update_available is False


def test_an_older_latest_release_is_not_an_update(site):
    # The latest release older than the one installed: the command
    # then says "up to date" (test_cli) instead of installing it.
    assert _u.find_release(current_version="1.0.0").update_available is False


def test_the_installer_and_its_checksums_come_from_the_release(tmp_path, monkeypatch, release_key):
    from steerholm import signatures
    fetched = []
    release = FakeRelease(monkeypatch)
    release.sign(release_key)
    real_bytes, real_download = _u.download_bytes, _u._download
    monkeypatch.setattr(_u, "download_bytes", lambda url, **k: (fetched.append(url), real_bytes(url, **k))[1])
    monkeypatch.setattr(_u, "_download", lambda url, dest: (fetched.append(url), real_download(url, dest)))
    _u.download_release("v0.9.0", tmp_path, system="Linux")
    base = "https://releases.steerholm.ai/download/v0.9.0"
    # The signed checksums first: nothing else is downloaded for a release
    # that is not signed.
    assert fetched == [f"{base}/checksums.txt",
                       f"{base}/keys.2.txt",
                       f"{base}/{signatures.signature_name('checksums.txt', release_key.public)}",
                       f"{base}/install.sh",
                       f"{base}/steerholm-linux-x64.tar.gz"]
