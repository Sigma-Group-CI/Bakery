"""
<summary>
The PyQt6 user interface: the main window with the object tree, the query
and browse tabs and the activity log; the connection, settings and restore
dialogs; and the worker thread that keeps database calls off the GUI
thread.
</summary>
<remarks>
Threading rules in this file: every call into the Session runs on a
DbWorker and reports back through signals, queued one at a time through
MainWindow.run_db so a single connection is never used from two threads.
The GUI thread never calls the session. A worker is parented to the
window and is waited for before the window closes, because Qt aborts the
process if a QThread is destroyed while running. Passwords typed into the
connection dialog or the connect prompt are kept in memory per connection
id for this session only, unless "Remember password" is ticked, in which
case they go to the password store outside the project tree.
When the desktop has a system tray the window lives behind a tray icon:
closing it only hides it, the tray menu or a click on the icon shows it
again, and Quit (File menu, Ctrl+Q or the tray) is the only way to end the
process. With no tray, closing the window quits as before.
The updater only says that a new version is out or installed; everything
the user sees of it, and the question before a restart, is here.
</remarks>
"""
from __future__ import annotations

import csv
import datetime as dt
import decimal
import html
import json
import os
import re
import sys
import traceback
from pathlib import Path
from typing import Callable

from PyQt6 import sip
from PyQt6.QtCore import QDate, QDateTime, QLocale, QMimeData, QPointF, QProcess, QRectF, QSize, Qt, QThread, pyqtSignal
from PyQt6.QtGui import (QAction, QBrush, QColor, QDoubleValidator, QFont, QFontDatabase, QIcon, QIntValidator,
                         QKeySequence, QPainter, QPainterPath, QPalette, QPen, QTextCursor)
from PyQt6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDateEdit, QDateTimeEdit, QDialog,
                             QDialogButtonBox,
                             QFileDialog, QFormLayout, QGraphicsItem, QGraphicsPathItem, QGraphicsScene,
                             QGraphicsSimpleTextItem, QGraphicsView, QGroupBox, QHBoxLayout, QHeaderView, QInputDialog, QLabel,
                             QLineEdit, QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
                             QRadioButton, QSizePolicy, QSpinBox, QSplitter, QStackedWidget, QSystemTrayIcon, QTableWidget,
                             QTableWidgetItem, QTabWidget, QTimeEdit, QToolBar, QToolButton, QTreeWidget, QTreeWidgetItem,
                             QVBoxLayout, QWidget)

from . import APP_ID, APP_NAME, __version__, docker, finder, sql
from .db import BatchResult, DriverMissing, ResultSet, Session
from .model import APP_DIR, SETTING_RANGES, THEMES, Connection, LocalStore, PasswordStore, Settings
from .updater import PROGRAM, Updater
from .updaterules import version_text

GREEN = QColor("#2e8b57")
RED = QColor("#c0392b")
GREY = QColor("#808080")
AMBER = QColor("#b8860b")
# The crust colour from the app icon, used for the name on the welcome panel. It reads on dark and light alike.
CRUST = QColor("#d9823a")

ICON_DIR = APP_DIR / "icons"

KIND_SERVER, KIND_DATABASE, KIND_FOLDER, KIND_TABLE, KIND_VIEW, KIND_PLACEHOLDER = range(6)
ROLE_KIND = Qt.ItemDataRole.UserRole
ROLE_DATA = Qt.ItemDataRole.UserRole + 1

TABLE_MIME = "application/x-bakery-table"

_SYSTEM_LOOK: dict[str, object] = {}


def apply_theme(app: QApplication, theme: str) -> None:
    """
    <summary>Switch the whole application between the desktop's own look, a dark Fusion palette and a light one.</summary>
    <remarks>The desktop style and palette are captured the first time this runs so "system" can be restored without a restart. Dark and light both use the Fusion style, because the platform style may draw from the desktop theme rather than the palette.</remarks>
    """
    if not _SYSTEM_LOOK:
        _SYSTEM_LOOK["style"] = app.style().objectName()
        _SYSTEM_LOOK["palette"] = QPalette(app.palette())
    if theme == "system":
        app.setStyle(str(_SYSTEM_LOOK["style"]))
        app.setPalette(_SYSTEM_LOOK["palette"])
        return
    app.setStyle("Fusion")
    if theme == "light":
        app.setPalette(app.style().standardPalette())
        return
    pal = QPalette()
    window, base, alt, text, disabled, accent = (QColor("#2b2b2b"), QColor("#1e1e1e"), QColor("#262626"),
                                                 QColor("#e6e6e6"), QColor("#7a7a7a"), QColor("#2a82da"))
    R = QPalette.ColorRole
    for role, colour in ((R.Window, window), (R.WindowText, text), (R.Base, base), (R.AlternateBase, alt),
                         (R.ToolTipBase, base), (R.ToolTipText, text), (R.Text, text), (R.Button, window),
                         (R.ButtonText, text), (R.BrightText, QColor("#ff5555")), (R.Link, accent),
                         (R.Highlight, accent), (R.HighlightedText, QColor("#ffffff")), (R.PlaceholderText, disabled)):
        pal.setColor(role, colour)
    for role in (R.WindowText, R.Text, R.ButtonText, R.HighlightedText):
        pal.setColor(QPalette.ColorGroup.Disabled, role, disabled)
    app.setPalette(pal)


def icon(name: str) -> QIcon:
    """<summary>A theme icon by freedesktop name; an empty icon when the theme lacks it, which Qt renders as text only.</summary>"""
    return QIcon.fromTheme(name)


def app_icon() -> QIcon:
    """<summary>The app's own icon from icons/, with the PNG sizes added so menus and task bars get crisp bitmaps; falls back to a theme icon.</summary>"""
    ico = QIcon()
    svg = ICON_DIR / f"{APP_ID}.svg"
    if svg.is_file():
        ico.addFile(str(svg))
    for size in (16, 24, 32, 48, 64, 128, 256):
        png = ICON_DIR / f"{APP_ID}-{size}.png"
        if png.is_file():
            ico.addFile(str(png), QSize(size, size))
    return ico if not ico.isNull() else icon("server-database")


def mono_font() -> QFont:
    """<summary>The system's fixed width font, for the editor and the messages pane.</summary>"""
    return QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)


def format_value(value) -> str:
    """
    <summary>A cell's display text: NULL spelt out, dates as DD/MM/YYYY, binary as hex, everything else via str.</summary>
    <remarks>Binary is cut at 32 bytes so a varbinary(max) column does not turn the grid into a wall of hex; the CSV export writes the full value.</remarks>
    """
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, dt.datetime):
        text = value.strftime("%d/%m/%Y %H:%M:%S")
        return text + (f".{value.microsecond // 1000:03d}" if value.microsecond else "")
    if isinstance(value, dt.date):
        return value.strftime("%d/%m/%Y")
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        head = raw[:32].hex()
        return "0x" + head + ("…" if len(raw) > 32 else "")
    if isinstance(value, decimal.Decimal):
        return format(value, "f")
    return str(value)


def export_value(value) -> str:
    """<summary>A cell's CSV text: empty for NULL, ISO dates, full hex for binary.</summary>"""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "0x" + bytes(value).hex()
    if isinstance(value, dt.datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, dt.date):
        return value.isoformat()
    return format_value(value)


def detach_worker(worker: QThread | None) -> None:
    """
    <summary>Let a still running worker outlive the widget that owns it: reparent it to nothing and have it delete itself when it finishes.</summary>
    <remarks>Used when the window must close while a long query is mid flight and would not stop. Without this Qt aborts the whole process on "QThread: Destroyed while thread is still running".</remarks>
    """
    if worker is None:
        return
    try:
        if worker.isRunning():
            worker.setParent(None)
            worker.finished.connect(worker.deleteLater)
    except RuntimeError:
        pass


def alive(*objects) -> bool:
    """
    <summary>Whether every given Qt object still exists on the C++ side.</summary>
    <param name="objects">Widgets or tree items a queued callback is about to touch.</param>
    <returns>False when any of them is None or has been deleted.</returns>
    <remarks>Database work is queued, so its callback can arrive after the user closed the tab it belongs to or a
    refresh rebuilt the tree. Touching a deleted object raises "wrapped C/C++ object has been deleted"; callbacks
    check this first and drop a result nobody can see any more.</remarks>
    """
    return all(o is not None and not sip.isdeleted(o) for o in objects)


# ------------------------------------------------------------------ workers
class DbWorker(QThread):
    """<summary>Runs one callable that takes the Session off the GUI thread; an exception becomes the failed signal with its message.</summary>"""
    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, session: Session | None, func: Callable[[Session | None], object], parent=None):
        super().__init__(parent)
        self.session = session
        self.func = func

    def run(self) -> None:
        try:
            self.done.emit(self.func(self.session))
        except DriverMissing as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001  (anything from the driver or docker is reported, never swallowed)
            self.failed.emit(str(exc) or type(exc).__name__)


# ------------------------------------------------------------------ grids
def fill_grid(table: QTableWidget, rs: ResultSet) -> None:
    """
    <summary>Load one result set into a QTableWidget: headers, formatted cells, NULLs greyed, right aligned numbers.</summary>
    <remarks>Column widths are fitted to content only for small sets; a big one keeps the default width because fitting thousands of rows is slow.</remarks>
    """
    table.setUpdatesEnabled(False)
    table.clear()
    table.setColumnCount(len(rs.columns))
    table.setRowCount(len(rs.rows))
    table.setHorizontalHeaderLabels([c or f"(column {i + 1})" for i, c in enumerate(rs.columns)])
    for r, row in enumerate(rs.rows):
        for c, value in enumerate(row):
            item = QTableWidgetItem(format_value(value))
            if value is None:
                item.setForeground(GREY)
            elif isinstance(value, (int, float, decimal.Decimal)) and not isinstance(value, bool):
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            table.setItem(r, c, item)
    if len(rs.rows) <= 500:
        table.resizeColumnsToContents()
        for c in range(table.columnCount()):
            table.setColumnWidth(c, min(table.columnWidth(c), 400))
    table.setUpdatesEnabled(True)


def make_grid(parent=None) -> QTableWidget:
    """<summary>A read only results grid with row selection, alternating colours and Ctrl+C copying the selection as tab separated text.</summary>"""
    t = QTableWidget(parent)
    t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    t.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
    t.setAlternatingRowColors(True)
    t.horizontalHeader().setDefaultSectionSize(120)
    t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    t.verticalHeader().setDefaultSectionSize(22)
    t.setWordWrap(False)
    copy = QAction("Copy", t)
    copy.setShortcut(QKeySequence.StandardKey.Copy)
    copy.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
    copy.triggered.connect(lambda: copy_selection(t))
    t.addAction(copy)
    return t


def copy_selection(table: QTableWidget) -> None:
    """<summary>Put the selected cells on the clipboard as rows of tab separated values, in grid order.</summary>"""
    ranges = table.selectedRanges()
    if not ranges:
        return
    rows: dict[int, dict[int, str]] = {}
    for rng in ranges:
        for r in range(rng.topRow(), rng.bottomRow() + 1):
            for c in range(rng.leftColumn(), rng.rightColumn() + 1):
                item = table.item(r, c)
                rows.setdefault(r, {})[c] = item.text() if item else ""
    lines = []
    for r in sorted(rows):
        cols = rows[r]
        lines.append("\t".join(cols[c] for c in sorted(cols)))
    QApplication.clipboard().setText("\n".join(lines))


def save_csv(parent: QWidget, rs: ResultSet, suggested: str) -> str | None:
    """<summary>Ask for a file name and write the result set as UTF-8 CSV with a header row; returns the path written or None.</summary>"""
    path, _ = QFileDialog.getSaveFileName(parent, "Export as CSV", suggested, "CSV files (*.csv);;All files (*)")
    if not path:
        return None
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(rs.columns)
        for row in rs.rows:
            writer.writerow([export_value(v) for v in row])
    return path


# ------------------------------------------------------------------ dialogs
class FinderDialog(QDialog):
    """
    <summary>Look for SQL Servers to connect to and turn the one picked into a new connection.</summary>
    <remarks>
    The scan runs on its own DbWorker with no session, outside the main
    window's queue, because it never touches the database connection; it
    can take a couple of seconds while Browser replies come in. The scan
    starts as soon as the dialog opens. The worker is waited for before the
    dialog goes, since Qt aborts if a running QThread is destroyed.
    chosen holds the pick after Add connection is pressed.
    </remarks>
    """
    SOURCES = {"docker": "Docker", "browser": "Network", "local": "This machine"}

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Find SQL Servers")
        self.found: list[finder.FoundServer] = []
        self.chosen: finder.FoundServer | None = None
        self._worker: DbWorker | None = None
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Source", "Server", "Host", "Port", "Version"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.itemSelectionChanged.connect(self._update)
        self.table.itemDoubleClicked.connect(lambda _i: self._add())
        self.status = QLabel("")
        self.status.setWordWrap(True)
        note = QLabel("Looks at Docker containers on this machine, asks the SQL Server Browser on the local "
                      "network (UDP 1434) and checks port 1433 here. SQL Server on Linux does not run the "
                      "Browser, so a Linux server on another machine has to be added by hand.")
        note.setWordWrap(True)
        note.setStyleSheet(f"color: {GREY.name()}")
        self.scan_btn = QPushButton(icon("view-refresh"), "Scan again")
        self.scan_btn.clicked.connect(self.scan)
        self.add_btn = QPushButton(icon("list-add"), "Add connection…")
        self.add_btn.clicked.connect(self._add)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.reject)
        bar = QHBoxLayout()
        bar.addWidget(self.scan_btn)
        bar.addStretch(1)
        bar.addWidget(self.add_btn)
        bar.addWidget(close_btn)
        layout = QVBoxLayout(self)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.status)
        layout.addWidget(note)
        layout.addLayout(bar)
        self.resize(760, 400)
        self._update()
        self.scan()

    def scan(self) -> None:
        """<summary>Start a scan unless one is already running; the table fills when it finishes.</summary>"""
        if self._worker is not None:
            return
        self.status.setText("Scanning…")
        self.table.setRowCount(0)
        self.found = []
        worker = DbWorker(None, lambda _s: finder.find_all(), self)
        worker.done.connect(self._done)
        worker.failed.connect(lambda m: self.status.setText(f"Scan failed: {m}"))
        worker.finished.connect(self._finished)
        self._worker = worker
        self._update()
        worker.start()

    def _done(self, result) -> None:
        """<summary>Fill the table from (finds, notes).</summary>"""
        self.found, notes = result
        self.table.setRowCount(len(self.found))
        for r, f in enumerate(self.found):
            server = f.container or f.name or f.host
            if f.instance and f.instance.upper() != "MSSQLSERVER":
                server = f"{server}\\{f.instance}"
            for c, text in enumerate((self.SOURCES.get(f.source, f.source), server, f.host, str(f.port), f.version)):
                self.table.setItem(r, c, QTableWidgetItem(text))
        self.table.resizeColumnsToContents()
        count = f"Found {len(self.found)} server{'s' if len(self.found) != 1 else ''}."
        self.status.setText(" ".join([count, *notes]))
        if self.found:
            self.table.selectRow(0)

    def _finished(self) -> None:
        self._worker = None
        self._update()

    def _update(self) -> None:
        self.scan_btn.setEnabled(self._worker is None)
        self.add_btn.setEnabled(bool(self.table.selectedItems()))

    def _add(self) -> None:
        """<summary>Close with the selected find as chosen.</summary>"""
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        self.chosen = self.found[rows[0].row()]
        self.accept()

    def done(self, result: int) -> None:  # noqa: D401  (QDialog.done override)
        """<summary>Wait for a running scan before the dialog closes.</summary>"""
        if self._worker is not None:
            self._worker.wait()
        super().done(result)


class ConnectionDialog(QDialog):
    """
    <summary>Add or edit a saved connection, including the password and whether to remember it.</summary>
    <remarks>
    The password field is blank when editing a remembered connection and a
    blank field on save means "keep what is stored"; typing anything
    replaces it. Unticking Remember on save forgets the stored password.
    The dialog validates through Connection.validate and refuses to close
    on a problem, listing them in one box.
    </remarks>
    """

    def __init__(self, conn: Connection | None, parent=None, template: Connection | None = None):
        """
        <param name="conn">The saved connection to edit, or None for a new one.</param>
        <param name="template">For a new connection, values to start from (the server finder passes one); ignored when editing.</param>
        """
        super().__init__(parent)
        self.setWindowTitle("Edit connection" if conn else "New connection")
        self.conn = conn.copy() if conn else (template.copy() if template else Connection.new())
        self.editing = conn is not None
        self.password: str | None = None
        self._build()
        self._load()

    def _build(self) -> None:
        form = QFormLayout()
        self.name = QLineEdit()
        self.host = QLineEdit()
        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        self.user = QLineEdit()
        self.pw = QLineEdit()
        self.pw.setEchoMode(QLineEdit.EchoMode.Password)
        self.remember = QCheckBox("Remember password (stored owner only in your config folder)")
        self.database = QLineEdit()
        self.database.setPlaceholderText("master")
        self.container = QLineEdit()
        self.container.setPlaceholderText("leave empty for a server that is not in Docker")
        form.addRow("Name", self.name)
        form.addRow("Host", self.host)
        form.addRow("Port", self.port)
        form.addRow("Login", self.user)
        form.addRow("Password", self.pw)
        form.addRow("", self.remember)
        form.addRow("Default database", self.database)
        form.addRow("Docker container", self.container)
        note = QLabel("The container name lets Restore copy a local .bak into the container first, "
                      "because the server can only read files on its own filesystem.")
        note.setWordWrap(True)
        note.setStyleSheet("color: grey")
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addWidget(buttons)
        self.resize(520, self.sizeHint().height())

    def _load(self) -> None:
        c = self.conn
        self.name.setText(c.name)
        self.host.setText(c.host)
        self.port.setValue(c.port)
        self.user.setText(c.user)
        self.database.setText(c.database)
        self.container.setText(c.container)
        self.remember.setChecked(c.remember_password)
        if self.editing and c.remember_password:
            self.pw.setPlaceholderText("unchanged")

    def _accept(self) -> None:
        c = self.conn
        c.name = self.name.text().strip()
        c.host = self.host.text().strip()
        c.port = self.port.value()
        c.user = self.user.text().strip()
        c.database = self.database.text().strip() or "master"
        c.container = self.container.text().strip()
        c.remember_password = self.remember.isChecked()
        problems = c.validate()
        if problems:
            QMessageBox.warning(self, self.windowTitle(), "\n".join(problems))
            return
        self.password = self.pw.text() if self.pw.text() else None
        self.accept()


class SettingsDialog(QDialog):
    """<summary>Timeouts, page and row limits, the container backup folder and the confirmation toggle.</summary>"""

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.settings = settings.copy()
        form = QFormLayout()
        self.login_timeout = QSpinBox()
        self.login_timeout.setRange(*SETTING_RANGES["login_timeout"])
        self.login_timeout.setSuffix(" s")
        self.query_timeout = QSpinBox()
        self.query_timeout.setRange(*SETTING_RANGES["query_timeout"])
        self.query_timeout.setSuffix(" s")
        self.query_timeout.setSpecialValueText("no limit")
        self.page_size = QSpinBox()
        self.page_size.setRange(*SETTING_RANGES["page_size"])
        self.max_rows = QSpinBox()
        self.max_rows.setRange(*SETTING_RANGES["max_rows"])
        self.backup_dir = QLineEdit()
        self.confirm = QCheckBox("Ask before a restore that replaces an existing database")
        self.theme = QComboBox()
        self.theme.addItems(["System", "Dark", "Light"])
        form.addRow("Theme", self.theme)
        form.addRow("Login timeout", self.login_timeout)
        form.addRow("Query timeout", self.query_timeout)
        form.addRow("Browser page size", self.page_size)
        form.addRow("Rows kept per query result", self.max_rows)
        form.addRow("Backup folder inside a container", self.backup_dir)
        form.addRow("", self.confirm)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)
        s = self.settings
        self.login_timeout.setValue(s.login_timeout)
        self.query_timeout.setValue(s.query_timeout)
        self.page_size.setValue(s.page_size)
        self.max_rows.setValue(s.max_rows)
        self.backup_dir.setText(s.backup_dir)
        self.confirm.setChecked(s.confirm_destructive)
        self.theme.setCurrentIndex(THEMES.index(s.theme) if s.theme in THEMES else 0)
        self.resize(520, self.sizeHint().height())

    def _accept(self) -> None:
        s = self.settings
        s.login_timeout = self.login_timeout.value()
        s.query_timeout = self.query_timeout.value()
        s.page_size = self.page_size.value()
        s.max_rows = self.max_rows.value()
        s.backup_dir = self.backup_dir.text().strip() or Settings().backup_dir
        s.confirm_destructive = self.confirm.isChecked()
        s.theme = THEMES[self.theme.currentIndex()]
        s.clamp()
        self.accept()


class UpdateBox(QGroupBox):
    """
    <summary>The Updates part of the About dialog: what the updater last said, and the buttons that apply now.</summary>
    <remarks>
    Follows the updater's changed signal, so it stays right while a check
    or a download runs. Update now and Restart go through the main window,
    which refuses while database work is running.
    </remarks>
    """

    def __init__(self, main: "MainWindow", updater: Updater):
        """
        <summary>Build the box and connect it to the updater, which outlives it.</summary>
        <param name="main">The window that starts the install and the restart.</param>
        <param name="updater">The running updater.</param>
        """
        super().__init__("Updates")
        self.updater = updater
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.install_btn = QPushButton("Update now")
        self.install_btn.clicked.connect(lambda: main.install_update())
        self.restart_btn = QPushButton("Restart Bakery")
        self.restart_btn.clicked.connect(lambda: main.restart_updated())
        self.notes_btn = QPushButton("Release notes")
        self.notes_btn.clicked.connect(lambda: updater.open_page())
        self.skip_btn = QPushButton("Not this version")
        self.skip_btn.clicked.connect(lambda: updater.skip())
        self.check_btn = QPushButton("Check now")
        self.check_btn.clicked.connect(lambda: updater.check())
        row = QHBoxLayout()
        for button in (self.install_btn, self.restart_btn, self.notes_btn, self.skip_btn, self.check_btn):
            button.setAutoDefault(False)
            row.addWidget(button)
        row.addStretch()
        self.daily = QCheckBox("Look for a new version once a day")
        self.daily.setChecked(updater.daily)
        self.daily.toggled.connect(updater.set_daily)
        layout = QVBoxLayout(self)
        layout.addWidget(self.message)
        layout.addLayout(row)
        layout.addWidget(self.daily)
        updater.changed.connect(self.refresh)
        self.refresh()

    def refresh(self) -> None:
        """<summary>Show the updater's message and only the buttons that would do something.</summary>"""
        u = self.updater
        installed = u.state == "installed"
        self.message.setText(u.message)
        self.install_btn.setVisible(u.can_install)
        self.restart_btn.setVisible(installed)
        self.notes_btn.setVisible(u.on_offer)
        self.skip_btn.setVisible(u.on_offer)
        self.check_btn.setVisible(not installed)
        self.check_btn.setEnabled(not u.busy)


class AboutDialog(QDialog):
    """<summary>What Bakery is, its version, where it keeps things, and the Updates box when there is an updater.</summary>"""

    def __init__(self, main: "MainWindow"):
        """<summary>Build the dialog from the window's stores and its updater.</summary>"""
        super().__init__(main)
        self.setWindowTitle(f"About {APP_NAME}")
        text = QLabel(f"<b>{APP_NAME}</b> {__version__}<br><br>"
                      "A SQL Server client for Debian family Linux: saved connections, a query editor, "
                      "a table browser and restore from .bak, including into a Docker container.<br><br>"
                      f"Connections are stored in <code>{html.escape(str(main.store.path))}</code> (no passwords). "
                      f"Remembered passwords are in <code>{html.escape(str(main.passwords.path))}</code>, owner only.")
        text.setWordWrap(True)
        logo = QLabel()
        logo.setPixmap(app_icon().pixmap(64, 64))
        top = QHBoxLayout()
        top.addWidget(logo, 0, Qt.AlignmentFlag.AlignTop)
        top.addWidget(text, 1)
        layout = QVBoxLayout(self)
        layout.addLayout(top)
        if main.updater is not None:
            layout.addWidget(UpdateBox(main, main.updater))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)
        self.setMinimumWidth(560)


class RestoreDialog(QDialog):
    """
    <summary>Restore a database from a .bak: pick the file, read its header and file list, choose the target name, confirm the MOVE targets, run it.</summary>
    <remarks>
    Two sources: a local file, which is copied into the connection's Docker
    container first, or a path the server can already see. Reading the
    header is a separate step from restoring so the user sees what the file
    is (source database, version, date, size) before choosing a name. The
    MOVE targets are editable in the table in case the server's data folder
    is not where SERVERPROPERTY says. All database work goes through the
    main window's queue so it shares the one connection.
    </remarks>
    """

    def __init__(self, main: "MainWindow"):
        super().__init__(main)
        self.main = main
        self.setWindowTitle("Restore a database from a backup")
        self.header: sql.BackupHeader | None = None
        self.files: list[sql.BackupFile] = []
        self.server_path = ""
        self.restored = False
        self._build()
        self._update_source()

    def _build(self) -> None:
        conn = self.main.connection
        has_container = bool(conn and conn.container)
        src = QGroupBox("Backup file")
        src_layout = QVBoxLayout(src)
        self.radio_local = QRadioButton(f"Local file, copied into the container '{conn.container}' first"
                                        if has_container else "Local file (needs a Docker container on the connection)")
        self.radio_local.setEnabled(has_container)
        self.radio_server = QRadioButton("A path the server can already read")
        (self.radio_local if has_container else self.radio_server).setChecked(True)
        self.radio_local.toggled.connect(self._update_source)
        row = QHBoxLayout()
        self.path = QLineEdit()
        self.browse = QPushButton(icon("document-open"), "Choose…")
        self.browse.clicked.connect(self._choose_file)
        self.read = QPushButton(icon("view-refresh"), "Read backup")
        self.read.clicked.connect(self._read_backup)
        row.addWidget(self.path, 1)
        row.addWidget(self.browse)
        row.addWidget(self.read)
        src_layout.addWidget(self.radio_local)
        src_layout.addWidget(self.radio_server)
        src_layout.addLayout(row)

        info = QGroupBox("What the backup holds")
        self.summary = QLabel("Read the backup to see its header.")
        self.summary.setWordWrap(True)
        self.summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        QVBoxLayout(info).addWidget(self.summary)

        target = QGroupBox("Restore as")
        form = QFormLayout(target)
        self.target = QLineEdit()
        self.target.textChanged.connect(self._retarget)
        self.replace = QCheckBox("Replace an existing database of this name (WITH REPLACE)")
        form.addRow("Database name", self.target)
        form.addRow("", self.replace)
        self.moves = QTableWidget(0, 3)
        self.moves.setHorizontalHeaderLabels(["Logical file", "Type", "Restore to"])
        self.moves.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.moves.verticalHeader().setVisible(False)
        self.moves.setMinimumHeight(110)
        form.addRow("Files", self.moves)

        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setTextVisible(False)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        buttons = QDialogButtonBox()
        self.restore_btn = buttons.addButton("Restore", QDialogButtonBox.ButtonRole.AcceptRole)
        self.restore_btn.setIcon(icon("document-revert"))
        self.restore_btn.setEnabled(False)
        self.close_btn = buttons.addButton(QDialogButtonBox.StandardButton.Close)
        buttons.accepted.connect(self._restore)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(src)
        layout.addWidget(info)
        layout.addWidget(target)
        layout.addWidget(self.progress)
        layout.addWidget(self.status)
        layout.addWidget(buttons)
        self.resize(760, 620)

    # -- source
    def _update_source(self) -> None:
        local = self.radio_local.isChecked()
        self.browse.setEnabled(local)
        self.path.setPlaceholderText("/path/to/backup.bak on this machine" if local
                                     else "/var/opt/mssql/backups/backup.bak on the server")

    def _choose_file(self) -> None:
        start = os.path.dirname(self.path.text()) or str(Path.home())
        path, _ = QFileDialog.getOpenFileName(self, "Choose a backup", start, "SQL Server backups (*.bak);;All files (*)")
        if path:
            self.path.setText(path)

    def _busy(self, on: bool, text: str = "") -> None:
        self.progress.setRange(0, 0 if on else 1)
        self.status.setText(text)
        for w in (self.read, self.browse, self.path, self.target, self.replace, self.radio_local, self.radio_server):
            w.setEnabled(not on)
        self.restore_btn.setEnabled(not on and self.header is not None and bool(self.target.text().strip()))
        self.close_btn.setEnabled(not on)
        if not on:
            self._update_source()

    def _read_backup(self) -> None:
        path = self.path.text().strip()
        if not path:
            QMessageBox.warning(self, self.windowTitle(), "Choose a backup file first.")
            return
        local = self.radio_local.isChecked()
        conn = self.main.connection
        settings = self.main.store.settings
        if local and not os.path.isfile(path):
            QMessageBox.warning(self, self.windowTitle(), f"Not a file: {path}")
            return
        self.header = None
        self.files = []
        self.moves.setRowCount(0)

        def work(session: Session):
            server_path = path
            if local:
                res = docker.copy_in(conn.container, path, settings.backup_dir)
                if not res.ok:
                    raise RuntimeError(res.output)
                server_path = res.output
            header = session.backup_header(server_path)
            files = session.backup_files(server_path)
            return server_path, header, files

        self._busy(True, "Copying the file into the container…" if local else "Reading the backup header…")
        self.main.run_db("Read backup", work, self._read_done, self._read_failed)

    def _read_done(self, result) -> None:
        self.server_path, self.header, self.files = result
        h = self.header
        size = f"{h.size_bytes / 1048576:,.1f} MB" if h.size_bytes else "unknown size"
        # The label is rich text and these values come from the backup file and the path typed, so escape them.
        e = html.escape
        self.summary.setText(
            f"<b>Database</b> {e(h.database_name or '?')} &nbsp; <b>Type</b> {e(h.backup_type or '?')}<br>"
            f"<b>Taken</b> {e(h.finished or '?')} on {e(h.server_name or '?')}<br>"
            f"<b>Server version</b> {h.version_name()} (major {h.major_version if h.major_version is not None else '?'}) "
            f"&nbsp; <b>Compatibility</b> {h.compatibility_level if h.compatibility_level is not None else '?'}<br>"
            f"<b>Collation</b> {e(h.collation or '?')} &nbsp; <b>Size</b> {size}<br>"
            f"<b>Read from</b> {e(self.server_path)}")
        problems = sql.restore_problems(h, self.main.session.info.major if self.main.session else None)
        if not self.target.text().strip():
            self.target.setText(h.database_name)
        else:
            self._retarget()
        if problems:
            self._busy(False, "Cannot restore: " + " ".join(problems))
            self.restore_btn.setEnabled(False)
            self.main.log_msg("Backup cannot be restored here: " + " ".join(problems), error=True)
            return
        info = self.main.session.info if self.main.session else None
        if h.major_version is not None and info and info.major and h.major_version < info.major:
            note = f"The backup is from {h.version_name()}; it will be upgraded to this server's version on restore. "
        else:
            note = ""
        self._busy(False, note + "Choose the target name, check the file paths, then press Restore.")
        self.main.log_msg(f"Backup read: {h.database_name or '?'} ({h.version_name()}, {size}) at {self.server_path}")

    def _read_failed(self, message: str) -> None:
        self._busy(False, "Could not read the backup: " + message)
        self.main.log_msg("Read backup failed: " + message, error=True)

    # -- target
    def _retarget(self, *_args) -> None:
        name = self.target.text().strip()
        self.restore_btn.setEnabled(self.header is not None and bool(name) and self.progress.maximum() == 1)
        if not self.files or not name:
            return
        info = self.main.session.info if self.main.session else None
        data_dir = (info.data_path if info and info.data_path else "/var/opt/mssql/data").rstrip("/")
        log_dir = (info.log_path if info and info.log_path else data_dir).rstrip("/")
        try:
            targets = sql.move_targets(self.files, name, data_dir, log_dir)
        except ValueError as exc:
            self.status.setText(str(exc))
            self.restore_btn.setEnabled(False)
            self.moves.setRowCount(0)
            return
        by_name = dict(targets)
        self.moves.setRowCount(len(self.files))
        for r, f in enumerate(self.files):
            for c, text in enumerate((f.logical_name, {"D": "data", "L": "log"}.get(f.file_type, f.file_type))):
                item = QTableWidgetItem(text)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.moves.setItem(r, c, item)
            self.moves.setItem(r, 2, QTableWidgetItem(by_name.get(f.logical_name, "")))

    def _collect_moves(self) -> list[tuple[str, str]]:
        out = []
        for r in range(self.moves.rowCount()):
            logical = self.moves.item(r, 0).text()
            target = (self.moves.item(r, 2).text() if self.moves.item(r, 2) else "").strip()
            if not target:
                raise ValueError(f"Give a path for '{logical}'.")
            out.append((logical, target))
        return out

    def _restore(self) -> None:
        name = self.target.text().strip()
        if not sql.valid_database_name(name):
            QMessageBox.warning(self, self.windowTitle(), "That is not a usable database name.")
            return
        try:
            moves = self._collect_moves()
        except ValueError as exc:
            QMessageBox.warning(self, self.windowTitle(), str(exc))
            return
        replace = self.replace.isChecked()
        path = self.server_path
        settings = self.main.store.settings

        def check(session: Session):
            return session.database_exists(name)

        def after_check(exists: bool) -> None:
            if exists and not replace:
                self._busy(False, f"A database called '{name}' already exists. Tick Replace to overwrite it, or choose another name.")
                return
            if exists and replace and settings.confirm_destructive:
                answer = QMessageBox.question(
                    self, "Replace database",
                    f"'{name}' already exists on this server. Restoring with REPLACE overwrites it and its data is gone.\n\n"
                    "Replace it?", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No)
                if answer != QMessageBox.StandardButton.Yes:
                    self._busy(False, "Not restored.")
                    return
            self._busy(True, f"Restoring '{name}'… this can take a while for a large backup.")
            self.main.log_msg(f"Restoring '{name}' from {path}" + (" with REPLACE" if replace else ""))
            self.main.run_db("Restore", lambda s: s.restore(name, path, moves, replace), self._restore_done,
                             self._restore_failed)

        self._busy(True, "Checking for an existing database…")
        self.main.run_db("Check database", check, after_check, self._restore_failed)

    def _restore_done(self, seconds: float) -> None:
        self.restored = True
        name = self.target.text().strip()
        self._busy(False, f"Restored '{name}' in {seconds:,.1f} seconds.")
        self.main.log_msg(f"Restored '{name}' in {seconds:,.1f} seconds.")
        self.main.refresh_tree()

    def _restore_failed(self, message: str) -> None:
        self._busy(False, "Restore failed: " + message)
        self.main.log_msg("Restore failed: " + message, error=True)

    def reject(self) -> None:
        """<summary>Refuse to close while the main window is still running this dialog's work.</summary>"""
        if self.progress.maximum() == 0:
            return
        super().reject()


# ------------------------------------------------------------------ tabs
class QueryTab(QWidget):
    """
    <summary>A query editor over a results area: one grid per result set and a messages pane, split vertically.</summary>
    <remarks>The editor text is split on GO lines and each batch is run in turn; the results of every batch land in the same tab, numbered, and the messages pane carries the row counts, any error and the elapsed time.</remarks>
    """

    def __init__(self, title: str, database: str, text: str = "", parent=None):
        super().__init__(parent)
        self.title = title
        self.database = database
        self.results: list[ResultSet] = []
        self.editor = QPlainTextEdit()
        self.editor.setFont(mono_font())
        self.editor.setPlainText(text)
        self.editor.setPlaceholderText("Type T-SQL here and press F5 to run. GO on its own line separates batches.")
        self.editor.setTabStopDistance(4 * self.editor.fontMetrics().horizontalAdvance(" "))
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.messages = QPlainTextEdit()
        self.messages.setReadOnly(True)
        self.messages.setFont(mono_font())
        self.tabs.addTab(self.messages, "Messages")
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.editor)
        splitter.addWidget(self.tabs)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 2)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(splitter)

    def selected_or_all(self) -> str:
        """<summary>The selected text if there is one, like SSMS, else the whole editor.</summary>"""
        cursor = self.editor.textCursor()
        return cursor.selectedText().replace(" ", "\n") if cursor.hasSelection() else self.editor.toPlainText()

    def show_results(self, results: list[BatchResult]) -> None:
        """<summary>Replace the grids and messages with the outcome of a run.</summary>"""
        while self.tabs.count() > 1:
            w = self.tabs.widget(1)
            self.tabs.removeTab(1)
            w.deleteLater()
        self.results = []
        lines = []
        total = 0.0
        n = 0
        for b, batch in enumerate(results, 1):
            total += batch.seconds
            for rs in batch.sets:
                if rs.columns:
                    n += 1
                    grid = make_grid()
                    fill_grid(grid, rs)
                    self.tabs.addTab(grid, f"Result {n}")
                    self.results.append(rs)
                    lines.append(f"({len(rs.rows)}{'+' if rs.truncated else ''} {'row' if len(rs.rows) == 1 and not rs.truncated else 'rows'} returned)")
                    if rs.truncated:
                        lines.append("    The result was cut at the rows kept per query setting.")
                elif rs.rowcount >= 0:
                    lines.append(f"({rs.rowcount} {'row' if rs.rowcount == 1 else 'rows'} affected)")
                else:
                    lines.append("Commands completed successfully.")
            if batch.error:
                lines.append(f"Batch {b} failed: {batch.error}")
        lines.append(f"Done in {total:,.2f} s.")
        self.messages.setPlainText("\n".join(lines))
        if n and not any(b.error for b in results):
            self.tabs.setCurrentIndex(1)
        else:
            self.tabs.setCurrentIndex(0)

    def current_result(self) -> ResultSet | None:
        """<summary>The result set whose grid is showing, or None when Messages is current.</summary>"""
        idx = self.tabs.currentIndex() - 1
        return self.results[idx] if 0 <= idx < len(self.results) else None


class BrowseTab(QWidget):
    """
    <summary>Pages through one table: a filter and order box, page buttons and the grid.</summary>
    <remarks>The filter and order boxes take raw T-SQL. A bad expression shows the server's error in the status label and leaves the previous page in place. The count is fetched with each page so the label can say "rows 1 to 200 of 12,345" under the current filter.</remarks>
    """

    def __init__(self, main: "MainWindow", database: str, schema: str, table: str, parent=None):
        super().__init__(parent)
        self.main = main
        self.database, self.schema, self.table = database, schema, table
        self.key_columns: list[str] = []
        self.offset = 0
        self.total = 0
        self.result = ResultSet()
        top = QHBoxLayout()
        self.where = QLineEdit()
        self.where.setPlaceholderText("WHERE … (T-SQL, optional)")
        self.where.returnPressed.connect(self.first)
        self.order = QLineEdit()
        self.order.setPlaceholderText("ORDER BY … (optional, defaults to the primary key)")
        self.order.returnPressed.connect(self.first)
        self.apply = QPushButton(icon("view-filter"), "Apply")
        self.apply.clicked.connect(self.first)
        top.addWidget(QLabel("Filter"))
        top.addWidget(self.where, 3)
        top.addWidget(QLabel("Order"))
        top.addWidget(self.order, 2)
        top.addWidget(self.apply)
        nav = QHBoxLayout()
        self.btn_first = QPushButton(icon("go-first"), "")
        self.btn_prev = QPushButton(icon("go-previous"), "")
        self.btn_next = QPushButton(icon("go-next"), "")
        self.btn_last = QPushButton(icon("go-last"), "")
        for b, slot in ((self.btn_first, self.first), (self.btn_prev, self.prev), (self.btn_next, self.next),
                        (self.btn_last, self.last)):
            b.clicked.connect(slot)
            b.setFixedWidth(36)
            nav.addWidget(b)
        self.label = QLabel("")
        nav.addWidget(self.label, 1)
        self.columns_btn = QPushButton(icon("view-list-details"), "Columns")
        self.columns_btn.clicked.connect(self.show_columns)
        nav.addWidget(self.columns_btn)
        self.grid = make_grid()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.addLayout(top)
        layout.addLayout(nav)
        layout.addWidget(self.grid, 1)

    @property
    def page_size(self) -> int:
        return self.main.store.settings.page_size

    def load(self, offset: int = 0) -> None:
        """<summary>Fetch one page and the count under the current filter and order; the key columns are read on the first load.</summary>
        <remarks>The tab's own buttons stay live after a disconnect, unlike the toolbar actions, so a missing session is reported here rather than surfacing as a driver error from the worker.</remarks>"""
        if self.main.session is None:
            self.label.setText("Not connected. Connect to the server again to page this table.")
            return
        db, sc, tb = self.database, self.schema, self.table
        where, order = self.where.text(), self.order.text()
        size = self.page_size
        need_keys = not self.key_columns and not getattr(self, "_keys_read", False)
        keys = self.key_columns

        def work(session: Session):
            k = session.key_columns(db, sc, tb) if need_keys else keys
            total = session.count(db, sc, tb, where)
            page = session.page(db, sc, tb, max(0, min(offset, max(0, total - 1))), size, where, order, k)
            return k, total, page

        def done(result) -> None:
            if not alive(self):
                return
            self.key_columns, self.total, self.result = result
            self._keys_read = True
            self.offset = max(0, min(offset, max(0, self.total - 1)))
            fill_grid(self.grid, self.result)
            first = self.offset + 1 if self.result.rows else 0
            last = self.offset + len(self.result.rows)
            self.label.setText(f"rows {first:,} to {last:,} of {self.total:,}")
            self._buttons()

        def failed(message: str) -> None:
            self.main.log_msg(f"Browse {sc}.{tb}: {message}", error=True)
            if not alive(self):
                return
            self.label.setText("Error: " + message)
            self._buttons()

        self.label.setText("Loading…")
        for b in (self.btn_first, self.btn_prev, self.btn_next, self.btn_last, self.apply):
            b.setEnabled(False)
        self.main.run_db(f"Browse {sc}.{tb}", work, done, failed)

    def _buttons(self) -> None:
        size = self.page_size
        self.apply.setEnabled(True)
        self.btn_first.setEnabled(self.offset > 0)
        self.btn_prev.setEnabled(self.offset > 0)
        self.btn_next.setEnabled(self.offset + size < self.total)
        self.btn_last.setEnabled(self.offset + size < self.total)

    def first(self) -> None:
        self.load(0)

    def prev(self) -> None:
        self.load(max(0, self.offset - self.page_size))

    def next(self) -> None:
        self.load(self.offset + self.page_size)

    def last(self) -> None:
        size = self.page_size
        self.load(((max(self.total, 1) - 1) // size) * size)

    def show_columns(self) -> None:
        """<summary>Open a query tab listing the table's columns, types and key membership.</summary>"""
        self.main.open_query(f"Columns of {self.schema}.{self.table}", self.database,
                             sql.columns_sql(self.database, self.schema, self.table), run=True)


# ------------------------------------------------------------------ query designer
DATE_TYPES = ("date",)
DATETIME_TYPES = ("datetime", "datetime2", "smalldatetime", "datetimeoffset")
TIME_TYPES = ("time",)
INT_TYPES = ("int", "bigint", "smallint", "tinyint")


def value_editor(type_name: str, op: str, text: str = "") -> QWidget:
    """
    <summary>An input widget for a WHERE value that suits the column type: calendar popups for dates, a time picker, true or false for bit, validated numbers, else text. IN and NOT IN always get a text box for the comma list.</summary>
    <param name="text">A previous value to carry over where it parses; dates are read as ISO.</param>
    """
    t = type_name.lower()
    if op in ("IN", "NOT IN"):
        e = QLineEdit(text)
        e.setPlaceholderText("value, value, value")
        return e
    if t in DATE_TYPES:
        e = QDateEdit()
        e.setCalendarPopup(True)
        e.setDisplayFormat("dd/MM/yyyy")
        d = QDate.fromString(text[:10], "yyyy-MM-dd")
        e.setDate(d if d.isValid() else QDate.currentDate())
        return e
    if t in DATETIME_TYPES:
        e = QDateTimeEdit()
        e.setCalendarPopup(True)
        e.setDisplayFormat("dd/MM/yyyy HH:mm:ss")
        d = QDateTime.fromString(text[:19], "yyyy-MM-dd HH:mm:ss")
        e.setDateTime(d if d.isValid() else QDateTime.currentDateTime())
        return e
    if t in TIME_TYPES:
        e = QTimeEdit()
        e.setDisplayFormat("HH:mm:ss")
        if text:
            e.setTime(e.time().fromString(text[:8], "HH:mm:ss"))
        return e
    if t == "bit":
        e = QComboBox()
        e.addItem("true (1)", "1")
        e.addItem("false (0)", "0")
        if text.strip() == "0":
            e.setCurrentIndex(1)
        return e
    e = QLineEdit(text)
    if t in INT_TYPES:
        e.setValidator(QIntValidator())
        e.setPlaceholderText("whole number")
    elif t in sql.NUMERIC_TYPES:
        v = QDoubleValidator()
        v.setLocale(QLocale.c())
        v.setNotation(QDoubleValidator.Notation.StandardNotation)
        e.setValidator(v)
        e.setPlaceholderText("number")
    return e


def editor_value(editor: QWidget | None) -> str:
    """<summary>The value an editor holds as the text the SQL builder wants: ISO dates and times, 1 or 0 for bit, the text otherwise.</summary>"""
    if editor is None:
        return ""
    if isinstance(editor, QDateEdit):
        return editor.date().toString("yyyy-MM-dd")
    if isinstance(editor, QTimeEdit):
        return editor.time().toString("HH:mm:ss")
    if isinstance(editor, QDateTimeEdit):
        return editor.dateTime().toString("yyyy-MM-dd HH:mm:ss")
    if isinstance(editor, QComboBox):
        return str(editor.currentData() or "")
    if isinstance(editor, QLineEdit):
        return editor.text()
    return ""


def connect_editor(editor: QWidget, slot: Callable) -> None:
    """<summary>Call slot whenever the editor's value changes, whichever kind it is.</summary>"""
    for name in ("dateTimeChanged", "timeChanged", "currentIndexChanged", "textChanged"):
        signal = getattr(editor, name, None)
        if signal is not None:
            signal.connect(lambda *_a: slot())
            return


class AddTableDialog(QDialog):
    """<summary>Pick a table to add to a design, the join kind, and which table already in the design it joins to.</summary>"""

    def __init__(self, tables: list[dict], existing: list[sql.DesignTable], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Add table")
        self.table = QComboBox()
        for t in tables:
            self.table.addItem(f"{t['schema']}.{t['name']}" + ("  (view)" if str(t.get("kind")) == "VIEW" else ""),
                               (str(t["schema"]), str(t["name"])))
        self.kind = QComboBox()
        self.kind.addItems(["Inner join", "Left join"])
        self.to = QComboBox()
        for t in existing:
            self.to.addItem(f"{t.alias}: {t.schema}.{t.name}", t.alias)
        form = QFormLayout(self)
        form.addRow("Table", self.table)
        if existing:
            form.addRow("Join", self.kind)
            form.addRow("Join to", self.to)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def chosen(self) -> tuple[str, str, str, str | None]:
        """<summary>(schema, name, join kind, alias joined to or None for the first table).</summary>"""
        schema, name = self.table.currentData()
        kind = "LEFT" if self.kind.currentIndex() == 1 else "INNER"
        return schema, name, kind, self.to.currentData() if self.to.count() else None


class JoinDialog(QDialog):
    """<summary>Pick the column pair for a join when no foreign key links the two tables.</summary>"""

    def __init__(self, new: sql.DesignTable, new_cols: list[str], other: sql.DesignTable, other_cols: list[str],
                 parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Join {new.alias} to {other.alias}")
        self.new, self.other = new, other
        self.left = QComboBox()
        self.left.addItems(new_cols)
        self.right = QComboBox()
        self.right.addItems(other_cols)
        shared = [c for c in new_cols if c in other_cols]
        if shared:
            self.left.setCurrentText(shared[0])
            self.right.setCurrentText(shared[0])
        form = QFormLayout(self)
        form.addRow(QLabel(f"No foreign key links {new.schema}.{new.name} to {other.schema}.{other.name}. "
                           "Choose the columns to match; the ON text can be edited afterwards."))
        form.addRow(f"{new.alias}: {new.schema}.{new.name}", self.left)
        form.addRow(f"{other.alias}: {other.schema}.{other.name}", self.right)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def on_text(self) -> str:
        """<summary>The ON clause for the chosen pair.</summary>"""
        return (f"{sql.column_ref(self.new.alias, self.left.currentText())} = "
                f"{sql.column_ref(self.other.alias, self.right.currentText())}")


class JoinEditDialog(QDialog):
    """<summary>Edit an existing join: the kind and the raw ON text.</summary>"""

    def __init__(self, t: sql.DesignTable, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Join for {t.alias}: {t.schema}.{t.name}")
        self.kind = QComboBox()
        self.kind.addItems(["Inner join", "Left join"])
        self.kind.setCurrentIndex(1 if t.join_kind == "LEFT" else 0)
        self.on = QLineEdit(t.on_text)
        self.on.setFont(mono_font())
        self.on.setMinimumWidth(420)
        form = QFormLayout(self)
        form.addRow("Join", self.kind)
        form.addRow("ON", self.on)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def apply(self, t: sql.DesignTable) -> None:
        """<summary>Write the dialog's values back into the table.</summary>"""
        t.join_kind = "LEFT" if self.kind.currentIndex() == 1 else "INNER"
        t.on_text = self.on.text()


JOIN_PAIR = re.compile(r"(\w+)\.\[((?:[^\]]|\]\])+)\]\s*=\s*(\w+)\.\[((?:[^\]]|\]\])+)\]")


def join_pairs(on_text: str) -> list[tuple[str, str, str, str]]:
    """<summary>(alias, column, alias, column) for every "a.[x] = b.[y]" in an ON clause; anything else in the text is ignored for drawing.</summary>"""
    return [(a, ca.replace("]]", "]"), b, cb.replace("]]", "]")) for a, ca, b, cb in JOIN_PAIR.findall(on_text)]


class TableBox(QGraphicsItem):
    """
    <summary>A draggable box on the design canvas: a title bar with the alias and name, then one row per column with a tick box for output.</summary>
    <remarks>Clicking in the tick square toggles the column; clicking elsewhere drags. Primary key columns show a key glyph. The canvas is told about moves so the join lines follow.</remarks>
    """
    WIDTH = 200
    HEAD = 24
    ROW = 19
    TICK = 20

    def __init__(self, canvas: "DesignCanvas", table: sql.DesignTable, columns: list[dict]):
        super().__init__()
        self.canvas = canvas
        self.table = table
        self.columns = columns
        self.ticks: dict[str, bool] = {str(c["column"]): False for c in columns}
        self.setFlags(QGraphicsItem.GraphicsItemFlag.ItemIsMovable | QGraphicsItem.GraphicsItemFlag.ItemIsSelectable
                      | QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges)
        self.setZValue(1)

    def boundingRect(self) -> QRectF:  # noqa: N802
        return QRectF(0, 0, self.WIDTH, self.HEAD + self.ROW * max(1, len(self.columns)) + 4)

    def paint(self, painter: QPainter, _option, _widget=None) -> None:
        r = self.boundingRect()
        pal = self.canvas.palette()
        accent, base, text = pal.highlight().color(), pal.base().color(), pal.text().color()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(accent if self.isSelected() else pal.mid().color(), 2 if self.isSelected() else 1))
        painter.setBrush(QBrush(base))
        painter.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), 4, 4)
        painter.setBrush(QBrush(accent))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(QRectF(0.5, 0.5, r.width() - 1, self.HEAD), 4, 4)
        painter.drawRect(QRectF(0.5, self.HEAD / 2, r.width() - 1, self.HEAD / 2))
        painter.setPen(pal.highlightedText().color())
        font = painter.font()
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(QRectF(6, 0, r.width() - 12, self.HEAD), int(Qt.AlignmentFlag.AlignVCenter),
                         f"{self.table.alias}: {self.table.schema}.{self.table.name}")
        font.setBold(False)
        painter.setFont(font)
        y = self.HEAD + 2
        for c in self.columns:
            name = str(c["column"])
            box = QRectF(5, y + 3, 12, 12)
            painter.setPen(QPen(pal.mid().color()))
            painter.setBrush(QBrush(GREEN if self.ticks.get(name) else base))
            painter.drawRect(box)
            if self.ticks.get(name):
                painter.setPen(QPen(QColor("white"), 2))
                painter.drawLine(QPointF(7.5, y + 9), QPointF(10.5, y + 12.5))
                painter.drawLine(QPointF(10.5, y + 12.5), QPointF(15, y + 6))
            painter.setPen(text)
            label = name + ("  ★" if c.get("pk") else "")
            painter.drawText(QRectF(self.TICK + 2, y, r.width() - self.TICK - 60, self.ROW),
                             int(Qt.AlignmentFlag.AlignVCenter), painter.fontMetrics().elidedText(
                                 label, Qt.TextElideMode.ElideRight, int(r.width() - self.TICK - 62)))
            painter.setPen(GREY)
            painter.drawText(QRectF(r.width() - 58, y, 54, self.ROW),
                             int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight), str(c.get("type", ""))[:10])
            y += self.ROW

    def row_at(self, pos: QPointF) -> str | None:
        """<summary>The column name under a point in item coordinates, or None for the title bar.</summary>"""
        idx = int((pos.y() - self.HEAD - 2) // self.ROW)
        if 0 <= idx < len(self.columns) and pos.y() >= self.HEAD:
            return str(self.columns[idx]["column"])
        return None

    def anchor(self, column: str, side: str) -> QPointF:
        """<summary>Scene point at the left or right edge of a column's row, or the title bar when the column is unknown.</summary>"""
        names = [str(c["column"]) for c in self.columns]
        y = self.HEAD / 2 if column not in names else self.HEAD + 2 + self.ROW * names.index(column) + self.ROW / 2
        return self.mapToScene(QPointF(0 if side == "left" else self.WIDTH, y))

    def mousePressEvent(self, event) -> None:  # noqa: N802
        col = self.row_at(event.pos())
        if col is not None and event.pos().x() < self.TICK and event.button() == Qt.MouseButton.LeftButton:
            self.ticks[col] = not self.ticks.get(col, False)
            self.update()
            self.canvas.changed()
            event.accept()
            return
        super().mousePressEvent(event)

    def itemChange(self, change, value):  # noqa: N802
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            self.canvas.update_lines()
        return super().itemChange(change, value)

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        menu = QMenu()
        tick_all = menu.addAction("Tick every column")
        untick = menu.addAction("Untick every column")
        menu.addSeparator()
        edit = menu.addAction("Edit join…") if self.table.on_text or self.canvas.boxes.index(self) > 0 else None
        remove = menu.addAction("Remove table")
        chosen = menu.exec(event.screenPos())
        if chosen is tick_all or chosen is untick:
            for k in self.ticks:
                self.ticks[k] = chosen is tick_all
            self.update()
            self.canvas.changed()
        elif chosen is remove:
            self.canvas.remove_requested(self.table.alias)
        elif edit is not None and chosen is edit:
            self.canvas.edit_join(self.table.alias)


class JoinLine(QGraphicsPathItem):
    """<summary>The line between two boxes for one join, one curve per column pair, with the join kind written at the middle; double click edits it.</summary>"""

    def __init__(self, canvas: "DesignCanvas", table: sql.DesignTable, pairs: list[tuple[TableBox, str, TableBox, str]]):
        super().__init__()
        self.canvas = canvas
        self.table = table
        self.pairs = pairs
        self.label = QGraphicsSimpleTextItem(self)
        self.label.setBrush(QBrush(canvas.palette().highlight().color()))
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable)
        self.setZValue(0)
        self.update_path()

    def update_path(self) -> None:
        """<summary>Recompute the curves from the boxes' current positions, leaving from the facing edges.</summary>"""
        path = QPainterPath()
        mid = None
        for a, ca, b, cb in self.pairs:
            left_first = a.scenePos().x() + TableBox.WIDTH / 2 <= b.scenePos().x() + TableBox.WIDTH / 2
            p1 = a.anchor(ca, "right" if left_first else "left")
            p2 = b.anchor(cb, "left" if left_first else "right")
            dx = max(40.0, abs(p2.x() - p1.x()) / 2)
            c1 = QPointF(p1.x() + (dx if left_first else -dx), p1.y())
            c2 = QPointF(p2.x() + (-dx if left_first else dx), p2.y())
            path.moveTo(p1)
            path.cubicTo(c1, c2, p2)
            path.addEllipse(p1, 3, 3)
            path.addEllipse(p2, 3, 3)
            if mid is None:
                mid = QPointF((p1.x() + p2.x()) / 2, (p1.y() + p2.y()) / 2)
        self.setPath(path)
        self.label.setText("left" if self.table.join_kind == "LEFT" else "inner")
        if mid is not None:
            self.label.setPos(mid.x() - self.label.boundingRect().width() / 2, mid.y() - 16)
        self.setPen(QPen(QColor("#e67e22") if self.isSelected() else self.canvas.palette().highlight().color(), 2))

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        self.canvas.edit_join(self.table.alias)
        event.accept()

    def itemChange(self, change, value):  # noqa: N802
        if change == QGraphicsItem.GraphicsItemChange.ItemSelectedHasChanged:
            self.update_path()
        return super().itemChange(change, value)


class DesignCanvas(QGraphicsView):
    """
    <summary>The diagram pane of the designer: boxes for the tables in the design and lines for the joins.</summary>
    <remarks>The tab owns the design; the canvas only draws it and reports back through the three callbacks (a tick changed, remove this alias, edit this alias's join). Join lines are rebuilt from the ON text by pattern, so an ON clause typed by hand that is not "a.[x] = b.[y]" pairs still draws as a line between the title bars.</remarks>
    """

    def __init__(self, on_changed: Callable[[], None], on_remove: Callable[[str], None], on_edit_join: Callable[[str], None],
                 on_add: Callable[[], None], on_drop: Callable[[str, str, str, QPointF], None], parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setDragMode(QGraphicsView.DragMode.RubberBandDrag)
        self.setBackgroundBrush(QBrush(self.palette().alternateBase().color()))
        self.setAcceptDrops(True)
        self.dropped = on_drop
        self.boxes: list[TableBox] = []
        self.lines: list[JoinLine] = []
        self.changed = on_changed
        self.remove_requested = on_remove
        self.edit_join = on_edit_join
        self.add_requested = on_add
        self.setMinimumHeight(180)

    def box_for(self, alias: str) -> TableBox | None:
        return next((b for b in self.boxes if b.table.alias == alias), None)

    def add_box(self, table: sql.DesignTable, columns: list[dict], pos: QPointF | None = None) -> TableBox:
        """<summary>Place a new box at the given scene point, or to the right of the last one staggered so lines are visible, and redraw the lines.</summary>"""
        box = TableBox(self, table, columns)
        n = len(self.boxes)
        box.setPos(pos if pos is not None else QPointF(30 + n * (TableBox.WIDTH + 70), 30 + (n % 2) * 50))
        self._scene.addItem(box)
        self.boxes.append(box)
        self.rebuild_lines()
        return box

    def remove_box(self, alias: str) -> None:
        box = self.box_for(alias)
        if box is not None:
            self._scene.removeItem(box)
            self.boxes.remove(box)
        self.rebuild_lines()

    def rebuild_lines(self) -> None:
        """<summary>Drop every line and draw one per joined table from its ON text.</summary>"""
        for line in self.lines:
            self._scene.removeItem(line)
        self.lines = []
        for box in self.boxes[1:]:
            t = box.table
            pairs = []
            for a, ca, b, cb in join_pairs(t.on_text):
                ba, bb = self.box_for(a), self.box_for(b)
                if ba is not None and bb is not None:
                    pairs.append((ba, ca, bb, cb))
            if not pairs:
                aliases = [a for a in re.findall(r"\b(t\d+)\b", t.on_text) if a != t.alias]
                other = self.box_for(aliases[0]) if aliases else (self.boxes[0] if self.boxes[0] is not box else None)
                if other is None:
                    continue
                pairs = [(box, "", other, "")]
            line = JoinLine(self, t, pairs)
            self._scene.addItem(line)
            self.lines.append(line)
        self.update_lines()

    def update_lines(self) -> None:
        for line in self.lines:
            line.update_path()
        rect = self._scene.itemsBoundingRect().adjusted(-40, -40, 40, 40)
        self._scene.setSceneRect(rect.united(QRectF(0, 0, self.viewport().width(), self.viewport().height())))

    def ticked(self) -> list[tuple[str, str]]:
        """<summary>(alias, column) for every ticked row, in box then column order.</summary>"""
        out = []
        for box in self.boxes:
            for c in box.columns:
                name = str(c["column"])
                if box.ticks.get(name):
                    out.append((box.table.alias, name))
        return out

    def selected_alias(self) -> str | None:
        for item in self._scene.selectedItems():
            if isinstance(item, TableBox):
                return item.table.alias
        return None

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        if self.itemAt(event.pos()) is not None:
            super().contextMenuEvent(event)
            return
        menu = QMenu(self)
        add = menu.addAction(icon("list-add"), "Add table…")
        if menu.exec(event.globalPos()) is add:
            self.add_requested()

    def changeEvent(self, event) -> None:  # noqa: N802
        if event.type() == event.Type.PaletteChange:
            self.setBackgroundBrush(QBrush(self.palette().alternateBase().color()))
            for line in self.lines:
                line.label.setBrush(QBrush(self.palette().highlight().color()))
            self.update_lines()
            self._scene.update()
        super().changeEvent(event)

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasFormat(TABLE_MIME):
            event.acceptProposedAction()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasFormat(TABLE_MIME):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802
        """<summary>A table dragged from the server tree lands as a new box where it was dropped.</summary>"""
        if not event.mimeData().hasFormat(TABLE_MIME):
            return
        try:
            database, schema, name = json.loads(bytes(event.mimeData().data(TABLE_MIME)).decode("utf-8"))
        except (ValueError, TypeError):
            return
        event.acceptProposedAction()
        self.dropped(str(database), str(schema), str(name), self.mapToScene(event.position().toPoint()))

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Delete and self.selected_alias():
            self.remove_requested(self.selected_alias())
            return
        super().keyPressEvent(event)


class DesignerTab(QWidget):
    """
    <summary>A visual query builder: a diagram of table boxes joined by lines, a WHERE grid, an ORDER BY grid, the generated SELECT and its result.</summary>
    <remarks>
    The design is rebuilt from the widgets on every change and the SQL
    preview updated, so what runs is always what is shown. Joins are
    suggested from the database's foreign keys when a table is added and
    fall back to a column pair dialog; double clicking a join line edits
    the kind and the ON text, which stays raw T-SQL like the browser's
    filter box. Columns are ticked in the boxes. Values in the WHERE grid
    are quoted or checked as numbers from the column type. Catalogue reads
    (columns, foreign keys, the table list) go through the main window's
    queue like everything else.
    </remarks>
    """

    def __init__(self, main: "MainWindow", database: str, parent=None):
        super().__init__(parent)
        self.main = main
        self.database = database
        self.design = sql.Design(database)
        self.columns_by_alias: dict[str, list[dict]] = {}
        self.fks: list[dict] | None = None
        self.all_tables: list[dict] | None = None
        self.result = ResultSet()
        self._build()
        self.refresh_sql()

    # -- construction
    def _build(self) -> None:
        self.canvas = DesignCanvas(self.refresh_sql, self.remove_table, self.edit_join, self.add_table, self.on_drop)
        self.add_table_btn = QPushButton(icon("list-add"), "Add table…")
        self.add_table_btn.clicked.connect(self.add_table)
        self.remove_table_btn = QPushButton(icon("list-remove"), "Remove table")
        self.remove_table_btn.clicked.connect(lambda: self.remove_table(None))
        hint = QLabel("Drag a table in from the tree, or Add table. Tick columns in the boxes; double click a "
                      "line to edit the join. No ticks means every column.")
        hint.setStyleSheet(f"color: {GREY.name()}")
        tables_box = self._group("Tables", self.canvas, [self.add_table_btn, self.remove_table_btn, hint])

        self.where = QTableWidget(0, 5)
        self.where.setHorizontalHeaderLabels(["And/Or", "Column", "Operator", "Value", "Value 2"])
        self.where.horizontalHeader().setStretchLastSection(True)
        self.where.verticalHeader().setVisible(False)
        self.where.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.where.verticalHeader().setDefaultSectionSize(30)
        self.where.itemChanged.connect(lambda _i: self.refresh_sql())
        add_cond = QPushButton(icon("list-add"), "Add condition")
        add_cond.clicked.connect(self.add_condition)
        rem_cond = QPushButton(icon("list-remove"), "Remove")
        rem_cond.clicked.connect(lambda: self._remove_row(self.where))
        where_box = self._group("Where", self.where, [add_cond, rem_cond])

        self.order = QTableWidget(0, 2)
        self.order.setHorizontalHeaderLabels(["Column", "Direction"])
        self.order.horizontalHeader().setStretchLastSection(True)
        self.order.verticalHeader().setVisible(False)
        self.order.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.order.verticalHeader().setDefaultSectionSize(30)
        add_ord = QPushButton(icon("list-add"), "Add order")
        add_ord.clicked.connect(self.add_order)
        rem_ord = QPushButton(icon("list-remove"), "Remove")
        rem_ord.clicked.connect(lambda: self._remove_row(self.order))
        self.top = QSpinBox()
        self.top.setRange(0, 1000000)
        self.top.setValue(1000)
        self.top.setSpecialValueText("all rows")
        self.top.valueChanged.connect(lambda _v: self.refresh_sql())
        order_box = self._group("Order by", self.order, [add_ord, rem_ord, QLabel("   Top"), self.top])

        grids = QSplitter(Qt.Orientation.Horizontal)
        grids.addWidget(where_box)
        grids.addWidget(order_box)
        grids.setStretchFactor(0, 3)
        grids.setStretchFactor(1, 2)
        grids.setSizes([760, 840])
        upper = QSplitter(Qt.Orientation.Vertical)
        upper.addWidget(tables_box)
        upper.addWidget(grids)
        upper.setStretchFactor(0, 3)
        upper.setStretchFactor(1, 2)
        upper.setSizes([330, 260])

        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setFont(mono_font())
        self.status = QLabel("")
        self.run_btn = QPushButton(icon("media-playback-start"), "Run")
        self.run_btn.clicked.connect(self.run)
        open_btn = QPushButton(icon("document-new"), "Open in query tab")
        open_btn.clicked.connect(self.open_in_query)
        copy_btn = QPushButton(icon("edit-copy"), "Copy SQL")
        copy_btn.clicked.connect(lambda: QApplication.clipboard().setText(self.preview.toPlainText()))
        self.status.setWordWrap(True)
        bar = QHBoxLayout()
        bar.addWidget(self.run_btn)
        bar.addWidget(open_btn)
        bar.addWidget(copy_btn)
        bar.addStretch(1)
        sql_widget = QWidget()
        sql_widget.setMinimumWidth(380)
        sql_layout = QVBoxLayout(sql_widget)
        sql_layout.setContentsMargins(0, 0, 0, 0)
        sql_layout.addLayout(bar)
        sql_layout.addWidget(self.preview, 1)
        sql_layout.addWidget(self.status)
        self.grid = make_grid()
        lower = QSplitter(Qt.Orientation.Horizontal)
        lower.addWidget(sql_widget)
        lower.addWidget(self.grid)
        lower.setStretchFactor(0, 2)
        lower.setStretchFactor(1, 3)
        lower.setSizes([600, 1000])

        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(upper)
        split.addWidget(lower)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        split.setSizes([600, 370])
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.addWidget(split)

    @staticmethod
    def _group(title: str, widget: QWidget, buttons: list[QWidget]) -> QGroupBox:
        """<summary>A titled box holding one widget with a row of buttons under it.</summary>"""
        box = QGroupBox(title)
        v = QVBoxLayout(box)
        v.setContentsMargins(4, 4, 4, 4)
        v.addWidget(widget, 1)
        h = QHBoxLayout()
        for b in buttons:
            h.addWidget(b)
        h.addStretch(1)
        v.addLayout(h)
        return box

    # -- catalogue
    def _ensure_catalogue(self, then: Callable[[], None]) -> None:
        """<summary>Read the table list and foreign keys once, then continue.</summary>"""
        if self.all_tables is not None and self.fks is not None:
            then()
            return
        db = self.database

        def work(session: Session):
            return session.tables(db), session.foreign_keys(db)

        def done(result) -> None:
            if not alive(self):
                return
            self.all_tables, self.fks = result
            then()

        self.main.run_db("Reading tables", work, done, self._failed)

    def _failed(self, message: str) -> None:
        self.main.log_msg(f"Designer: {message}", error=True)
        if alive(self):
            self.status.setText("Error: " + message)

    def add_table(self) -> None:
        """<summary>Open the Add table dialog and add the chosen table with a join.</summary>"""
        def go() -> None:
            dlg = AddTableDialog(self.all_tables or [], self.design.tables, self)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            schema, name, kind, to_alias = dlg.chosen()
            self.add_table_named(schema, name, kind, to_alias)

        self._ensure_catalogue(go)

    def on_drop(self, database: str, schema: str, name: str, pos: QPointF) -> None:
        """<summary>A table dropped from the tree joins the first table in the design, or starts it; a table from another database is refused.</summary>"""
        if database != self.database:
            self.status.setText(f"{schema}.{name} is in {database}; this designer is for {self.database}.")
            return
        to_alias = self.design.tables[0].alias if self.design.tables else None
        self.add_table_named(schema, name, "INNER", to_alias, pos)

    def add_table_named(self, schema: str, name: str, kind: str = "INNER", to_alias: str | None = None,
                        pos: QPointF | None = None) -> None:
        """<summary>Add a table by name: read its columns, suggest or ask for the join, then draw its box.</summary>
        <remarks>The alias is given out when the columns arrive, not when the request is queued: two tables added
        before the first read returns would otherwise both get the same alias.</remarks>"""
        new = sql.DesignTable(schema, name, "", kind)
        db = self.database

        def work(session: Session):
            fks = self.fks if self.fks is not None else session.foreign_keys(db)
            return session.columns(db, schema, name), fks

        def done(result) -> None:
            if not alive(self):
                return
            cols, self.fks = result
            new.alias = sql.next_alias(self.design.tables)
            self.columns_by_alias[new.alias] = cols
            if to_alias:
                others = [t for t in self.design.tables if t.alias == to_alias] + \
                         [t for t in self.design.tables if t.alias != to_alias]
                hit = sql.suggest_join(self.fks or [], new, others)
                if hit is not None:
                    new.on_text = hit[1]
                else:
                    other = others[0]
                    dlg = JoinDialog(new, [str(c["column"]) for c in cols], other,
                                     [str(c["column"]) for c in self.columns_by_alias.get(other.alias, [])], self)
                    if dlg.exec() != QDialog.DialogCode.Accepted:
                        self.columns_by_alias.pop(new.alias, None)
                        return
                    new.on_text = dlg.on_text()
            self.design.tables.append(new)
            self.canvas.add_box(new, cols, pos)
            self._refill_combos()
            self.refresh_sql()

        self.main.run_db(f"Reading columns of {name}", work, done, self._failed)

    def edit_join(self, alias: str) -> None:
        """<summary>Open the join dialog for a table's line and redraw.</summary>"""
        t = next((t for t in self.design.tables if t.alias == alias), None)
        if t is None or t is self.design.tables[0]:
            return
        dlg = JoinEditDialog(t, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            dlg.apply(t)
            self.canvas.rebuild_lines()
            self.refresh_sql()

    def remove_table(self, alias: str | None) -> None:
        """<summary>Remove a table (the selected box when alias is None) with its conditions and order entries. The first table stays.</summary>"""
        alias = alias or self.canvas.selected_alias() or (self.design.tables[-1].alias if self.design.tables else None)
        idx = next((i for i, t in enumerate(self.design.tables) if t.alias == alias), -1)
        if idx <= 0:
            self.status.setText("The first table cannot be removed; open a new designer instead.")
            return
        # A join that names this alias would be left pointing at nothing, and the alias would be handed to the
        # next table added, silently joining to the wrong table. Make the user deal with that join first.
        uses = re.compile(rf"\b{re.escape(alias)}\.")
        dependants = [t.alias for t in self.design.tables if t.alias != alias and uses.search(t.on_text)]
        if dependants:
            self.status.setText(f"{', '.join(dependants)} {'joins' if len(dependants) == 1 else 'join'} to {alias}. "
                                f"Remove {'it' if len(dependants) == 1 else 'them'} or edit the join first.")
            return
        del self.design.tables[idx]
        self.columns_by_alias.pop(alias, None)
        self.canvas.remove_box(alias)
        for grid, col in ((self.where, 1), (self.order, 0)):
            for r in range(grid.rowCount() - 1, -1, -1):
                combo = grid.cellWidget(r, col)
                data = combo.currentData() if combo else None
                if data and data[0] == alias:
                    grid.removeRow(r)
        self._refill_combos()
        self.refresh_sql()

    # -- columns
    def _column_entries(self) -> list[tuple[str, str, bool, str]]:
        """<summary>(alias, column, quoted, label) for every column of every table in the design.</summary>"""
        out = []
        for t in self.design.tables:
            for c in self.columns_by_alias.get(t.alias, []):
                type_name = str(c.get("type", "")).lower()
                quoted = type_name not in sql.NUMERIC_TYPES
                out.append((t.alias, str(c["column"]), quoted, f"{t.alias}.{c['column']}", type_name))
        return out

    def _refill_combos(self) -> None:
        """<summary>Rebuild every column combo after the tables change, keeping selections that still exist.</summary>"""
        entries = self._column_entries()
        for grid, col in ((self.where, 1), (self.order, 0)):
            for r in range(grid.rowCount()):
                combo = grid.cellWidget(r, col)
                if combo is not None:
                    self._fill_column_combo(combo, entries, combo.currentText())

    @staticmethod
    def _fill_column_combo(combo: QComboBox, entries, keep: str = "") -> None:
        combo.blockSignals(True)
        combo.clear()
        for alias, col, quoted, label, type_name in entries:
            combo.addItem(label, (alias, col, quoted, type_name))
        if keep:
            idx = combo.findText(keep)
            if idx >= 0:
                combo.setCurrentIndex(idx)
        combo.blockSignals(False)

    # -- where and order rows
    def add_condition(self) -> None:
        """<summary>Append a WHERE row with the column, operator and conjunction combos.</summary>"""
        row = self.where.rowCount()
        self.where.blockSignals(True)
        self.where.insertRow(row)
        conj = QComboBox()
        conj.addItems(["AND", "OR"])
        conj.setEnabled(row > 0)
        conj.currentIndexChanged.connect(lambda _i: self.refresh_sql())
        column = QComboBox()
        self._fill_column_combo(column, self._column_entries())
        column.currentIndexChanged.connect(lambda _i, w=column: self._set_value_editors(self._row_of(w)))
        op = QComboBox()
        op.addItems(list(sql.OPERATORS))
        op.currentIndexChanged.connect(lambda _i, w=op: self._set_value_editors(self._row_of(w)))
        self.where.setCellWidget(row, 0, conj)
        self.where.setCellWidget(row, 1, column)
        self.where.setCellWidget(row, 2, op)
        self.where.blockSignals(False)
        self._set_value_editors(row)
        self.where.resizeColumnsToContents()
        self.where.setColumnWidth(3, max(190, self.where.columnWidth(3)))
        editor = self.where.cellWidget(row, 3)
        if editor is not None:
            editor.setFocus()
        self.refresh_sql()

    def _row_of(self, widget: QWidget) -> int:
        """<summary>The WHERE row holding a cell widget, found by identity because rows above it may have been removed.</summary>"""
        for r in range(self.where.rowCount()):
            for c in range(self.where.columnCount()):
                if self.where.cellWidget(r, c) is widget:
                    return r
        return -1

    def _set_value_editors(self, row: int) -> None:
        """<summary>Give a WHERE row value editors that fit its column type and operator: a calendar for dates, a time picker, true or false for bit, a checked number box, or plain text; a list box for IN.</summary>"""
        if row < 0:
            return
        column, op = self.where.cellWidget(row, 1), self.where.cellWidget(row, 2)
        data = column.currentData() if column is not None else None
        type_name = data[3] if data and len(data) > 3 else ""
        op_text = op.currentText().upper() if op is not None else "="
        for col in (3, 4):
            old = self.where.cellWidget(row, col)
            keep = editor_value(old) if old is not None else ""
            editor = value_editor(type_name, op_text, keep)
            enabled = op_text not in ("IS NULL", "IS NOT NULL") and (col == 3 or op_text == "BETWEEN")
            editor.setEnabled(enabled)
            connect_editor(editor, self.refresh_sql)
            self.where.setCellWidget(row, col, editor)
        self.refresh_sql()

    def add_order(self) -> None:
        row = self.order.rowCount()
        self.order.insertRow(row)
        column = QComboBox()
        self._fill_column_combo(column, self._column_entries())
        column.currentIndexChanged.connect(lambda _i: self.refresh_sql())
        direction = QComboBox()
        direction.addItems(["Ascending", "Descending"])
        direction.currentIndexChanged.connect(lambda _i: self.refresh_sql())
        self.order.setCellWidget(row, 0, column)
        self.order.setCellWidget(row, 1, direction)
        self.order.resizeColumnsToContents()
        self.refresh_sql()

    def _remove_row(self, grid: QTableWidget) -> None:
        rows = grid.selectionModel().selectedRows()
        row = rows[0].row() if rows else grid.rowCount() - 1
        if row >= 0:
            grid.removeRow(row)
            if grid is self.where and grid.rowCount():
                first = grid.cellWidget(0, 0)
                if first is not None:
                    first.setEnabled(False)
            self.refresh_sql()

    # -- the design
    def collect(self) -> sql.Design:
        """<summary>Read the boxes and grids into a fresh Design.</summary>"""
        d = sql.Design(self.database, top=self.top.value())
        d.tables = [sql.DesignTable(t.schema, t.name, t.alias, t.join_kind, t.on_text) for t in self.design.tables]
        d.columns = self.canvas.ticked()
        for r in range(self.where.rowCount()):
            column = self.where.cellWidget(r, 1)
            data = column.currentData() if column else None
            if not data:
                continue
            alias, col, quoted = data[0], data[1], data[2]
            value = editor_value(self.where.cellWidget(r, 3))
            value2 = editor_value(self.where.cellWidget(r, 4))
            d.conditions.append(sql.Condition(alias, col, self.where.cellWidget(r, 2).currentText(), value, value2,
                                              quoted, self.where.cellWidget(r, 0).currentText()))
        for r in range(self.order.rowCount()):
            column = self.order.cellWidget(r, 0)
            data = column.currentData() if column else None
            if data:
                d.order.append((data[0], data[1], self.order.cellWidget(r, 1).currentIndex() == 1))
        return d

    def refresh_sql(self) -> str:
        """<summary>Rebuild the SQL preview from the widgets; a design error shows in the status line and empties the preview.</summary>"""
        try:
            text = sql.design_sql(self.collect())
        except ValueError as exc:
            self.preview.setPlainText("")
            self.status.setText(str(exc))
            self.run_btn.setEnabled(False)
            return ""
        self.preview.setPlainText(text)
        self.status.setText("")
        self.run_btn.setEnabled(self.main.session is not None)
        return text

    # -- running
    def run(self) -> None:
        """<summary>Run the generated SELECT in its database and fill the grid.</summary>"""
        text = self.refresh_sql()
        if not text or self.main.session is None:
            return
        db = self.database

        def work(session: Session):
            session.execute(f"USE {sql.quote_ident(db)};")
            return session.run_batch(text)

        def done(res: BatchResult) -> None:
            if res.error:
                self._failed(res.error)
                return
            if not alive(self):
                return
            self.result = next((rs for rs in res.sets if rs.columns), ResultSet())
            fill_grid(self.grid, self.result)
            cut = " (cut at the rows kept per query setting)" if self.result.truncated else ""
            self.status.setText(f"{len(self.result.rows):,} rows in {res.seconds:,.2f} s{cut}")
            self.main.log_msg(f"Designer: {len(self.result.rows):,} rows in {res.seconds:,.2f} s.")

        self.status.setText("Running…")
        self.main.run_db("Running designed query", work, done, self._failed)

    def open_in_query(self) -> None:
        """<summary>Copy the generated SQL into a new query tab for hand editing.</summary>"""
        text = self.refresh_sql()
        if text:
            first = self.design.tables[0]
            self.main.open_query(f"{first.schema}.{first.name} query", self.database, text + "\n")


class WelcomePanel(QWidget):
    """
    <summary>What the tab area shows when no tab is open: the logo, the name and version, a one line description
    and buttons for the first steps (connect, add a connection, find servers).</summary>
    <remarks>
    The buttons are bound to the main window's own actions, so they enable and disable with them and there is
    one place each step is wired up. The version reads "development copy" when run from the source tree, where
    __version__ is still the "dev" placeholder the build stamps over. refresh() is called from the main window's
    action update, which already runs whenever the connections, the selection or the tabs change.
    </remarks>
    """

    def __init__(self, connect: QAction, new_conn: QAction, find: QAction, parent=None):
        """
        <param name="connect">The Connect action, which uses the connection chosen in the toolbar list.</param>
        <param name="new_conn">The New connection action.</param>
        <param name="find">The Find servers action.</param>
        """
        super().__init__(parent)
        logo = QLabel()
        logo.setPixmap(app_icon().pixmap(QSize(112, 112)))
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        name = QLabel(APP_NAME)
        font = name.font()
        font.setPointSizeF(font.pointSizeF() * 2.6)
        font.setBold(True)
        name.setFont(font)
        name.setStyleSheet(f"color: {CRUST.name()}")
        name.setAlignment(Qt.AlignmentFlag.AlignCenter)
        version = QLabel("development copy" if __version__ == "dev" else f"Version {__version__}")
        version.setStyleSheet(f"color: {GREY.name()}")
        version.setAlignment(Qt.AlignmentFlag.AlignCenter)
        tagline = QLabel("Connect to SQL Server, run queries, browse tables and restore backups, "
                         "including into a Docker container.")
        tagline.setWordWrap(True)
        tagline.setAlignment(Qt.AlignmentFlag.AlignCenter)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        for action in (connect, new_conn, find):
            b = QToolButton()
            b.setDefaultAction(action)
            b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            b.setMinimumHeight(34)
            buttons.addWidget(b)
        buttons.addStretch(1)
        self.hint = QLabel("")
        self.hint.setWordWrap(True)
        self.hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint.setStyleSheet(f"color: {GREY.name()}")
        column = QVBoxLayout()
        column.setSpacing(10)
        for w in (logo, name, version, tagline):
            column.addWidget(w)
        column.addSpacing(8)
        column.addLayout(buttons)
        column.addWidget(self.hint)
        holder = QWidget()
        holder.setLayout(column)
        holder.setMaximumWidth(560)
        outer = QVBoxLayout(self)
        outer.addStretch(1)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(holder)
        row.addStretch(1)
        outer.addLayout(row)
        outer.addStretch(2)

    def refresh(self, connections: int, chosen: Connection | None, live: bool) -> None:
        """
        <summary>Set the hint under the buttons to the next step that makes sense now.</summary>
        <param name="connections">How many saved connections there are.</param>
        <param name="chosen">The connection picked in the toolbar list, if any.</param>
        <param name="live">Whether a session is open.</param>
        """
        if live:
            text = "Connected. Pick a database in the tree, then New query, Browse table or Query designer."
        elif connections == 0:
            text = "No saved connections yet. Add one, or let Bakery look for servers in Docker and on the network."
        elif chosen is not None:
            text = f"Connect opens {chosen.name}. Pick another in the Server list on the toolbar."
        else:
            text = "Pick a connection in the Server list on the toolbar, then Connect."
        self.hint.setText(text)


class ObjectTree(QTreeWidget):
    """<summary>The server tree, which lets a table or view be dragged out as TABLE_MIME JSON [database, schema, name] for the designer canvas.</summary>"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragOnly)

    def mimeData(self, items) -> QMimeData | None:  # noqa: N802
        mime = QMimeData()
        for item in items:
            if item.data(0, ROLE_KIND) in (KIND_TABLE, KIND_VIEW):
                database, schema, name = item.data(0, ROLE_DATA)
                mime.setData(TABLE_MIME, json.dumps([database, schema, name]).encode("utf-8"))
                mime.setText(f"{schema}.{name}")
                return mime
        return None


# ------------------------------------------------------------------ main window
class MainWindow(QMainWindow):
    """
    <summary>The object tree, the tab area, the toolbar and the activity log, plus the serial queue every database call goes through.</summary>
    <remarks>
    One connection is live at a time; the toolbar combo picks which saved
    connection Connect uses. run_db queues work and runs one DbWorker at a
    time, so the session is never shared across threads and a long restore
    simply delays a tree refresh rather than racing it. While work runs the
    status bar names it and Run and Restore are disabled. When a system
    tray exists the window hides there on close and the process lives
    until Quit; see <see cref="closeEvent"/>.
    </remarks>
    """

    def __init__(self, store: LocalStore, passwords: PasswordStore):
        super().__init__()
        self.store = store
        self.passwords = passwords
        self.session: Session | None = None
        self.connection: Connection | None = None
        self._session_passwords: dict[str, str] = {}
        self._worker: DbWorker | None = None
        self._queue: list[tuple[str, Callable, Callable | None, Callable | None]] = []
        self._query_seq = 0
        self._quitting = False
        self._tray_explained = False
        self.updater: Updater | None = None
        self._update_message_up = False
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(app_icon())
        self.resize(1200, 760)
        self._build()
        self.tray = self._build_tray()
        self.reload_connections()
        self._update_actions()
        if not docker.available():
            self.log_msg("docker is not on the PATH: restores from a local file into a container will not work until it is.")

    # -- UI
    def _build(self) -> None:
        """<summary>Create actions, toolbar, menus, the tree, the tab area and the log pane.</summary>"""
        tb = QToolBar("Main")
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.addToolBar(tb)

        def act(text, icon_name, slot, shortcut=None, tip=None):
            a = QAction(icon(icon_name), text, self)
            a.triggered.connect(slot)
            if shortcut:
                a.setShortcut(QKeySequence(shortcut))
            if tip:
                a.setToolTip(tip)
            return a

        self.act_connect = act("Connect", "network-connect", self.connect_selected, "Ctrl+Shift+C",
                               "Connect to the server chosen in the list")
        self.act_disconnect = act("Disconnect", "network-disconnect", self.disconnect, "Ctrl+Shift+D")
        self.act_new_conn = act("New connection…", "list-add", self.add_connection)
        self.act_find = act("Find servers…", "edit-find", self.find_servers, "Ctrl+Shift+F",
                            "Look for SQL Servers in Docker, on the local network and on this machine")
        self.act_edit_conn = act("Edit connection…", "document-edit", self.edit_connection)
        self.act_remove_conn = act("Remove connection", "list-remove", self.remove_connection)
        self.act_new_query = act("New query", "document-new", self.new_query, "Ctrl+N")
        self.act_run = act("Run", "media-playback-start", self.run_query, "F5", "Run the selection or the whole editor")
        self.act_browse = act("Browse table", "view-list-details", self.browse_selected, "Ctrl+B",
                              "Page through the table selected in the tree")
        self.act_design = act("Query designer", "view-form", self.design_query, "Ctrl+D",
                              "Build a query visually from the table selected in the tree")
        self.act_restore = act("Restore backup…", "document-revert", self.restore_backup, "Ctrl+R",
                               "Restore a database from a .bak file")
        self.act_refresh = act("Refresh", "view-refresh", self.refresh_tree, "Ctrl+Shift+R")
        self.act_export = act("Export result as CSV…", "document-save-as", self.export_csv, "Ctrl+Shift+E")
        self.act_close_tab = act("Close tab", "window-close", lambda: self._close_tab(self.tabs.currentIndex()), "Ctrl+W")
        self.act_settings = act("Settings", "configure", self.open_settings, "Ctrl+,")
        self.act_data = act("Open data folder", "folder", self.open_data_folder)
        self.act_show = act(f"Show {APP_NAME}", "view-restore", self.toggle_window)
        self.act_quit = act("Quit", "application-exit", self.quit_app, "Ctrl+Q")
        self.act_about = act("About", "help-about", self.about)
        # Hidden until the updater has something to offer; _refresh_update words it.
        self.act_update = act("Update", "system-software-update", self.update_action)
        self.act_update.setVisible(False)

        self.conn_combo = QComboBox()
        self.conn_combo.setMinimumWidth(220)
        self.conn_combo.setToolTip("Saved connections")
        # Keeps the welcome panel's hint naming the connection Connect will use.
        self.conn_combo.currentIndexChanged.connect(lambda _i: self._update_actions())
        tb.addWidget(QLabel(" Server "))
        tb.addWidget(self.conn_combo)
        tb.addAction(self.act_connect)
        tb.addAction(self.act_disconnect)
        tb.addAction(self.act_find)
        tb.addSeparator()
        tb.addAction(self.act_new_query)
        tb.addAction(self.act_run)
        tb.addAction(self.act_browse)
        tb.addAction(self.act_design)
        tb.addSeparator()
        tb.addAction(self.act_restore)
        tb.addAction(self.act_refresh)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        tb.addWidget(spacer)
        tb.addAction(self.act_settings)

        mb = self.menuBar()
        m_file = mb.addMenu("&File")
        for a in (self.act_new_query, self.act_export, self.act_close_tab):
            m_file.addAction(a)
        m_file.addSeparator()
        m_file.addAction(self.act_quit)
        m_server = mb.addMenu("&Server")
        for a in (self.act_connect, self.act_disconnect):
            m_server.addAction(a)
        m_server.addSeparator()
        for a in (self.act_find, self.act_new_conn, self.act_edit_conn, self.act_remove_conn):
            m_server.addAction(a)
        m_server.addSeparator()
        m_server.addAction(self.act_refresh)
        m_query = mb.addMenu("&Query")
        for a in (self.act_run, self.act_browse, self.act_design, self.act_restore):
            m_query.addAction(a)
        m_tools = mb.addMenu("&Tools")
        m_tools.addAction(self.act_data)
        m_tools.addSeparator()
        m_tools.addAction(self.act_settings)
        m_help = mb.addMenu("&Help")
        m_help.addAction(self.act_update)
        m_help.addAction(self.act_about)

        self.tree = ObjectTree()
        self.tree.setHeaderHidden(True)
        self.tree.setMinimumWidth(160)
        self.tree.itemExpanded.connect(self._expand_item)
        self.tree.itemDoubleClicked.connect(self._double_click)
        self.tree.itemSelectionChanged.connect(self._update_actions)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._tree_menu)

        self.tabs = QTabWidget()
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.setDocumentMode(True)
        self.tabs.tabCloseRequested.connect(self._close_tab)
        self.tabs.currentChanged.connect(lambda _i: self._update_actions())

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(1000)
        self.log.setPlaceholderText("Activity log")

        side = QSplitter(Qt.Orientation.Horizontal)
        side.addWidget(self.tree)
        # The welcome panel stands in for the tab area whenever no tab is open; see _update_actions.
        self.welcome = WelcomePanel(self.act_connect, self.act_new_conn, self.act_find)
        self.work_area = QStackedWidget()
        self.work_area.addWidget(self.welcome)
        self.work_area.addWidget(self.tabs)
        side.addWidget(self.work_area)
        side.setStretchFactor(0, 0)
        side.setStretchFactor(1, 1)
        # A narrow tree so the tabs, the designer above all, get the width.
        side.setSizes([200, 1000])
        main = QSplitter(Qt.Orientation.Vertical)
        main.addWidget(side)
        main.addWidget(self.log)
        main.setStretchFactor(0, 5)
        main.setStretchFactor(1, 1)
        self.setCentralWidget(main)
        self.statusBar().showMessage("Not connected")

    # -- helpers
    def log_msg(self, text: str, error: bool = False) -> None:
        """<summary>Append a timestamped line to the activity log, red for an error.</summary>
        <remarks>An ordinary line carries no colour, so it takes the palette's text colour. Qt's rich text does not
        know "inherit" and drew it black, which could not be read on the dark theme.</remarks>"""
        stamp = dt.datetime.now().strftime("%H:%M:%S")
        self.log.moveCursor(QTextCursor.MoveOperation.End)
        style = f' style="color:{RED.name()}"' if error else ""
        self.log.appendHtml(f'<span{style}>[{stamp}] {text.replace("&", "&amp;").replace("<", "&lt;")}</span>')

    def selected_connection(self) -> Connection | None:
        """<summary>The saved connection chosen in the toolbar combo, or None when there are none.</summary>"""
        conn_id = self.conn_combo.currentData()
        return self.store.get(conn_id) if conn_id else None

    def selected_item(self) -> QTreeWidgetItem | None:
        items = self.tree.selectedItems()
        return items[0] if items else None

    def selected_table(self) -> tuple[str, str, str] | None:
        """<summary>(database, schema, name) of the table or view selected in the tree, or None.</summary>"""
        item = self.selected_item()
        if item and item.data(0, ROLE_KIND) in (KIND_TABLE, KIND_VIEW):
            return tuple(item.data(0, ROLE_DATA))
        return None

    def current_database(self) -> str:
        """<summary>The database the tree selection sits in, else the connection's default, else master.</summary>"""
        item = self.selected_item()
        while item is not None:
            kind = item.data(0, ROLE_KIND)
            if kind == KIND_DATABASE:
                return item.data(0, ROLE_DATA)
            if kind in (KIND_TABLE, KIND_VIEW):
                return item.data(0, ROLE_DATA)[0]
            item = item.parent()
        return (self.connection.database if self.connection else "") or "master"

    def _update_actions(self) -> None:
        live = self.session is not None
        busy = self._worker is not None
        has_conn = self.selected_connection() is not None
        self.act_connect.setEnabled(has_conn and not live and not busy)
        self.act_disconnect.setEnabled(live and not busy)
        self.act_edit_conn.setEnabled(has_conn)
        self.act_remove_conn.setEnabled(has_conn and not live)
        self.act_new_query.setEnabled(live)
        current = self.tabs.currentWidget()
        self.act_run.setEnabled(live and not busy and isinstance(current, (QueryTab, DesignerTab)))
        self.act_browse.setEnabled(live and not busy and self.selected_table() is not None)
        self.act_design.setEnabled(live and not busy)
        self.act_restore.setEnabled(live and not busy)
        self.act_refresh.setEnabled(live and not busy)
        self.act_export.setEnabled(isinstance(current, (QueryTab, BrowseTab, DesignerTab)))
        self.act_close_tab.setEnabled(current is not None)
        self.work_area.setCurrentWidget(self.tabs if self.tabs.count() else self.welcome)
        self.welcome.refresh(len(self.store.connections), self.selected_connection(), live)

    # -- queue
    def run_db(self, label: str, func: Callable[[Session | None], object], after: Callable | None = None,
               on_error: Callable[[str], None] | None = None) -> None:
        """
        <summary>Queue one piece of database work; it runs when the worker before it finishes.</summary>
        <param name="label">What the status bar shows while it runs.</param>
        <param name="func">Called on the worker with the session; its return value goes to after.</param>
        <param name="after">Called on the GUI thread with the result.</param>
        <param name="on_error">Called on the GUI thread with the message; the default logs it.</param>
        """
        self._queue.append((label, func, after, on_error))
        self._next()

    def _next(self) -> None:
        if self._worker is not None or not self._queue:
            return
        label, func, after, on_error = self._queue.pop(0)
        self.statusBar().showMessage(f"{label}…")
        worker = DbWorker(self.session, func, self)
        worker.done.connect(lambda result: self._done(worker, after, result))
        worker.failed.connect(lambda message: self._failed(worker, on_error, message))
        self._worker = worker
        self._update_actions()
        worker.start()

    def _finish(self, worker: DbWorker) -> None:
        """<summary>Retire a worker that has signalled: release the queue slot and restore the status bar, without starting the next job yet.</summary>"""
        worker.wait(2000)
        worker.deleteLater()
        if self._worker is worker:
            self._worker = None
        self.statusBar().showMessage(self.connection.label() if self.session and self.connection else "Not connected")
        self._update_actions()

    def _done(self, worker: DbWorker, after: Callable | None, result) -> None:
        """
        <summary>Deliver a result to its callback, then start the next queued job.</summary>
        <remarks>The callback runs while the queue is idle, so anything it does that checks "is work running" (opening a query tab that runs at once, say) sees the truth. Starting the next job first made such a callback a silent no op whenever another job was waiting. The next job starts even if the callback raises; the exception still reaches the excepthook.</remarks>
        """
        self._finish(worker)
        try:
            if after is not None:
                after(result)
        finally:
            self._next()

    def _failed(self, worker: DbWorker, on_error: Callable | None, message: str) -> None:
        """<summary>Deliver a failure to its callback, or log it, then start the next queued job; see <see cref="_done"/> for the order.</summary>"""
        self._finish(worker)
        try:
            if on_error is not None:
                on_error(message)
            else:
                self.log_msg(message, error=True)
        finally:
            self._next()

    # -- connections
    def reload_connections(self, select_id: str | None = None) -> None:
        """<summary>Refill the toolbar combo from the store, keeping or setting the selection.</summary>"""
        current = select_id or self.conn_combo.currentData()
        self.conn_combo.blockSignals(True)
        self.conn_combo.clear()
        for c in sorted(self.store.connections, key=lambda c: c.name.lower()):
            self.conn_combo.addItem(c.label(), c.id)
        if current:
            idx = self.conn_combo.findData(current)
            if idx >= 0:
                self.conn_combo.setCurrentIndex(idx)
        self.conn_combo.blockSignals(False)
        self._update_actions()

    def find_servers(self) -> None:
        """<summary>Open the server finder and, when a server is picked, a new connection dialog filled in from it.</summary>"""
        dlg = FinderDialog(self)
        if dlg.exec() != QDialog.DialogCode.Accepted or dlg.chosen is None:
            return
        f = dlg.chosen
        template = Connection.new(name=f.label(), host=f.host, port=f.port, container=f.container)
        conn_dlg = ConnectionDialog(None, self, template)
        if conn_dlg.exec() == QDialog.DialogCode.Accepted:
            self._save_connection(conn_dlg)

    def add_connection(self) -> None:
        dlg = ConnectionDialog(None, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._save_connection(dlg)

    def edit_connection(self) -> None:
        conn = self.selected_connection()
        if conn is None:
            return
        dlg = ConnectionDialog(conn, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._save_connection(dlg)

    def _save_connection(self, dlg: ConnectionDialog) -> None:
        conn = dlg.conn
        if dlg.password is not None:
            self._session_passwords[conn.id] = dlg.password
        if conn.remember_password:
            pw = dlg.password if dlg.password is not None else self._session_passwords.get(conn.id)
            if pw is not None:
                self.passwords.set(conn.id, pw)
            elif self.passwords.get(conn.id) is None:
                conn.remember_password = False
                self.log_msg("No password was given, so none was remembered.")
        else:
            self.passwords.forget(conn.id)
        self.store.upsert(conn)
        self.reload_connections(conn.id)
        self.log_msg(f"Saved connection '{conn.name}'.")

    def remove_connection(self) -> None:
        conn = self.selected_connection()
        if conn is None:
            return
        answer = QMessageBox.question(self, "Remove connection", f"Remove the saved connection '{conn.name}'?",
                                      QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                      QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.passwords.forget(conn.id)
        self._session_passwords.pop(conn.id, None)
        self.store.remove(conn.id)
        self.reload_connections()
        self.log_msg(f"Removed connection '{conn.name}'.")

    def _password_for(self, conn: Connection) -> str | None:
        """<summary>The password from the store, then this session's memory, then a prompt; None when the prompt is cancelled.</summary>"""
        pw = self.passwords.get(conn.id) if conn.remember_password else None
        if pw is None:
            pw = self._session_passwords.get(conn.id)
        if pw is None:
            pw, ok = QInputDialog.getText(self, "Password", f"Password for {conn.user} on {conn.host}:",
                                          QLineEdit.EchoMode.Password)
            if not ok:
                return None
            self._session_passwords[conn.id] = pw
        return pw

    def connect_selected(self) -> None:
        """<summary>Open a session on the chosen connection and fill the tree.</summary>"""
        conn = self.selected_connection()
        if conn is None or self.session is not None:
            return
        pw = self._password_for(conn)
        if pw is None:
            return
        session = Session(conn, pw, self.store.settings)

        def work(_s):
            return session.connect()

        def done(info) -> None:
            self.session = session
            self.connection = conn
            self.setWindowTitle(f"{APP_NAME}: {conn.name} ({conn.host})")
            self.log_msg(f"Connected to {conn.label()}: {sql.version_name(info.major)} {info.version} {info.edition}.")
            self.refresh_tree()
            if self.tabs.count() == 0:
                self.new_query()
                # The designer opens alongside and in front, so it is what a fresh connection shows.
                self.design_query()

        def failed(message: str) -> None:
            self._session_passwords.pop(conn.id, None)
            self.log_msg(f"Could not connect to {conn.label()}: {message}", error=True)
            QMessageBox.critical(self, "Connect", message)

        self.log_msg(f"Connecting to {conn.label()}…")
        self.run_db("Connecting", work, done, failed)

    def disconnect(self) -> None:
        """<summary>Close the session, clear the tree and keep the tabs (their text is still useful).</summary>"""
        if self.session is None or self._worker is not None:
            return
        self.session.close()
        name = self.connection.label() if self.connection else ""
        self.session = None
        self.connection = None
        self.tree.clear()
        self.setWindowTitle(APP_NAME)
        self.statusBar().showMessage("Not connected")
        self.log_msg(f"Disconnected from {name}.")
        self._update_actions()

    # -- tree
    def refresh_tree(self) -> None:
        """<summary>Reload the database list; expanded databases are reloaded on their next expand.</summary>"""
        if self.session is None:
            return

        def done(rows: list[dict]) -> None:
            self.tree.clear()
            root = QTreeWidgetItem([self.connection.label() if self.connection else "Server"])
            root.setIcon(0, icon("network-server"))
            root.setData(0, ROLE_KIND, KIND_SERVER)
            self.tree.addTopLevelItem(root)
            for row in rows:
                name = str(row["name"])
                state = str(row.get("state_desc") or "")
                label = name if state == "ONLINE" else f"{name} ({state.lower()})"
                item = QTreeWidgetItem([label])
                item.setIcon(0, icon("server-database"))
                item.setData(0, ROLE_KIND, KIND_DATABASE)
                item.setData(0, ROLE_DATA, name)
                item.setToolTip(0, f"{state}, {row.get('recovery_model_desc', '')}, compatibility "
                                   f"{row.get('compatibility_level', '')}, created {row.get('created', '')}")
                if name in sql.SYSTEM_DATABASES:
                    item.setForeground(0, GREY)
                if state == "ONLINE":
                    item.addChild(self._placeholder())
                root.addChild(item)
            root.setExpanded(True)
            self._update_actions()

        self.run_db("Reading databases", lambda s: s.databases(), done)

    @staticmethod
    def _placeholder() -> QTreeWidgetItem:
        """<summary>A child that marks a node as not yet loaded; expanding the parent replaces it.</summary>"""
        p = QTreeWidgetItem(["loading…"])
        p.setData(0, ROLE_KIND, KIND_PLACEHOLDER)
        p.setForeground(0, GREY)
        return p

    def _expand_item(self, item: QTreeWidgetItem) -> None:
        if item.data(0, ROLE_KIND) != KIND_DATABASE or self.session is None:
            return
        if not (item.childCount() == 1 and item.child(0).data(0, ROLE_KIND) == KIND_PLACEHOLDER):
            return
        database = item.data(0, ROLE_DATA)

        def done(rows: list[dict]) -> None:
            if not alive(item):
                return
            item.takeChildren()
            tables = QTreeWidgetItem(["Tables"])
            tables.setIcon(0, icon("folder"))
            tables.setData(0, ROLE_KIND, KIND_FOLDER)
            views = QTreeWidgetItem(["Views"])
            views.setIcon(0, icon("folder"))
            views.setData(0, ROLE_KIND, KIND_FOLDER)
            for row in rows:
                schema, name, kind = str(row["schema"]), str(row["name"]), str(row["kind"])
                count = row.get("rows")
                label = f"{schema}.{name}" + (f"  ({int(count):,})" if count is not None else "")
                node = QTreeWidgetItem([label])
                node.setIcon(0, icon("x-office-spreadsheet" if kind == "TABLE" else "view-list-text"))
                node.setData(0, ROLE_KIND, KIND_TABLE if kind == "TABLE" else KIND_VIEW)
                node.setData(0, ROLE_DATA, [database, schema, name])
                (tables if kind == "TABLE" else views).addChild(node)
            tables.setText(0, f"Tables ({tables.childCount()})")
            views.setText(0, f"Views ({views.childCount()})")
            item.addChild(tables)
            item.addChild(views)
            tables.setExpanded(True)

        def failed(message: str) -> None:
            self.log_msg(f"Could not list {database}: {message}", error=True)
            if not alive(item):
                return
            item.takeChildren()
            item.setExpanded(False)
            item.addChild(self._placeholder())

        self.run_db(f"Reading {database}", lambda s: s.tables(database), done, failed)

    def _double_click(self, item: QTreeWidgetItem, _col: int) -> None:
        if item.data(0, ROLE_KIND) in (KIND_TABLE, KIND_VIEW):
            self.browse_selected()

    def _tree_menu(self, pos) -> None:
        item = self.tree.itemAt(pos)
        menu = QMenu(self)
        if item is not None:
            self.tree.setCurrentItem(item)
            kind = item.data(0, ROLE_KIND)
            if kind in (KIND_TABLE, KIND_VIEW):
                menu.addAction(self.act_browse)
                top = menu.addAction(icon("document-new"), "Select top 1000 rows")
                top.triggered.connect(self.script_select)
                cols = menu.addAction(icon("view-list-details"), "Columns")
                cols.triggered.connect(self.script_columns)
                menu.addAction(self.act_design)
            elif kind == KIND_DATABASE:
                q = menu.addAction(icon("document-new"), "New query here")
                q.triggered.connect(self.new_query)
                menu.addAction(self.act_design)
                menu.addAction(self.act_restore)
        menu.addSeparator()
        menu.addAction(self.act_refresh)
        menu.exec(self.tree.viewport().mapToGlobal(pos))
        menu.deleteLater()

    # -- tabs
    def open_query(self, title: str, database: str, text: str = "", run: bool = False) -> QueryTab:
        """<summary>Add a query tab in a database, optionally running its text at once.</summary>"""
        tab = QueryTab(title, database, text)
        self.tabs.addTab(tab, title)
        self.tabs.setTabToolTip(self.tabs.count() - 1, f"Database: {database}")
        self.tabs.setCurrentWidget(tab)
        tab.editor.setFocus()
        if run and text:
            self.run_query()
        return tab

    def new_query(self) -> None:
        if self.session is None:
            return
        self._query_seq += 1
        db = self.current_database()
        self.open_query(f"Query {self._query_seq} [{db}]", db)

    def run_query(self) -> None:
        """<summary>Run the current query tab's selection or whole text, batch by batch, in its database.</summary>"""
        tab = self.tabs.currentWidget()
        if self.session is None or self._worker is not None:
            return
        if isinstance(tab, DesignerTab):
            tab.run()
            return
        if not isinstance(tab, QueryTab):
            return
        batches = sql.split_batches(tab.selected_or_all())
        if not batches:
            return
        database = tab.database

        def work(session: Session):
            session.execute(f"USE {sql.quote_ident(database)};")
            results = []
            for batch in batches:
                res = session.run_batch(batch)
                results.append(res)
                if res.error:
                    break
            return results

        def done(results: list[BatchResult]) -> None:
            if alive(tab):
                tab.show_results(results)
            errors = [r.error for r in results if r.error]
            rows = sum(len(rs.rows) for r in results for rs in r.sets)
            if errors:
                self.log_msg(f"{tab.title}: {errors[0]}", error=True)
            else:
                self.log_msg(f"{tab.title}: {len(results)} batch(es), {rows:,} rows, "
                             f"{sum(r.seconds for r in results):,.2f} s.")

        def failed(message: str) -> None:
            self.log_msg(f"{tab.title}: {message}", error=True)
            if alive(tab):
                tab.messages.setPlainText(message)
                tab.tabs.setCurrentIndex(0)

        tab.messages.setPlainText("Running…")
        tab.tabs.setCurrentIndex(0)
        self.run_db(f"Running {tab.title}", work, done, failed)

    def browse_selected(self) -> None:
        """<summary>Open, or raise, a browse tab for the table selected in the tree.</summary>"""
        target = self.selected_table()
        if target is None or self.session is None:
            return
        database, schema, name = target
        for i in range(self.tabs.count()):
            w = self.tabs.widget(i)
            if isinstance(w, BrowseTab) and (w.database, w.schema, w.table) == target:
                self.tabs.setCurrentIndex(i)
                return
        tab = BrowseTab(self, database, schema, name)
        self.tabs.addTab(tab, f"{schema}.{name}")
        self.tabs.setTabToolTip(self.tabs.count() - 1, f"Database: {database}")
        self.tabs.setCurrentWidget(tab)
        tab.load(0)

    def design_query(self) -> None:
        """<summary>Open a designer tab in the current database, seeded with the selected table when there is one.</summary>"""
        if self.session is None:
            return
        target = self.selected_table()
        database = target[0] if target else self.current_database()
        tab = DesignerTab(self, database)
        title = f"Design: {target[1]}.{target[2]}" if target else f"Design [{database}]"
        self.tabs.addTab(tab, title)
        self.tabs.setTabToolTip(self.tabs.count() - 1, f"Database: {database}")
        self.tabs.setCurrentWidget(tab)
        if target:
            tab.add_table_named(target[1], target[2])

    def script_select(self) -> None:
        """<summary>A query tab holding SELECT TOP 1000 with the column list, run at once.</summary>"""
        target = self.selected_table()
        if target is None or self.session is None:
            return
        database, schema, name = target

        def done(cols: list[dict]) -> None:
            text = sql.select_top_sql(database, schema, name, [str(c["column"]) for c in cols])
            self.open_query(f"{schema}.{name} top 1000", database, text, run=True)

        self.run_db(f"Reading columns of {name}", lambda s: s.columns(database, schema, name), done)

    def script_columns(self) -> None:
        target = self.selected_table()
        if target is None:
            return
        database, schema, name = target
        self.open_query(f"Columns of {schema}.{name}", database, sql.columns_sql(database, schema, name), run=True)

    def _close_tab(self, index: int) -> None:
        if index < 0:
            return
        w = self.tabs.widget(index)
        self.tabs.removeTab(index)
        w.deleteLater()
        self._update_actions()

    def export_csv(self) -> None:
        """<summary>Write the showing result set of the current tab to a CSV file chosen by the user.</summary>"""
        tab = self.tabs.currentWidget()
        rs = None
        suggested = "result.csv"
        if isinstance(tab, QueryTab):
            rs = tab.current_result()
            suggested = f"{tab.title.split(' [')[0].replace(' ', '_').lower()}.csv"
        elif isinstance(tab, BrowseTab):
            rs = tab.result
            suggested = f"{tab.schema}_{tab.table}_page.csv"
        elif isinstance(tab, DesignerTab):
            rs = tab.result
            suggested = "designed_query.csv"
        if rs is None or not rs.columns:
            QMessageBox.information(self, "Export", "Show a result grid first; the Messages tab has nothing to export.")
            return
        path = save_csv(self, rs, str(Path.home() / suggested))
        if path:
            self.log_msg(f"Exported {len(rs.rows):,} rows to {path}.")

    # -- restore
    def restore_backup(self) -> None:
        if self.session is None or self._worker is not None:
            return
        dlg = RestoreDialog(self)
        dlg.exec()
        dlg.deleteLater()

    # -- settings and about
    def open_settings(self) -> None:
        dlg = SettingsDialog(self.store.settings, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            old_theme = self.store.settings.theme
            self.store.settings = dlg.settings
            self.store.save()
            if self.session is not None:
                self.session.settings = dlg.settings
            if dlg.settings.theme != old_theme:
                apply_theme(QApplication.instance(), dlg.settings.theme)
            self.log_msg("Settings saved. Timeouts apply to the next connection.")

    def open_data_folder(self) -> None:
        """<summary>Open the folder holding bakery.json in the file manager.</summary>"""
        from PyQt6.QtCore import QUrl  # noqa: PLC0415
        from PyQt6.QtGui import QDesktopServices  # noqa: PLC0415
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.store.path.parent)))

    def about(self) -> None:
        """<summary>Show the About dialog, which holds the Updates box.</summary>"""
        dlg = AboutDialog(self)
        dlg.exec()
        dlg.deleteLater()

    # -- updates
    def use_updater(self, updater: Updater) -> None:
        """
        <summary>Connect the updater to the menus, the tray and the log.</summary>
        <param name="updater">Made by main and not here, so a window built by a test never goes online.</param>
        """
        self.updater = updater
        updater.changed.connect(self._refresh_update)
        updater.announced.connect(self._update_announced)
        updater.restart_needed.connect(self._update_installed)
        updater.quit_now.connect(self.quit_app)

    def _refresh_update(self) -> None:
        """<summary>Show the update entry in the Help and tray menus while a version is on offer or waiting for a restart.</summary>"""
        u = self.updater
        installed = u.state == "installed"
        if u.release is not None:
            latest = version_text(u.release.version)
            self.act_update.setText(f"Restart into version {latest}…" if installed else f"Update to version {latest}…")
        self.act_update.setVisible(installed or u.on_offer)

    def update_action(self) -> None:
        """<summary>The menus' update entry: restart when the new version is in place, otherwise show the offer in About.</summary>"""
        modal = QApplication.activeModalWidget()
        if modal is not None:
            self.show_window()
            modal.raise_()
            modal.activateWindow()
            return
        if self.updater.state == "installed":
            self.restart_updated()
        else:
            self.show_window()
            self.about()

    def _update_announced(self, latest: str) -> None:
        """<summary>The daily check found a version: say so in the log and, with a tray, in a notification.</summary>"""
        self.log_msg(f"Version {latest} of {APP_NAME} is out. See Help, About.")
        if self.tray is not None:
            self._update_message_up = True
            self.tray.showMessage(f"{APP_NAME} {latest} is out", "Click here to see it and update.",
                                  QSystemTrayIcon.MessageIcon.Information, 10000)

    def _message_clicked(self) -> None:
        """
        <summary>A notification was clicked: show the offer if the last one was about an update.</summary>
        <remarks>Qt does not say which notification it was, and the "still running" one must not open About.</remarks>
        """
        if self._update_message_up:
            self._update_message_up = False
            self.update_action()

    def _database_busy(self) -> bool:
        """<summary>Whether a query or restore is running or queued, telling the user to wait if so.</summary>"""
        if self._worker is None and not self._queue:
            return False
        QMessageBox.information(QApplication.activeModalWidget() or self, APP_NAME,
                                "Database work is still running. Wait for it to finish first.")
        return True

    def install_update(self) -> None:
        """<summary>Update now: start the install unless database work is running.</summary>"""
        if not self._database_busy():
            self.updater.install()

    def _update_installed(self) -> None:
        """
        <summary>The new version is in place: offer the restart now if nothing is in the way.</summary>
        <remarks>Work started, or another dialog opened, while the install ran is left alone; the restart then waits in the Help and tray menus.</remarks>
        """
        self.log_msg(self.updater.message)
        modal = QApplication.activeModalWidget()
        if self._worker is None and not self._queue and (modal is None or isinstance(modal, AboutDialog)):
            self.restart_updated()

    def restart_updated(self) -> None:
        """
        <summary>Close this copy and start the installed one, asking first when tabs are open because their SQL is not saved.</summary>
        <remarks>The new copy is started only once this one has really closed, so a refused close never leaves two running.</remarks>
        """
        if self._database_busy():
            return
        modal = QApplication.activeModalWidget()
        if self.tabs.count():
            answer = QMessageBox.question(modal or self, APP_NAME,
                                          "Restart Bakery now? Open tabs are closed and SQL typed in them is not kept.",
                                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                          QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes or self._database_busy():
                return
        if isinstance(modal, AboutDialog):
            modal.reject()
        if self.quit_app():
            started = QProcess.startDetached(PROGRAM, [])
            if not (started[0] if isinstance(started, tuple) else started):
                sys.stderr.write(f"{APP_NAME} is updated but could not be started again. Open it from the menu.\n")

    # -- system tray
    def _build_tray(self) -> QSystemTrayIcon | None:
        """
        <summary>Put the app in the system tray with a menu to show the window or quit; None when the session has no tray.</summary>
        <remarks>
        A left click or double click on the icon toggles the window. The
        tray is looked for once, here, at startup: without one the window
        behaves as before and closing it quits, and a tray that appears
        later is not picked up. On KDE Plasma under Wayland Qt talks to the
        tray over D-Bus (StatusNotifierItem), so this works without X11.
        </remarks>
        """
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return None
        tray = QSystemTrayIcon(app_icon(), self)
        tray.setToolTip(APP_NAME)
        menu = QMenu(self)
        menu.addAction(self.act_show)
        menu.addAction(self.act_update)
        menu.addSeparator()
        menu.addAction(self.act_quit)
        menu.aboutToShow.connect(lambda: self.act_show.setText(
            f"Hide {APP_NAME}" if self.isVisible() and not self.isMinimized() else f"Show {APP_NAME}"))
        tray.setContextMenu(menu)
        tray.activated.connect(self._tray_activated)
        tray.messageClicked.connect(self._message_clicked)
        tray.show()
        return tray

    def _tray_activated(self, reason) -> None:
        """<summary>A left click or double click on the tray icon shows the window if hidden, else hides it; the right click menu is Qt's own.</summary>"""
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.toggle_window()

    def toggle_window(self) -> None:
        """<summary>Hide the window to the tray when it is showing, otherwise bring it back; without a tray it only ever shows.</summary>"""
        if self.tray is not None and self.isVisible() and not self.isMinimized():
            self.hide_to_tray()
        else:
            self.show_window()

    def show_window(self) -> None:
        """
        <summary>Bring the window back from the tray or from minimised and ask for focus.</summary>
        <remarks>Wayland does not let an app steal focus, so activateWindow may only flash the task bar entry there.</remarks>
        """
        self.show()
        self.setWindowState((self.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive)
        self.raise_()
        self.activateWindow()

    def hide_to_tray(self) -> None:
        """
        <summary>Hide the window; a running query or restore is left to finish and its result lands in the hidden tabs.</summary>
        <remarks>The first time, a tray notification says the app is still running, because a window that vanishes on close with no word is easy to read as a crash.</remarks>
        """
        if self.tray is None:
            return
        self.hide()
        if not self._tray_explained:
            self._tray_explained = True
            self._update_message_up = False
            self.tray.showMessage(APP_NAME, "Still running in the system tray. Click the icon to show the window, "
                                  "or use its menu to quit.", QSystemTrayIcon.MessageIcon.Information, 5000)

    def quit_app(self) -> bool:
        """
        <summary>Quit for real, from the tray menu, File > Quit or Ctrl+Q: the close that follows ends the process instead of hiding.</summary>
        <remarks>
        While a modal dialog is open (a connection being edited, the
        restore dialog, a question box) this brings the window forward
        instead of quitting, so half typed work is not thrown away from the
        tray behind the user's back.
        </remarks>
        <returns>True when the window closed and the process is ending.</returns>
        """
        modal = QApplication.activeModalWidget()
        if modal is not None:
            self.show_window()
            modal.raise_()
            modal.activateWindow()
            return False
        self._quitting = True
        try:
            return self.close()
        finally:
            self._quitting = False

    def end_session(self) -> None:
        """<summary>The desktop is logging out: let the window close for real so the logout is not held up by a hidden window.</summary>"""
        self._quitting = True
        self.close()

    def closeEvent(self, event) -> None:  # noqa: N802
        """
        <summary>Refuse to close while database work runs; with a tray and no Quit asked for, hide instead; otherwise close the session and end the process.</summary>
        <remarks>The application is set not to quit on the last window closing, so the quit here is explicit and happens on every real close, tray or not. A quit while an update is installing waits for it; the updater asks again when it ends.</remarks>
        """
        if self._worker is not None:
            if self.isHidden():
                self.show_window()
            QMessageBox.information(self, APP_NAME, "Database work is still running. Wait for it to finish first.")
            event.ignore()
            return
        if self.tray is not None and not self._quitting:
            self.hide_to_tray()
            event.ignore()
            return
        if self.updater is not None and self.updater.hold_quit():
            self.log_msg(self.updater.message)
            if self.tray is not None:
                self._update_message_up = False
                self.tray.showMessage(APP_NAME, self.updater.message, QSystemTrayIcon.MessageIcon.Information, 5000)
            event.ignore()
            return
        if self.session is not None:
            self.session.close()
            self.session = None
        if self.tray is not None:
            self.tray.hide()
        event.accept()
        QApplication.quit()


def _install_excepthook(get_window: Callable[[], MainWindow | None]) -> None:
    """<summary>Log uncaught exceptions from Qt slots to stderr and the activity log instead of letting PyQt abort the process.</summary>"""
    def hook(exc_type, exc, tb):
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        sys.stderr.write(text)
        win = get_window()
        if win is not None:
            try:
                win.log_msg(f"Unexpected error: {exc_type.__name__}: {exc}", error=True)
            except Exception:  # noqa: BLE001
                pass
    sys.excepthook = hook


def main(argv: list[str] | None = None) -> int:
    """<summary>Create the application, load the data file and password store, show the window and run the event loop.</summary>
    <returns>The Qt exit code, or 1 when the data file could not be read.</returns>"""
    app = QApplication(argv if argv is not None else sys.argv)
    app.setApplicationName(APP_NAME)
    app.setDesktopFileName(APP_ID)
    app.setWindowIcon(app_icon())
    store = LocalStore()
    try:
        store.load()
    except RuntimeError as exc:
        QMessageBox.critical(None, APP_NAME, str(exc))
        return 1
    passwords = PasswordStore()
    passwords.load()
    apply_theme(app, store.settings.theme)
    holder: dict[str, MainWindow] = {}
    _install_excepthook(lambda: holder.get("win"))
    # The main window decides when the process ends (tray or a real close),
    # so Qt must not quit on its own when the window hides.
    app.setQuitOnLastWindowClosed(False)
    win = MainWindow(store, passwords)
    holder["win"] = win
    app.commitDataRequest.connect(lambda _manager: win.end_session())
    win.use_updater(Updater(store, win))
    win.updater.start()
    win.show()
    return app.exec()
