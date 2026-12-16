"""
<summary>
Pure T-SQL builders and result parsers with no driver import, so the tests
can cover them without a server: identifier and literal quoting, the paged
SELECT the table browser runs, the RESTORE statement with its MOVE clauses, the SELECT the query designer
builds from its grids, and the readers for RESTORE HEADERONLY and RESTORE FILELISTONLY rows.
</summary>
<remarks>
Everything that goes into a statement here is quoted by these functions,
never by string formatting elsewhere. Object names use bracket quoting
with the closing bracket doubled; string literals use N'...' with the quote
doubled. The browser's WHERE and ORDER BY text is the one thing taken from
the user as raw T-SQL, on purpose: it is a developer tool and a filter box
that only took equality would be useless. It runs under the same login
the user typed, so it grants nothing they do not already have.
</remarks>
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

SYSTEM_DATABASES = ("master", "model", "msdb", "tempdb")

VERSION_NAMES = {
    10: "SQL Server 2008/R2",
    11: "SQL Server 2012",
    12: "SQL Server 2014",
    13: "SQL Server 2016",
    14: "SQL Server 2017",
    15: "SQL Server 2019",
    16: "SQL Server 2022",
    17: "SQL Server 2025",
}

DB_NAME_PATTERN = re.compile(r"^[^\[\]\x00-\x1f]{1,128}$")


def quote_ident(name: str) -> str:
    """<summary>Bracket quote one identifier, doubling any closing bracket inside it.</summary>"""
    return "[" + name.replace("]", "]]") + "]"


def quote_str(value: str) -> str:
    """<summary>An N'...' literal with embedded quotes doubled.</summary>"""
    return "N'" + value.replace("'", "''") + "'"


def qualified(database: str, schema: str, table: str) -> str:
    """<summary>[db].[schema].[table], each part quoted.</summary>"""
    return ".".join(quote_ident(p) for p in (database, schema, table))


def version_name(major: int | None) -> str:
    """<summary>The product name for a major version number, or "unknown".</summary>"""
    return VERSION_NAMES.get(major or 0, "unknown")


def valid_database_name(name: str) -> bool:
    """<summary>Whether a string can be a database name: non empty, no brackets or control characters, 128 or fewer.</summary>"""
    return bool(DB_NAME_PATTERN.match(name)) and name.strip() == name


# ------------------------------------------------------------------ catalogue
DATABASES_SQL = (
    "SELECT name, state_desc, recovery_model_desc, compatibility_level, "
    "CONVERT(varchar(19), create_date, 120) AS created "
    "FROM sys.databases ORDER BY CASE WHEN database_id <= 4 THEN 0 ELSE 1 END, name;"
)

SERVER_INFO_SQL = (
    "SELECT CAST(SERVERPROPERTY('ProductVersion') AS varchar(32)) AS version, "
    "CAST(SERVERPROPERTY('ProductMajorVersion') AS int) AS major, "
    "CAST(SERVERPROPERTY('Edition') AS varchar(64)) AS edition, "
    "CAST(SERVERPROPERTY('InstanceDefaultDataPath') AS nvarchar(512)) AS data_path, "
    "CAST(SERVERPROPERTY('InstanceDefaultLogPath') AS nvarchar(512)) AS log_path, "
    "CAST(SERVERPROPERTY('Collation') AS varchar(64)) AS collation;"
)


def tables_sql(database: str) -> str:
    """<summary>Every user table and view in a database with its row count, schema first then name.</summary>
    <remarks>Row counts come from sys.partitions, which is instant and close enough for a tree label; views show no count.</remarks>"""
    db = quote_ident(database)
    return (
        f"SELECT s.name AS [schema], t.name AS [name], 'TABLE' AS kind, "
        f"SUM(CASE WHEN p.index_id IN (0, 1) THEN p.rows ELSE 0 END) AS [rows] "
        f"FROM {db}.sys.tables t "
        f"JOIN {db}.sys.schemas s ON s.schema_id = t.schema_id "
        f"LEFT JOIN {db}.sys.partitions p ON p.object_id = t.object_id "
        f"WHERE t.is_ms_shipped = 0 "
        f"GROUP BY s.name, t.name "
        f"UNION ALL "
        f"SELECT s.name, v.name, 'VIEW', NULL "
        f"FROM {db}.sys.views v "
        f"JOIN {db}.sys.schemas s ON s.schema_id = v.schema_id "
        f"WHERE v.is_ms_shipped = 0 "
        f"ORDER BY 1, 2;"
    )


def columns_sql(database: str, schema: str, table: str) -> str:
    """<summary>The columns of one table or view in ordinal order, with type, length, nullability and primary key membership.</summary>"""
    db = quote_ident(database)
    return (
        f"SELECT c.column_id AS ordinal, c.name AS [column], ty.name AS [type], "
        f"c.max_length AS max_length, c.precision AS [precision], c.scale AS scale, "
        f"c.is_nullable AS nullable, c.is_identity AS [identity], "
        f"CASE WHEN ic.column_id IS NULL THEN 0 ELSE 1 END AS pk "
        f"FROM {db}.sys.columns c "
        f"JOIN {db}.sys.types ty ON ty.user_type_id = c.user_type_id "
        f"JOIN {db}.sys.objects o ON o.object_id = c.object_id "
        f"JOIN {db}.sys.schemas s ON s.schema_id = o.schema_id "
        f"LEFT JOIN {db}.sys.indexes i ON i.object_id = c.object_id AND i.is_primary_key = 1 "
        f"LEFT JOIN {db}.sys.index_columns ic ON ic.object_id = c.object_id AND ic.index_id = i.index_id "
        f"AND ic.column_id = c.column_id "
        f"WHERE s.name = {quote_str(schema)} AND o.name = {quote_str(table)} "
        f"ORDER BY c.column_id;"
    )


# ------------------------------------------------------------------ browsing
def _order_clause(order_by: str, key_columns: list[str]) -> str:
    """<summary>The ORDER BY for a paged select: the user's text, else the key columns, else a constant that OFFSET accepts.</summary>"""
    if order_by.strip():
        return "ORDER BY " + order_by.strip()
    if key_columns:
        return "ORDER BY " + ", ".join(quote_ident(c) for c in key_columns)
    return "ORDER BY (SELECT NULL)"


def _where_clause(where: str) -> str:
    """<summary>"WHERE ..." from the user's filter text, or empty; a leading WHERE typed by the user is tolerated.</summary>"""
    text = where.strip()
    if not text:
        return ""
    if text[:5].upper() == "WHERE" and (len(text) == 5 or text[5].isspace()):
        text = text[5:].strip()
    return "WHERE " + text if text else ""


def page_sql(database: str, schema: str, table: str, offset: int, limit: int,
             where: str = "", order_by: str = "", key_columns: list[str] | None = None) -> str:
    """
    <summary>One page of a table: SELECT * with the filter, an order and OFFSET/FETCH.</summary>
    <param name="offset">Rows to skip, zero for the first page.</param>
    <param name="limit">Rows to fetch.</param>
    <param name="where">Raw T-SQL for the WHERE clause, without the keyword or with it.</param>
    <param name="order_by">Raw T-SQL for the ORDER BY, without the keyword; empty uses the key columns.</param>
    <param name="key_columns">Primary key columns, used for a stable order when order_by is empty.</param>
    <remarks>OFFSET needs an ORDER BY; a heap with no key gets ORDER BY (SELECT NULL), which SQL Server accepts and which makes the page order arbitrary but legal.</remarks>
    """
    parts = [f"SELECT * FROM {qualified(database, schema, table)}"]
    w = _where_clause(where)
    if w:
        parts.append(w)
    parts.append(_order_clause(order_by, key_columns or []))
    parts.append(f"OFFSET {int(offset)} ROWS FETCH NEXT {int(limit)} ROWS ONLY;")
    return " ".join(parts)


def count_sql(database: str, schema: str, table: str, where: str = "") -> str:
    """<summary>COUNT_BIG(*) over the table with the same filter the page uses.</summary>"""
    parts = [f"SELECT COUNT_BIG(*) FROM {qualified(database, schema, table)}"]
    w = _where_clause(where)
    if w:
        parts.append(w)
    return " ".join(parts) + ";"


def select_top_sql(database: str, schema: str, table: str, columns: list[str], top: int = 1000) -> str:
    """<summary>A SELECT TOP script with the column list spelt out, for the query editor.</summary>"""
    cols = ",\n       ".join(quote_ident(c) for c in columns) if columns else "*"
    return f"SELECT TOP ({int(top)}) {cols}\nFROM {qualified(database, schema, table)};\n"


# ------------------------------------------------------------------ query designer
NUMERIC_TYPES = ("int", "bigint", "smallint", "tinyint", "bit", "decimal", "numeric", "money", "smallmoney",
                 "float", "real")

OPERATORS = ("=", "<>", ">", ">=", "<", "<=", "LIKE", "NOT LIKE", "IN", "NOT IN", "BETWEEN", "IS NULL",
             "IS NOT NULL")

NUMBER_PATTERN = re.compile(r"^-?\d+(\.\d+)?$")


def foreign_keys_sql(database: str) -> str:
    """<summary>Every foreign key column pair in a database: the referencing table and column, the referenced table and column, with the constraint name and ordinal for composite keys.</summary>"""
    db = quote_ident(database)
    return (
        f"SELECT fk.name AS [name], fs.name AS [from_schema], ft.name AS [from_table], fc.name AS [from_column], "
        f"ps.name AS [to_schema], pt.name AS [to_table], pc.name AS [to_column], c.constraint_column_id AS ordinal "
        f"FROM {db}.sys.foreign_keys fk "
        f"JOIN {db}.sys.foreign_key_columns c ON c.constraint_object_id = fk.object_id "
        f"JOIN {db}.sys.tables ft ON ft.object_id = fk.parent_object_id "
        f"JOIN {db}.sys.schemas fs ON fs.schema_id = ft.schema_id "
        f"JOIN {db}.sys.columns fc ON fc.object_id = c.parent_object_id AND fc.column_id = c.parent_column_id "
        f"JOIN {db}.sys.tables pt ON pt.object_id = fk.referenced_object_id "
        f"JOIN {db}.sys.schemas ps ON ps.schema_id = pt.schema_id "
        f"JOIN {db}.sys.columns pc ON pc.object_id = c.referenced_object_id AND pc.column_id = c.referenced_column_id "
        f"ORDER BY fk.name, c.constraint_column_id;"
    )


@dataclass
class DesignTable:
    """<summary>One table in a designed query: its name, the alias it gets in the SQL, and how it joins to a table already in the design.</summary>
    <remarks>The first table has no join. on_text is the ON clause as raw T-SQL, written by the foreign key lookup or the join dialog and editable after; the aliases in it are the ones shown in the grid.</remarks>"""
    schema: str
    name: str
    alias: str
    join_kind: str = "INNER"
    on_text: str = ""


@dataclass
class Condition:
    """<summary>One row of the WHERE grid: alias.column, an operator, the typed value(s) and the conjunction that joins it to the row before.</summary>
    <remarks>quoted says the value is a string and gets N'...'; a numeric column takes the value as a number and refuses anything that is not one. IN splits the value on commas; BETWEEN uses value and value2.</remarks>"""
    alias: str
    column: str
    op: str = "="
    value: str = ""
    value2: str = ""
    quoted: bool = True
    conjunction: str = "AND"


@dataclass
class Design:
    """<summary>Everything the designer tab holds, in a form the builder can turn into one SELECT.</summary>"""
    database: str
    tables: list[DesignTable] = field(default_factory=list)
    columns: list[tuple[str, str]] = field(default_factory=list)
    conditions: list[Condition] = field(default_factory=list)
    order: list[tuple[str, str, bool]] = field(default_factory=list)
    top: int = 1000


def next_alias(tables: list[DesignTable]) -> str:
    """<summary>The first alias of the form t1, t2, ... not already used.</summary>"""
    used = {t.alias for t in tables}
    n = 1
    while f"t{n}" in used:
        n += 1
    return f"t{n}"


def column_ref(alias: str, column: str) -> str:
    """<summary>alias.[column] with only the column quoted; aliases are generated and never need it.</summary>"""
    return f"{alias}.{quote_ident(column)}"


def literal(value: str, quoted: bool) -> str:
    """<summary>A string literal, or a number checked to look like one.</summary>
    <exception cref="ValueError">A numeric column was given something that is not a plain number.</exception>"""
    if quoted:
        return quote_str(value)
    text = value.strip()
    if not NUMBER_PATTERN.match(text):
        raise ValueError(f"'{value}' is not a number, and the column is numeric.")
    return text


def condition_sql(c: Condition) -> str:
    """<summary>One predicate from a Condition row, without its conjunction.</summary>
    <exception cref="ValueError">A value is missing or malformed for the operator.</exception>"""
    ref = column_ref(c.alias, c.column)
    op = c.op.upper()
    if op in ("IS NULL", "IS NOT NULL"):
        return f"{ref} {op}"
    if op in ("IN", "NOT IN"):
        items = [v.strip() for v in c.value.split(",") if v.strip()]
        if not items:
            raise ValueError(f"{op} needs a comma separated list of values.")
        return f"{ref} {op} (" + ", ".join(literal(v, c.quoted) for v in items) + ")"
    if op == "BETWEEN":
        if not c.value.strip() or not c.value2.strip():
            raise ValueError("BETWEEN needs both values.")
        return f"{ref} BETWEEN {literal(c.value, c.quoted)} AND {literal(c.value2, c.quoted)}"
    if op not in OPERATORS:
        raise ValueError(f"Unknown operator {c.op}.")
    if not c.value.strip() and not c.quoted:
        raise ValueError(f"{ref} {op} needs a value.")
    return f"{ref} {op} {literal(c.value, c.quoted)}"


def suggest_join(fks: list[dict], new: DesignTable, existing: list[DesignTable]) -> tuple[str, str] | None:
    """
    <summary>Find a foreign key between the new table and one already in the design, in either direction, and return (alias joined to, ON text).</summary>
    <remarks>The first match in the catalogue's order wins; composite keys produce an ON with every column pair ANDed. Tables already in the design are tried in the order they were added, so a table joins to the earliest one it has a key to.</remarks>
    """
    for other in existing:
        pairs: dict[str, list[str]] = {}
        for fk in fks:
            frm = (fk["from_schema"], fk["from_table"])
            to = (fk["to_schema"], fk["to_table"])
            if frm == (new.schema, new.name) and to == (other.schema, other.name):
                pairs.setdefault(fk["name"], []).append(
                    f"{column_ref(new.alias, fk['from_column'])} = {column_ref(other.alias, fk['to_column'])}")
            elif to == (new.schema, new.name) and frm == (other.schema, other.name):
                pairs.setdefault(fk["name"], []).append(
                    f"{column_ref(new.alias, fk['to_column'])} = {column_ref(other.alias, fk['from_column'])}")
        if pairs:
            first = next(iter(pairs.values()))
            return other.alias, " AND ".join(first)
    return None


def design_sql(d: Design) -> str:
    """
    <summary>The SELECT a Design describes: TOP, the column list or every table's columns, the joins, WHERE and ORDER BY.</summary>
    <exception cref="ValueError">The design has no table, a joined table has no ON text, or a condition is malformed.</exception>
    """
    if not d.tables:
        raise ValueError("Add a table first.")
    cols = [column_ref(a, c) for a, c in d.columns] or [f"{t.alias}.*" for t in d.tables]
    top = f"TOP ({int(d.top)}) " if d.top and d.top > 0 else ""
    lines = [f"SELECT {top}" + ",\n       ".join(cols)]
    first = d.tables[0]
    lines.append(f"FROM {qualified(d.database, first.schema, first.name)} AS {first.alias}")
    for t in d.tables[1:]:
        if not t.on_text.strip():
            raise ValueError(f"Table {t.alias} ({t.schema}.{t.name}) has no join condition.")
        kind = "LEFT JOIN" if t.join_kind.upper().startswith("LEFT") else "INNER JOIN"
        lines.append(f"{kind} {qualified(d.database, t.schema, t.name)} AS {t.alias} ON {t.on_text.strip()}")
    for i, c in enumerate(d.conditions):
        prefix = "WHERE " if i == 0 else ("   OR " if c.conjunction.upper() == "OR" else "  AND ")
        lines.append(prefix + condition_sql(c))
    if d.order:
        lines.append("ORDER BY " + ", ".join(f"{column_ref(a, c)}{' DESC' if desc else ''}" for a, c, desc in d.order))
    return "\n".join(lines) + ";"


# ------------------------------------------------------------------ restore
@dataclass
class BackupFile:
    """<summary>One row of RESTORE FILELISTONLY that matters for a MOVE: logical name, original path, type letter (D, L, S, F).</summary>"""
    logical_name: str
    physical_name: str
    file_type: str


@dataclass
class BackupHeader:
    """<summary>The RESTORE HEADERONLY fields that decide whether a restore can work, plus what to show the user.</summary>"""
    database_name: str = ""
    backup_type: str = ""
    finished: str = ""
    major_version: int | None = None
    collation: str = ""
    compatibility_level: int | None = None
    size_bytes: int | None = None
    key_algorithm: str = ""
    server_name: str = ""

    def version_name(self) -> str:
        """<summary>The product name of the server that took the backup.</summary>"""
        return version_name(self.major_version)


def _pick(row: dict, *names):
    """<summary>The first of several column names present in a row, or None. HEADERONLY column names drift between versions.</summary>"""
    for n in names:
        if n in row and row[n] is not None:
            return row[n]
    return None


def parse_header(row: dict) -> BackupHeader:
    """<summary>Build a BackupHeader from a HEADERONLY row keyed by column name.</summary>
    <remarks>Values are read by name rather than position because the column layout changes between versions and the row has around sixty columns.</remarks>"""
    h = BackupHeader()
    h.database_name = str(_pick(row, "DatabaseName") or "")
    h.backup_type = str(_pick(row, "BackupTypeDescription") or "")
    finished = _pick(row, "BackupFinishDate")
    h.finished = finished.strftime("%d/%m/%Y %H:%M:%S") if hasattr(finished, "strftime") else str(finished or "")
    major = _pick(row, "SoftwareVersionMajor")
    h.major_version = int(major) if isinstance(major, (int, float)) or (isinstance(major, str) and major.isdigit()) else None
    h.collation = str(_pick(row, "Collation") or "")
    compat = _pick(row, "CompatibilityLevel")
    h.compatibility_level = int(compat) if isinstance(compat, (int, float)) else None
    size = _pick(row, "BackupSize")
    h.size_bytes = int(size) if isinstance(size, (int, float)) else None
    h.key_algorithm = str(_pick(row, "KeyAlgorithm") or "")
    h.server_name = str(_pick(row, "ServerName") or "")
    return h


def parse_filelist(rows: list[dict]) -> list[BackupFile]:
    """<summary>BackupFile records from FILELISTONLY rows keyed by column name.</summary>"""
    out = []
    for row in rows:
        out.append(BackupFile(str(row.get("LogicalName") or ""), str(row.get("PhysicalName") or ""),
                              str(row.get("Type") or "").strip().upper()))
    return out


def restore_problems(header: BackupHeader, server_major: int | None) -> list[str]:
    """<summary>Reasons the restore cannot work on this server, empty when it can.</summary>
    <remarks>A backup restores into its own major version or newer, never older; a TDE backup needs the certificate here first.
    Only a full backup, whose type is exactly "Database", restores on its own. A differential ("Database Differential"),
    a partial or a file backup also mentions the word but needs a base restored WITH NORECOVERY first, so it is refused.</remarks>"""
    problems = []
    if header.major_version is not None and server_major is not None and header.major_version > server_major:
        problems.append(f"This backup is from {header.version_name()} (major {header.major_version}); "
                        f"this server is {version_name(server_major)} (major {server_major}). "
                        "SQL Server cannot restore to an older version.")
    if header.key_algorithm and header.key_algorithm.upper() != "NULL":
        problems.append(f"This backup is encrypted with {header.key_algorithm}. The certificate from the source "
                        "server must be installed here before it can be restored.")
    if header.backup_type and header.backup_type.strip().lower() != "database":
        problems.append(f"This is a {header.backup_type.lower()}, not a full database backup. Bakery only restores "
                        "full backups.")
    return problems


def move_targets(files: list[BackupFile], database: str, data_dir: str, log_dir: str | None = None) -> list[tuple[str, str]]:
    """
    <summary>Where each file in the backup lands: (logical name, new path) pairs for the MOVE clauses.</summary>
    <remarks>
    The backup records Windows paths like C:\\... that do not exist on a
    Linux server, so every file needs a MOVE. Data files are named after the
    target database with a sequence number, .mdf for the first and .ndf for
    the rest; log files get _log with their own sequence. FILESTREAM (S) and
    full text (F) files are refused by raising, because SQL Server for Linux
    does not support FILESTREAM and a restore with one would fail half way.
    </remarks>
    <exception cref="ValueError">The backup contains a file type that cannot be restored here.</exception>
    """
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", database).strip("_") or "database"
    data_dir = data_dir.rstrip("/") or "/var/opt/mssql/data"
    log_dir = (log_dir or data_dir).rstrip("/")
    data_seq = log_seq = 0
    out = []
    for f in files:
        if f.file_type == "D":
            data_seq += 1
            ext = "mdf" if data_seq == 1 else "ndf"
            out.append((f.logical_name, f"{data_dir}/{safe}_{data_seq}.{ext}"))
        elif f.file_type == "L":
            log_seq += 1
            out.append((f.logical_name, f"{log_dir}/{safe}_log{log_seq}.ldf"))
        elif f.file_type in ("S", "F"):
            raise ValueError(f"The backup contains a FILESTREAM or full text file ('{f.logical_name}'), "
                             "which SQL Server for Linux cannot restore.")
        else:
            raise ValueError(f"Unrecognised file type '{f.file_type}' for '{f.logical_name}'.")
    if not out:
        raise ValueError("The backup lists no data or log files.")
    return out


def restore_sql(database: str, backup_path: str, moves: list[tuple[str, str]], replace: bool = False) -> str:
    """<summary>The RESTORE DATABASE statement with RECOVERY, STATS and one MOVE per file.</summary>
    <param name="replace">Add WITH REPLACE, which overwrites an existing database of that name. The caller confirms this with the user.</param>"""
    lines = [f"RESTORE DATABASE {quote_ident(database)}",
             f"FROM DISK = {quote_str(backup_path)}",
             "WITH RECOVERY, STATS = 10" + (", REPLACE" if replace else "")]
    for logical, target in moves:
        lines.append(f"    , MOVE {quote_str(logical)} TO {quote_str(target)}")
    return "\n".join(lines) + ";"


def header_sql(backup_path: str) -> str:
    """<summary>RESTORE HEADERONLY for a path the server can read.</summary>"""
    return f"RESTORE HEADERONLY FROM DISK = {quote_str(backup_path)};"


def filelist_sql(backup_path: str) -> str:
    """<summary>RESTORE FILELISTONLY for a path the server can read.</summary>"""
    return f"RESTORE FILELISTONLY FROM DISK = {quote_str(backup_path)};"


def database_exists_sql(database: str) -> str:
    """<summary>1 when a database of that name exists, else no rows.</summary>"""
    return f"SELECT 1 FROM sys.databases WHERE name = {quote_str(database)};"


def split_batches(text: str) -> list[str]:
    """
    <summary>Split editor text on GO lines, the way sqlcmd and SSMS do, dropping empty batches.</summary>
    <remarks>GO is only recognised on a line of its own (surrounding whitespace allowed, any case), never inside a statement. An optional count after GO is ignored rather than honoured.</remarks>
    """
    batches: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        if re.match(r"^\s*GO(\s+\d+)?\s*$", line, re.IGNORECASE):
            chunk = "\n".join(current).strip()
            if chunk:
                batches.append(chunk)
            current = []
        else:
            current.append(line)
    chunk = "\n".join(current).strip()
    if chunk:
        batches.append(chunk)
    return batches
