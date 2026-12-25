"""Tests for in-app updates, using a small local web server instead of GitHub."""
import hashlib
import http.server
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import walkguard_updater as up

INSTALLER = b"MZ" + os.urandom(200_000)


def release_json(base, **asset_changes):
    asset = {
        "name": up.INSTALLER_NAME, "state": "uploaded", "size": len(INSTALLER),
        "digest": "sha256:" + hashlib.sha256(INSTALLER).hexdigest(),
        "browser_download_url": base + "/dl/WalkGuard-Setup.exe",
    }
    asset.update(asset_changes)
    return {"tag_name": "v2.0.0", "draft": False, "prerelease": False, "assets": [asset]}


class FakeGitHub(http.server.BaseHTTPRequestHandler):
    routes = {}
    hits = []

    def do_GET(self):
        self.hits.append(self.path)
        status, body, headers = self.routes.get(self.path, (404, b"", {}))
        self.send_response(status)
        for k, v in {"Content-Length": str(len(body)), **headers}.items():
            self.send_header(k, v)
        self.end_headers()
        # In pieces, like a real server: one huge write is sometimes reset by Windows security tools.
        for i in range(0, len(body), 16384):
            self.wfile.write(body[i:i + 16384])

    def log_message(self, *_a):
        pass


class UpdaterTestCase(unittest.TestCase):
    def setUp(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        FakeGitHub.hits.clear()
        FakeGitHub.routes = {"/dl/WalkGuard-Setup.exe": (200, INSTALLER, {})}
        self.publish(release_json(self.base))
        for name, value in (("LATEST_RELEASE_URL", self.base + "/latest"), ("DOWNLOAD_PREFIX", self.base + "/dl/")):
            p = mock.patch.object(up, name, value)
            p.start()
            self.addCleanup(p.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "updates"

    def publish(self, data):
        FakeGitHub.routes["/latest"] = (200, json.dumps(data).encode(), {})

    def get(self):
        return up.download(up.fetch_latest("1.0.0"), self.folder, lambda _f: None)

    def assertNothingLeft(self):
        self.assertEqual(list(self.folder.glob("*")), [])


class TestVersions(unittest.TestCase):
    def test_versions_compare_as_numbers(self):
        self.assertTrue(up.is_newer("v1.10.0", "1.9.9"))
        for candidate, current in (("1.1.0", "1.1.0"), ("1.0.9", "1.1.0"), ("2.0.0-beta", "1.0.0"),
                                   ("2.0", "1.0.0"), ("", "1.0.0"), (None, "1.0.0"), ("٢.0.0", "1.0.0")):
            with self.subTest(candidate=candidate):
                self.assertFalse(up.is_newer(candidate, current))

    def test_official_links_use_https(self):
        for url in (up.LATEST_RELEASE_URL, up.RELEASES_PAGE, up.DOWNLOAD_PREFIX):
            self.assertTrue(url.startswith("https://"))


class TestCheck(UpdaterTestCase):
    def test_finds_only_newer_stable_versions(self):
        self.assertEqual(up.fetch_latest("1.9.9").version, "2.0.0")
        self.assertIsNone(up.fetch_latest("2.0.0"))
        self.assertIsNone(up.fetch_latest("2.0.1"))
        for flag in ("draft", "prerelease"):
            self.publish({**release_json(self.base), flag: True})
            self.assertIsNone(up.fetch_latest("1.0.0"))

    def test_no_release_published_yet_is_not_an_error(self):
        del FakeGitHub.routes["/latest"]
        self.assertIsNone(up.fetch_latest("1.0.0"))

    def test_unverifiable_or_foreign_installers_are_refused(self):
        for change in ({"digest": None}, {"digest": "md5:abc"}, {"size": 0}, {"size": "5"},
                       {"size": up.MAX_INSTALLER_BYTES + 1}, {"name": "other.exe"}, {"state": "new"},
                       {"browser_download_url": "https://evil.example/WalkGuard-Setup.exe"},
                       {"browser_download_url": None}):
            with self.subTest(change=change):
                self.publish(release_json(self.base, **change))
                with self.assertRaises(up.UpdateError):
                    up.fetch_latest("1.0.0")

    def test_bad_replies_become_readable_errors(self):
        for reply in ((500, b"", {}), (403, b"", {}), (200, b"<html>", {}), (200, b"[]", {}),
                      (200, b"{}", {"Content-Length": "50"})):
            with self.subTest(reply=reply):
                FakeGitHub.routes["/latest"] = reply
                if reply[2]:  # connection closes before the promised length
                    self.assertIsNone(up.fetch_latest("1.0.0"))
                    continue
                with self.assertRaises(up.UpdateError):
                    up.fetch_latest("1.0.0")

    def test_offline(self):
        with mock.patch.object(up, "LATEST_RELEASE_URL", "http://127.0.0.1:9/"), \
                self.assertRaisesRegex(up.UpdateError, "internet"):
            up.fetch_latest("1.0.0")

    def test_insecure_redirect_is_refused(self):
        FakeGitHub.routes["/latest"] = (302, b"", {"Location": self.base + "/dl/WalkGuard-Setup.exe"})
        with self.assertRaisesRegex(up.UpdateError, "insecure"):
            up.fetch_latest("1.0.0")


class TestDownload(UpdaterTestCase):
    def test_download_is_verified_and_reused(self):
        seen = []
        release = up.fetch_latest("1.0.0")
        path = up.download(release, self.folder, seen.append)
        self.assertEqual(path.read_bytes(), INSTALLER)
        self.assertEqual(seen[-1], 1.0)
        self.assertEqual([p.name for p in self.folder.iterdir()], [path.name])
        self.get()
        self.assertEqual(FakeGitHub.hits.count("/dl/WalkGuard-Setup.exe"), 1)
        path.write_bytes(b"damaged")
        self.assertEqual(self.get().read_bytes(), INSTALLER)

    def test_wrong_short_or_long_files_are_thrown_away(self):
        flipped = INSTALLER[:-1] + bytes([INSTALLER[-1] ^ 1])
        for name, body, headers in (("flipped", flipped, {}), ("long", INSTALLER + b"x", {}),
                                    ("short", INSTALLER[:1000], {}),
                                    ("cut off", INSTALLER[:1000], {"Content-Length": str(len(INSTALLER))})):
            with self.subTest(name):
                FakeGitHub.routes["/dl/WalkGuard-Setup.exe"] = (200, body, headers)
                with self.assertRaises(up.UpdateError):
                    self.get()
                self.assertNothingLeft()

    def test_dropped_connection_gives_a_readable_message(self):
        release = up.fetch_latest("1.0.0")
        for exc in (ConnectionResetError(10054, "x"), TimeoutError("x")):
            with self.subTest(exc=exc), mock.patch.object(up, "_open") as opened:
                opened.return_value.__enter__.return_value.read.side_effect = exc
                with self.assertRaisesRegex(up.UpdateError, "interrupted"):
                    up.download(release, self.folder, lambda _f: None)
                self.assertNothingLeft()

    def test_full_disk(self):
        with mock.patch.object(up.os, "replace", side_effect=OSError(28, "No space left")), \
                self.assertRaisesRegex(up.UpdateError, "No space"):
            self.get()
        self.assertNothingLeft()

    def test_cleanup_only_touches_installers(self):
        self.get()
        keep = self.folder / "install.log"
        keep.write_text("log")
        up.clean_downloads(self.folder)
        self.assertEqual(list(self.folder.iterdir()), [keep])
        up.clean_downloads(self.folder / "missing")


class TestInstall(UpdaterTestCase):
    def test_installer_changed_after_download_is_never_started(self):
        release = up.fetch_latest("1.0.0")
        path = self.get()
        path.write_bytes(b"MZ something else")
        with mock.patch.object(up.subprocess, "Popen") as popen, self.assertRaises(up.UpdateError):
            up.start_installer(path, release)
        popen.assert_not_called()
        self.assertFalse(path.exists())

    def test_installer_is_told_to_wait_and_how_to_recover(self):
        release = up.fetch_latest("1.0.0")
        path = self.get()
        log = path.with_name("install.log")
        log.write_text("from the last update")

        def slow_start(*_a, **_k):
            self.assertFalse(log.exists(), "an old log must not look like a started installer")
            threading.Timer(0.5, log.write_text, ("Log opened",)).start()
            return mock.Mock(poll=lambda: None)

        started = time.monotonic()
        with mock.patch.object(up.subprocess, "Popen", side_effect=slow_start) as popen, \
                mock.patch.dict(os.environ, {"_PYI_ARCHIVE_FILE": "x", "WALKGUARD_KEEP": "y"}):
            up.start_installer(path, release)
        self.assertGreater(time.monotonic() - started, 0.4)  # stays open while it is being scanned
        command, options = popen.call_args[0][0], popen.call_args[1]
        self.assertIn(f"/WAITPID={os.getpid()}", command)
        self.assertIn(f"/RESTARTEXE={sys.executable}", command)
        self.assertNotIn("_PYI_ARCHIVE_FILE", options["env"])
        self.assertEqual(options["env"]["WALKGUARD_KEEP"], "y")

    def test_installer_that_never_runs(self):
        release = up.fetch_latest("1.0.0")
        path = self.get()
        blocked, stuck = mock.Mock(poll=lambda: 1), mock.Mock(poll=lambda: None)
        with mock.patch.object(up, "INSTALLER_START_SECONDS", 0.1):
            for process, words in ((blocked, "antivirus"), (stuck, "didn't start")):
                with self.subTest(words), mock.patch.object(up.subprocess, "Popen", return_value=process), \
                        self.assertRaisesRegex(up.UpdateError, words):
                    up.start_installer(path, release)
        stuck.kill.assert_called_once()

    def test_state_machine(self):
        posted = threading.Semaphore(0)
        queue = []

        def post(fn):
            queue.append(fn)
            posted.release()

        def run_until(u, state):
            while u.state != state:
                self.assertTrue(posted.acquire(timeout=10), f"stuck in {u.state}")
                queue.pop(0)()

        u = up.Updater("1.0.0", self.folder, post, lambda: None)
        results = []
        self.assertFalse(u.download(lambda: None))
        self.assertFalse(u.install(results.append))
        self.assertTrue(u.check(results.append))
        self.assertFalse(u.check(results.append), "one check at a time")
        run_until(u, up.AVAILABLE)
        good, FakeGitHub.routes["/dl/WalkGuard-Setup.exe"] = (
            FakeGitHub.routes["/dl/WalkGuard-Setup.exe"], (200, b"junk", {}))
        u.download(lambda: results.append("ready"))
        self.assertEqual(u.state, up.DOWNLOADING)
        run_until(u, up.AVAILABLE)  # failed, and can be tried again
        self.assertTrue(u.error)
        FakeGitHub.routes["/dl/WalkGuard-Setup.exe"] = good
        u.download(lambda: results.append("ready"))
        run_until(u, up.READY)
        self.assertEqual((u.error, u.percent, results), ("", 100, [True, "ready"]))
        with mock.patch.object(up.subprocess, "Popen", side_effect=OSError("blocked")):
            self.assertTrue(u.install(results.append))
            run_until(u, up.AVAILABLE)
        self.assertFalse(results[-1])
        self.assertIn("blocked", u.error)
        FakeGitHub.routes["/latest"] = (500, b"", {})
        u.check(results.append, quiet=True)
        run_until(u, up.AVAILABLE)  # a failed background check keeps the known update, silently
        self.assertEqual((u.error, u.release.version, results[-1]), ("", "2.0.0", False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
