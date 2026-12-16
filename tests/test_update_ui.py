"""
<summary>
Tests for what the window does with the updater: the menu entry, the About
dialog's Updates box, and when a restart is offered, asked about or held back.
</summary>
<remarks>
The updater here is a stand-in that never goes online or installs anything, and
starting the new copy is replaced by a recorder. The window is built offscreen
with its data files in a temporary folder.
</remarks>
"""
from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_SCRATCH = tempfile.mkdtemp(prefix="bakery-tests-")
os.environ.setdefault("BAKERY_FILE", os.path.join(_SCRATCH, "bakery.json"))
os.environ.setdefault("BAKERY_PASSWORDS_FILE", os.path.join(_SCRATCH, "config", "passwords.json"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from PyQt6.QtCore import QUrl  # noqa: E402
from PyQt6.QtWidgets import QApplication, QMessageBox, QWidget  # noqa: E402

from bakery_app import gui, updaterules  # noqa: E402
from bakery_app.model import LocalStore, PasswordStore  # noqa: E402
from bakery_app.updater import Updater  # noqa: E402

YES, NO = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No


class UpdateUiTests(unittest.TestCase):
    """<summary>The window, its menus and the About dialog following an updater through each state.</summary>"""

    @classmethod
    def setUpClass(cls):
        """<summary>One QApplication for the process, kept so it is not collected.</summary>"""
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        """<summary>A window with a packaged updater at 1.0.9 and an offer of 1.0.10 ready to hand over.</summary>"""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = pathlib.Path(folder.name)
        store = LocalStore(root / "bakery.json")
        self.win = gui.MainWindow(store, PasswordStore(root / "passwords.json"))
        self.updater = Updater(store, self.win, version="1.0.9", packaged=True, installer=["/bin/false"])
        self.win.use_updater(self.updater)
        self.addCleanup(self._drop_window)
        started = mock.patch.object(gui.QProcess, "startDetached", return_value=(True, 1))
        self.started = started.start()
        self.addCleanup(started.stop)
        # A real quit would mark the shared application as ending for later tests.
        ended = mock.patch.object(gui.QApplication, "quit")
        ended.start()
        self.addCleanup(ended.stop)

    def _drop_window(self):
        """<summary>Throw the window away without its close logic.</summary>"""
        self.win._worker = None
        self.win.deleteLater()

    def offer(self):
        """<summary>Put a complete release 1.0.10 on offer, as a check would.</summary>"""
        base = updaterules.TRUSTED_PREFIX + "/releases"
        names = (updaterules.deb_name((1, 0, 10)), updaterules.SUMS_NAME)
        files = {n: QUrl(f"{base}/download/v1.0.10/{n}") for n in names}
        self.updater._judge(updaterules.Release((1, 0, 10), QUrl(f"{base}/tag/v1.0.10"), files), True)

    def installed(self):
        """<summary>Move on to the state after a successful install.</summary>"""
        self.offer()
        self.updater._settle("installed", "Version 1.0.10 is installed. Restart Bakery to use it.")

    def test_menu_entry_follows_the_offer(self):
        """<summary>Hidden at first, worded for the offer, gone when skipped, worded for the restart once installed.</summary>"""
        entry = self.win.act_update
        self.assertFalse(entry.isVisible())
        self.offer()
        self.assertTrue(entry.isVisible())
        self.assertIn("Update to version 1.0.10", entry.text())
        self.updater.skip()
        self.assertFalse(entry.isVisible())
        self.installed()
        self.assertTrue(entry.isVisible())
        self.assertIn("Restart into version 1.0.10", entry.text())

    def test_about_shows_only_the_buttons_that_apply(self):
        """<summary>Check now alone at rest, the offer's three when there is one, and only Restart once installed.</summary>"""
        box = gui.AboutDialog(self.win).findChild(gui.UpdateBox)
        shown = lambda: [b.text() for b in (box.install_btn, box.restart_btn, box.notes_btn, box.skip_btn,  # noqa: E731
                                            box.check_btn) if not b.isHidden()]
        self.assertEqual(shown(), ["Check now"])
        self.offer()
        self.assertEqual(shown(), ["Update now", "Release notes", "Not this version", "Check now"])
        self.installed()
        self.assertEqual(shown(), ["Restart Bakery"])

    def test_about_works_without_an_updater(self):
        """<summary>A window with no updater shows About without the Updates box.</summary>"""
        self.win.updater = None
        self.assertIsNone(gui.AboutDialog(self.win).findChild(gui.UpdateBox))

    def test_install_waits_for_database_work(self):
        """<summary>Update now does nothing but say so while a query runs.</summary>"""
        self.offer()
        self.win._worker = mock.Mock()
        with mock.patch.object(self.updater, "install") as install, \
                mock.patch.object(gui.QMessageBox, "information") as told:
            self.win.install_update()
            install.assert_not_called()
            told.assert_called_once()
            self.win._worker = None
            self.win.install_update()
            install.assert_called_once()

    def test_restart_with_no_tabs_does_not_ask(self):
        """<summary>Nothing can be lost, so the new copy is started straight away.</summary>"""
        self.installed()
        with mock.patch.object(gui.QMessageBox, "question") as asked:
            self.updater.restart_needed.emit()
        asked.assert_not_called()
        self.started.assert_called_once_with("/usr/bin/bakery", [])

    def test_restart_asks_when_tabs_are_open(self):
        """<summary>No keeps everything as it was; Yes restarts.</summary>"""
        self.installed()
        self.win.tabs.addTab(QWidget(), "Query 1")
        with mock.patch.object(gui.QMessageBox, "question", return_value=NO):
            self.updater.restart_needed.emit()
        self.started.assert_not_called()
        self.assertEqual(self.win.tabs.count(), 1)
        with mock.patch.object(gui.QMessageBox, "question", return_value=YES):
            self.win.restart_updated()
        self.started.assert_called_once()

    def test_restart_is_left_for_later_while_work_runs(self):
        """<summary>An install that ends during a query neither asks nor restarts.</summary>"""
        self.installed()
        self.win._worker = mock.Mock()
        with mock.patch.object(gui.QMessageBox, "question") as asked, \
                mock.patch.object(gui.QMessageBox, "information") as told:
            self.updater.restart_needed.emit()
        asked.assert_not_called()
        told.assert_not_called()
        self.started.assert_not_called()
        self.assertTrue(self.win.act_update.isVisible())

    def test_quit_is_held_during_an_install(self):
        """<summary>Quit is refused while installing and goes through once the install ends.</summary>"""
        self.offer()
        self.updater.state = "installing"
        self.assertFalse(self.win.quit_app())
        self.updater.state = "installed"
        self.updater.quit_now.emit()
        gui.QApplication.quit.assert_called_once()
        self.started.assert_not_called()

    def test_held_quit_is_asked_for_once(self):
        """<summary>A later install does not repeat a quit that was held for an earlier one.</summary>"""
        asked = []
        self.updater.quit_now.connect(lambda: asked.append(1))
        self.updater.state = "installing"
        self.assertTrue(self.updater.hold_quit())
        self.updater._fail("stopped")
        self.updater._fail("stopped again")
        self.assertEqual(len(asked), 1)

    def test_quit_is_refused_while_a_dialog_is_open(self):
        """<summary>Half typed work in a dialog is not thrown away by a quit or a restart.</summary>"""
        with mock.patch.object(gui.QApplication, "activeModalWidget", return_value=QWidget()):
            self.assertFalse(self.win.quit_app())
            self.installed()
            self.updater.restart_needed.emit()
        gui.QApplication.quit.assert_not_called()
        self.started.assert_not_called()

    def test_daily_check_comes_round_again(self):
        """<summary>Each daily look sets the timer for the next one.</summary>"""
        self.updater.timer.stop()
        with mock.patch.object(self.updater, "check") as check:
            self.updater._daily()
        check.assert_called_once_with(manual=False)
        self.assertTrue(self.updater.timer.isActive())
        self.assertGreater(self.updater.timer.interval(), 23 * 60 * 60 * 1000)
        self.updater.timer.stop()


if __name__ == "__main__":
    unittest.main()
