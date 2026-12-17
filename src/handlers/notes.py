"""Example: reading and updating a database. A small SQLite table of notes (set BOOTAGENTS_DB to choose the file).
Each function is one specific, parameterised operation, so whoever calls it (an agent, or an LLM through a tool)
can never run arbitrary SQL."""
import os, sqlite3, tempfile
from contextlib import closing
from pathlib import Path
from functions.tools import tool

_TEXT = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}


def _connect() -> sqlite3.Connection:
    path = Path(os.environ.get("BOOTAGENTS_DB") or Path(tempfile.gettempdir()) / "bootagents.db")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, text TEXT NOT NULL, "
                 "created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
    return conn


@tool("note_add", "Store a new note in the database and return it.", _TEXT, writes=True)
def note_add(text):
    with closing(_connect()) as db, db:
        cur = db.execute("INSERT INTO notes (text) VALUES (?)", (text,))
        return dict(db.execute("SELECT * FROM notes WHERE id = ?", (cur.lastrowid,)).fetchone())


@tool("note_update", "Change the text of an existing note and return the updated note.",
      {"type": "object", "properties": {"id": {"type": "integer"}, "text": {"type": "string"}}, "required": ["id", "text"]},
      writes=True)
def note_update(id, text):
    with closing(_connect()) as db, db:
        if db.execute("UPDATE notes SET text = ? WHERE id = ?", (text, id)).rowcount == 0:
            raise ValueError(f"there is no note with id {id}")
        return dict(db.execute("SELECT * FROM notes WHERE id = ?", (id,)).fetchone())


@tool("note_search", "Find the notes whose text contains a word or phrase (case-insensitive).",
      {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]})
def note_search(query):
    with closing(_connect()) as db:
        like = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        return [dict(r) for r in db.execute("SELECT * FROM notes WHERE text LIKE ? ESCAPE '\\' ORDER BY id", (like,))]


@tool("note_list", "List every stored note, oldest first.")
def note_list():
    with closing(_connect()) as db:
        return [dict(r) for r in db.execute("SELECT * FROM notes ORDER BY id")]
