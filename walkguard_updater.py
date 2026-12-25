"""
WalkGuard in-app updates.

New versions are published on GitHub Releases. This module finds the latest one, downloads
its installer, checks it against the SHA-256 GitHub reports for that file, and starts it.
It has no UI code: the app watches Updater.state and draws it.

The only thing ever sent is a plain HTTPS request to GitHub; no user data is included.
"""

from __future__ import annotations

import ctypes
import datetime as dt
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

REPO = "pranav07V/walk-guard"
LATEST_RELEASE_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
DOWNLOAD_PREFIX = f"https://github.com/{REPO}/releases/download/"
INSTALLER_NAME = "WalkGuard-Setup.exe"

TIMEOUT_SECONDS = 20
MAX_JSON_BYTES = 2_000_000
MAX_INSTALLER_BYTES = 300_000_000
CHECK_INTERVAL_SECONDS = 24 * 3600
# Antivirus tools can hold a brand-new installer for a minute or more before it runs.
INSTALLER_START_SECONDS = 300


class UpdateError(Exception):
    """Something went wrong; the message is written for the user."""


@dataclass(frozen=True)
class Release:
    version: str
    url: str
    size: int
    sha256: str

    @property
    def page(self) -> str:
        return f"{RELEASES_PAGE}/tag/v{self.version}"


def parse_version(text: Any) -> Optional[Tuple[int, int, int]]:
    """'v1.2.3' or '1.2.3' -> (1, 2, 3); anything else (e.g. a beta) -> None."""
    m = re.fullmatch(r"v?(\d{1,6})\.(\d{1,6})\.(\d{1,6})", str(text or "").strip(), re.ASCII)
    return None if m is None else (int(m[1]), int(m[2]), int(m[3]))


def is_newer(candidate: Any, current: Any) -> bool:
    a, b = parse_version(candidate), parse_version(current)
    return a is not None and b is not None and a > b


def can_self_update() -> bool:
    """Only the packaged app can replace itself; a source checkout is updated with git."""
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        if not newurl.lower().startswith("https://"):
            raise UpdateError("The update server sent an insecure link, so the update was stopped.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, accept: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "WalkGuard-Updater", "Accept": accept})
    return urllib.request.build_opener(_HttpsOnlyRedirects).open(req, timeout=TIMEOUT_SECONDS)


def release_from_json(data: Any, current: str) -> Optional[Release]:
    """The release described by GitHub's JSON if it is newer than `current`, else None."""
    if not isinstance(data, dict):
        raise UpdateError("GitHub sent an unexpected reply. Please try again later.")
    if data.get("draft") or data.get("prerelease") or not is_newer(data.get("tag_name"), current):
        return None
    version = ".".join(str(n) for n in parse_version(data["tag_name"]) or ())
    not_ready = UpdateError(f"Version {version} is out, but its installer isn't available yet. Try again later.")
    assets = data.get("assets")
    asset = next(
        (a for a in (assets if isinstance(assets, list) else [])
         if isinstance(a, dict) and a.get("name") == INSTALLER_NAME and a.get("state", "uploaded") == "uploaded"),
        None,
    )
    if asset is None:
        raise not_ready
    url, size = asset.get("browser_download_url"), asset.get("size")
    digest = re.fullmatch(r"sha256:([0-9a-f]{64})", str(asset.get("digest") or "").lower())
    if digest is None or not isinstance(size, int) or not 0 < size <= MAX_INSTALLER_BYTES:
        raise not_ready  # never install something that can't be verified
    if not isinstance(url, str) or not url.startswith(DOWNLOAD_PREFIX):
        raise UpdateError("The update points somewhere unexpected, so it was stopped.")
    return Release(version, url, size, digest[1])


def fetch_latest(current: str) -> Optional[Release]:
    """Ask GitHub for the latest release. None means there is nothing newer."""
    try:
        with _open(LATEST_RELEASE_URL, "application/vnd.github+json") as resp:
            data = json.loads(resp.read(MAX_JSON_BYTES))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None  # nothing published yet
        if exc.code in (403, 429):
            raise UpdateError("GitHub is limiting requests right now. Please try again in an hour.") from exc
        raise UpdateError(f"GitHub couldn't be reached (error {exc.code}). Please try again later.") from exc
    except (OSError, ValueError, http.client.HTTPException) as exc:  # offline, timeout, TLS, cut-off reply
        raise UpdateError("Couldn't reach GitHub. Check your internet connection.") from exc
    return release_from_json(data, current)


def file_matches(path: Path, release: Release) -> bool:
    try:
        if path.stat().st_size != release.size:
            return False
        digest = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return False
    return digest.hexdigest() == release.sha256


def download(release: Release, folder: Path, progress: Callable[[float], None]) -> Path:
    """Download the installer into `folder` and verify it. Returns its path."""
    target = folder / f"WalkGuard-Setup-{release.version}.exe"
    if file_matches(target, release):
        return target
    part = target.with_suffix(".part")
    try:
        folder.mkdir(parents=True, exist_ok=True)
        done = 0
        with _open(release.url, "application/octet-stream") as resp, open(part, "wb") as out:
            for chunk in iter(lambda: resp.read(1 << 17), b""):
                done += len(chunk)
                if done > release.size:
                    break
                out.write(chunk)
                progress(done / release.size)
        if done < release.size:
            raise UpdateError("The download was cut off. Please try again.")
        if not file_matches(part, release):
            raise UpdateError("The download didn't match the published file, so it was thrown away.")
        os.replace(part, target)
    except UpdateError:
        _remove(part)
        raise
    except (urllib.error.URLError, ConnectionError, TimeoutError, http.client.HTTPException) as exc:
        _remove(part)
        raise UpdateError("The download was interrupted. Check your internet connection and try again.") from exc
    except Exception as exc:  # full disk, blocked by antivirus
        _remove(part)
        raise UpdateError(f"The download failed: {exc}") from exc
    return target


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def clean_downloads(folder: Path) -> None:
    """Delete installers that have done their job (or were left half-finished)."""
    for pattern in ("WalkGuard-Setup-*.exe", "WalkGuard-Setup-*.part"):
        for p in folder.glob(pattern):
            _remove(p)


def installer_command(installer: Path, log: Path, pid: int, exe: str) -> List[str]:
    return [
        str(installer),
        "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-",
        "/UPDATE=1",
        f"/WAITPID={pid}",  # wait for this copy to finish saving and exit
        f"/RESTARTEXE={exe}",  # started again if the update can't be installed
        f"/LOG={log}",
    ]


def start_installer(installer: Path, release: Release) -> None:
    """Start the verified installer and return once it is really running.

    It then waits for this process to end, so the caller must quit the app right afterwards.
    """
    if not file_matches(installer, release):  # changed on disk since it was downloaded
        _remove(installer)
        raise UpdateError("The downloaded update was changed or removed. Please download it again.")
    # Don't leak this PyInstaller process's private state into the new version.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("_PYI", "_MEI", "TCL_LIB", "TK_LIB"))}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    flags = 0
    if sys.platform == "win32":
        ctypes.windll.kernel32.SetDllDirectoryW(None)
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    log = installer.with_name("install.log")
    _remove(log)
    try:
        process = subprocess.Popen(
            installer_command(installer, log, os.getpid(), sys.executable),
            cwd=str(installer.parent),  # not the app folder, which is about to be replaced
            env=env, close_fds=True, creationflags=flags,
        )
    except OSError as exc:
        raise UpdateError(f"Windows couldn't start the update: {exc}") from exc
    # Opening its log is the first thing the installer does.
    deadline = time.monotonic() + INSTALLER_START_SECONDS
    while not log.exists():
        if process.poll() is not None:
            raise UpdateError("The update was stopped before it could start, possibly by your antivirus.")
        if time.monotonic() > deadline:
            process.kill()
            raise UpdateError("The update didn't start. Please try again.")
        time.sleep(0.2)


IDLE, CHECKING, CURRENT, AVAILABLE, DOWNLOADING, READY, INSTALLING = (
    "idle", "checking", "current", "available", "downloading", "ready", "installing",
)


class Updater:
    """Update state for the UI. Network work runs on a thread; results arrive through `post`."""

    def __init__(
        self,
        current: str,
        folder: Path,
        post: Callable[[Callable[[], None]], None],
        on_change: Callable[[], None],
    ) -> None:
        self.current = current
        self.folder = folder
        self._post = post
        self._on_change = on_change
        self.state = IDLE
        self.release: Optional[Release] = None
        self.installer: Optional[Path] = None
        self.error: str = ""
        self.percent: int = 0
        self.checked_at: Optional[dt.datetime] = None  # last successful check

    @property
    def busy(self) -> bool:
        return self.state in (CHECKING, DOWNLOADING, INSTALLING)

    def _set(self, **changes: Any) -> None:
        for name, value in changes.items():
            setattr(self, name, value)
        self._on_change()

    def _in_background(self, work: Callable[[], Dict[str, Any]], done: Callable[[Dict[str, Any], str], None]) -> None:
        def _run() -> None:
            result: Dict[str, Any] = {}
            error = ""
            try:
                result = work()
            except UpdateError as exc:
                error = str(exc)
            except Exception as exc:  # a bug must not leave the UI stuck on "Checking…"
                error = f"Update failed: {type(exc).__name__}: {exc}"
            self._post(lambda: done(result, error))

        threading.Thread(target=_run, name="WalkGuardUpdater", daemon=True).start()

    def check(self, on_done: Callable[[bool], None], quiet: bool = False) -> bool:
        """Look for a new version. `quiet` hides failures (background checks while offline)."""
        if self.busy or self.state == READY:
            return False
        before = self.state
        self._set(state=CHECKING, error="")

        def _done(result: Dict[str, Any], error: str) -> None:
            if error:
                self._set(state=before, error="" if quiet else error)
            else:
                release = result["release"]
                self.checked_at = dt.datetime.now()
                self._set(state=AVAILABLE if release else CURRENT, release=release)
            on_done(not error)

        self._in_background(lambda: {"release": fetch_latest(self.current)}, _done)
        return True

    def download(self, on_ready: Callable[[], None]) -> bool:
        release = self.release
        if self.state != AVAILABLE or release is None:
            return False
        self._set(state=DOWNLOADING, error="", percent=0)
        last = [0]

        def _progress(fraction: float) -> None:
            pct = min(100, int(fraction * 100))
            if pct != last[0]:
                last[0] = pct
                self._post(lambda: self._set(percent=pct))

        def _done(result: Dict[str, Any], error: str) -> None:
            if error:
                self._set(state=AVAILABLE, error=error)
                return
            self._set(state=READY, installer=result["installer"])
            on_ready()

        self._in_background(lambda: {"installer": download(release, self.folder, _progress)}, _done)
        return True

    def install(self, on_done: Callable[[bool], None]) -> bool:
        """Start the installer. When `on_done` gets True, the app must quit."""
        release, installer = self.release, self.installer
        if self.state != READY or release is None or installer is None:
            return False
        self._set(state=INSTALLING, error="")

        def _work() -> Dict[str, Any]:
            start_installer(installer, release)
            return {}

        def _done(_result: Dict[str, Any], error: str) -> None:
            if error:
                self._set(state=AVAILABLE, installer=None, error=error)
            on_done(not error)

        self._in_background(_work, _done)
        return True
