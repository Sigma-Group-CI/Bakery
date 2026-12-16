"""
<summary>Looks on GitHub for a newer Bakery, offers it, and installs it when asked.</summary>
<remarks>
Once a day while "Look for a new version once a day" is ticked, the first time a minute and
a half after start, it asks GitHub for the latest release. That one request, with a
User-Agent naming the program and its version, is all that is sent. Nothing is ever
installed without the user pressing Update now.

Only a copy installed from the .deb can be updated from here. It downloads the .deb and
SHA256SUMS, checks the sum, and runs <see cref="INSTALL_SCRIPT"/> through pkexec, so the
desktop asks for the password. Any other copy, such as a source checkout, is only told that
a new version is out. A failure before apt-get runs leaves the installed copy as it was.

The updater never restarts the app itself. It says when the new version is in place, and the
main window asks before it closes anything, because query tabs are not saved. Until that
restart the old version is still the one running, so the state stays "installed" and no
further check is made; otherwise the daily one would offer the same version again.
</remarks>
"""

from __future__ import annotations

import hashlib
import shutil
import tempfile
from pathlib import Path
from typing import Callable

from PyQt6.QtCore import QObject, QProcess, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from . import __version__
from . import updaterules as rules
from .model import LocalStore

FIRST_CHECK_MS = 90 * 1000
"""<summary>Wait before the first check, so it neither slows the start nor runs before the network is up.</summary>"""
DAILY_MS = 24 * 60 * 60 * 1000
"""<summary>Time between checks after the first.</summary>"""
MAX_FEED_BYTES = 1024 * 1024
"""<summary>The most GitHub's answer may be; real ones are a few kilobytes.</summary>"""
MAX_SUMS_BYTES = 64 * 1024
"""<summary>The most the checksum file may be.</summary>"""
MAX_DEB_BYTES = 200 * 1024 * 1024
"""<summary>The most the .deb may be; real ones are a few megabytes.</summary>"""
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
"""<summary>Where pkexec and apt-get are looked for. The user's PATH is not used, since a
program planted there as pkexec could show a password prompt of its own.</summary>"""
PROGRAM = "/usr/bin/bakery"
"""<summary>The packaged launcher, started again after an update.</summary>"""

INSTALL_SCRIPT = """set -eu
t=$(mktemp -d)
trap 'rm -rf "$t"' EXIT
cp -- "$2" "$t/update.deb"
printf '%s  %s\\n' "$1" "$t/update.deb" | sha256sum -c --status - || exit 3
[ "$(dpkg-deb -f "$t/update.deb" Package)" = bakery ] || exit 4
[ "$(dpkg-deb -f "$t/update.deb" Version)" = "$3" ] || exit 4
[ "$(dpkg-deb -f "$t/update.deb" Architecture)" = all ] || exit 4
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-remove \
-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold "$t/update.deb" </dev/null
"""
"""
<summary>The script pkexec runs as root. Arguments: the sum, the downloaded .deb, the version.</summary>
<remarks>It copies the .deb to a folder only root can write and checks the sum again on that
copy, so nothing running as the user can swap the file while the password prompt is open. It
then checks the copy really is this package at this version. Exit 3 is a wrong sum, exit 4
the wrong package. --no-remove stops apt-get taking any other package away.</remarks>
"""


def is_packaged() -> bool:
    """<summary>Whether this copy runs from where the .deb installs it.</summary>"""
    return str(Path(__file__).resolve().parent) == rules.PACKAGE_DIR


def system_tool(name: str) -> str:
    """<summary>Full path of a system program, or empty. Looks only in <see cref="SYSTEM_PATH"/>.</summary>"""
    return shutil.which(name, path=SYSTEM_PATH) or ""


class Updater(QObject):
    """
    <summary>Checks for, downloads and installs new versions, one step at a time.</summary>
    <remarks><c>state</c> is one of idle, checking, upToDate, available, downloading,
    installing, installed or failed, and <c>message</c> says the same for the user. Made by
    <c>gui.main</c> and not by the window, so tests that build a window never go online.
    The feed, trust, packaged and installer parameters exist for the tests; nothing the user's
    environment holds can set them.</remarks>
    """

    changed = pyqtSignal()
    announced = pyqtSignal(str)
    """<summary>A newer version was found by the daily check; carries it. Sent once per version per run.</summary>"""
    restart_needed = pyqtSignal()
    """<summary>The new version is installed and takes over when the owner next starts it.</summary>"""
    quit_now = pyqtSignal()
    """<summary>The install has ended and a quit was asked for meanwhile; see <see cref="hold_quit"/>.</summary>"""

    def __init__(self, store: LocalStore, parent: QObject | None = None, *, version: str = __version__,
                 feed: str = rules.FEED_URL, trust: str = rules.TRUSTED_PREFIX,
                 packaged: bool | None = None, installer: list[str] | None = None):
        """
        <summary>Sets the updater up; nothing is fetched until <see cref="start"/> or <see cref="check"/>.</summary>
        <param name="store">The data file, whose settings keep the daily check switch and the skipped version.</param>
        <param name="parent">The Qt owner.</param>
        <param name="version">The running version.</param>
        <param name="feed">Address of the latest release's JSON.</param>
        <param name="trust">Address every release page and file must be under.</param>
        <param name="packaged">Whether this copy came from the .deb; None finds out.</param>
        <param name="installer">Command that runs the install script; None means pkexec.</param>
        """
        super().__init__(parent)
        self.store = store
        self.version = version
        self.feed = QUrl(feed)
        self.trust = trust
        self.packaged = is_packaged() if packaged is None else packaged
        self.installer = installer if installer is not None else [system_tool("pkexec")]
        self.state = "idle"
        self.message = f"You have version {version}."
        self.release: rules.Release | None = None
        self._announced = ""
        self._quit_when_done = False
        self._work: tempfile.TemporaryDirectory | None = None
        self._process: QProcess | None = None
        self.net = QNetworkAccessManager(self)
        # Each redirect is checked in _fetch: GitHub passes downloads to its file servers.
        self.net.setRedirectPolicy(QNetworkRequest.RedirectPolicy.UserVerifiedRedirectPolicy)
        self.net.setTransferTimeout(60 * 1000)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._daily)

    # ---- settings and state

    @property
    def daily(self) -> bool:
        """<summary>Whether the daily check is on. It is unless the user has switched it off.</summary>"""
        return self.store.settings.check_updates

    def set_daily(self, on: bool) -> None:
        """<summary>Switch the daily check on or off and remember it. Switching on looks soon.</summary>"""
        self.store.settings.check_updates = on
        self.store.save()
        if on:
            self.timer.start(5000)
        else:
            self.timer.stop()

    def start(self) -> None:
        """
        <summary>Begin the daily checks, if they are switched on.</summary>
        <remarks>A source checkout has no version to compare, so it never looks by itself.</remarks>
        """
        if self.daily and rules.parse_version(self.version) is not None:
            self.timer.start(FIRST_CHECK_MS)

    def _daily(self) -> None:
        """<summary>The timer's check, then wait a day for the next.</summary>"""
        self.check(manual=False)
        self.timer.start(DAILY_MS)

    @property
    def busy(self) -> bool:
        """<summary>Whether a check, download or install is under way.</summary>"""
        return self.state in ("checking", "downloading", "installing")

    @property
    def on_offer(self) -> bool:
        """<summary>Whether a newer version is waiting, including after an install that failed.</summary>"""
        return self.state in ("available", "failed") and self.release is not None

    @property
    def can_install(self) -> bool:
        """<summary>Whether Update now would work: a packaged copy, a complete release and the system tools.</summary>"""
        return bool(self.on_offer and self.packaged and self.release.installable() and self.installer[0]
                    and system_tool("apt-get") and system_tool("dpkg-deb"))

    def _settle(self, state: str, message: str) -> None:
        """<summary>Move to a state and tell the window.</summary>"""
        self.state, self.message = state, message
        self.changed.emit()

    def _fail(self, why: str) -> None:
        """<summary>End an update that went wrong, clear its download, and carry out any held quit.</summary>"""
        self._clear_work()
        self._settle("failed", why)
        if self._quit_when_done:
            self._release_quit()

    def _clear_work(self) -> None:
        """<summary>Remove the download folder, if there is one.</summary>"""
        if self._work is not None:
            self._work.cleanup()
            self._work = None

    def hold_quit(self) -> bool:
        """
        <summary>Ask whether a quit must wait for an install under way.</summary>
        <returns>True when the caller should not quit now; <c>quit_now</c> follows when the
        install ends. Quitting part way would lose the result, though not stop apt-get.</returns>
        """
        if self.state != "installing":
            return False
        self._quit_when_done = True
        self._settle("installing", "Bakery will quit as soon as the install has finished.")
        return True

    def _release_quit(self) -> None:
        """<summary>Carry out a held quit, once: if the window refuses it, a later install must not ask again.</summary>"""
        self._quit_when_done = False
        self.quit_now.emit()

    # ---- checking

    def check(self, manual: bool = True) -> None:
        """
        <summary>Ask GitHub for the latest release.</summary>
        <param name="manual">True for Check now, which also shows a version the user skipped
        and makes no notification.</param>
        <remarks>Does nothing while something is under way, or once an update is installed and
        waiting for a restart.</remarks>
        """
        if self.busy or self.state == "installed":
            return
        before = self.state if self.on_offer else ""
        self._settle("checking", "Looking for a new version…")

        def done(body: bytes, error: str) -> None:
            """<summary>Judge the answer. An offer already made stands if this look failed.</summary>"""
            release = None if error else rules.parse_release(body, self.trust)
            if release is None:
                why = f"Could not look for a new version: {error or 'the answer from GitHub could not be read.'}"
                if before:
                    why += f" Version {rules.version_text(self.release.version)} is still on offer."
                self._settle(before or "idle", why)
                return
            self._judge(release, manual)

        self._fetch(self.feed, MAX_FEED_BYTES, done)

    def _judge(self, release: rules.Release, manual: bool) -> None:
        """<summary>Offer a release, or say why not.</summary>"""
        latest = rules.version_text(release.version)
        self.release = release
        if rules.parse_version(self.version) is None:
            self._settle("upToDate", f"This is a development copy. The latest release is {latest}.")
            return
        if not rules.should_offer(self.version, latest):
            self._settle("upToDate", f"Bakery is up to date. The latest release is {latest}.")
            return
        if not manual and not rules.should_offer(self.version, latest, self._skipped()):
            self._settle("upToDate", self._skipped_text(latest))
            return
        self.state = "available"  # can_install asks for this
        if self.can_install:
            how = ("Update now asks for your password, installs it and restarts Bakery, checking with you first if tabs are open.")
        elif not self.packaged:
            how = "This copy was not installed from the .deb, so it is not updated here. See the release page."
        else:
            how = "It cannot be installed from here. Get it from the release page."
        self._settle("available", f"Version {latest} is out. You have {self.version}. {how}")
        if not manual and self._announced != latest:
            self._announced = latest
            self.announced.emit(latest)

    def _skipped(self) -> str:
        """<summary>The version the user chose not to be offered, or empty.</summary>"""
        return self.store.settings.skipped_update

    @staticmethod
    def _skipped_text(latest: str) -> str:
        """<summary>What to say about a version the user skipped.</summary>"""
        return f"Version {latest} is out; you chose not to be offered it. Check now shows it again."

    def skip(self) -> None:
        """<summary>Not this version: stop offering this release until a newer one is out.</summary>"""
        if self.on_offer:
            latest = rules.version_text(self.release.version)
            self.store.settings.skipped_update = latest
            self.store.save()
            self._settle("upToDate", self._skipped_text(latest))

    def open_page(self) -> None:
        """<summary>Open the release's page in the browser.</summary>"""
        if self.release is not None:
            QDesktopServices.openUrl(self.release.page)

    def _fetch(self, url: QUrl, limit: int, done: Callable[[bytes, str], None]) -> None:
        """
        <summary>Download something small enough to hold in memory.</summary>
        <param name="url">The address.</param>
        <param name="limit">The most bytes to accept; more stops the download.</param>
        <param name="done">Called with the body and an empty string, or empty bytes and the reason it failed.</param>
        """
        request = QNetworkRequest(url)
        request.setHeader(QNetworkRequest.KnownHeaders.UserAgentHeader, f"Bakery/{self.version}")
        request.setRawHeader(b"Accept", b"application/vnd.github+json" if url == self.feed
                             else b"application/octet-stream")
        # Uncompressed, so the limit counts the bytes that are kept.
        request.setRawHeader(b"Accept-Encoding", b"identity")
        reply = self.net.get(request)
        stopped: list[str] = []

        def stop(why: str) -> None:
            """<summary>Abandon the download, remembering the reason for <c>finished</c>.</summary>"""
            if not stopped:
                stopped.append(why)
                reply.abort()

        def redirected(to: QUrl) -> None:
            """<summary>Follow a redirect only to an allowed address.</summary>"""
            if rules.redirect_allowed(to, self.trust):
                reply.redirectAllowed.emit()
            else:
                stop("GitHub sent the download somewhere it is not allowed to come from.")

        def progress(received: int, total: int) -> None:
            """<summary>Stop a download that is, or says it will be, too large.</summary>"""
            if max(received, total) > limit:
                stop("the file was larger than expected.")

        def finished() -> None:
            """<summary>Pass the result on in words the user can read.</summary>"""
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            ok = not stopped and reply.error() == QNetworkReply.NetworkError.NoError and status == 200
            body = bytes(reply.readAll().data()) if ok else b""
            reply.deleteLater()
            if ok and len(body) <= limit:
                done(body, "")
            elif ok:
                done(b"", "the file was larger than expected.")
            elif stopped:
                done(b"", stopped[0])
            elif status in (403, 429):
                done(b"", "GitHub asked for a pause. It will be tried again later.")
            elif status and status != 200:
                done(b"", f"GitHub answered {status}.")
            else:
                done(b"", "GitHub could not be reached.")

        reply.redirected.connect(redirected)
        reply.downloadProgress.connect(progress)
        reply.finished.connect(finished)

    # ---- installing

    def install(self) -> None:
        """<summary>Update now: download the .deb, check it, and install it as root.</summary>"""
        if not self.can_install:
            return
        release = self.release
        latest, name = rules.version_text(release.version), rules.deb_name(release.version)
        self._settle("downloading", f"Downloading version {latest}…")

        def got_sums(body: bytes, error: str) -> None:
            """<summary>Find the .deb's sum, then fetch the .deb.</summary>"""
            expected = rules.parse_sums(body).get(name, "")
            if error:
                self._fail(f"The checksum file could not be downloaded: {error} Nothing was changed.")
            elif not expected:
                self._fail(f"The release has no checksum for {name}. Nothing was changed.")
            else:
                self._fetch(release.files[name], MAX_DEB_BYTES, lambda b, e: got_deb(b, e, expected))

        def got_deb(body: bytes, error: str, expected: str) -> None:
            """<summary>Check the .deb against its sum, save it, and hand it to the root side.</summary>"""
            if error:
                self._fail(f"{name} could not be downloaded: {error} Nothing was changed.")
                return
            if hashlib.sha256(body).hexdigest() != expected:
                self._fail(f"{name} did not match its checksum, so it was not used. Nothing was changed.")
                return
            try:
                self._work = tempfile.TemporaryDirectory(prefix="bakery-update-")
                path = Path(self._work.name) / name
                path.write_bytes(body)
            except OSError as e:
                self._fail(f"{name} could not be saved ({e.strerror}). Nothing was changed.")
                return
            self._run_installer(expected, str(path), latest)

        self._fetch(release.files[rules.SUMS_NAME], MAX_SUMS_BYTES, got_sums)

    def _run_installer(self, expected: str, path: str, latest: str) -> None:
        """
        <summary>Run the install script as root and act on how it ended.</summary>
        <param name="expected">The .deb's sum.</param>
        <param name="path">The downloaded .deb.</param>
        <param name="latest">The version it must hold.</param>
        <remarks>There is no time limit: the password prompt waits for the user, and stopping
        pkexec would not stop an apt-get already running.</remarks>
        """
        self._settle("installing", f"Installing version {latest}. The desktop will ask for your password…")
        process = self._process = QProcess(self)
        process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)

        def ended(code: int, status: QProcess.ExitStatus) -> None:
            """<summary>Turn the exit code into a message, or go on to the restart.</summary>"""
            output = bytes(process.readAll().data()).decode("utf-8", "replace")
            process.deleteLater()
            if status != QProcess.ExitStatus.NormalExit:
                self._fail("The installer stopped unexpectedly. Your package manager says what state Bakery is in.")
            elif code in (126, 127):
                self._fail("The password was not given or the installer could not run. Nothing was changed.")
            elif code == 3:
                self._fail("The .deb changed after it was checked, so it was not installed. Nothing was changed.")
            elif code == 4:
                self._fail("The .deb was not the Bakery package expected, so it was not installed. "
                           "Nothing was changed.")
            elif code != 0:
                tail = " ".join(output.split("\n")[-4:]).strip()[:300]
                self._fail(f"The package tool could not install it ({tail}).")
            else:
                self._clear_work()
                self._settle("installed", f"Version {latest} is installed. Restart Bakery to use it.")
                if self._quit_when_done:
                    self._release_quit()
                else:
                    self.restart_needed.emit()

        def failed_to_start(error: QProcess.ProcessError) -> None:
            """<summary>pkexec itself could not be run; finished is not sent in that case.</summary>"""
            if error == QProcess.ProcessError.FailedToStart:
                process.deleteLater()
                self._fail("The password prompt could not be started. Nothing was changed.")

        process.finished.connect(ended)
        process.errorOccurred.connect(failed_to_start)
        program, *args = self.installer
        process.start(program, [*args, "/bin/sh", "-c", INSTALL_SCRIPT, "sh", expected, path, latest])
