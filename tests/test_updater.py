"""
<summary>
Tests for the update rules (bakery_app.updaterules) and the Updater object
(bakery_app.updater), written from the specification alone.
</summary>
<remarks>
Everything is served from an http.server on 127.0.0.1 at a free port and handed
to Updater through its feed and trust arguments, so there is no internet. The
privileged step is replaced by an installer prefix that runs a stand-in apt-get
first on PATH as the ordinary user and records its arguments; the real pkexec
and apt-get are never run. Small real .deb files are built with dpkg-deb in
temporary folders. Results are awaited by running the Qt event loop against a
deadline so a hang fails instead of blocking. The data file is redirected
before the package is imported. Run with:
    python3 -m unittest discover -s tests -t .
</remarks>
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_SCRATCH = tempfile.mkdtemp(prefix="bakery-updater-tests-")
os.environ["BAKERY_FILE"] = os.path.join(_SCRATCH, "bakery.json")
os.environ["BAKERY_PASSWORDS_FILE"] = os.path.join(_SCRATCH, "config", "passwords.json")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from PyQt6.QtCore import QCoreApplication, QUrl  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from bakery_app import model, updaterules as ur  # noqa: E402
from bakery_app.model import LocalStore, Settings  # noqa: E402
from bakery_app.updater import Updater  # noqa: E402

_APP = QApplication.instance() or QApplication([])
P = ur.TRUSTED_PREFIX


def u(text: str) -> QUrl:
    """<summary>Shorthand for building a QUrl from text.</summary>
    <param name="text">The URL text.</param>
    <returns>The parsed QUrl.</returns>"""
    return QUrl(text)


class ParseVersionTests(unittest.TestCase):
    """<summary>parse_version, version_text, deb_name and should_offer.</summary>"""

    def test_plain_versions(self):
        """<summary>Three numbers parse, with one optional v or V and white space ignored.</summary>"""
        self.assertEqual(ur.parse_version("1.0.3"), (1, 0, 3))
        self.assertEqual(ur.parse_version("v1.0.3"), (1, 0, 3))
        self.assertEqual(ur.parse_version("V1.0.3"), (1, 0, 3))
        self.assertEqual(ur.parse_version("  1.2.3\n"), (1, 2, 3))
        self.assertEqual(ur.parse_version("99999.0.12345"), (99999, 0, 12345))

    def test_rejected_versions(self):
        """<summary>Anything else is None.</summary>"""
        for bad in ("dev", "1.0", "1.0.3-rc1", "1.0.3.400", "vv1.0.3", "100000.0.0", "1.0.",
                    "", "1..3", "-1.0.3", "1.0.3 beta", "١.0.3", "1.0.٣", "v 1.0.3"):
            with self.subTest(text=bad):
                self.assertIsNone(ur.parse_version(bad))

    def test_version_text_and_deb_name(self):
        """<summary>Formatting helpers.</summary>"""
        self.assertEqual(ur.version_text((1, 0, 3)), "1.0.3")
        self.assertEqual(ur.deb_name((1, 0, 10)), "bakery_1.0.10_all.deb")

    def test_constants(self):
        """<summary>The published constants.</summary>"""
        self.assertEqual(ur.TRUSTED_PREFIX, "https://github.com/Sigma-Group-CI/Bakery")
        self.assertEqual(ur.FEED_URL,
                         "https://api.github.com/repos/Sigma-Group-CI/Bakery/releases/latest")
        self.assertEqual(ur.SUMS_NAME, "SHA256SUMS")
        self.assertEqual(ur.PACKAGE_DIR, "/usr/lib/bakery/bakery_app")

    def test_should_offer(self):
        """<summary>Strictly newer, numeric, and not the skipped one.</summary>"""
        self.assertTrue(ur.should_offer("1.0.9", "1.0.10"))
        self.assertFalse(ur.should_offer("1.0.10", "1.0.9"))
        self.assertFalse(ur.should_offer("1.0.9", "1.0.9"))
        self.assertFalse(ur.should_offer("1.0.9", "1.0.10", "1.0.10"))
        self.assertTrue(ur.should_offer("1.0.9", "1.0.11", "1.0.10"))
        self.assertTrue(ur.should_offer("1.0.9", "v1.0.10", "1.0.9"))

    def test_should_offer_unreadable(self):
        """<summary>An unreadable current or latest version is never offered.</summary>"""
        self.assertFalse(ur.should_offer("dev", "1.0.10"))
        self.assertFalse(ur.should_offer("1.0.9", "latest"))
        self.assertFalse(ur.should_offer("", ""))


class IsUnderTests(unittest.TestCase):
    """<summary>is_under accepts only plain paths below the prefix.</summary>"""

    def test_accepts(self):
        """<summary>Prefix, slash and something more.</summary>"""
        self.assertTrue(ur.is_under(u(P + "/releases/tag/v1.0.1"), P))
        self.assertTrue(ur.is_under(u(P + "/x"), P))

    def test_rejects(self):
        """<summary>The prefix itself, siblings, other hosts, schemes and sneaky parts.</summary>"""
        bad = [
            P, P + "/", P + "-other/x", P + "other/x",
            "http://github.com/Sigma-Group-CI/Bakery/x",
            "https://example.org/Sigma-Group-CI/Bakery/x",
            "https://user@github.com/Sigma-Group-CI/Bakery/x",
            "https://user:pw@github.com/Sigma-Group-CI/Bakery/x",
            P + "/x?q=1", P + "/x#frag", P + "/../Other/x", P + "/a/../x",
            P + "/%2e%2e/x", P + "/%2E%2E/x", P + "/a/%2e%2e/x", P + "/.%2e/x",
        ]
        for url in bad:
            with self.subTest(url=url):
                self.assertFalse(ur.is_under(u(url), P))

    def test_local_prefix(self):
        """<summary>The same rules hold for a loopback prefix.</summary>"""
        prefix = "http://127.0.0.1:8123/Bakery"
        self.assertTrue(ur.is_under(u(prefix + "/releases/a"), prefix))
        self.assertFalse(ur.is_under(u("http://127.0.0.1:8124/Bakery/releases/a"), prefix))
        self.assertFalse(ur.is_under(u("http://127.0.0.1:8123/Bakery-other/a"), prefix))


class RedirectAllowedTests(unittest.TestCase):
    """<summary>redirect_allowed lists the hosts a download may hop to.</summary>"""

    def test_allowed_hosts(self):
        """<summary>The fixed GitHub hosts over https, with queries allowed.</summary>"""
        for host in ("github.com", "api.github.com", "objects.githubusercontent.com",
                     "release-assets.githubusercontent.com"):
            with self.subTest(host=host):
                self.assertTrue(ur.redirect_allowed(u(f"https://{host}/a/b?token=1"), P))

    def test_refused(self):
        """<summary>Other hosts, schemes, ports and user names.</summary>"""
        for url in ("http://github.com/a", "https://example.org/a", "https://github.com:8443/a",
                    "https://user@github.com/a", "https://evilgithub.com/a",
                    "https://github.com.example.org/a", "ftp://github.com/a",
                    "https://raw.githubusercontent.com/a"):
            with self.subTest(url=url):
                self.assertFalse(ur.redirect_allowed(u(url), P))

    def test_trust_scheme_host_port(self):
        """<summary>The trust prefix's own scheme, host and port are allowed, nothing else.</summary>"""
        trust = "http://127.0.0.1:8123/Bakery"
        self.assertTrue(ur.redirect_allowed(u("http://127.0.0.1:8123/anything"), trust))
        self.assertFalse(ur.redirect_allowed(u("http://127.0.0.1:8124/anything"), trust))
        self.assertFalse(ur.redirect_allowed(u("https://127.0.0.1:8123/anything"), trust))
        self.assertFalse(ur.redirect_allowed(u("http://127.0.0.2:8123/anything"), trust))
        self.assertFalse(ur.redirect_allowed(u("http://user@127.0.0.1:8123/anything"), trust))


def release_body(tag="v1.0.5", assets=None, prefix=P, **over) -> bytes:
    """<summary>Build a latest release JSON document.</summary>
    <param name="tag">The tag_name.</param>
    <param name="assets">Asset dicts, or None for the .deb and SHA256SUMS of the tag.</param>
    <param name="prefix">The trusted prefix the URLs sit under.</param>
    <param name="over">Top level fields to override.</param>
    <returns>The encoded body.</returns>"""
    if assets is None:
        base = f"{prefix}/releases/download/{tag}"
        ver = tag.lstrip("vV")
        assets = [{"name": f"bakery_{ver}_all.deb", "browser_download_url": f"{base}/bakery_{ver}_all.deb"},
                  {"name": "SHA256SUMS", "browser_download_url": f"{base}/SHA256SUMS"}]
    doc = {"tag_name": tag, "html_url": f"{prefix}/releases/tag/{tag}", "draft": False,
           "prerelease": False, "assets": assets}
    doc.update(over)
    return json.dumps(doc).encode()


class ParseReleaseTests(unittest.TestCase):
    """<summary>parse_release and parse_sums.</summary>"""

    def test_good_release(self):
        """<summary>A normal release parses and is installable.</summary>"""
        rel = ur.parse_release(release_body())
        self.assertIsNotNone(rel)
        self.assertEqual(rel.version, (1, 0, 5))
        self.assertTrue(ur.is_under(rel.page, P + "/releases"))
        self.assertEqual(set(rel.files), {"bakery_1.0.5_all.deb", "SHA256SUMS"})
        self.assertIsInstance(rel.files["SHA256SUMS"], QUrl)
        self.assertTrue(rel.installable())

    def test_not_installable_without_sums_or_deb(self):
        """<summary>installable needs both the .deb and SHA256SUMS.</summary>"""
        base = f"{P}/releases/download/v1.0.5"
        only_deb = [{"name": "bakery_1.0.5_all.deb", "browser_download_url": base + "/bakery_1.0.5_all.deb"}]
        only_sums = [{"name": "SHA256SUMS", "browser_download_url": base + "/SHA256SUMS"}]
        wrong = [{"name": "bakery_1.0.4_all.deb", "browser_download_url": base + "/bakery_1.0.4_all.deb"},
                 only_sums[0]]
        for assets in (only_deb, only_sums, wrong, []):
            rel = ur.parse_release(release_body(assets=assets))
            self.assertIsNotNone(rel)
            self.assertFalse(rel.installable())

    def test_none_cases(self):
        """<summary>Non objects, drafts, pre-releases, bad tags and foreign pages give None.</summary>"""
        bodies = [b"", b"not json", b"[]", b"null", b"3", b'"x"', b"\xff\xfe\x00",
                  release_body(draft=True), release_body(prerelease=True),
                  release_body(tag="nightly"), release_body(tag="v1.0"),
                  release_body(html_url="https://example.org/Sigma-Group-CI/Bakery/releases/tag/v1.0.5"),
                  release_body(html_url=P + "/issues/1"),
                  release_body(html_url=P + "-other/releases/tag/v1.0.5"),
                  release_body(tag_name=5), release_body(html_url=None)]
        for body in bodies:
            with self.subTest(body=body[:40]):
                self.assertIsNone(ur.parse_release(body))

    def test_assets_filtered(self):
        """<summary>Foreign, oddly named or wrongly typed assets are left out.</summary>"""
        base = f"{P}/releases/download/v1.0.5"
        assets = [
            {"name": "SHA256SUMS", "browser_download_url": base + "/SHA256SUMS"},
            {"name": "bakery_1.0.5_all.deb", "browser_download_url": "https://example.org/x.deb"},
            {"name": "a/b", "browser_download_url": base + "/a/b"},
            {"name": "up/../x", "browser_download_url": base + "/x"},
            {"name": 5, "browser_download_url": base + "/five"},
            {"name": "num", "browser_download_url": 5},
            {"name": "q", "browser_download_url": base + "/q?x=1"},
            {"name": "outside", "browser_download_url": P + "/releases/other/outside"},
            "junk", None, 3, [],
        ]
        rel = ur.parse_release(release_body(assets=assets))
        self.assertIsNotNone(rel)
        self.assertEqual(set(rel.files), {"SHA256SUMS"})
        self.assertFalse(rel.installable())

    def test_assets_wrong_type(self):
        """<summary>A non list assets field does not raise.</summary>"""
        for assets in ("x", 3, {"a": 1}, None):
            doc = json.loads(release_body())
            doc["assets"] = assets
            rel = ur.parse_release(json.dumps(doc).encode())
            if rel is not None:
                self.assertEqual(rel.files, {})

    def test_custom_prefix(self):
        """<summary>The prefix argument replaces the trusted one.</summary>"""
        prefix = "http://127.0.0.1:9/Bakery"
        rel = ur.parse_release(release_body(prefix=prefix), prefix)
        self.assertIsNotNone(rel)
        self.assertTrue(rel.installable())
        self.assertIsNone(ur.parse_release(release_body(prefix=prefix)))

    def test_hostile_input_never_raises(self):
        """<summary>Deeply nested, huge and odd documents give None or a release, never an error.</summary>"""
        hostile = [b"[" * 100000, b"{" * 100000, b"{" + b'"a":' * 5000 + b"1}",
                   json.dumps({"tag_name": "v1.0.5" * 10000}).encode(),
                   json.dumps({"tag_name": "v1.0.5", "html_url": "http://[::1", "assets": [{"name": "x"}]}).encode(),
                   b"\x00" * 1000, json.dumps({"assets": [[]] * 1000}).encode()]
        for body in hostile:
            ur.parse_release(body)

    def test_parse_sums(self):
        """<summary>Both separators, lower casing, and skipping of other lines.</summary>"""
        h1, h2, h3 = "a" * 64, "B" * 64, "c" * 64
        body = (f"{h1}  one.deb\n{h2} *two.deb\nnot a line\n{'z' * 64}  bad\n{h3[:-1]}  short\n\n"
                f"{h3}  three.txt\n").encode()
        sums = ur.parse_sums(body)
        self.assertEqual(sums, {"one.deb": h1, "two.deb": h2.lower(), "three.txt": h3})
        self.assertEqual(ur.parse_sums(b""), {})
        self.assertEqual(ur.parse_sums(b"\xff\xfe junk"), {})


class UpdaterSettingsTests(unittest.TestCase):
    """<summary>The two new settings fields and their persistence.</summary>"""

    def test_defaults(self):
        """<summary>Checking is on and nothing is skipped by default.</summary>"""
        s = Settings()
        self.assertTrue(s.check_updates)
        self.assertEqual(s.skipped_update, "")

    def test_wrong_types_fall_back(self):
        """<summary>Wrong typed values in the file give the defaults.</summary>"""
        for data in ({"check_updates": "no", "skipped_update": 5},
                     {"check_updates": 0, "skipped_update": ["1.0.5"]},
                     {"check_updates": None, "skipped_update": None}):
            with self.subTest(data=data):
                s = Settings.from_dict(data)
                self.assertTrue(s.check_updates)
                self.assertEqual(s.skipped_update, "")

    def test_unreadable_skipped_version_reset(self):
        """<summary>A skipped_update that is not a version becomes empty.</summary>"""
        for text in ("dev", "1.0", "garbage", "1.0.3-rc1"):
            self.assertEqual(Settings.from_dict({"skipped_update": text}).skipped_update, "")
        self.assertEqual(Settings.from_dict({"skipped_update": "1.0.5"}).skipped_update, "1.0.5")

    def test_round_trip_through_file(self):
        """<summary>Both fields survive save and load.</summary>"""
        with tempfile.TemporaryDirectory(prefix="bakery-upd-store-") as tmp:
            path = pathlib.Path(tmp) / "bakery.json"
            store = LocalStore(path)
            store.settings.check_updates = False
            store.settings.skipped_update = "2.3.4"
            store.save()
            again = LocalStore(path)
            again.load()
            self.assertFalse(again.settings.check_updates)
            self.assertEqual(again.settings.skipped_update, "2.3.4")
            doc = json.loads(path.read_text())
            self.assertIn("check_updates", doc["settings"])
            self.assertIn("skipped_update", doc["settings"])


class FakeGitHub:
    """<summary>A loopback HTTP server with routes that tests can change.</summary>
    <remarks>Routes map a path to (status, body, headers). Every request is recorded
    as (path, user agent). It runs on a daemon thread and is shut down by close.</remarks>"""

    def __init__(self):
        """<summary>Start serving on a free port of 127.0.0.1.</summary>"""
        self.routes: dict = {}
        self.requests: list[tuple[str, str]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            """<summary>Serve from the routes table.</summary>"""

            def do_GET(self):
                """<summary>Answer a GET from the routes table, 404 when unknown.</summary>"""
                outer.requests.append((self.path, self.headers.get("User-Agent", "")))
                status, body, headers = outer.routes.get(self.path, (404, b"no", {}))
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *args):
                """<summary>Keep the test output quiet.</summary>"""

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.trust = f"{self.base}/Bakery"
        self.feed = f"{self.base}/feed"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        """<summary>Stop the server and release the port.</summary>"""
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def asset(self, name: str) -> str:
        """<summary>The path of a release asset for the default tag naming.</summary>
        <param name="name">The asset name.</param>
        <returns>The path part served for it.</returns>"""
        return f"/Bakery/releases/download/dl/{name}"

    def publish(self, tag="v1.0.5", assets=True, **over):
        """<summary>Serve a release document on the feed path.</summary>
        <param name="tag">The tag.</param>
        <param name="assets">True for the .deb and SHA256SUMS under this server.</param>
        <param name="over">Top level overrides.</param>"""
        ver = tag.lstrip("vV")
        listing = None
        if assets:
            listing = [{"name": f"bakery_{ver}_all.deb",
                        "browser_download_url": self.trust + "/releases/download/dl/" + f"bakery_{ver}_all.deb"},
                       {"name": "SHA256SUMS",
                        "browser_download_url": self.trust + "/releases/download/dl/SHA256SUMS"}]
        else:
            listing = []
        body = release_body(tag, listing, prefix=self.trust, **over)
        self.routes["/feed"] = (200, body, {"Content-Type": "application/json"})


def make_deb(folder: pathlib.Path, package="bakery", version="1.0.5", arch="all") -> pathlib.Path:
    """<summary>Build a tiny real .deb with dpkg-deb.</summary>
    <param name="folder">A temporary folder to work in.</param>
    <param name="package">The Package field.</param>
    <param name="version">The Version field.</param>
    <param name="arch">The Architecture field.</param>
    <returns>The path of the .deb.</returns>"""
    root = folder / f"root-{package}-{version}-{arch}"
    (root / "DEBIAN").mkdir(parents=True, exist_ok=True)
    (root / "usr" / "share" / package).mkdir(parents=True, exist_ok=True)
    (root / "usr" / "share" / package / "f.txt").write_text("hello\n")
    (root / "DEBIAN" / "control").write_text(
        f"Package: {package}\nVersion: {version}\nArchitecture: {arch}\n"
        "Maintainer: Tester <tester@example.org>\nDescription: test package\n")
    deb = folder / f"{package}_{version}_{arch}.deb"
    subprocess.run(["dpkg-deb", "--root-owner-group", "-b", str(root), str(deb)], check=True,
                   capture_output=True)
    return deb


def wait_for(condition, timeout=20.0) -> bool:
    """<summary>Run the Qt event loop until the condition holds or the deadline passes.</summary>
    <param name="condition">A callable returning true when done.</param>
    <param name="timeout">Seconds to wait.</param>
    <returns>True if the condition was met in time.</returns>"""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QCoreApplication.processEvents()
        if condition():
            return True
        time.sleep(0.005)
    QCoreApplication.processEvents()
    return bool(condition())


def settle(seconds=0.4):
    """<summary>Run the event loop for a short fixed time, to prove something does not happen.</summary>
    <param name="seconds">How long to run.</param>"""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        QCoreApplication.processEvents()
        time.sleep(0.005)


class UpdaterCase(unittest.TestCase):
    """<summary>Base class: a fake server, a store, stand-in tools and an Updater factory.</summary>"""

    def setUp(self):
        """<summary>Create the server, temporary folders and the stand-in apt-get.</summary>"""
        self.tmp = tempfile.TemporaryDirectory(prefix="bakery-updater-")
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        self.gh = FakeGitHub()
        self.addCleanup(self.gh.close)
        self.store_path = self.dir / "data" / "bakery.json"
        self.store = LocalStore(self.store_path)
        self.stubs = self.dir / "stubs"
        self.stubs.mkdir()
        self.apt_log = self.dir / "apt.log"
        self.apt_code = self.dir / "apt.code"
        self.apt_sleep = self.dir / "apt.sleep"
        apt = self.stubs / "apt-get"
        apt.write_text(
            "#!/bin/sh\n"
            f'echo "$@" >> "{self.apt_log}"\n'
            f'if [ -f "{self.apt_sleep}" ]; then sleep "$(cat "{self.apt_sleep}")"; fi\n'
            f'if [ -f "{self.apt_code}" ]; then exit "$(cat "{self.apt_code}")"; fi\n'
            "exit 0\n")
        os.chmod(apt, 0o755)
        self.installer = ["/usr/bin/env", f"PATH={self.stubs}:/usr/bin:/bin"]
        self.updaters: list[Updater] = []
        self.addCleanup(self.dispose)

    def dispose(self):
        """<summary>Stop timers and schedule the Updaters for deletion.</summary>"""
        for up in self.updaters:
            up.timer.stop()
            up.deleteLater()
        settle(0.05)

    def make(self, version="1.0.0", **kw) -> Updater:
        """<summary>Create an Updater wired to the fake server.</summary>
        <param name="version">The running version.</param>
        <param name="kw">Overrides for the keyword arguments.</param>
        <returns>The Updater.</returns>"""
        args = dict(version=version, feed=self.gh.feed, trust=self.gh.trust, packaged=True,
                    installer=self.installer)
        args.update(kw)
        up = Updater(self.store, **args)
        self.updaters.append(up)
        return up

    def collect(self, up: Updater, name: str) -> list:
        """<summary>Record every emission of a signal.</summary>
        <param name="up">The updater.</param>
        <param name="name">Signal name.</param>
        <returns>A list that grows with each emission.</returns>"""
        seen: list = []
        getattr(up, name).connect(lambda *a: seen.append(a))
        return seen

    def run_check(self, up: Updater, manual=True):
        """<summary>Call check and wait for it to finish.</summary>
        <param name="up">The updater.</param>
        <param name="manual">The manual flag.</param>"""
        up.check(manual=manual)
        self.assertTrue(wait_for(lambda: up.state not in ("checking",)), "check did not finish")

    def serve_package(self, version="1.0.5", sums="good", deb=None):
        """<summary>Publish a release and serve its SHA256SUMS and .deb.</summary>
        <param name="version">The release version.</param>
        <param name="sums">good, wrong, missing or none (404).</param>
        <param name="deb">A pre-built .deb, or None to build a genuine one.</param>
        <returns>The .deb bytes served.</returns>"""
        self.gh.publish("v" + version)
        path = deb or make_deb(self.dir, version=version)
        body = path.read_bytes()
        name = f"bakery_{version}_all.deb"
        self.gh.routes[self.gh.asset(name)] = (200, body, {})
        digest = hashlib.sha256(body).hexdigest()
        if sums == "good":
            text = f"{digest}  {name}\n"
        elif sums == "wrong":
            text = f"{'0' * 64}  {name}\n"
        elif sums == "missing":
            text = f"{digest}  other.deb\n"
        else:
            text = None
        if text is not None:
            self.gh.routes[self.gh.asset("SHA256SUMS")] = (200, text.encode(), {})
        return body

    def apt_calls(self) -> list[str]:
        """<summary>The recorded apt-get argument lines.</summary>
        <returns>One string per call.</returns>"""
        return self.apt_log.read_text().splitlines() if self.apt_log.exists() else []

    def offer(self, up: Updater):
        """<summary>Run a manual check and assert an offer resulted.</summary>
        <param name="up">The updater.</param>"""
        self.run_check(up, True)
        self.assertEqual(up.state, "available", up.message)

    def install_and_wait(self, up: Updater):
        """<summary>Call install and wait until it leaves the working states.</summary>
        <param name="up">The updater.</param>"""
        up.install()
        self.assertTrue(wait_for(lambda: up.state in ("installed", "failed")), f"stuck in {up.state}")


class CheckTests(UpdaterCase):
    """<summary>Looking for a release.</summary>"""

    def test_newer_release_is_available(self):
        """<summary>A newer release gives state available and a release object.</summary>"""
        self.gh.publish("v1.0.5")
        up = self.make("1.0.0")
        self.assertEqual(up.state, "idle")
        self.offer(up)
        self.assertEqual(up.release.version, (1, 0, 5))
        self.assertTrue(up.on_offer)

    def test_sends_user_agent(self):
        """<summary>The request carries User-Agent Bakery/version.</summary>"""
        self.gh.publish("v1.0.5")
        up = self.make("1.0.0")
        self.run_check(up)
        self.assertTrue(self.gh.requests)
        path, agent = self.gh.requests[0]
        self.assertEqual(path, "/feed")
        self.assertEqual(agent, "Bakery/1.0.0")

    def test_same_or_older_is_up_to_date(self):
        """<summary>Not newer means upToDate.</summary>"""
        self.gh.publish("v1.0.5")
        for running in ("1.0.5", "1.0.6", "2.0.0"):
            up = self.make(running)
            self.run_check(up)
            self.assertEqual(up.state, "upToDate", running)
            self.assertFalse(up.on_offer)

    def test_numeric_comparison(self):
        """<summary>1.0.10 is newer than 1.0.9.</summary>"""
        self.gh.publish("v1.0.10")
        up = self.make("1.0.9")
        self.offer(up)

    def test_announced_only_when_not_manual(self):
        """<summary>Manual checks do not announce.</summary>"""
        self.gh.publish("v1.0.5")
        up = self.make("1.0.0")
        heard = self.collect(up, "announced")
        self.run_check(up, True)
        self.assertEqual(heard, [])

    def test_announced_once_per_version_per_run(self):
        """<summary>An automatic check announces the version once, with its text.</summary>"""
        self.gh.publish("v1.0.5")
        up = self.make("1.0.0")
        heard = self.collect(up, "announced")
        self.run_check(up, False)
        self.run_check(up, False)
        self.assertEqual(heard, [("1.0.5",)])
        self.gh.publish("v1.0.6")
        self.run_check(up, False)
        self.assertEqual(heard, [("1.0.5",), ("1.0.6",)])

    def test_changed_is_emitted(self):
        """<summary>changed fires when the state moves.</summary>"""
        self.gh.publish("v1.0.5")
        up = self.make("1.0.0")
        heard = self.collect(up, "changed")
        self.run_check(up)
        self.assertTrue(heard)

    def test_skipped_version_hidden_from_automatic_check(self):
        """<summary>A skipped version is not offered automatically but is offered manually.</summary>"""
        self.gh.publish("v1.0.5")
        self.store.settings.skipped_update = "1.0.5"
        up = self.make("1.0.0")
        heard = self.collect(up, "announced")
        self.run_check(up, False)
        self.assertEqual(up.state, "upToDate")
        self.assertEqual(heard, [])
        self.run_check(up, True)
        self.assertEqual(up.state, "available")

    def test_version_newer_than_skipped_is_offered(self):
        """<summary>Skipping 1.0.5 does not hide 1.0.6.</summary>"""
        self.gh.publish("v1.0.6")
        self.store.settings.skipped_update = "1.0.5"
        up = self.make("1.0.0")
        self.run_check(up, False)
        self.assertEqual(up.state, "available")

    def test_failed_looks_give_idle_with_message(self):
        """<summary>404, 500, junk and oversize bodies give idle and a reason.</summary>"""
        cases = {
            "404": (404, b"no", {}),
            "500": (500, b"boom", {}),
            "junk": (200, b"<html>not json</html>", {}),
            "draft": (200, release_body(prefix=self.gh.trust, draft=True), {}),
            "huge": (200, release_body(prefix=self.gh.trust) + b" " * (1024 * 1024 + 10), {}),
        }
        for label, route in cases.items():
            with self.subTest(case=label):
                self.gh.routes["/feed"] = route
                up = self.make("1.0.0")
                self.run_check(up)
                self.assertEqual(up.state, "idle")
                self.assertTrue(up.message.strip())
                self.assertFalse(up.on_offer)

    def test_connection_refused_gives_idle(self):
        """<summary>A feed nobody listens on fails softly.</summary>"""
        dead = FakeGitHub()
        url = dead.feed
        dead.close()
        up = self.make("1.0.0", feed=url)
        self.run_check(up)
        self.assertEqual(up.state, "idle")
        self.assertTrue(up.message.strip())

    def test_failed_look_keeps_standing_offer(self):
        """<summary>A later failed look does not withdraw an offer.</summary>"""
        self.gh.publish("v1.0.5")
        up = self.make("1.0.0")
        self.offer(up)
        self.gh.routes["/feed"] = (500, b"boom", {})
        self.run_check(up)
        self.assertEqual(up.state, "available")
        self.assertTrue(up.on_offer)
        self.assertEqual(up.release.version, (1, 0, 5))

    def test_check_does_nothing_once_installed(self):
        """<summary>After a successful install, check sends no request.</summary>"""
        self.serve_package()
        up = self.make("1.0.0")
        self.offer(up)
        self.install_and_wait(up)
        self.assertEqual(up.state, "installed")
        before = len(self.gh.requests)
        up.check(manual=True)
        settle()
        self.assertEqual(len(self.gh.requests), before)
        self.assertEqual(up.state, "installed")


class TimerAndSkipTests(UpdaterCase):
    """<summary>start, set_daily and skip.</summary>"""

    def test_start_runs_timer_without_checking(self):
        """<summary>start begins the daily timer and makes no request.</summary>"""
        self.gh.publish("v1.0.5")
        up = self.make("1.0.0")
        self.assertTrue(up.daily)
        up.start()
        self.assertTrue(up.timer.isActive())
        settle()
        self.assertEqual(self.gh.requests, [])
        self.assertEqual(up.state, "idle")

    def test_start_does_nothing_when_daily_off(self):
        """<summary>With checking off in the settings start leaves the timer stopped.</summary>"""
        self.store.settings.check_updates = False
        up = self.make("1.0.0")
        self.assertFalse(up.daily)
        up.start()
        self.assertFalse(up.timer.isActive())

    def test_set_daily_remembers_and_controls_timer(self):
        """<summary>Off stops the timer and saves, on starts it and saves.</summary>"""
        up = self.make("1.0.0")
        up.start()
        up.set_daily(False)
        self.assertFalse(up.daily)
        self.assertFalse(up.timer.isActive())
        saved = LocalStore(self.store_path)
        saved.load()
        self.assertFalse(saved.settings.check_updates)
        up.set_daily(True)
        self.assertTrue(up.daily)
        self.assertTrue(up.timer.isActive())
        saved.load()
        self.assertTrue(saved.settings.check_updates)

    def test_skip_stores_and_clears_offer(self):
        """<summary>skip saves the version, goes to upToDate and withdraws the offer.</summary>"""
        self.gh.publish("v1.0.5")
        up = self.make("1.0.0")
        self.offer(up)
        up.skip()
        self.assertEqual(up.state, "upToDate")
        self.assertFalse(up.on_offer)
        self.assertEqual(self.store.settings.skipped_update, "1.0.5")
        saved = LocalStore(self.store_path)
        saved.load()
        self.assertEqual(saved.settings.skipped_update, "1.0.5")


class InstallTests(UpdaterCase):
    """<summary>Downloading, verifying and installing.</summary>"""

    def test_not_packaged_cannot_install(self):
        """<summary>A source checkout still offers, but cannot install and install does nothing.</summary>"""
        self.serve_package()
        up = self.make("1.0.0", packaged=False)
        self.offer(up)
        self.assertFalse(up.can_install)
        seen = len(self.gh.requests)
        up.install()
        settle()
        self.assertEqual(up.state, "available")
        self.assertEqual(len(self.gh.requests), seen)
        self.assertEqual(self.apt_calls(), [])

    def test_packaged_default_is_false_in_checkout(self):
        """<summary>packaged=None works it out, and a source checkout is not packaged.</summary>"""
        self.serve_package()
        up = self.make("1.0.0", packaged=None)
        self.offer(up)
        self.assertFalse(up.can_install)

    def test_can_install_when_packaged_and_installable(self):
        """<summary>Packaged, on offer and installable with tools present.</summary>"""
        self.serve_package()
        up = self.make("1.0.0")
        self.assertFalse(up.can_install, "nothing is on offer yet")
        self.offer(up)
        self.assertTrue(up.can_install)

    def test_release_without_assets_cannot_install(self):
        """<summary>No .deb and checksum files means no install.</summary>"""
        self.gh.publish("v1.0.5", assets=False)
        up = self.make("1.0.0")
        self.offer(up)
        self.assertFalse(up.can_install)

    def test_successful_install(self):
        """<summary>A good package ends installed, with apt-get run once with --no-remove.</summary>"""
        self.serve_package()
        up = self.make("1.0.0")
        restarts = self.collect(up, "restart_needed")
        self.offer(up)
        self.install_and_wait(up)
        self.assertEqual(up.state, "installed", up.message)
        settle(0.2)
        self.assertEqual(len(restarts), 1)
        calls = self.apt_calls()
        self.assertEqual(len(calls), 1)
        self.assertIn("install", calls[0].split())
        self.assertIn("--no-remove", calls[0].split())
        self.assertIn(".deb", calls[0])

    def test_downloads_sums_before_package(self):
        """<summary>SHA256SUMS is requested before the .deb.</summary>"""
        self.serve_package()
        up = self.make("1.0.0")
        self.offer(up)
        self.install_and_wait(up)
        paths = [p for p, _ in self.gh.requests]
        self.assertLess(paths.index(self.gh.asset("SHA256SUMS")),
                        paths.index(self.gh.asset("bakery_1.0.5_all.deb")))

    def assert_refused(self, up: Updater):
        """<summary>Assert a failed state, no apt-get call and no restart signal.</summary>
        <param name="up">The updater.</param>"""
        self.assertEqual(up.state, "failed")
        self.assertTrue(up.message.strip())
        self.assertEqual(self.apt_calls(), [])

    def test_wrong_checksum_fails(self):
        """<summary>A mismatched checksum fails and apt-get never runs.</summary>"""
        self.serve_package(sums="wrong")
        up = self.make("1.0.0")
        restarts = self.collect(up, "restart_needed")
        self.offer(up)
        self.install_and_wait(up)
        self.assert_refused(up)
        self.assertEqual(restarts, [])

    def test_missing_checksum_entry_fails(self):
        """<summary>A SHA256SUMS without the package fails.</summary>"""
        self.serve_package(sums="missing")
        up = self.make("1.0.0")
        self.offer(up)
        self.install_and_wait(up)
        self.assert_refused(up)

    def test_unavailable_checksum_file_fails(self):
        """<summary>A 404 for SHA256SUMS fails.</summary>"""
        self.serve_package(sums="none")
        up = self.make("1.0.0")
        self.offer(up)
        self.install_and_wait(up)
        self.assert_refused(up)

    def test_failed_package_download_fails(self):
        """<summary>A 500 on the .deb fails.</summary>"""
        self.serve_package()
        self.gh.routes[self.gh.asset("bakery_1.0.5_all.deb")] = (500, b"boom", {})
        up = self.make("1.0.0")
        self.offer(up)
        self.install_and_wait(up)
        self.assert_refused(up)

    def test_redirect_to_other_host_fails(self):
        """<summary>A redirect to a host that is not allowed fails.</summary>"""
        self.serve_package()
        self.gh.routes[self.gh.asset("bakery_1.0.5_all.deb")] = (
            302, b"", {"Location": "https://example.invalid/bakery_1.0.5_all.deb"})
        up = self.make("1.0.0")
        self.offer(up)
        self.install_and_wait(up)
        self.assert_refused(up)

    def test_redirect_within_trust_succeeds(self):
        """<summary>A redirect to the trusted scheme, host and port is followed.</summary>"""
        body = self.serve_package()
        self.gh.routes[self.gh.asset("bakery_1.0.5_all.deb")] = (
            302, b"", {"Location": self.gh.base + "/moved/pkg.deb"})
        self.gh.routes["/moved/pkg.deb"] = (200, body, {})
        up = self.make("1.0.0")
        self.offer(up)
        self.install_and_wait(up)
        self.assertEqual(up.state, "installed", up.message)

    def test_other_package_with_good_checksum_fails(self):
        """<summary>A .deb for another package is refused by the root script.</summary>"""
        other = make_deb(self.dir, package="notbakery", version="1.0.5")
        self.serve_package(deb=other)
        up = self.make("1.0.0")
        self.offer(up)
        self.install_and_wait(up)
        self.assert_refused(up)

    def test_other_version_with_good_checksum_fails(self):
        """<summary>A .deb of a different version is refused.</summary>"""
        other = make_deb(self.dir, version="1.0.4")
        self.serve_package(deb=other)
        up = self.make("1.0.0")
        self.offer(up)
        self.install_and_wait(up)
        self.assert_refused(up)

    def test_other_architecture_with_good_checksum_fails(self):
        """<summary>A .deb that is not Architecture all is refused.</summary>"""
        other = make_deb(self.dir, version="1.0.5", arch="amd64")
        self.serve_package(deb=other)
        up = self.make("1.0.0")
        self.offer(up)
        self.install_and_wait(up)
        self.assert_refused(up)

    def test_apt_failure_fails_without_restart(self):
        """<summary>A failing apt-get gives failed and no restart_needed.</summary>"""
        self.serve_package()
        self.apt_code.write_text("100")
        up = self.make("1.0.0")
        restarts = self.collect(up, "restart_needed")
        self.offer(up)
        self.install_and_wait(up)
        self.assertEqual(up.state, "failed")
        self.assertEqual(len(self.apt_calls()), 1)
        settle(0.2)
        self.assertEqual(restarts, [])

    def test_no_password_given_fails(self):
        """<summary>Installer exit codes 126 and 127 give failed and no restart_needed.</summary>"""
        for code in (126, 127):
            with self.subTest(code=code):
                self.serve_package()
                up = self.make("1.0.0", installer=["/bin/sh", "-c", f"exit {code}", "sh"])
                restarts = self.collect(up, "restart_needed")
                self.offer(up)
                self.install_and_wait(up)
                self.assertEqual(up.state, "failed")
                self.assertTrue(up.message.strip())
                settle(0.1)
                self.assertEqual(restarts, [])
        self.assertEqual(self.apt_calls(), [])

    def test_retry_after_failure(self):
        """<summary>After failed, install can be tried again.</summary>"""
        self.serve_package()
        self.apt_code.write_text("100")
        up = self.make("1.0.0")
        restarts = self.collect(up, "restart_needed")
        self.offer(up)
        self.install_and_wait(up)
        self.assertEqual(up.state, "failed")
        self.apt_code.write_text("0")
        self.install_and_wait(up)
        self.assertEqual(up.state, "installed", up.message)
        settle(0.2)
        self.assertEqual(len(restarts), 1)

    def test_installer_receives_hash_deb_and_version(self):
        """<summary>The installer is run with sh -c, script, sh, checksum, .deb path and version.</summary>"""
        body = self.serve_package()
        log = self.dir / "argv.log"
        spy = self.dir / "spy"
        spy.write_text(f'#!/bin/sh\nprintf "%s\\0" "$@" > "{log}"\nexit 0\n')
        os.chmod(spy, 0o755)
        up = self.make("1.0.0", installer=[str(spy)])
        self.offer(up)
        self.install_and_wait(up)
        self.assertEqual(up.state, "installed", up.message)
        args = log.read_text().split("\0")  # the script itself holds new lines
        self.assertEqual(args[0], "/bin/sh")
        self.assertEqual(args[1], "-c")
        self.assertEqual(args[3], "sh")
        self.assertEqual(args[4], hashlib.sha256(body).hexdigest())
        self.assertTrue(args[5].endswith(".deb"))
        self.assertEqual(args[6], "1.0.5")


class HoldQuitTests(UpdaterCase):
    """<summary>hold_quit and quit_now while an install is running.</summary>"""

    def test_hold_quit_false_unless_installing(self):
        """<summary>Idle, available and installed are all False.</summary>"""
        self.serve_package()
        up = self.make("1.0.0")
        self.assertFalse(up.hold_quit())
        self.offer(up)
        self.assertFalse(up.hold_quit())
        self.install_and_wait(up)
        self.assertFalse(up.hold_quit())

    def run_held(self, code: str):
        """<summary>Start a slow install, ask to hold the quit and wait for it to end.</summary>
        <param name="code">The apt-get exit code as text.</param>
        <returns>The updater, and lists of quit_now and restart_needed emissions.</returns>"""
        self.serve_package()
        self.apt_sleep.write_text("1")
        self.apt_code.write_text(code)
        up = self.make("1.0.0")
        quits = self.collect(up, "quit_now")
        restarts = self.collect(up, "restart_needed")
        self.offer(up)
        up.install()
        self.assertTrue(wait_for(lambda: up.state == "installing"), f"state is {up.state}")
        self.assertTrue(up.hold_quit())
        self.assertTrue(wait_for(lambda: bool(quits), 30), "quit_now never came")
        settle(0.2)
        return up, quits, restarts

    def test_quit_now_after_successful_install(self):
        """<summary>A held quit ends with quit_now and no restart_needed on success.</summary>"""
        up, quits, restarts = self.run_held("0")
        self.assertEqual(len(quits), 1)
        self.assertEqual(restarts, [])

    def test_quit_now_after_failed_install(self):
        """<summary>A held quit still ends with quit_now when the install fails.</summary>"""
        up, quits, restarts = self.run_held("100")
        self.assertEqual(len(quits), 1)
        self.assertEqual(restarts, [])
        self.assertEqual(up.state, "failed")


if __name__ == "__main__":
    unittest.main()
