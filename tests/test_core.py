"""
<summary>
Unit tests for the parts of Bakery that run without a display, a server or
Docker: the data file and password store, the T-SQL builders and parsers,
the restore planning, and the Docker helper with subprocess replaced by a
recorder.
</summary>
<remarks>
The data file and password paths are redirected through environment
variables before the package is imported, because model.py reads them at
import time. Nothing here imports pymssql: db.py is imported for its
message helper and result types only, and Session is never constructed
against a server. Run with:
    python3 -m unittest discover -s tests -t .
</remarks>
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest

_SCRATCH = tempfile.mkdtemp(prefix="bakery-tests-")
os.environ["BAKERY_FILE"] = os.path.join(_SCRATCH, "bakery.json")
os.environ["BAKERY_PASSWORDS_FILE"] = os.path.join(_SCRATCH, "config", "passwords.json")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from bakery_app import db, docker, finder, model, sql  # noqa: E402
from bakery_app.model import Connection, LocalStore, PasswordStore, Settings  # noqa: E402


class SettingsTests(unittest.TestCase):
    """<summary>Type checking and clamping of the settings block.</summary>"""

    def test_defaults_and_clamp(self):
        s = Settings.from_dict({"page_size": 5, "max_rows": 10**9, "login_timeout": "8", "confirm_destructive": 1})
        self.assertEqual(s.page_size, 10)
        self.assertEqual(s.max_rows, 1000000)
        self.assertEqual(s.login_timeout, 8)
        self.assertTrue(s.confirm_destructive, "an int is not a bool and must leave the default alone")
        self.assertEqual(Settings.from_dict({"theme": "dark"}).theme, "dark")
        self.assertEqual(Settings.from_dict({"theme": "purple"}).theme, "dark")
        self.assertEqual(Settings().theme, "dark")

    def test_bool_refused_for_int(self):
        s = Settings.from_dict({"page_size": True})
        self.assertEqual(s.page_size, Settings().page_size)

    def test_backup_dir_must_be_absolute(self):
        s = Settings.from_dict({"backup_dir": "backups"})
        self.assertEqual(s.backup_dir, Settings().backup_dir)

    def test_copy_is_independent(self):
        s = Settings()
        c = s.copy()
        c.page_size = 999
        self.assertEqual(s.page_size, Settings().page_size)


class ConnectionTests(unittest.TestCase):
    """<summary>Validation and the id rules of a saved connection.</summary>"""

    def test_new_gets_id(self):
        c = Connection.new(name="x")
        self.assertEqual(len(c.id), 12)
        self.assertNotEqual(Connection.new().id, Connection.new().id)

    def test_validate(self):
        c = Connection.new(name="", host="bad host", port=0, user="", container="bad name")
        problems = c.validate()
        self.assertEqual(len(problems), 5)
        good = Connection.new(name="Local", host="127.0.0.1", port=1433, user="sa", container="mssql")
        self.assertEqual(good.validate(), [])

    def test_from_dict_drops_password_and_unknown_keys(self):
        c = Connection.from_dict({"name": "n", "password": "nope", "port": "1433", "unknown": 1})
        self.assertFalse(hasattr(c, "password"))
        self.assertEqual(c.port, 1433)
        self.assertNotIn("password", c.to_dict())

    def test_label(self):
        self.assertEqual(Connection.new(name="Dev", host="h", port=1).label(), "Dev (h,1)")


class LocalStoreTests(unittest.TestCase):
    """<summary>Round trips and refusal of a corrupt data file.</summary>"""

    def setUp(self):
        self.path = pathlib.Path(_SCRATCH) / "store" / "bakery.json"
        if self.path.exists():
            self.path.unlink()

    def test_missing_file_is_defaults(self):
        s = LocalStore(self.path)
        s.load()
        self.assertEqual(s.connections, [])
        self.assertEqual(s.settings, Settings())

    def test_round_trip_and_mode(self):
        s = LocalStore(self.path)
        c = Connection.new(name="Local", container="mssql")
        s.upsert(c)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        again = LocalStore(self.path)
        again.load()
        self.assertEqual(again.connections[0].to_dict(), c.to_dict())
        c.name = "Renamed"
        s.upsert(c)
        again.load()
        self.assertEqual(len(again.connections), 1)
        self.assertEqual(again.connections[0].name, "Renamed")
        s.remove(c.id)
        again.load()
        self.assertEqual(again.connections, [])

    def test_corrupt_file_raises(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("[1, 2]")
        s = LocalStore(self.path)
        with self.assertRaises(RuntimeError):
            s.load()

    def test_no_password_key_written(self):
        s = LocalStore(self.path)
        s.upsert(Connection.new(name="x", remember_password=True))
        self.assertNotIn("password", self.path.read_text().lower().replace("remember_password", ""))


class PasswordStoreTests(unittest.TestCase):
    """<summary>The owner only store: mode, round trip, tolerance of a corrupt file.</summary>"""

    def test_round_trip_mode_and_forget(self):
        path = pathlib.Path(_SCRATCH) / "pw" / "passwords.json"
        p = PasswordStore(path)
        p.load()
        self.assertIsNone(p.get("a"))
        p.set("a", "secret value")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        again = PasswordStore(path)
        again.load()
        self.assertEqual(again.get("a"), "secret value")
        again.forget("a")
        again.forget("never there")
        self.assertEqual(json.loads(path.read_text()), {})

    def test_stale_temporary_file_does_not_leak_its_mode(self):
        path = pathlib.Path(_SCRATCH) / "pw3" / "passwords.json"
        path.parent.mkdir(parents=True)
        stale = path.with_suffix(".tmp")
        stale.write_text("{}")
        os.chmod(stale, 0o644)
        p = PasswordStore(path)
        p.set("a", "secret value")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_corrupt_is_empty(self):
        path = pathlib.Path(_SCRATCH) / "pw2" / "passwords.json"
        path.parent.mkdir(parents=True)
        path.write_text("not json")
        p = PasswordStore(path)
        p.load()
        self.assertIsNone(p.get("a"))

    def test_default_path_is_outside_app_dir(self):
        self.assertFalse(str(model.PASSWORDS_FILE).startswith(str(model.APP_DIR)))


class QuotingTests(unittest.TestCase):
    """<summary>Identifier and literal quoting, the one place injection is prevented.</summary>"""

    def test_ident(self):
        self.assertEqual(sql.quote_ident("a]b"), "[a]]b]")
        self.assertEqual(sql.qualified("d", "s", "t"), "[d].[s].[t]")

    def test_str(self):
        self.assertEqual(sql.quote_str("it's"), "N'it''s'")

    def test_valid_database_name(self):
        self.assertTrue(sql.valid_database_name("Enterprise_Test"))
        self.assertTrue(sql.valid_database_name("with space"))
        self.assertFalse(sql.valid_database_name(""))
        self.assertFalse(sql.valid_database_name("a]b"))
        self.assertFalse(sql.valid_database_name(" lead"))
        self.assertFalse(sql.valid_database_name("x" * 129))


class BrowseSqlTests(unittest.TestCase):
    """<summary>The paged SELECT and its count.</summary>"""

    def test_page_with_keys(self):
        q = sql.page_sql("d", "dbo", "t", 200, 100, key_columns=["Id", "Sub"])
        self.assertEqual(q, "SELECT * FROM [d].[dbo].[t] ORDER BY [Id], [Sub] OFFSET 200 ROWS FETCH NEXT 100 ROWS ONLY;")

    def test_page_heap_and_where(self):
        q = sql.page_sql("d", "dbo", "t", 0, 50, where="WHERE  x = 1 ")
        self.assertEqual(q, "SELECT * FROM [d].[dbo].[t] WHERE x = 1 ORDER BY (SELECT NULL) OFFSET 0 ROWS FETCH NEXT 50 ROWS ONLY;")
        q = sql.page_sql("d", "dbo", "t", 0, 50, where="x = 1", order_by="x DESC")
        self.assertIn("WHERE x = 1 ORDER BY x DESC", q)

    def test_where_keyword_only_stripped_as_a_word(self):
        self.assertIn("WHERE whereabouts = 1", sql.page_sql("d", "s", "t", 0, 1, where="whereabouts = 1"))

    def test_count(self):
        self.assertEqual(sql.count_sql("d", "s", "t"), "SELECT COUNT_BIG(*) FROM [d].[s].[t];")
        self.assertEqual(sql.count_sql("d", "s", "t", "a=1"), "SELECT COUNT_BIG(*) FROM [d].[s].[t] WHERE a=1;")

    def test_select_top(self):
        text = sql.select_top_sql("d", "s", "t", ["a", "b"], 10)
        self.assertTrue(text.startswith("SELECT TOP (10) [a],\n       [b]\nFROM [d].[s].[t];"))
        self.assertIn("SELECT TOP (1000) *", sql.select_top_sql("d", "s", "t", []))

    def test_catalogue_queries_quote_database(self):
        self.assertIn("[my db].sys.tables", sql.tables_sql("my db"))
        self.assertIn("s.name = N'dbo' AND o.name = N'it''s'", sql.columns_sql("d", "dbo", "it's"))


class DesignerSqlTests(unittest.TestCase):
    """<summary>The query designer's SELECT builder, join suggestion and value checking.</summary>"""

    def _design(self):
        return sql.Design("db", [sql.DesignTable("dbo", "a", "t1"),
                                 sql.DesignTable("dbo", "b", "t2", "LEFT", "t2.[a_id] = t1.[id]")])

    def test_single_table_defaults_to_every_column_and_top(self):
        text = sql.design_sql(sql.Design("db", [sql.DesignTable("dbo", "a", "t1")]))
        self.assertEqual(text, "SELECT TOP (1000) t1.*\nFROM [db].[dbo].[a] AS t1;")

    def test_join_columns_where_and_order(self):
        d = self._design()
        d.columns = [("t1", "id"), ("t2", "na]me")]
        d.conditions = [sql.Condition("t1", "id", ">", "5", quoted=False),
                        sql.Condition("t2", "name", "LIKE", "o'x%", conjunction="OR")]
        d.order = [("t1", "id", True), ("t2", "name", False)]
        d.top = 0
        text = sql.design_sql(d)
        self.assertEqual(text.splitlines(), [
            "SELECT t1.[id],", "       t2.[na]]me]",
            "FROM [db].[dbo].[a] AS t1",
            "LEFT JOIN [db].[dbo].[b] AS t2 ON t2.[a_id] = t1.[id]",
            "WHERE t1.[id] > 5", "   OR t2.[name] LIKE N'o''x%'",
            "ORDER BY t1.[id] DESC, t2.[name];"])

    def test_in_between_and_null_operators(self):
        self.assertEqual(sql.condition_sql(sql.Condition("t1", "x", "IN", "1, 2 ,3", quoted=False)),
                         "t1.[x] IN (1, 2, 3)")
        self.assertEqual(sql.condition_sql(sql.Condition("t1", "x", "NOT IN", "a,b")), "t1.[x] NOT IN (N'a', N'b')")
        self.assertEqual(sql.condition_sql(sql.Condition("t1", "x", "BETWEEN", "1", "9", quoted=False)),
                         "t1.[x] BETWEEN 1 AND 9")
        self.assertEqual(sql.condition_sql(sql.Condition("t1", "x", "is null")), "t1.[x] IS NULL")
        self.assertEqual(sql.condition_sql(sql.Condition("t1", "x", "IS NOT NULL", "ignored")), "t1.[x] IS NOT NULL")

    def test_numeric_values_are_checked(self):
        self.assertEqual(sql.literal("-1.5", False), "-1.5")
        with self.assertRaises(ValueError):
            sql.literal("1; DROP", False)
        with self.assertRaises(ValueError):
            sql.condition_sql(sql.Condition("t1", "x", "=", "", quoted=False))
        with self.assertRaises(ValueError):
            sql.condition_sql(sql.Condition("t1", "x", "BETWEEN", "1", "", quoted=False))
        with self.assertRaises(ValueError):
            sql.condition_sql(sql.Condition("t1", "x", "IN", " , "))
        with self.assertRaises(ValueError):
            sql.condition_sql(sql.Condition("t1", "x", "~", "1"))

    def test_missing_table_or_join_refused(self):
        with self.assertRaises(ValueError):
            sql.design_sql(sql.Design("db"))
        d = self._design()
        d.tables[1].on_text = "  "
        with self.assertRaises(ValueError):
            sql.design_sql(d)

    def test_next_alias_skips_used(self):
        self.assertEqual(sql.next_alias([]), "t1")
        self.assertEqual(sql.next_alias([sql.DesignTable("s", "a", "t1"), sql.DesignTable("s", "b", "t3")]), "t2")

    def test_suggest_join_both_directions_and_composite(self):
        fks = [
            {"name": "FK_b_a", "from_schema": "dbo", "from_table": "b", "from_column": "a_id",
             "to_schema": "dbo", "to_table": "a", "to_column": "id", "ordinal": 1},
            {"name": "FK_c_b", "from_schema": "dbo", "from_table": "c", "from_column": "b1",
             "to_schema": "dbo", "to_table": "b", "to_column": "k1", "ordinal": 1},
            {"name": "FK_c_b", "from_schema": "dbo", "from_table": "c", "from_column": "b2",
             "to_schema": "dbo", "to_table": "b", "to_column": "k2", "ordinal": 2},
        ]
        a, b, c = sql.DesignTable("dbo", "a", "t1"), sql.DesignTable("dbo", "b", "t2"), sql.DesignTable("dbo", "c", "t3")
        self.assertEqual(sql.suggest_join(fks, b, [a]), ("t1", "t2.[a_id] = t1.[id]"))
        self.assertEqual(sql.suggest_join(fks, a, [b]), ("t2", "t1.[id] = t2.[a_id]"))
        self.assertEqual(sql.suggest_join(fks, c, [a, b]), ("t2", "t3.[b1] = t2.[k1] AND t3.[b2] = t2.[k2]"))
        self.assertIsNone(sql.suggest_join(fks, c, [a]))

    def test_foreign_keys_sql_quotes_database(self):
        self.assertIn("[my]]db].sys.foreign_keys", sql.foreign_keys_sql("my]db"))


class BatchSplitTests(unittest.TestCase):
    """<summary>GO handling in the editor.</summary>"""

    def test_split(self):
        text = "SELECT 1\nGO\n\n  go 3 \nSELECT 2\n-- GO inside a comment stays\nSELECT 'GO'\nGO"
        self.assertEqual(sql.split_batches(text), ["SELECT 1", "SELECT 2\n-- GO inside a comment stays\nSELECT 'GO'"])
        self.assertEqual(sql.split_batches("  \nGO\n"), [])


class RestorePlanningTests(unittest.TestCase):
    """<summary>Header parsing, the version and encryption refusals, MOVE targets and the final statement.</summary>"""

    def header_row(self, **over):
        row = {"DatabaseName": "Shop", "BackupTypeDescription": "Database",
               "BackupFinishDate": dt.datetime(2026, 9, 14, 21, 0, 4), "SoftwareVersionMajor": 16,
               "Collation": "SQL_Latin1_General_CP1_CI_AS", "CompatibilityLevel": 150, "BackupSize": 71761920,
               "KeyAlgorithm": None, "ServerName": "WINBOX"}
        row.update(over)
        return row

    def test_parse_header(self):
        h = sql.parse_header(self.header_row())
        self.assertEqual(h.database_name, "Shop")
        self.assertEqual(h.finished, "14/09/2026 21:00:04")
        self.assertEqual(h.version_name(), "SQL Server 2022")
        self.assertEqual(h.size_bytes, 71761920)
        self.assertEqual(h.key_algorithm, "")

    def test_problems(self):
        self.assertEqual(sql.restore_problems(sql.parse_header(self.header_row()), 17), [])
        newer = sql.restore_problems(sql.parse_header(self.header_row(SoftwareVersionMajor=17)), 16)
        self.assertEqual(len(newer), 1)
        self.assertIn("cannot restore to an older version", newer[0])
        tde = sql.restore_problems(sql.parse_header(self.header_row(KeyAlgorithm="AES_256")), 17)
        self.assertIn("encrypted", tde[0])
        log = sql.restore_problems(sql.parse_header(self.header_row(BackupTypeDescription="Transaction Log")), 17)
        self.assertIn("not a full database backup", log[0])
        for kind in ("Database Differential", "Partial", "Partial Differential", "File or Filegroup"):
            refused = sql.restore_problems(sql.parse_header(self.header_row(BackupTypeDescription=kind)), 17)
            self.assertEqual(len(refused), 1, kind)
            self.assertIn("not a full database backup", refused[0])
        self.assertEqual(sql.restore_problems(sql.parse_header(self.header_row(BackupTypeDescription="DATABASE")), 17), [])

    def files(self):
        return sql.parse_filelist([
            {"LogicalName": "Shop_Data", "PhysicalName": "C:\\Data\\Shop.mdf", "Type": "D"},
            {"LogicalName": "Shop_Data2", "PhysicalName": "C:\\Data\\Shop2.ndf", "Type": "D "},
            {"LogicalName": "Shop_Log", "PhysicalName": "C:\\Data\\Shop_log.ldf", "Type": "L"},
        ])

    def test_move_targets(self):
        moves = sql.move_targets(self.files(), "Shop Copy", "/var/opt/mssql/data/", "/var/opt/mssql/log")
        self.assertEqual(moves, [("Shop_Data", "/var/opt/mssql/data/Shop_Copy_1.mdf"),
                                 ("Shop_Data2", "/var/opt/mssql/data/Shop_Copy_2.ndf"),
                                 ("Shop_Log", "/var/opt/mssql/log/Shop_Copy_log1.ldf")])

    def test_move_refuses_filestream_and_empty(self):
        with self.assertRaises(ValueError):
            sql.move_targets([sql.BackupFile("fs", "C:\\fs", "S")], "x", "/d")
        with self.assertRaises(ValueError):
            sql.move_targets([], "x", "/d")

    def test_restore_sql(self):
        moves = sql.move_targets(self.files(), "Shop", "/var/opt/mssql/data")
        text = sql.restore_sql("Shop", "/var/opt/mssql/backups/it's.bak", moves, replace=True)
        self.assertEqual(text.splitlines()[0], "RESTORE DATABASE [Shop]")
        self.assertEqual(text.splitlines()[1], "FROM DISK = N'/var/opt/mssql/backups/it''s.bak'")
        self.assertEqual(text.splitlines()[2], "WITH RECOVERY, STATS = 10, REPLACE")
        self.assertIn("    , MOVE N'Shop_Log' TO N'/var/opt/mssql/data/Shop_log1.ldf'", text)
        self.assertTrue(text.endswith(";"))
        self.assertNotIn("REPLACE", sql.restore_sql("Shop", "/x.bak", moves))

    def test_header_and_filelist_sql(self):
        self.assertEqual(sql.header_sql("/a.bak"), "RESTORE HEADERONLY FROM DISK = N'/a.bak';")
        self.assertEqual(sql.filelist_sql("/a.bak"), "RESTORE FILELISTONLY FROM DISK = N'/a.bak';")
        self.assertEqual(sql.database_exists_sql("x"), "SELECT 1 FROM sys.databases WHERE name = N'x';")


class DbHelperTests(unittest.TestCase):
    """<summary>The driver error message cleaner and the result types, without a driver.</summary>"""

    def test_message_from_bytes_args(self):
        exc = Exception(18456, b"Login failed for user 'sa'.DB-Lib error message 20018, severity 14")
        self.assertEqual(db._message(exc), "Login failed for user 'sa'.")
        self.assertEqual(db._message(Exception("plain")), "plain")
        self.assertEqual(db._message(Exception()), "Exception")

    def test_message_from_nested_connect_args(self):
        # A failed connect: pymssql.OperationalError((18456, b"..."),), one tuple deeper than a query error.
        exc = Exception((18456, b"Login failed for user 'sa'.DB-Lib error message 20018, severity 14"))
        self.assertEqual(db._message(exc), "Login failed for user 'sa'.")

    def test_result_defaults(self):
        rs = db.ResultSet()
        self.assertEqual(rs.rowcount, -1)
        self.assertFalse(rs.truncated)
        self.assertEqual(db.BatchResult().sets, [])


class _Recorder:
    """<summary>A subprocess.run stand in that records calls and answers from a script of (returncode, stdout, stderr).</summary>"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        code, out, err = self.script.pop(0) if self.script else (0, "", "")
        return subprocess.CompletedProcess(cmd, code, out, err)


class DockerTests(unittest.TestCase):
    """<summary>Command building, the sg retry and the copy sequence, with no docker involved.</summary>"""

    def test_run_ok(self):
        rec = _Recorder([(0, "running\n", "")])
        res = docker.run(["inspect", "x"], runner=rec)
        self.assertTrue(res.ok)
        self.assertEqual(res.output, "running")
        self.assertEqual(rec.calls[0], ["docker", "inspect", "x"])

    def test_run_permission_denied_retries_through_sg_when_in_group(self):
        rec = _Recorder([(1, "", "permission denied while trying to connect to the docker API at unix:///var/run/docker.sock"),
                         (0, "ok", "")])
        original = docker.in_docker_group
        docker.in_docker_group = lambda: True
        try:
            res = docker.run(["ps"], runner=rec)
        finally:
            docker.in_docker_group = original
        self.assertTrue(res.ok)
        self.assertEqual(rec.calls[1][:3], ["sg", "docker", "-c"])
        self.assertEqual(rec.calls[1][3], "docker ps")

    def test_run_permission_denied_without_group_explains(self):
        rec = _Recorder([(1, "", "permission denied ... docker.sock")])
        original = docker.in_docker_group
        docker.in_docker_group = lambda: False
        try:
            res = docker.run(["ps"], runner=rec)
        finally:
            docker.in_docker_group = original
        self.assertFalse(res.ok)
        self.assertIn("docker group", res.output)
        self.assertEqual(len(rec.calls), 1)

    def test_container_running(self):
        self.assertTrue(docker.container_running("m", runner=_Recorder([(0, "running", "")])).ok)
        res = docker.container_running("m", runner=_Recorder([(0, "exited", "")]))
        self.assertFalse(res.ok)
        self.assertEqual(res.output, "exited")

    def test_copy_in_sequence(self):
        bak = pathlib.Path(_SCRATCH) / "my backup.bak"
        bak.write_bytes(b"x")
        rec = _Recorder([(0, "", ""), (0, "", ""), (0, "", "")])
        res = docker.copy_in("mssql", str(bak), "/var/opt/mssql/backups/", runner=rec)
        self.assertTrue(res.ok)
        self.assertEqual(res.output, "/var/opt/mssql/backups/my backup.bak")
        self.assertEqual(rec.calls[0], ["docker", "exec", "-u", "0", "mssql", "mkdir", "-p", "/var/opt/mssql/backups"])
        self.assertEqual(rec.calls[1], ["docker", "cp", str(bak), "mssql:/var/opt/mssql/backups/my backup.bak"])
        self.assertEqual(rec.calls[2][5:], ["chown", "mssql:root", "/var/opt/mssql/backups/my backup.bak"])

    def test_copy_in_chown_failure_falls_back_to_chmod(self):
        bak = pathlib.Path(_SCRATCH) / "b.bak"
        bak.write_bytes(b"x")
        rec = _Recorder([(0, "", ""), (0, "", ""), (1, "", "no such user"), (0, "", "")])
        res = docker.copy_in("mssql", str(bak), "/b", runner=rec)
        self.assertTrue(res.ok)
        self.assertEqual(rec.calls[3][5:], ["chmod", "a+r", "/b/b.bak"])

    def test_copy_in_missing_file_and_cp_failure(self):
        res = docker.copy_in("mssql", os.path.join(_SCRATCH, "missing.bak"), "/b", runner=_Recorder([]))
        self.assertFalse(res.ok)
        bak = pathlib.Path(_SCRATCH) / "c.bak"
        bak.write_bytes(b"x")
        res = docker.copy_in("mssql", str(bak), "/b", runner=_Recorder([(0, "", ""), (1, "", "no space")]))
        self.assertFalse(res.ok)
        self.assertIn("docker cp failed", res.output)

    def test_copy_in_read_only_folder_falls_back(self):
        bak = pathlib.Path(_SCRATCH) / "d.bak"
        bak.write_bytes(b"x")
        ro = "Error response from daemon: openat d.bak: read-only file system"
        rec = _Recorder([(0, "", ""), (1, "", ro), (0, "", ""), (0, "", ""), (0, "", "")])
        res = docker.copy_in("mssql", str(bak), "/var/opt/mssql/backups", runner=rec)
        self.assertTrue(res.ok)
        self.assertEqual(res.output, f"{docker.FALLBACK_DIR}/d.bak")
        self.assertEqual(rec.calls[2][5:], ["mkdir", "-p", docker.FALLBACK_DIR])
        self.assertEqual(rec.calls[3], ["docker", "cp", str(bak), f"mssql:{docker.FALLBACK_DIR}/d.bak"])
        res = docker.copy_in("mssql", str(bak), "/b", runner=_Recorder([(0, "", ""), (1, "", "no space")]))
        self.assertNotIn(docker.FALLBACK_DIR, res.output)


class FinderTests(unittest.TestCase):
    """<summary>The server finder's parsers, fed recorded Browser replies and docker ps lines.</summary>"""

    @staticmethod
    def _reply(text: str) -> bytes:
        body = text.encode("latin-1")
        return bytes([finder.BROWSER_RESPONSE]) + len(body).to_bytes(2, "little") + body

    def test_browser_reply_two_instances(self):
        data = self._reply("ServerName;BOX;InstanceName;MSSQLSERVER;IsClustered;No;Version;16.0.1000.6;tcp;1433;;"
                           "ServerName;BOX;InstanceName;SQLEXPRESS;IsClustered;No;Version;15.0.2000.5;tcp;50123;;")
        found = finder.parse_browser_response(data, "123.123.123.10")
        self.assertEqual([(f.host, f.port, f.instance) for f in found],
                         [("123.123.123.10", 1433, "MSSQLSERVER"), ("123.123.123.10", 50123, "SQLEXPRESS")])
        self.assertEqual(found[0].label(), "BOX")
        self.assertEqual(found[1].label(), "BOX\\SQLEXPRESS")

    def test_browser_reply_pipes_only_and_junk(self):
        data = self._reply("ServerName;BOX;InstanceName;PIPES;np;\\\\BOX\\pipe\\sql\\query;;")
        self.assertEqual(finder.parse_browser_response(data, "123.123.123.10"), [])
        self.assertEqual(finder.parse_browser_response(b"\x04xx", "123.123.123.10"), [])
        self.assertEqual(finder.parse_browser_response(b"", "123.123.123.10"), [])

    def test_docker_ps(self):
        out = ("sqlserver\tmcr.microsoft.com/mssql/server:2025-latest\t0.0.0.0:1433->1433/tcp, [::]:1433->1433/tcp\n"
               "web\tnginx:latest\t0.0.0.0:80->80/tcp\n"
               "other\tmcr.microsoft.com/mssql/server:2022-latest\t123.123.123.5:14330->1433/tcp\n"
               "unpublished\tmcr.microsoft.com/mssql/server:2022-latest\t1433/tcp\n")
        found = finder.parse_docker_ps(out)
        self.assertEqual([(f.container, f.host, f.port) for f in found],
                         [("sqlserver", "127.0.0.1", 1433), ("other", "123.123.123.5", 14330)])
        self.assertEqual(found[0].label(), "Docker sqlserver")

    def test_merge_keeps_first(self):
        a = finder.FoundServer("docker", "127.0.0.1", 1433, container="sqlserver")
        b = finder.FoundServer("local", "127.0.0.1", 1433)
        c = finder.FoundServer("local", "127.0.0.1", 1444)
        self.assertEqual(finder.merge([a], [b, c]), [a, c])


if __name__ == "__main__":
    unittest.main()
