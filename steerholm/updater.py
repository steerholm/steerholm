import hashlib
import http.client
import platform
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import __version__, signatures
from .childenv import child_env


# Every lookup and download goes through releases.steerholm.ai, which redirects
# to GitHub's release downloads (web addresses, not GitHub's rate-limited API):
# /download/<tag>/<file> and /download/latest/<file>. Where the files are kept
# is the redirects' business; a host of its own keeps them apart from the
# website.
RELEASES = "https://releases.steerholm.ai"
DOWNLOADS = f"{RELEASES}/download"
LATEST_URL = f"{DOWNLOADS}/latest/checksums.txt"


class UpdateError(RuntimeError):
    pass


@dataclass(frozen=True)
class ReleaseInfo:
    tag: str
    update_available: bool


def normalize_tag(version: str) -> str:
    return "v" + re.sub(r"^[vV]", "", version.strip())


# `0.2.0`, and pre-releases of it in either spelling: `0.2.0-rc.1`, `0.2.0rc1`.
_VERSION = re.compile(r"v?(\d+(?:\.\d+)*)(?:-?([a-z]+)\.?(\d*))?", re.IGNORECASE)


def _version_key(version: str) -> tuple:
    """Order versions so that a pre-release sorts BEFORE its final release.

    Without that, `0.2.0-rc.1` reads as 0.2.0.1 — newer than 0.2.0 — and a tester
    on the release candidate is never offered the release. Labels compare by
    name, which already orders alpha < beta < rc (and a < b < rc).

    A build from main, `<release>+dev` (RELEASING.md), sorts just after that
    release: not offered it again, and not taken back to it.
    """
    match = _VERSION.match(version.strip())
    built = 1 if "+" in version else 0
    if not match:
        return ((0,), 1, "", 0, built)
    release = tuple(int(part) for part in match.group(1).split("."))
    label, number = match.group(2), match.group(3)
    if label is None:
        return (release, 1, "", 0, built)  # a final release outranks any pre-release of it
    return (release, 0, label.lower(), int(number or 0), built)


def is_newer(candidate: str, current: str) -> bool:
    return _version_key(candidate) > _version_key(current)


def installer_asset_name(system: Optional[str] = None) -> str:
    system = system or platform.system()
    if system in {"Linux", "Darwin"}:
        return "install.sh"
    if system == "Windows":
        return "install.ps1"
    raise UpdateError(f"Unsupported platform: {system}")


def download_url(tag: str, name: str) -> str:
    return f"{DOWNLOADS}/{normalize_tag(tag)}/{name}"


# Failures of the network, not of this machine: a local write error while saving
# a download (disk full) is an OSError too, and is not the server's to answer for.
_UNREACHABLE = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException)


def _unreachable(url: str, e: Exception) -> UpdateError:
    """The release server could not be reached or refused, said plainly.

    Unhandled, these ended `holm update` in a traceback — an offline machine, a
    proxy, a rate limit on a shared address.
    """
    if isinstance(e, urllib.error.HTTPError):
        return UpdateError(f"The release server answered {e.code} {e.reason} for {url}.")
    reason = e.reason if isinstance(e, urllib.error.URLError) else e
    return UpdateError(f"Could not reach the release server ({url}): {reason}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Leave a redirect unfollowed: urllib then raises it as an HTTPError, whose
    Location says where it leads."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECTS = urllib.request.build_opener(_NoRedirect)
_MAX_REDIRECTS = 5


def _follow(url: str, timeout: float, done=lambda url: False) -> str:
    """HEAD `url`, then each address it redirects to, one at a time, until an
    address is `done` (not asked for) or answers without redirecting; returns
    that address.

    One request per hop, never a page's body: HEAD, which urllib's own
    redirect-following would turn into a GET. A refusal raises the HTTPError
    (its `filename` is the address that refused); a failure to connect raises
    UpdateError naming the address.
    """
    for _ in range(_MAX_REDIRECTS + 1):
        if done(url):
            return url
        request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "steerholm"})
        try:
            with _NO_REDIRECTS.open(request, timeout=timeout):
                return url
        except urllib.error.HTTPError as e:
            location = e.headers.get("Location") if 300 <= e.code < 400 else None
            if not location:
                raise
            e.close()
            url = urllib.parse.urljoin(url, location)
        except _UNREACHABLE as e:
            raise _unreachable(url, e) from e
    raise UpdateError(f"Too many redirects from {url}.")


# GitHub sends the latest release's file to the same file under its tag:
# .../releases/download/v0.2.0/checksums.txt.
_TAG_IN_PATH = re.compile(r"/releases/download/([^/]+)/checksums\.txt$")


def _tag_in(url: str) -> Optional[str]:
    match = _TAG_IN_PATH.search(urllib.parse.urlsplit(url).path)
    return match.group(1) if match else None


def fetch_latest_tag(timeout: float = 30.0) -> str:
    """The latest release's tag (pre-releases are never the latest): the
    address releases.steerholm.ai/download/latest/checksums.txt leads to names
    it, so the file is not downloaded."""
    try:
        final = _follow(LATEST_URL, timeout, done=_tag_in)
    except urllib.error.HTTPError as e:
        raise _unreachable(e.filename or LATEST_URL, e) from e
    tag = _tag_in(final)
    if not tag or not _VERSION.fullmatch(tag):
        raise UpdateError(f"Could not tell the latest release from {LATEST_URL} (it led to {final}).")
    return normalize_tag(tag)


def _require_release(tag: str) -> None:
    """A named release exists: every release publishes checksums.txt."""
    url = download_url(tag, "checksums.txt")
    try:
        _follow(url, timeout=30)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise UpdateError(f"There is no release {tag}.") from e
        raise _unreachable(e.filename or url, e) from e


def _download(url: str, destination: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "steerholm"})
    with destination.open("wb") as output:
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                shutil.copyfileobj(response, output)
        except _UNREACHABLE as e:
            raise _unreachable(url, e) from e


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_checksums(text: str) -> dict[str, str]:
    checksums = {}
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2:
            checksums[parts[-1].lstrip("*")] = parts[0].lower()
    return checksums


def verify_checksum(path: Path, checksums_text: str) -> None:
    checksums = parse_checksums(checksums_text)
    expected = checksums.get(path.name)
    if not expected:
        raise UpdateError(f"checksums.txt does not include {path.name}.")
    actual = sha256_file(path)
    if actual != expected:
        raise UpdateError(f"Checksum verification failed for {path.name}.")


# How many keys files one update may walk (TUF's default for its root files).
MAX_KEYS_FILES = 256


def download_bytes(url: str, missing_ok: bool = False) -> Optional[bytes]:
    """The file at `url`; None for a 404 when `missing_ok`."""
    request = urllib.request.Request(url, headers={"User-Agent": "steerholm"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = response.read()
    except urllib.error.HTTPError as e:
        if missing_ok and e.code == 404:
            return None
        raise _unreachable(url, e) from e
    except _UNREACHABLE as e:
        raise _unreachable(url, e) from e
    return data


def _fetch(tag: str):
    """A release's small files by name, for signatures.py: None when missing."""
    def fetch(name: str) -> Optional[str]:
        data = download_bytes(download_url(tag, name), missing_ok=True)
        return None if data is None else data.decode("utf-8", "replace")
    return fetch


def trusted_keys(tag: str) -> signatures.Keys:
    """The keys this binary trusts for `tag`: the keys file it was built with,
    then each keys file after it that the release carries, each handed over by
    the one before. Raises UpdateError."""
    keys = signatures.built_in()
    if keys is None:
        raise UpdateError("This build has no release keys, so it cannot check a release. "
                          "Nothing was installed.")
    fetch = _fetch(tag)
    for _ in range(MAX_KEYS_FILES):
        data = download_bytes(download_url(tag, signatures.keys_file_name(keys.number + 1)),
                              missing_ok=True)
        if data is None:
            return keys
        try:
            keys = signatures.hand_over(keys, data, fetch)
        except signatures.SignatureError as e:
            raise UpdateError(f"{tag}'s keys do not follow from the ones this build trusts: {e} "
                              "Nothing was installed.") from e
    raise UpdateError(f"{tag} carries more than {MAX_KEYS_FILES} new keys files. Nothing was installed.")


def verify_signed(tag: str, checksums: bytes) -> None:
    """checksums.txt is signed for this release by the main key of the keys
    this binary trusts for it. Raises UpdateError."""
    keys = trusted_keys(tag)
    try:
        signatures.check_release(keys, tag, checksums, _fetch(tag))
    except signatures.SignatureError as e:
        raise UpdateError(f"{e} `holm update` will not install it. Nothing was installed.") from e


def archive_asset_name(system: Optional[str] = None, machine: Optional[str] = None) -> str:
    """The release archive install.sh and install.ps1 would download here."""
    system = system or platform.system()
    machine = (machine or platform.machine()).lower()
    if system == "Linux" and machine in {"x86_64", "amd64"}:
        return "steerholm-linux-x64.tar.gz"
    # install.sh: an x86_64 Python on Apple Silicon reports x86_64; native Intel
    # Macs are not supported.
    if system == "Darwin" and machine in {"arm64", "x86_64"}:
        return "steerholm-darwin-arm64.tar.gz"
    if system == "Windows":
        return "steerholm-windows-x64.zip"
    raise UpdateError(f"Unsupported platform: {system} {machine}")


@dataclass(frozen=True)
class Downloaded:
    installer: Path
    archive: Path


def download_release(tag: str, destination: Path, system: Optional[str] = None,
                     machine: Optional[str] = None) -> Downloaded:
    """The release's installer and archive, once checksums.txt's signature and
    both their checksums check out. The installer is then given the archive,
    so it installs exactly what was checked here."""
    # Every release publishes checksums.txt, so a missing one means its download
    # failed or was blocked — exactly when the installer must not run unverified.
    try:
        checksums = download_bytes(download_url(tag, "checksums.txt"))
    except UpdateError as e:
        raise UpdateError(
            f"Could not download checksums.txt for {tag}, so the installer cannot be "
            f"verified. Nothing was installed; try again. ({e})"
        ) from e
    verify_signed(tag, checksums)
    text = checksums.decode("utf-8", "replace")

    paths = []
    for name in (installer_asset_name(system), archive_asset_name(system, machine)):
        path = destination / name
        _download(download_url(tag, name), path)
        verify_checksum(path, text)
        paths.append(path)
    return Downloaded(*paths)


def run_installer(installer_path: Path, system: Optional[str] = None, version: Optional[str] = None,
                  archive: Optional[Path] = None) -> None:
    system = system or platform.system()
    if system in {"Linux", "Darwin"}:
        installer_path.chmod(0o755)
        command = ["bash", str(installer_path)]
    elif system == "Windows":
        command = [
            "powershell",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(installer_path),
        ]
    else:
        raise UpdateError(f"Unsupported platform: {system}")

    # The installer refuses to run over an installed Steerholm unless `holm
    # update` runs it: that is the only way an installed one is updated.
    extra = {"STEERHOLM_UPDATE": "1"}
    if version:
        extra["STEERHOLM_VERSION"] = version
    if archive:
        # Install this archive, checked by `holm`: the installer then downloads nothing.
        extra["STEERHOLM_LOCAL_ARCHIVE"] = str(archive)
    env = child_env(extra)

    try:
        subprocess.run(command, check=True, env=env)
    except subprocess.CalledProcessError as e:
        raise UpdateError(f"Installer exited with status {e.returncode}.") from e


def run_update_installer(tag: str, system: Optional[str] = None) -> None:
    with tempfile.TemporaryDirectory(prefix="steerholm-update-") as tmp:
        release = download_release(tag, Path(tmp), system=system)
        run_installer(release.installer, system, version=tag, archive=release.archive)


def find_release(tag: Optional[str] = None, current_version: str = __version__) -> ReleaseInfo:
    """The release `holm update` would install: `tag`, checked to exist, or the
    latest. Whether to install it is the command's call."""
    if tag:
        if not _VERSION.fullmatch(tag.strip()):
            raise UpdateError(f"Not a release tag: {tag}")
        tag = normalize_tag(tag)
        _require_release(tag)
    else:
        tag = fetch_latest_tag()
    return ReleaseInfo(tag=tag, update_available=is_newer(tag, current_version))
