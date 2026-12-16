"""
<summary>
The desktop's one data file: bakery.json beside the app, holding the
settings and the saved connections. Passwords are never in it. A password
the user asks to remember goes to the password store in the user's config
folder at mode 600; one not remembered is asked for on connect and kept in
memory for the session only.
</summary>
<remarks>
"Beside the app" means next to the package folder, which is the project
folder when run from the checkout and the mirror folder when run from
"Bakery App/". BAKERY_FILE in the environment overrides that for tests or
for keeping the file elsewhere; BAKERY_PASSWORDS_FILE does the same for the
password store. Because bakery.json sits in a synced, versioned tree it is
listed in .gitignore and in the build's server owned set so it never
reaches git, a zip or a mirror. The password store lives outside the tree
for the same reason gold rule 2 gives: credentials never live inside a
project tree.
</remarks>
"""
from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
DATA_FILE = Path(os.environ.get("BAKERY_FILE") or APP_DIR / "bakery.json")
PASSWORDS_FILE = Path(os.environ.get("BAKERY_PASSWORDS_FILE")
                      or Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "bakery" / "passwords.json")

THEMES = ("system", "dark", "light")

SETTING_RANGES = {
    "login_timeout": (2, 120),
    "query_timeout": (0, 86400),
    "page_size": (10, 10000),
    "max_rows": (100, 1000000),
}

HOST_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
CONTAINER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
VERSION_PATTERN = re.compile(r"[vV]?[0-9]{1,5}(\.[0-9]{1,5}){2}\Z")


def _coerce(value, kind):
    """
    <summary>Accept a JSON value for a field only when it matches the declared type; None means keep the default.</summary>
    <remarks>bool is a subclass of int in Python, so booleans are refused for int fields explicitly.</remarks>
    """
    if kind is bool:
        return value if isinstance(value, bool) else None
    if kind is int:
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    return value if isinstance(value, kind) else None


@dataclass
class Settings:
    """
    <summary>Timeouts and sizes that apply to every connection.</summary>
    <remarks>
    query_timeout of 0 means no limit, which a long restore needs. page_size
    is how many rows the table browser fetches at a time; max_rows caps what
    a query tab will hold, because a SELECT without a TOP over a big table
    would otherwise fill memory. backup_dir is where a backup is copied to
    inside a Docker container before the restore; the SQL Server image owns
    /var/opt/mssql so a folder under it is always writable by the server.
    theme is system, dark or light: system keeps the desktop's style and palette.
    Dark is the default, and an unknown value falls back to it.
    check_updates is the daily look for a new release and skipped_update the
    version the user chose not to be offered; both are set in the About
    dialog, not in Settings, and belong to <see cref="updater.Updater"/>.
    </remarks>
    """
    login_timeout: int = 8
    query_timeout: int = 0
    page_size: int = 200
    max_rows: int = 10000
    backup_dir: str = "/var/opt/mssql/backups"
    confirm_destructive: bool = True
    theme: str = "dark"
    check_updates: bool = True
    skipped_update: str = ""

    @classmethod
    def from_dict(cls, data: dict) -> "Settings":
        """<summary>Defaults overlaid with whatever in the object has the right type, clamped to range.</summary>"""
        s = cls()
        if isinstance(data, dict):
            for f in fields(cls):
                if f.name in data:
                    value = _coerce(data[f.name], type(getattr(s, f.name)))
                    if value is not None:
                        setattr(s, f.name, value)
        s.clamp()
        return s

    def clamp(self) -> None:
        """<summary>Pull every numeric field into its allowed range in place.</summary>"""
        for name, (low, high) in SETTING_RANGES.items():
            setattr(self, name, min(max(getattr(self, name), low), high))
        if not self.backup_dir.startswith("/"):
            self.backup_dir = Settings().backup_dir
        if self.theme not in THEMES:
            self.theme = "dark"
        if self.skipped_update and not VERSION_PATTERN.match(self.skipped_update):
            self.skipped_update = ""

    def copy(self) -> "Settings":
        """<summary>An independent copy, for a dialog to edit without touching the live object until saved.</summary>"""
        return Settings(**asdict(self))


@dataclass
class Connection:
    """
    <summary>One saved server: where it is, who to log in as, and the Docker container it runs in if any.</summary>
    <remarks>
    container is the name of the Docker container when the server runs in
    one. It is what makes a restore from a local file possible: the backup
    is copied into the container with docker cp before RESTORE runs, since
    the server can only read files on its own filesystem. Leave it empty for
    a server that is not in a container; a restore then takes a path the
    server can see. remember_password says whether the password store holds
    a password for this id. The password itself is never on this object.
    </remarks>
    """
    id: str = ""
    name: str = ""
    host: str = "127.0.0.1"
    port: int = 1433
    user: str = "sa"
    database: str = "master"
    container: str = ""
    remember_password: bool = False

    @classmethod
    def new(cls, **kwargs) -> "Connection":
        """<summary>A connection with a fresh id unless one is given.</summary>"""
        c = cls(**kwargs)
        if not c.id:
            c.id = uuid.uuid4().hex[:12]
        return c

    @classmethod
    def from_dict(cls, data: dict) -> "Connection":
        """<summary>Defaults overlaid with the typed fields of the object; unknown keys are ignored.</summary>"""
        c = cls()
        for f in fields(cls):
            if f.name in data:
                value = _coerce(data[f.name], type(getattr(c, f.name)))
                if value is not None:
                    setattr(c, f.name, value)
        if not c.id:
            c.id = uuid.uuid4().hex[:12]
        return c

    def to_dict(self) -> dict:
        """<summary>The JSON shape, which is just the fields.</summary>"""
        return asdict(self)

    def validate(self) -> list[str]:
        """<summary>Problems that would make a connect fail or the file unsafe, empty when usable.</summary>"""
        problems = []
        if not self.name.strip():
            problems.append("Give the connection a name.")
        if not HOST_PATTERN.match(self.host.strip()):
            problems.append("The host must be a host name or address with no spaces.")
        if not 1 <= self.port <= 65535:
            problems.append("The port must be between 1 and 65535.")
        if not self.user.strip():
            problems.append("The login name cannot be empty.")
        if self.database and not NAME_PATTERN.match(self.database) and not re.match(r"^[A-Za-z0-9_ .-]+$", self.database):
            problems.append("The database name has characters SQL Server will not accept.")
        if self.container and not CONTAINER_PATTERN.match(self.container):
            problems.append("The container name can only hold letters, digits, dots, underscores and hyphens.")
        return problems

    def label(self) -> str:
        """<summary>What the window title and tree root show: the name, then host and port.</summary>"""
        return f"{self.name} ({self.host},{self.port})"

    def copy(self) -> "Connection":
        """<summary>An independent copy for a dialog to edit.</summary>"""
        return Connection(**asdict(self))


class LocalStore:
    """
    <summary>Loads and saves bakery.json: settings and connections together.</summary>
    <remarks>
    Saves go through a temporary file and rename so a crash mid write
    cannot leave a truncated file. A file that exists but is not a JSON
    object raises RuntimeError with the path, which the window shows and
    then exits, rather than silently starting empty and overwriting it on
    the next save. A missing file is the normal first run and gives the
    defaults. A record that carries a "password" key from a hand edit is
    dropped on load and never written back, because this file sits in a
    synced tree.
    </remarks>
    """

    def __init__(self, path: Path = DATA_FILE):
        self.path = path
        self.settings = Settings()
        self.connections: list[Connection] = []

    def load(self) -> None:
        """<summary>Read the file; a missing file means defaults and no connections.</summary>
        <exception cref="RuntimeError">The file exists but is not readable as the data file.</exception>"""
        self.settings = Settings()
        self.connections = []
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text())
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            records = data.get("connections", [])
            if not isinstance(records, list):
                raise ValueError("expected a 'connections' list")
            self.settings = Settings.from_dict(data.get("settings", {}))
            self.connections = [Connection.from_dict(d) for d in records if isinstance(d, dict)]
        except (ValueError, TypeError, OSError) as exc:
            raise RuntimeError(f"Could not read {self.path}: {exc}") from exc

    def save(self) -> None:
        """<summary>Write everything atomically, readable by the owner only.</summary>"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def to_dict(self) -> dict:
        """<summary>The file's shape: version, settings, connections.</summary>"""
        return {"version": 1, "settings": asdict(self.settings),
                "connections": [c.to_dict() for c in self.connections]}

    def get(self, conn_id: str) -> Connection | None:
        """<summary>The connection with that id, or None.</summary>"""
        return next((c for c in self.connections if c.id == conn_id), None)

    def upsert(self, conn: Connection) -> None:
        """<summary>Replace the connection with the same id, or append, then save.</summary>"""
        for i, c in enumerate(self.connections):
            if c.id == conn.id:
                self.connections[i] = conn
                break
        else:
            self.connections.append(conn)
        self.save()

    def remove(self, conn_id: str) -> None:
        """<summary>Drop the connection with that id and save; a missing id is not an error.</summary>"""
        self.connections = [c for c in self.connections if c.id != conn_id]
        self.save()


class PasswordStore:
    """
    <summary>Remembered passwords, keyed by connection id, in one owner only file outside the project tree.</summary>
    <remarks>
    The file is plain JSON at mode 600 in the user's config folder, which is
    the same protection the system gives an SSH private key or a .netrc.
    There is no keyring integration, deliberately: the distro keyring
    bindings are not in the stock package set and a password that cannot be
    read back is worse than one protected by file mode. A user who does not
    want this unticks "Remember password" and is asked on each connect.
    A corrupt file is treated as empty and overwritten on the next save,
    because losing a remembered password only costs a prompt.
    </remarks>
    """

    def __init__(self, path: Path = PASSWORDS_FILE):
        self.path = path
        self._values: dict[str, str] = {}

    def load(self) -> None:
        """<summary>Read the file; missing or unreadable means no remembered passwords.</summary>"""
        self._values = {}
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text())
            if isinstance(data, dict):
                self._values = {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}
        except (ValueError, OSError):
            self._values = {}

    def save(self) -> None:
        """<summary>Write atomically at mode 600, creating the folder at 700.</summary>
        <remarks>os.open only applies its mode when it creates the file, so a temporary file left behind by an
        earlier crash would keep whatever mode it had. fchmod sets 600 whichever way the file came to exist.</remarks>"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(json.dumps(self._values, indent=2) + "\n")
        os.replace(tmp, self.path)

    def get(self, conn_id: str) -> str | None:
        """<summary>The remembered password, or None.</summary>"""
        return self._values.get(conn_id)

    def set(self, conn_id: str, password: str) -> None:
        """<summary>Remember a password and save.</summary>"""
        self._values[conn_id] = password
        self.save()

    def forget(self, conn_id: str) -> None:
        """<summary>Drop a remembered password and save; a missing id is not an error.</summary>"""
        if conn_id in self._values:
            del self._values[conn_id]
            self.save()
