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

from . import __version__
from .childenv import child_env


# Every lookup goes through releases.steerholm.ai, which redirects to GitHub's
# release pages and downloads (web addresses, not GitHub's rate-limited API).
# Where the files are kept is the redirects' business; a host of its own keeps
# them apart from the website.
RELEASES = "https://releases.steerholm.ai"
LATEST_URL = f"{RELEASES}/latest"
DOWNLOADS = f"{RELEASES}/download"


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
    """
    match = _VERSION.match(version.strip())
    if not match:
        return ((0,), 1, "", 0)
    release = tuple(int(part) for part in match.group(1).split("."))
    label, number = match.group(2), match.group(3)
    if label is None:
        return (release, 1, "", 0)  # a final release outranks any pre-release of it
    return (release, 0, label.lower(), int(number or 0))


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


# The latest-release page's address names its tag: .../releases/tag/v0.2.0.
_TAG_IN_PATH = re.compile(r"/releases/tag/([^/]+)/?$")


def _tag_in(url: str) -> Optional[str]:
    match = _TAG_IN_PATH.search(urllib.parse.urlsplit(url).path)
    return match.group(1) if match else None


def fetch_latest_tag(timeout: float = 30.0) -> str:
    """The latest release's tag (pre-releases are never the latest): the
    address releases.steerholm.ai/latest leads to names it, so the page is not
    asked for."""
    try:
        final = _follow(LATEST_URL, timeout, done=_tag_in)
    except urllib.error.HTTPError as e:
        raise _unreachable(e.filename or LATEST_URL, e) from e
    tag = _tag_in(final)
    if not tag or not _VERSION.fullmatch(tag):
        raise UpdateError(f"Could not tell the latest release from {LATEST_URL} (it led to {final}).")
    return tag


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


def download_text(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "steerholm"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read().decode("utf-8")
    except _UNREACHABLE as e:
        raise _unreachable(url, e) from e


def download_installer(tag: str, destination: Path, system: Optional[str] = None) -> Path:
    name = installer_asset_name(system)
    installer_path = destination / name
    _download(download_url(tag, name), installer_path)

    # Every release publishes checksums.txt, so a missing one means its download
    # failed or was blocked — exactly when the installer must not run unverified.
    try:
        checksums = download_text(download_url(tag, "checksums.txt"))
    except UpdateError as e:
        raise UpdateError(
            f"Could not download checksums.txt for {tag}, so the installer cannot be "
            f"verified. Nothing was installed; try again. ({e})"
        ) from e
    verify_checksum(installer_path, checksums)

    return installer_path


def run_installer(installer_path: Path, system: Optional[str] = None, version: Optional[str] = None) -> None:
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

    env = child_env({"STEERHOLM_VERSION": version} if version else None)

    try:
        subprocess.run(command, check=True, env=env)
    except subprocess.CalledProcessError as e:
        raise UpdateError(f"Installer exited with status {e.returncode}.") from e


def run_update_installer(tag: str, system: Optional[str] = None) -> None:
    with tempfile.TemporaryDirectory(prefix="steerholm-update-") as tmp:
        installer = download_installer(tag, Path(tmp), system=system)
        run_installer(installer, system, version=tag)


def update_binary(
    tag: Optional[str] = None,
    check_only: bool = False,
    force: bool = False,
    current_version: str = __version__,
) -> ReleaseInfo:
    if tag:
        if not _VERSION.fullmatch(tag.strip()):
            raise UpdateError(f"Not a release tag: {tag}")
        tag = normalize_tag(tag)
        _require_release(tag)
    else:
        tag = fetch_latest_tag()
    info = ReleaseInfo(tag=tag, update_available=is_newer(tag, current_version))

    if not info.update_available and not force and normalize_tag(current_version) == normalize_tag(info.tag):
        return info

    if not check_only:
        run_update_installer(info.tag)

    return info
