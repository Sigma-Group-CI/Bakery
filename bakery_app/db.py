"""
<summary>
The database session: one pymssql connection per window, with the handful
of operations the interface needs on top of it. Everything here blocks and
is called from a worker thread; the GUI never touches a Session directly.
</summary>
<remarks>
pymssql is imported lazily inside connect() so the rest of the app, and the
tests, load without the driver present; a missing driver becomes a
DriverMissing error with the apt package name in it, shown once, rather
than an import failure at start. The connection runs in autocommit, which
RESTORE requires (it refuses to run inside a transaction) and which matches
what a query window in SSMS does. A Session is used by one worker at a time:
the window queues database work serially, and the lock here is a guard
against a programming slip, not a design for concurrency.
</remarks>
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from . import sql
from .model import Connection, Settings


class DriverMissing(RuntimeError):
    """<summary>Raised when pymssql cannot be imported; the message names the package to install.</summary>"""


@dataclass
class ResultSet:
    """<summary>One result set of a batch: column names and rows as tuples, plus the count the server reported.</summary>
    <remarks>rowcount is the server's number for a statement with no result set (an UPDATE, say) and -1 when unknown. truncated says rows were cut at the max_rows setting.</remarks>"""
    columns: list[str] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)
    rowcount: int = -1
    truncated: bool = False


@dataclass
class BatchResult:
    """<summary>What running one batch produced: zero or more result sets, the elapsed time, and the error if it failed.</summary>"""
    sets: list[ResultSet] = field(default_factory=list)
    seconds: float = 0.0
    error: str = ""


@dataclass
class ServerInfo:
    """<summary>Version, edition and default paths read once on connect.</summary>"""
    version: str = ""
    major: int | None = None
    edition: str = ""
    data_path: str = ""
    log_path: str = ""
    collation: str = ""


def _message(exc: BaseException) -> str:
    """
    <summary>A readable message from a pymssql error, whose args are often (number, bytes).</summary>
    <remarks>pymssql wraps the server's text in bytes with a trailing "DB-Lib error message ..." line that only repeats the number; that tail is dropped.
    A failed connect nests one level deeper, args being ((number, bytes),), so tuples in args are opened out
    first; without that the login error showed as the raw tuple text.</remarks>
    """
    args: list = []
    pending = list(getattr(exc, "args", ()))
    while pending:
        a = pending.pop(0)
        if isinstance(a, tuple):
            pending[:0] = list(a)
        else:
            args.append(a)
    text = ""
    for a in args:
        if isinstance(a, bytes):
            text = a.decode("utf-8", "replace")
            break
        if isinstance(a, str) and len(a) > len(text):
            text = a
    if not text:
        text = str(exc) or type(exc).__name__
    marker = text.find("DB-Lib error message")
    if marker > 0:
        text = text[:marker].rstrip(", \n")
    return text.strip()


class Session:
    """
    <summary>A live connection to one server, with the catalogue reads and the restore built on top of plain queries.</summary>
    <remarks>
    Construct with the saved Connection and the password, then call
    connect(). Every method raises RuntimeError with the server's message on
    failure, so the worker can show it without knowing the driver's
    exception classes. close() is safe to call twice.
    </remarks>
    """

    def __init__(self, conn: Connection, password: str, settings: Settings):
        self.conn = conn
        self._password = password
        self.settings = settings
        self._db = None
        self._lock = threading.Lock()
        self.info = ServerInfo()

    # -- lifecycle
    def connect(self) -> ServerInfo:
        """<summary>Open the connection and read the server's version and paths.</summary>
        <exception cref="DriverMissing">pymssql is not installed.</exception>
        <exception cref="RuntimeError">The server refused the login or could not be reached.</exception>"""
        try:
            import pymssql  # noqa: PLC0415  (lazy on purpose, see the module remarks)
        except ImportError as exc:
            raise DriverMissing("The pymssql driver is not installed. Install it with: sudo apt install python3-pymssql") from exc
        try:
            self._db = pymssql.connect(
                server=self.conn.host, port=str(self.conn.port), user=self.conn.user, password=self._password,
                database=self.conn.database or "master", login_timeout=self.settings.login_timeout,
                timeout=self.settings.query_timeout, charset="UTF-8", as_dict=False, autocommit=True,
                appname="Bakery")
        except Exception as exc:  # noqa: BLE001  (every driver error is reported the same way)
            raise RuntimeError(_message(exc)) from exc
        row = self.query_dicts(sql.SERVER_INFO_SQL)
        if row:
            r = row[0]
            self.info = ServerInfo(str(r.get("version") or ""), r.get("major"), str(r.get("edition") or ""),
                                   str(r.get("data_path") or ""), str(r.get("log_path") or ""),
                                   str(r.get("collation") or ""))
        return self.info

    def close(self) -> None:
        """<summary>Close the connection; a connection that is already closed or broken is ignored.</summary>"""
        db, self._db = self._db, None
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass

    @property
    def connected(self) -> bool:
        """<summary>Whether connect() succeeded and close() has not been called.</summary>"""
        return self._db is not None

    # -- queries
    def run_batch(self, text: str, max_rows: int | None = None) -> BatchResult:
        """
        <summary>Execute one batch and collect every result set it produces, cut at max_rows each.</summary>
        <remarks>A batch that fails part way keeps the sets produced before the error and carries the message; the caller shows both. Rows are tuples so a wide result stays cheap.</remarks>
        """
        limit = self.settings.max_rows if max_rows is None else max_rows
        result = BatchResult()
        if self._db is None:
            result.error = "Not connected."
            return result
        started = time.monotonic()
        with self._lock:
            cur = self._db.cursor()
            try:
                cur.execute(text)
                while True:
                    rs = ResultSet()
                    if cur.description:
                        rs.columns = [str(d[0]) for d in cur.description]
                        rows = cur.fetchmany(limit + 1)
                        if len(rows) > limit:
                            rs.rows = [tuple(r) for r in rows[:limit]]
                            rs.truncated = True
                        else:
                            rs.rows = [tuple(r) for r in rows]
                        rs.rowcount = len(rs.rows)
                    else:
                        rs.rowcount = cur.rowcount if cur.rowcount is not None else -1
                    result.sets.append(rs)
                    if not cur.nextset():
                        break
            except Exception as exc:  # noqa: BLE001
                result.error = _message(exc)
            finally:
                try:
                    cur.close()
                except Exception:  # noqa: BLE001
                    pass
        result.seconds = time.monotonic() - started
        return result

    def query_dicts(self, text: str) -> list[dict]:
        """<summary>The first result set of a statement as a list of dicts keyed by column name.</summary>
        <exception cref="RuntimeError">The statement failed.</exception>"""
        res = self.run_batch(text, max_rows=self.settings.max_rows)
        if res.error:
            raise RuntimeError(res.error)
        for rs in res.sets:
            if rs.columns:
                return [dict(zip(rs.columns, row)) for row in rs.rows]
        return []

    def execute(self, text: str) -> None:
        """<summary>Run a statement for its effect, raising on failure.</summary>
        <exception cref="RuntimeError">The statement failed.</exception>"""
        res = self.run_batch(text, max_rows=1)
        if res.error:
            raise RuntimeError(res.error)

    # -- catalogue
    def databases(self) -> list[dict]:
        """<summary>Every database with state, recovery model, compatibility level and creation date; system ones first.</summary>"""
        return self.query_dicts(sql.DATABASES_SQL)

    def tables(self, database: str) -> list[dict]:
        """<summary>User tables and views of one database with approximate row counts.</summary>"""
        return self.query_dicts(sql.tables_sql(database))

    def columns(self, database: str, schema: str, table: str) -> list[dict]:
        """<summary>Columns of one table or view in ordinal order.</summary>"""
        return self.query_dicts(sql.columns_sql(database, schema, table))

    def foreign_keys(self, database: str) -> list[dict]:
        """<summary>Every foreign key column pair in a database, for the query designer's join suggestions.</summary>"""
        return self.query_dicts(sql.foreign_keys_sql(database))

    def key_columns(self, database: str, schema: str, table: str) -> list[str]:
        """<summary>Primary key column names in ordinal order, empty for a heap or a view.</summary>"""
        return [str(c["column"]) for c in self.columns(database, schema, table) if c.get("pk")]

    def page(self, database: str, schema: str, table: str, offset: int, limit: int,
             where: str = "", order_by: str = "", key_columns: list[str] | None = None) -> ResultSet:
        """<summary>One page of rows for the table browser.</summary>
        <exception cref="RuntimeError">The filter or order text is not valid T-SQL, or the query failed.</exception>"""
        res = self.run_batch(sql.page_sql(database, schema, table, offset, limit, where, order_by, key_columns),
                             max_rows=limit)
        if res.error:
            raise RuntimeError(res.error)
        return next((rs for rs in res.sets if rs.columns), ResultSet())

    def count(self, database: str, schema: str, table: str, where: str = "") -> int:
        """<summary>Row count under the browser's filter.</summary>"""
        rows = self.query_dicts(sql.count_sql(database, schema, table, where))
        if rows:
            value = next(iter(rows[0].values()))
            return int(value or 0)
        return 0

    # -- restore
    def backup_header(self, path: str) -> sql.BackupHeader:
        """<summary>Read RESTORE HEADERONLY for a path on the server's filesystem.</summary>"""
        rows = self.query_dicts(sql.header_sql(path))
        if not rows:
            raise RuntimeError(f"The server could not read a backup header from {path}.")
        return sql.parse_header(rows[0])

    def backup_files(self, path: str) -> list[sql.BackupFile]:
        """<summary>Read RESTORE FILELISTONLY for a path on the server's filesystem.</summary>"""
        rows = self.query_dicts(sql.filelist_sql(path))
        if not rows:
            raise RuntimeError(f"The server could not read the file list from {path}.")
        return sql.parse_filelist(rows)

    def database_exists(self, database: str) -> bool:
        """<summary>Whether a database of that name exists on the server.</summary>"""
        return bool(self.query_dicts(sql.database_exists_sql(database)))

    def restore(self, database: str, path: str, moves: list[tuple[str, str]], replace: bool) -> float:
        """
        <summary>Run the RESTORE DATABASE statement from master and return the seconds it took.</summary>
        <remarks>The connection is switched to master first because a restore cannot run while the connection sits in the database being replaced. It is switched back to the saved default afterwards, best effort.</remarks>
        <exception cref="RuntimeError">The restore failed; the message is the server's.</exception>
        """
        started = time.monotonic()
        self.execute("USE [master];")
        try:
            self.execute(sql.restore_sql(database, path, moves, replace))
        finally:
            default = self.conn.database or "master"
            try:
                self.execute(f"USE {sql.quote_ident(default)};")
            except RuntimeError:
                pass
        return time.monotonic() - started
