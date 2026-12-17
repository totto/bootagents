"""A general SQL interface, and the tools the `sql` agent type offers over it.

`SqlInterface` is what the agent talks to: six typed operations (describe, ensure_table, select, export, insert, update). `SQLite` is
the implementation for a SQLite file. Another database would be another subclass; the agent and its tools do not change.

The model never writes SQL. It turns an instruction in words (or a SQL statement it was given) into calls of the tools below,
and this module builds the SQL from the typed arguments:

    sql_describe       the tables there are, with their columns, keys and row counts
    sql_ensure_table   make sure a table exists: checked first, created only when missing; a table that exists is kept as it is,
                       missing columns are added, a column of another type is reported, nothing is ever dropped or changed
    sql_select         read rows: equality, comparison and `contains` conditions (AND), a text search, ordering, a limit
    sql_export         every matching row as a CSV or JSON file attached to the result (read only)
    sql_insert         add one or many rows; with a `key` (column names) a row that already has the key is not added twice:
                       `on_exists` says whether it is skipped (the default), updated or an error
    sql_update         change columns of the rows a `where` selects (at most MAX_UPDATE rows)

There is no delete, drop, alter or any other statement. Table and column names are checked against NAME and then quoted, every
value is a bound parameter, values are checked against the column's type, and each write is one transaction (a batch that fails
is rolled back whole). A table must exist before rows are inserted or changed, so the model has to ensure it first.
`functions.tools` validates the top-level fields of each call against the schema before any of this runs."""
import csv, io, json, re, sqlite3
from abc import ABC, abstractmethod
from contextlib import closing
from pathlib import Path

from functions import results, vault
from functions.env import works_dir
from functions.tools import Tool

NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")             # table and column names
FILE = re.compile(r"\w[\w.-]{0,63}")                   # the database file name: no folders
TYPES = {"text": ("TEXT", "string"), "integer": ("INTEGER", "integer"), "number": ("REAL", "number")}
OPS = ("=", "!=", "<", "<=", ">", ">=", "contains", "is_null", "not_null")
RESERVED = ("rowid", "oid", "_rowid_")                  # SQLite's own row number: not a name
ON_EXISTS = ("skip", "update", "error")
LIMIT, MAX_LIMIT = 20, 100                              # rows `select` returns by default, and at most
MAX_ROWS = 100                                          # rows in one insert call
MAX_UPDATE = 100                                        # rows one update call may change
MAX_COLUMNS, MAX_TABLES = 40, 50
SHOWN = 20                                              # rows an insert or update answer lists one by one
TOOL_NAMES = ("sql_describe", "sql_ensure_table", "sql_select", "sql_export", "sql_insert", "sql_update")
MAX_EXPORT = 100_000                                    # rows one export may write (it is all of them or an error)
EXPORTS = {"csv": "text/csv", "json": "application/json"}
WRITE_TOOLS = ("sql_ensure_table", "sql_insert", "sql_update")        # the tools that change the database


# ---------------------------------------------------------------- where the database is

def database_path(name: str) -> Path:
    """Where a skill's database file is: in the work area, under a plain file name (never a path)."""
    if not FILE.fullmatch(name):
        raise ValueError(f"database {name!r} must be a file name: letters, digits, dots, dashes, underscores")
    return works_dir() / name


CONNECTION = re.compile(r"sqlite:///(.+)")


def connection_path(url: str, name: str) -> Path:
    """The SQLite file a connection string names: `sqlite:///<file>` (a relative file is in the work area, an absolute one is
    where it says). Other kinds of database are not supported yet. The error names the credential, never the value."""
    m = CONNECTION.fullmatch(url.strip())
    if not m:
        raise ValueError(f"the credential {name} must be a connection string of the form sqlite:///<file> "
                         "(only SQLite is supported for now)")
    path = Path(m.group(1))
    return path if path.is_absolute() else works_dir() / path


def database_file(skill) -> Path:
    """Where a sql skill's database is: its `database` file in the work area, or the file its `connection` credential names."""
    if not skill.connection:
        return database_path(skill.database)
    with vault.scope([skill.connection]):
        return connection_path(vault.get(skill.connection), skill.connection)


# ---------------------------------------------------------------- checking what the model sends

def _q(name: str) -> str:
    return '"' + name + '"'              # names were checked against NAME, so there is nothing to escape


def _name(kind: str, value) -> str:
    if not isinstance(value, str) or not NAME.fullmatch(value) or value in RESERVED:
        raise ValueError(f"{kind} name {value!r} must be lower case letters, digits and underscores, starting with a letter")
    return value


def _kind(declared: str) -> str:
    """The type name of a column as the interface knows it, from what the database declares."""
    d = (declared or "").upper()
    if "INT" in d: return "integer"
    if any(w in d for w in ("REAL", "FLOA", "DOUB", "NUM", "DEC")): return "number"
    return "text"


def _fits(kind: str, value) -> bool:
    if value is None: return True
    if kind == "text": return isinstance(value, str)
    if isinstance(value, bool): return False
    return isinstance(value, int) if kind == "integer" else isinstance(value, (int, float))


def _check_value(where: str, column: dict, value) -> None:
    if not _fits(column["type"], value):
        raise ValueError(f"{where}: {column['name']} is {column['type']}, but {value!r} was given")


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _list(what: str, value, limit: int | None = None) -> list:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{what} must be a non-empty list")
    if limit and len(value) > limit:
        raise ValueError(f"{what} has {len(value)} entries; at most {limit} per call")
    return value


# ---------------------------------------------------------------- the interface

class SqlInterface(ABC):
    """What the sql agent can do with a database. Every method takes plain Python values (the model's arguments, already
    parsed from JSON), checks them completely and raises ValueError, in words the model can act on, when they are wrong."""

    @abstractmethod
    def exists(self) -> bool:
        """Whether the database itself is there yet (a read never creates it; the first sql_ensure_table does)."""

    @property
    @abstractmethod
    def label(self) -> str:
        """The database's name for the model: a file name, never a path or a connection string."""

    @abstractmethod
    def describe(self) -> list[dict]:
        """Every table: {"table", "columns": [{"name", "type", "required", "key"}], "rows"}."""

    @abstractmethod
    def ensure_table(self, table: str, columns: list[dict], key: list[str] | None = None) -> dict:
        """Make sure the table exists. {"table", "created", "added", "mismatches", "columns"}."""

    @abstractmethod
    def export(self, table: str, format: str = "csv", where: list[dict] | None = None, search: str | None = None,
               order_by: str | None = None, descending: bool = False, columns: list[str] | None = None) -> tuple[bytes, int]:
        """Every matching row as a file: (its bytes, the number of rows)."""

    @abstractmethod
    def select(self, table: str, where: list[dict] | None = None, search: str | None = None, order_by: str | None = None,
               descending: bool = False, limit: int = LIMIT, columns: list[str] | None = None) -> dict:
        """Rows that match every condition. {"table", "total", "rows", "truncated"}."""

    @abstractmethod
    def insert(self, table: str, rows: list[dict], key: list[str] | None = None, on_exists: str = "skip") -> dict:
        """Add rows, checking first for a row with the same key when there is one. {"table", "inserted", "skipped", "updated", "results"}."""

    @abstractmethod
    def update(self, table: str, values: dict, where: list[dict]) -> dict:
        """Change columns of the rows the conditions select. {"table", "changed", "rows"}."""


class SQLite(SqlInterface):
    """The interface over one SQLite file (created when first used)."""

    def __init__(self, path):
        self.path = Path(path)

    def exists(self) -> bool:
        return self.path.is_file()

    @property
    def label(self) -> str:
        return self.path.name

    def _open(self, create: bool = False) -> sqlite3.Connection:
        """The connection. A database that is not there is only made when `create` (sql_ensure_table); reading one that is missing
        looks at an empty in-memory one, so a describe or a failed select leaves no empty file behind."""
        if not create and not self.exists():
            db = sqlite3.connect(":memory:", isolation_level=None)
            db.row_factory = sqlite3.Row
            return db
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)       # transactions are started explicitly, below
        db.row_factory = sqlite3.Row
        return db

    # --- the schema
    @staticmethod
    def _tables(db) -> list[str]:
        return [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
                if NAME.fullmatch(r[0])]

    @staticmethod
    def _columns(db, table: str) -> list[dict] | None:
        """The columns of a table, or None if there is no such table (looked up in sqlite_master first)."""
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone():
            return None
        return [{"name": r["name"], "type": _kind(r["type"]), "required": bool(r["notnull"]) and not r["pk"], "key": bool(r["pk"])}
                for r in db.execute(f"PRAGMA table_info({_q(table)})")]

    def _table(self, db, table: str) -> dict[str, dict]:
        _name("table", table)
        cols = self._columns(db, table)
        if cols is None:
            have = ", ".join(self._tables(db)) or "none yet"
            raise ValueError(f"the table {table} does not exist (tables: {have}); create it first with sql_ensure_table")
        return {c["name"]: c for c in cols}

    @staticmethod
    def _natural_key(by: dict[str, dict]) -> list[str]:
        """The columns that identify a row of a table: its declared key, unless that is only the number the database gives."""
        keys = [n for n, c in by.items() if c["key"]]
        return [] if keys == ["id"] and by["id"]["type"] == "integer" else keys

    def describe(self) -> list[dict]:
        with closing(self._open()) as db:
            return [{"table": n, "columns": self._columns(db, n), "rows": db.execute(f"SELECT COUNT(*) FROM {_q(n)}").fetchone()[0]}
                    for n in self._tables(db)]

    def ensure_table(self, table, columns, key=None):
        _name("table", table)
        wanted = []
        for c in _list("columns", columns, MAX_COLUMNS):
            if not isinstance(c, dict) or c.get("type") not in TYPES:
                raise ValueError(f"every column is {{\"name\": ..., \"type\": one of {', '.join(TYPES)}}}; not {c!r}")
            wanted.append({"name": _name("column", c.get("name")), "type": c["type"], "required": c.get("required") is True})
        names = [c["name"] for c in wanted]
        if len(set(names)) != len(names):
            raise ValueError("a column is given twice")
        keys = list(key or [])
        if bad := [k for k in keys if k not in names]:
            raise ValueError(f"the key column {bad[0]} is not one of the columns")
        with closing(self._open(create=True)) as db:
            existing = self._columns(db, table)
            if existing is not None:                                           # it exists: keep it, add what is missing, report the rest
                have = {c["name"]: c for c in existing}
                added, mismatches = [], []
                for c in wanted:
                    if c["name"] not in have:
                        db.execute(f"ALTER TABLE {_q(table)} ADD COLUMN {_q(c['name'])} {TYPES[c['type']][0]}")   # nullable: rows already there have no value
                        added.append(c["name"])
                    elif have[c["name"]]["type"] != c["type"]:
                        mismatches.append(f"{c['name']} is {have[c['name']]['type']} in the table, not {c['type']}; it was not changed")
                if keys and set(keys) != {n for n, c in have.items() if c["key"]}:
                    mismatches.append(f"the table's key is {', '.join(n for n, c in have.items() if c['key']) or 'none'}, not {', '.join(keys)}; it was not changed")
                return {"table": table, "created": False, "added": added, "mismatches": mismatches, "columns": self._columns(db, table)}
            if len(self._tables(db)) >= MAX_TABLES:
                raise ValueError(f"the database already has {MAX_TABLES} tables; no more are made")
            if not keys and "id" in names:                                     # `id` is the number the database gives each row
                if next(c for c in wanted if c["name"] == "id")["type"] != "integer":
                    raise ValueError("a column called id must be an integer: it is the row number; use another name for text")
                keys = ["id"]
            defs = [] if keys else [f"{_q('id')} INTEGER PRIMARY KEY"]
            for c in wanted:
                d = f"{_q(c['name'])} {TYPES[c['type']][0]}"
                if keys == [c["name"]]: d += " PRIMARY KEY" + (" NOT NULL" if c["type"] == "text" else "")
                elif c["name"] in keys or c["required"]: d += " NOT NULL"
                defs.append(d)
            if len(keys) > 1:
                defs.append(f"PRIMARY KEY ({', '.join(map(_q, keys))})")
            db.execute(f"CREATE TABLE IF NOT EXISTS {_q(table)} ({', '.join(defs)})")
            return {"table": table, "created": True, "added": [], "mismatches": [], "columns": self._columns(db, table)}

    # --- reading
    @staticmethod
    def _where(by: dict[str, dict], conditions) -> tuple[str, list]:
        parts, params = [], []
        for i, cond in enumerate(conditions or [], 1):
            if not isinstance(cond, dict) or set(cond) - {"column", "op", "value"}:
                raise ValueError(f"condition {i} is {{\"column\": ..., \"op\": ..., \"value\": ...}}; not {cond!r}")
            col, op = cond.get("column"), cond.get("op", "=")
            if col not in by:
                raise ValueError(f"condition {i}: there is no column {col!r} (columns: {', '.join(by)})")
            if op not in OPS:
                raise ValueError(f"condition {i}: op must be one of {', '.join(OPS)}, not {op!r}")
            c = _q(col)
            if op in ("is_null", "not_null"):
                parts.append(f"{c} IS {'NOT ' if op == 'not_null' else ''}NULL")
                continue
            if "value" not in cond or cond["value"] is None:
                raise ValueError(f"condition {i}: {op} needs a value (to look for empty values use is_null)")
            if op == "contains":
                if not isinstance(cond["value"], str): raise ValueError(f"condition {i}: contains takes text")
                parts.append(f"{c} LIKE ? ESCAPE '\\'")
                params.append(_like(cond["value"]))
                continue
            _check_value(f"condition {i}", by[col], cond["value"])
            parts.append(f"{c} {op} ?")
            params.append(cond["value"])
        return " AND ".join(parts), params

    def _query(self, db, table, where, search, order_by, descending, columns) -> tuple[str, str, list, list]:
        """(SELECT without a limit, its " WHERE ..." part, their parameters, the column names it gives), everything checked
        against the table."""
        by = self._table(db, table)
        clause, params = self._where(by, where)
        parts = [clause] if clause else []
        if search is not None:
            texts = [n for n, c in by.items() if c["type"] == "text"]
            if not texts or not isinstance(search, str):
                raise ValueError(f"the {table} table has no text column to search, or the search is not text; match a column value instead")
            parts.append("(" + " OR ".join(f"{_q(n)} LIKE ? ESCAPE '\\'" for n in texts) + ")")
            params += [_like(search)] * len(texts)
        tail = " WHERE " + " AND ".join(parts) if parts else ""
        if columns is not None:
            if bad := [c for c in _list("columns", columns) if c not in by]:
                raise ValueError(f"there is no column {bad[0]!r} (columns: {', '.join(by)})")
        if order_by is not None and order_by not in by:
            raise ValueError(f"cannot order by {order_by!r} (columns: {', '.join(by)})")
        order = order_by or next((n for n, c in by.items() if c["key"]), "rowid")
        shown = ", ".join(map(_q, columns)) if columns else "*"
        query = f"SELECT {shown} FROM {_q(table)}{tail} ORDER BY {order if order == 'rowid' else _q(order)} {'DESC' if descending else 'ASC'}"
        return query, tail, params, list(columns or by)

    def select(self, table, where=None, search=None, order_by=None, descending=False, limit=LIMIT, columns=None):
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a whole number, at least 1")
        with closing(self._open()) as db:
            query, tail, params, _ = self._query(db, table, where, search, order_by, descending, columns)
            total = db.execute(f"SELECT COUNT(*) FROM {_q(table)}{tail}", params).fetchone()[0]
            rows = [dict(r) for r in db.execute(query + " LIMIT ?", params + [min(limit, MAX_LIMIT)])]
            return {"table": table, "total": total, "rows": rows, "truncated": total > len(rows)}

    def export(self, table, format="csv", where=None, search=None, order_by=None, descending=False, columns=None) -> tuple[bytes, int]:
        """(a file of every row that matches, the number of rows), as CSV (with a header line) or a JSON array of objects."""
        if format not in EXPORTS:
            raise ValueError(f"format must be one of {', '.join(EXPORTS)}, not {format!r}")
        out = io.StringIO()
        with closing(self._open()) as db:
            query, _, params, names = self._query(db, table, where, search, order_by, descending, columns)
            write = csv.writer(out, lineterminator="\r\n")
            if format == "csv": write.writerow(names)
            else: out.write("[")
            count = 0
            for row in db.execute(query + " LIMIT ?", params + [MAX_EXPORT + 1]):
                count += 1
                if count > MAX_EXPORT or out.tell() > results.MAX_BYTES:
                    raise ValueError(f"too many rows for one file (at most {MAX_EXPORT} rows and {results.MAX_BYTES:,} bytes): "
                                     "narrow them with where or columns")
                if format == "csv": write.writerow(tuple(row))
                else: out.write(("," if count > 1 else "") + "\n" + json.dumps(dict(row), ensure_ascii=False, default=str))
            if format == "json": out.write("\n]\n")
        return out.getvalue().encode("utf-8"), count

    # --- writing
    @staticmethod
    def _begin(db):
        db.execute("BEGIN IMMEDIATE")                                          # one writer at a time, so check-then-insert cannot race

    def insert(self, table, rows, key=None, on_exists="skip"):
        if on_exists not in ON_EXISTS:
            raise ValueError(f"on_exists must be one of {', '.join(ON_EXISTS)}, not {on_exists!r}")
        _list("rows", rows, MAX_ROWS)
        with closing(self._open()) as db:
            by = self._table(db, table)
            keys = list(key) if key else self._natural_key(by)
            if bad := [k for k in keys if k not in by]:
                raise ValueError(f"the key column {bad[0]!r} is not a column of {table} (columns: {', '.join(by)})")
            self._begin(db)
            try:
                results = [self._insert_one(db, table, by, keys, i, row, on_exists) for i, row in enumerate(rows, 1)]
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        count = lambda status: sum(r["status"] == status for r in results)
        out = {"table": table, "inserted": count("inserted"), "skipped": count("skipped"), "updated": count("updated"),
               "key": keys or None, "results": results[:SHOWN]}
        if len(results) > SHOWN:
            out["more_results"] = len(results) - SHOWN
        return out

    def _insert_one(self, db, table, by, keys, i, row, on_exists) -> dict:
        where = f"row {i}"
        if not isinstance(row, dict) or not row:
            raise ValueError(f"{where} must be an object with column values")
        for col, value in row.items():
            if col not in by:
                raise ValueError(f"{where}: there is no column {col!r} in {table} (columns: {', '.join(by)})")
            _check_value(where, by[col], value)
        if keys:
            if empty := [k for k in keys if row.get(k) is None]:
                raise ValueError(f"{where}: the key column {empty[0]} needs a value, so that an existing row can be found")
            found = db.execute(f"SELECT * FROM {_q(table)} WHERE " + " AND ".join(f"{_q(k)} = ?" for k in keys), [row[k] for k in keys]).fetchone()
            if found:
                if on_exists == "error":
                    raise ValueError(f"{where}: a row with {', '.join(f'{k} = {row[k]!r}' for k in keys)} already exists in {table}")
                changes = {c: v for c, v in row.items() if c not in keys and found[c] != v}
                if on_exists == "skip" or not changes:
                    return {"row": i, "status": "skipped", "existing": dict(found)}
                self._set(db, table, changes, " AND ".join(f"{_q(k)} = ?" for k in keys), [row[k] for k in keys])
                new = db.execute(f"SELECT * FROM {_q(table)} WHERE " + " AND ".join(f"{_q(k)} = ?" for k in keys), [row[k] for k in keys]).fetchone()
                return {"row": i, "status": "updated", "was": dict(found), "now": dict(new)}
        names = list(row)
        try:
            cur = db.execute(f"INSERT INTO {_q(table)} ({', '.join(map(_q, names))}) VALUES ({', '.join('?' * len(names))})", list(row.values()))
        except sqlite3.IntegrityError as e:
            raise ValueError(f"{where} was not added: {e}") from None
        return {"row": i, "status": "inserted", "now": dict(db.execute(f"SELECT * FROM {_q(table)} WHERE rowid = ?", (cur.lastrowid,)).fetchone())}

    @staticmethod
    def _set(db, table, changes: dict, clause: str, params: list) -> int:
        try:
            return db.execute(f"UPDATE {_q(table)} SET {', '.join(f'{_q(k)} = ?' for k in changes)} WHERE {clause}", [*changes.values(), *params]).rowcount
        except sqlite3.IntegrityError as e:
            raise ValueError(f"not changed: {e}") from None

    def update(self, table, values, where):
        if not isinstance(values, dict) or not values:
            raise ValueError("values must be an object with the columns to change")
        if not isinstance(where, list) or not where:
            raise ValueError("update needs at least one condition in `where`, so that only the intended rows change")
        with closing(self._open()) as db:
            by = self._table(db, table)
            for col, value in values.items():
                if col not in by:
                    raise ValueError(f"there is no column {col!r} in {table} (columns: {', '.join(by)})")
                _check_value("values", by[col], value)
            clause, params = self._where(by, where)
            self._begin(db)
            try:
                ids = [r[0] for r in db.execute(f"SELECT rowid FROM {_q(table)} WHERE {clause}", params)]
                if len(ids) > MAX_UPDATE:
                    raise ValueError(f"the conditions match {len(ids)} rows; one update changes at most {MAX_UPDATE}: narrow them")
                rows = []
                if ids:
                    marks = ", ".join("?" * len(ids))
                    self._set(db, table, values, f"rowid IN ({marks})", ids)
                    rows = [dict(r) for r in db.execute(f"SELECT * FROM {_q(table)} WHERE rowid IN ({marks}) LIMIT ?", [*ids, SHOWN])]
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return {"table": table, "changed": len(ids), "rows": rows}


# ---------------------------------------------------------------- the tools

_COLUMN = {"type": "object", "description": "name (lower case letters, digits, underscores), type (text, integer or number) and optionally required (true)"}
_CONDITION = {"type": "object", "description": f"column, op (one of {', '.join(OPS)}; default =) and value"}


def _schema(props: dict, required=()) -> dict:
    return {"type": "object", "properties": props, "required": list(required)}


def parse_tables(text: str) -> tuple[str, ...]:
    """The table names of a skill's `table` field (comma-separated; empty: none, i.e. any table). ValueError if one is not a name."""
    names = [n.strip() for n in (text or "").split(",") if n.strip()]
    for n in names:
        _name("table", n)
    if len(set(names)) != len(names) or len(names) > 10:
        raise ValueError("table lists each table once, at most 10")
    return tuple(names)


def _described(db: SqlInterface, tables: list[dict]) -> dict:
    """What sql_describe answers: the database's name, whether it exists yet and its tables."""
    out = {"database": db.label, "exists": db.exists(), "tables": tables}
    if not out["exists"]:
        out["note"] = "the database does not exist yet; sql_ensure_table creates it with the table, nothing is lost by calling it"
    return out


def make_tools(db: SqlInterface, only: tuple[str, ...] | list[str] | None = None) -> dict[str, Tool]:
    """The six tools over a database, by name. They only call the interface, so the model can do nothing it does not offer.
    With `only` (the tables a skill names) a call on any other table is refused, and sql_describe lists just those."""
    def tool(name, description, schema, fn):
        return Tool(name, description, schema, fn, writes=name in WRITE_TOOLS)

    def export(table, format="csv", **query):
        data, count = db.export(table, format, **query)
        return {"table": table, "rows": count, "attached": results.attach(f"{table}.{format}", data, EXPORTS[format])}

    items = [
        tool("sql_describe", "Check the database itself and list its tables with their columns (name, type, key, required) and row counts: "
             "{database, exists, tables}. `exists` false means the database is not there yet: sql_ensure_table creates it together with "
             "the first table. Look here first to see what exists.", _schema({}), lambda: _described(db, db.describe())),
        tool("sql_ensure_table", "Make sure a table exists. It is checked first and created only when missing; a table that exists is "
             "kept as it is (missing columns are added, a column of another type is reported, nothing is dropped). Give the columns and "
             "optionally `key`, the column names that identify a row (for example [\"email\"]); without a key rows are numbered by an `id` "
             "column the database adds.", _schema({
                 "table": {"type": "string", "description": "table name: lower case letters, digits, underscores"},
                 "columns": {"type": "array", "items": _COLUMN, "description": "the columns the table should have"},
                 "key": {"type": "array", "items": {"type": "string"}, "description": "column names that identify a row"}},
                 ["table", "columns"]), lambda **a: db.ensure_table(**a)),
        tool("sql_select", "Read rows of a table. `where` is a list of conditions that must all hold (column, op, value); `search` looks "
             "for text in every text column (case-insensitive). Returns the rows, the total number that matched and whether more "
             f"exist than were returned (default {LIMIT} rows, at most {MAX_LIMIT}).", _schema({
                 "table": {"type": "string"},
                 "where": {"type": "array", "items": _CONDITION, "description": "conditions that must all hold"},
                 "search": {"type": "string", "description": "text to look for in any text column"},
                 "order_by": {"type": "string", "description": "column to sort by (default: the key)"},
                 "descending": {"type": "boolean"},
                 "limit": {"type": "integer", "description": f"most rows to return (default {LIMIT}, at most {MAX_LIMIT})"},
                 "columns": {"type": "array", "items": {"type": "string"}, "description": "only these columns"}}, ["table"]),
             lambda **a: db.select(**a)),
        tool("sql_export", "Attach the rows of a table to your result as a file for the human (CSV or JSON), all that match: use it "
             "when a file or many rows are asked for. You get the row count, not the rows. It changes nothing.", _schema({
                 "table": {"type": "string"},
                 "format": {"type": "string", "description": "csv (default) or json"},
                 "where": {"type": "array", "items": _CONDITION, "description": "conditions that must all hold"},
                 "search": {"type": "string", "description": "text to look for in any text column"},
                 "order_by": {"type": "string", "description": "column to sort by (default: the key)"},
                 "descending": {"type": "boolean"},
                 "columns": {"type": "array", "items": {"type": "string"}, "description": "only these columns"}}, ["table"]), export),
        tool("sql_insert", "Add rows to a table (it must exist: use sql_ensure_table first). `rows` is a list of objects, column -> value "
             f"(at most {MAX_ROWS}). If a `key` is mentioned in the instruction, give it as the column names that identify a row: each row "
             "is then looked up first, and one that already exists is not added twice (`on_exists`: skip (default), update or error). "
             "Without a key the rows are simply added. Returns what happened to each row.", _schema({
                 "table": {"type": "string"},
                 "rows": {"type": "array", "items": {"type": "object"}, "description": "the rows to add, column -> value"},
                 "key": {"type": "array", "items": {"type": "string"}, "description": "column names that identify a row"},
                 "on_exists": {"type": "string", "description": "skip, update or error: what to do with a row whose key exists"}},
                 ["table", "rows"]), lambda **a: db.insert(**a)),
        tool("sql_update", "Change columns of existing rows. `where` (required) selects the rows, `values` has the columns to set. "
             f"At most {MAX_UPDATE} rows change in one call. Returns how many changed and the rows.", _schema({
                 "table": {"type": "string"},
                 "values": {"type": "object", "description": "column -> new value"},
                 "where": {"type": "array", "items": _CONDITION, "description": "conditions that select the rows to change"}},
                 ["table", "values", "where"]), lambda **a: db.update(**a)),
    ]
    tools = {t.name: t for t in items}
    if only:
        allowed = tuple(only)
        note = f" This role works only on the table(s): {', '.join(allowed)}."
        def guard(t: Tool) -> Tool:
            if t.name == "sql_describe":
                return Tool(t.name, t.description + note, t.schema, lambda: _described(db, [x for x in db.describe() if x["table"] in allowed]))
            def run(**args):
                if args.get("table") not in allowed:
                    raise ValueError(f"this role works only on the table(s) {', '.join(allowed)}, not {args.get('table')!r}")
                return t.fn(**args)
            return Tool(t.name, t.description + note, t.schema, run)
        tools = {n: guard(t) for n, t in tools.items()}
    return tools
