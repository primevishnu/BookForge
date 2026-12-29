"""Thread-safe SQLite database layer for BookForge."""
import json
import math
import re
import sqlite3
import threading
import time
from pathlib import Path

DB_FILENAME = "bookforge.db"

_UNSET = object()

_VALID_STATUSES = frozenset({"queued", "converting", "ready", "failed"})
_WIN_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_SITE_NOISE = re.compile(r"\s*\([^)]*(?:z-library|1lib|z-lib)[^)]*\)", re.IGNORECASE)
_MULTI_SPACE = re.compile(r"\s+")
_RESERVED_WIN = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


_DANGLING_WORDS = frozenset({"of", "the", "and", "a", "an", "in", "on", "at", "for", "to", "by", "with", "from"})


def clean_name(text: str, max_len: int = 96) -> str:
    """Turn a raw book title/filename into a clean, safe Windows folder/file stem."""
    value = _SITE_NOISE.sub("", str(text or ""))
    value = _WIN_ILLEGAL.sub(" ", value)
    value = value.replace("\u2026", " ").strip()
    value = _MULTI_SPACE.sub(" ", value).strip(" .-_")
    if len(value) > max_len:
        cut = value[:max_len]
        if " " in cut[max_len // 2:]:
            cut = cut.rsplit(" ", 1)[0]
        parts = cut.strip(" .-_(").split()
        while len(parts) > 2 and parts[-1].lower().strip(".,;:-(") in _DANGLING_WORDS:
            parts.pop()
        value = " ".join(parts).strip(" .-_(")
    if not value or value.upper() in _RESERVED_WIN:
        value = f"{value or 'Book'}_file"
    return value


def clean_stem(filename: str, ext: str | None = None, max_len: int = 96) -> str:
    """Strip extension(s) from filename and return a clean Windows-safe stem."""
    raw = str(filename or "").strip()
    lower = raw.lower()
    if lower.endswith(".fb2.zip"):
        raw = raw[:-8]
    elif lower.endswith(".kepub.epub"):
        raw = raw[:-11]
    elif ext:
        suffix = "." + ext.lower().lstrip(".")
        if lower.endswith(suffix):
            raw = raw[:-len(suffix)]
    else:
        p = Path(raw)
        if p.suffix:
            raw = p.stem
    return clean_name(raw, max_len=max_len)


def unique_folder(library_dir, base_name: str, current_folder: str | None = None, exclude_id: str | None = None) -> str:
    """Return a unique readable folder name inside library_dir."""
    lib_path = Path(library_dir)
    base = clean_name(base_name, max_len=96)
    taken = set()
    if lib_path.is_dir():
        for entry in lib_path.iterdir():
            if entry.is_dir():
                taken.add(entry.name.lower())
    with _lock:
        if _db_path is not None:
            conn = _get_conn()
            for row in conn.execute("SELECT id, folder FROM books").fetchall():
                if exclude_id and row["id"] == exclude_id:
                    continue
                if row["folder"]:
                    taken.add(row["folder"].lower())
                else:
                    taken.add(row["id"].lower())
    if current_folder:
        taken.discard(current_folder.lower())
    if base.lower() not in taken:
        return base
    n = 2
    while True:
        candidate = f"{base} ({n})"
        if candidate.lower() not in taken:
            return candidate
        n += 1


_BOOK_COLUMNS = frozenset({
    "name",
    "folder",
    "source",
    "format",
    "status",
    "added",
    "last_opened",
    "progress",
    "scroll_offset",
    "zoom",
    "pages",
    "reader_kind",
    "reader_file",
    "warning",
    "error",
    "conv_percent",
    "conv_stage",
    "conv_started",
    "conv_updated",
    "conv_done",
    "conv_total",
    "conv_bytes",
})

_EXPORT_COLUMNS = frozenset({
    "status",
    "percent",
    "stage",
    "started",
    "updated",
    "done",
    "total",
    "bytes",
    "size",
    "error",
    "filename",
})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    folder TEXT,
    source TEXT NOT NULL,
    format TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'converting', 'ready', 'failed')),
    added REAL NOT NULL,
    last_opened REAL,
    progress INTEGER NOT NULL DEFAULT 0,
    scroll_offset REAL NOT NULL DEFAULT 0.0,
    zoom REAL,
    pages INTEGER NOT NULL DEFAULT 0,
    reader_kind TEXT,
    reader_file TEXT,
    warning TEXT,
    error TEXT,
    conv_percent INTEGER,
    conv_stage TEXT,
    conv_started REAL,
    conv_updated REAL,
    conv_done INTEGER,
    conv_total INTEGER,
    conv_bytes INTEGER
);

CREATE TABLE IF NOT EXISTS exports (
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    format TEXT NOT NULL,
    status TEXT NOT NULL,
    percent INTEGER,
    stage TEXT,
    started REAL,
    updated REAL,
    done INTEGER,
    total INTEGER,
    bytes INTEGER,
    size INTEGER,
    error TEXT,
    filename TEXT,
    PRIMARY KEY (book_id, format)
);

CREATE TABLE IF NOT EXISTS bookmarks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    page INTEGER NOT NULL,
    label TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bookmarks_book ON bookmarks(book_id, page);
CREATE INDEX IF NOT EXISTS idx_books_added ON books(added DESC);
"""

_lock = threading.RLock()
_conns: set[sqlite3.Connection] = set()
_db_path: Path | None = None


def _close_all_unlocked() -> None:
    for conn in list(_conns):
        try:
            conn.close()
        except sqlite3.Error:
            pass
    _conns.clear()


def _open_connection(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _get_conn() -> sqlite3.Connection:
    # Caller holds _lock.
    if _db_path is None:
        raise RuntimeError("Database not initialized; call db.init(library_dir) first")
    # All access is serialized, including transactions and shutdown.
    if not _conns:
        _conns.add(_open_connection(_db_path))
    return next(iter(_conns))


def _row_to_export(row: sqlite3.Row) -> dict:
    return {
        "format": row["format"],
        "status": row["status"],
        "percent": row["percent"],
        "stage": row["stage"],
        "started": row["started"],
        "updated": row["updated"],
        "done": row["done"],
        "total": row["total"],
        "bytes": row["bytes"],
        "size": row["size"],
        "error": row["error"],
        "filename": row["filename"],
    }


def _row_to_book(row: sqlite3.Row, exports: dict[str, dict] | None = None) -> dict:
    keys = row.keys()
    folder = row["folder"] if "folder" in keys and row["folder"] else row["id"]
    return {
        "id": row["id"],
        "name": row["name"],
        "folder": folder,
        "source": row["source"],
        "format": row["format"],
        "status": row["status"],
        "added": row["added"],
        "last_opened": row["last_opened"],
        "progress": row["progress"],
        "scroll_offset": row["scroll_offset"],
        "zoom": row["zoom"],
        "pages": row["pages"],
        "reader_kind": row["reader_kind"],
        "warning": row["warning"],
        "reader_file": row["reader_file"],
        "error": row["error"],
        "conv_percent": row["conv_percent"],
        "conv_stage": row["conv_stage"],
        "conv_started": row["conv_started"],
        "conv_updated": row["conv_updated"],
        "conv_done": row["conv_done"],
        "conv_total": row["conv_total"],
        "conv_bytes": row["conv_bytes"],
        "exports": exports if exports is not None else {},
    }


def _row_to_bookmark(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "book_id": row["book_id"],
        "page": row["page"],
        "label": row["label"],
        "created_at": row["created_at"],
    }


def _normalize_status(value) -> str:
    if value == "preparing":
        return "converting"
    if value in _VALID_STATUSES:
        return value
    return "queued"


def _upsert_export_unlocked(conn: sqlite3.Connection, book_id: str, fmt: str, fields: dict) -> dict:
    filtered = {k: v for k, v in fields.items() if k in _EXPORT_COLUMNS}
    exists = conn.execute(
        "SELECT 1 FROM exports WHERE book_id = ? AND format = ?",
        (book_id, fmt),
    ).fetchone()
    if exists:
        if filtered:
            assignments = ", ".join(f"{col} = ?" for col in filtered)
            conn.execute(
                f"UPDATE exports SET {assignments} WHERE book_id = ? AND format = ?",
                (*filtered.values(), book_id, fmt),
            )
    else:
        values = {"book_id": book_id, "format": fmt, "status": "queued"}
        values.update(filtered)
        cols = ", ".join(values.keys())
        placeholders = ", ".join("?" for _ in values)
        conn.execute(
            f"INSERT INTO exports ({cols}) VALUES ({placeholders})",
            tuple(values.values()),
        )
    row = conn.execute(
        "SELECT * FROM exports WHERE book_id = ? AND format = ?",
        (book_id, fmt),
    ).fetchone()
    return _row_to_export(row)


def _sync_exports_unlocked(conn: sqlite3.Connection, book_id: str, exports) -> None:
    if not isinstance(exports, dict):
        return
    for fmt, entry in exports.items():
        if isinstance(fmt, str) and isinstance(entry, dict):
            _upsert_export_unlocked(conn, book_id, fmt, entry)


def _get_book_unlocked(conn: sqlite3.Connection, book_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    if row is None:
        return None
    exp_rows = conn.execute(
        "SELECT * FROM exports WHERE book_id = ? ORDER BY format ASC",
        (book_id,),
    ).fetchall()
    exports = {r["format"]: _row_to_export(r) for r in exp_rows}
    return _row_to_book(row, exports)


def init(library_dir) -> Path:
    """Configure the active database under library_dir, create schema, and migrate meta.json."""
    lib_path = Path(library_dir).resolve()
    lib_path.mkdir(parents=True, exist_ok=True)
    new_db_path = lib_path / DB_FILENAME
    with _lock:
        global _db_path
        if _db_path is not None and _db_path != new_db_path:
            _close_all_unlocked()
        _db_path = new_db_path
        conn = _get_conn()
        conn.executescript(_SCHEMA)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(books)").fetchall()}
        if "warning" not in cols:
            conn.execute("ALTER TABLE books ADD COLUMN warning TEXT")
        if "folder" not in cols:
            conn.execute("ALTER TABLE books ADD COLUMN folder TEXT")
        # Older concurrent uploads could claim one folder twice. Preserve every
        # row, but reserve a fresh folder for each additional claimant.
        with conn:
            seen = set()
            for row in conn.execute("SELECT id, folder FROM books ORDER BY added DESC, id").fetchall():
                folder = row["folder"] or row["id"]
                if folder.casefold() in seen:
                    new = unique_folder(lib_path, folder)
                    conn.execute("UPDATE books SET folder=?, status='failed', error=? WHERE id=?",
                                 (new, "Folder conflict. Add the same file again to restore this book.", row["id"]))
                seen.add(folder.casefold())
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_book_folder "
                         "ON books(COALESCE(NULLIF(folder, ''), id) COLLATE NOCASE)")
    migrate_json_library(lib_path)
    return new_db_path


def close_all() -> None:
    """Close all cached SQLite connections across threads."""
    global _db_path
    with _lock:
        _close_all_unlocked()
        _db_path = None


def _legacy_number(value, cast, default=None):
    try:
        number = cast(value)
        if cast is int:
            return number if -(2**63) <= number < 2**63 else default
        return number if math.isfinite(number) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _legacy_text(value, default=None):
    if isinstance(value, str) and value.isprintable():
        return value
    return default


def migrate_json_library(library_dir) -> int:
    """Import any legacy <library_dir>/*/meta.json records not yet in the database."""
    lib_path = Path(library_dir)
    if not lib_path.is_dir():
        return 0
    migrated = 0
    with _lock:
        conn = _get_conn()
        existing_ids = {row["id"] for row in conn.execute("SELECT id FROM books").fetchall()}
        with conn:
            for meta_path in sorted(lib_path.glob("*/meta.json")):
                folder_id = meta_path.parent.name
                if (folder_id in existing_ids or not re.fullmatch(r"[0-9a-f]{20}", folder_id)
                        or meta_path.resolve().parent.parent != lib_path.resolve()):
                    continue
                try:
                    meta = json.loads(meta_path.read_text("utf-8"))
                except (OSError, ValueError, RecursionError):
                    continue
                if not isinstance(meta, dict) or meta.get("id") != folder_id:
                    continue
                try:
                    default_added = meta_path.stat().st_mtime
                except OSError:
                    default_added = time.time()
                source = _legacy_text(meta.get("source"), "")
                status = _legacy_text(meta.get("status"))
                values = {
                    "id": folder_id,
                    "name": _legacy_text(meta.get("name"), source or folder_id),
                    "folder": folder_id,
                    "source": source,
                    "format": _legacy_text(meta.get("format"), Path(source).suffix.lstrip(".")),
                    "status": _normalize_status(status),
                    "added": _legacy_number(meta.get("added"), float, default_added),
                    "progress": _legacy_number(meta.get("progress"), int, 0),
                    "scroll_offset": _legacy_number(meta.get("scroll_offset"), float, 0.0),
                    "pages": _legacy_number(meta.get("pages"), int, 0),
                }
                for key in ("reader_kind", "reader_file", "warning", "error", "conv_stage"):
                    values[key] = _legacy_text(meta.get(key))
                for key in ("last_opened", "zoom", "conv_started", "conv_updated"):
                    values[key] = _legacy_number(meta.get(key), float)
                for key in ("conv_percent", "conv_done", "conv_total", "conv_bytes"):
                    values[key] = _legacy_number(meta.get(key), int)
                cols = ", ".join(values.keys())
                placeholders = ", ".join("?" for _ in values)
                cur = conn.execute(
                    f"INSERT OR IGNORE INTO books ({cols}) VALUES ({placeholders})",
                    tuple(values.values()),
                )
                if cur.rowcount == 0:
                    continue
                existing_ids.add(folder_id)
                exports = meta.get("exports")
                if isinstance(exports, dict):
                    for fmt, entry in exports.items():
                        if not _legacy_text(fmt) or not isinstance(entry, dict):
                            continue
                        fields = {"status": _normalize_status(_legacy_text(entry.get("status")))}
                        for key in ("stage", "error", "filename"):
                            fields[key] = _legacy_text(entry.get(key))
                        for key in ("started", "updated"):
                            fields[key] = _legacy_number(entry.get(key), float)
                        for key in ("percent", "done", "total", "bytes", "size"):
                            fields[key] = _legacy_number(entry.get(key), int)
                        _upsert_export_unlocked(conn, folder_id, fmt, fields)
                migrated += 1
    return migrated


def list_books(ids=None) -> list[dict]:
    """Return all books ordered by added DESC, each with a nested exports dict."""
    with _lock:
        conn = _get_conn()
        params = tuple(ids or ())
        placeholders = ",".join("?" for _ in params)
        books_filter = f" WHERE id IN ({placeholders})" if ids is not None else ""
        exports_filter = f" WHERE book_id IN ({placeholders})" if ids is not None else ""
        book_rows = conn.execute(
            "SELECT * FROM books" + books_filter + " ORDER BY added DESC, id ASC", params).fetchall()
        exp_rows = conn.execute(
            "SELECT * FROM exports" + exports_filter + " ORDER BY book_id ASC, format ASC", params).fetchall()
        by_book: dict[str, dict[str, dict]] = {}
        for row in exp_rows:
            by_book.setdefault(row["book_id"], {})[row["format"]] = _row_to_export(row)
        return [_row_to_book(row, by_book.get(row["id"], {})) for row in book_rows]


def get_book(book_id: str) -> dict | None:
    """Return a single book dict (with nested exports), or None if missing."""
    with _lock:
        return _get_book_unlocked(_get_conn(), book_id)


def upsert_book(book_id: str, **fields) -> dict:
    """Insert or update a book row (whitelisting valid columns) and return it."""
    exports = fields.pop("exports", _UNSET)
    filtered = {k: v for k, v in fields.items() if k in _BOOK_COLUMNS}
    with _lock:
        conn = _get_conn()
        with conn:
            exists = conn.execute("SELECT 1 FROM books WHERE id = ?", (book_id,)).fetchone()
            if exists:
                if filtered:
                    assignments = ", ".join(f"{col} = ?" for col in filtered)
                    conn.execute(
                        f"UPDATE books SET {assignments} WHERE id = ?",
                        (*filtered.values(), book_id),
                    )
            else:
                values = {
                    "id": book_id,
                    "name": book_id,
                    "source": "",
                    "format": "",
                    "status": "queued",
                    "added": time.time(),
                    "progress": 0,
                    "scroll_offset": 0.0,
                    "pages": 0,
                }
                values.update(filtered)
                cols = ", ".join(values.keys())
                placeholders = ", ".join("?" for _ in values)
                conn.execute(
                    f"INSERT INTO books ({cols}) VALUES ({placeholders})",
                    tuple(values.values()),
                )
            if exports is not _UNSET:
                _sync_exports_unlocked(conn, book_id, exports)
        return _get_book_unlocked(conn, book_id)


def update_book(book_id: str, **fields) -> dict | None:
    """Update an existing book row; return updated dict or None if missing."""
    exports = fields.pop("exports", _UNSET)
    filtered = {k: v for k, v in fields.items() if k in _BOOK_COLUMNS}
    with _lock:
        conn = _get_conn()
        with conn:
            exists = conn.execute("SELECT 1 FROM books WHERE id = ?", (book_id,)).fetchone()
            if not exists:
                return None
            if filtered:
                assignments = ", ".join(f"{col} = ?" for col in filtered)
                conn.execute(
                    f"UPDATE books SET {assignments} WHERE id = ?",
                    (*filtered.values(), book_id),
                )
            if exports is not _UNSET:
                _sync_exports_unlocked(conn, book_id, exports)
        return _get_book_unlocked(conn, book_id)


def delete_book(book_id: str) -> bool:
    """Delete a book (cascading to exports and bookmarks). Return True if deleted."""
    with _lock:
        conn = _get_conn()
        with conn:
            cur = conn.execute("DELETE FROM books WHERE id = ?", (book_id,))
        return cur.rowcount > 0


def set_progress(
    book_id: str,
    page: int,
    scroll_offset: float | None = None,
    zoom=_UNSET,
    touch_opened: bool = False,
) -> bool:
    """Update reading progress for a book. Pass zoom=None to reset zoom to fit width."""
    sets = ["progress = ?"]
    params: list = [int(page)]
    if scroll_offset is not None:
        sets.append("scroll_offset = ?")
        params.append(float(scroll_offset))
    if zoom is not _UNSET:
        sets.append("zoom = ?")
        params.append(None if zoom is None else float(zoom))
    if touch_opened:
        sets.append("last_opened = ?")
        params.append(time.time())
    params.append(book_id)
    with _lock:
        conn = _get_conn()
        with conn:
            cur = conn.execute(
                f"UPDATE books SET {', '.join(sets)} WHERE id = ?",
                tuple(params),
            )
        return cur.rowcount > 0


def upsert_export(book_id: str, fmt: str, **fields) -> dict | None:
    """Insert or update an export row for book_id/fmt; return None if book is missing."""
    with _lock:
        conn = _get_conn()
        with conn:
            exists = conn.execute("SELECT 1 FROM books WHERE id = ?", (book_id,)).fetchone()
            if not exists:
                return None
            return _upsert_export_unlocked(conn, book_id, fmt, fields)


def delete_export(book_id: str, fmt: str) -> bool:
    """Delete an export row. Return True if a row was deleted."""
    with _lock:
        conn = _get_conn()
        with conn:
            cur = conn.execute(
                "DELETE FROM exports WHERE book_id = ? AND format = ?",
                (book_id, fmt),
            )
        return cur.rowcount > 0


def list_bookmarks(book_id: str) -> list[dict]:
    """List bookmarks for a book ordered by page ASC, created_at ASC."""
    with _lock:
        conn = _get_conn()
        rows = conn.execute(
            "SELECT id, book_id, page, label, created_at FROM bookmarks "
            "WHERE book_id = ? ORDER BY page ASC, created_at ASC, id ASC",
            (book_id,),
        ).fetchall()
        return [_row_to_bookmark(row) for row in rows]


def add_bookmark(book_id: str, page: int, label: str = "") -> dict:
    """Insert a bookmark for a book and return the created bookmark dict."""
    page_int = int(page)
    text = (label or "").strip() or f"Page {page_int + 1}"
    created_at = time.time()
    with _lock:
        conn = _get_conn()
        with conn:
            cur = conn.execute(
                "INSERT INTO bookmarks (book_id, page, label, created_at) VALUES (?, ?, ?, ?)",
                (book_id, page_int, text, created_at),
            )
        return {
            "id": cur.lastrowid,
            "book_id": book_id,
            "page": page_int,
            "label": text,
            "created_at": created_at,
        }


def delete_bookmark(bookmark_id: int) -> bool:
    """Delete a bookmark by id. Return True if a row was deleted."""
    with _lock:
        conn = _get_conn()
        with conn:
            cur = conn.execute("DELETE FROM bookmarks WHERE id = ?", (int(bookmark_id),))
        return cur.rowcount > 0


def get_setting(key: str, default=None):
    """Return the JSON-decoded value for key, or default if missing/corrupt."""
    with _lock:
        conn = _get_conn()
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row["value"])
    except (TypeError, ValueError):
        return default


def set_setting(key: str, value) -> None:
    """JSON-encode and upsert a setting."""
    encoded = json.dumps(value)
    with _lock:
        conn = _get_conn()
        with conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, encoded),
            )


def get_all_settings() -> dict:
    """Return all settings as {key: decoded_value}."""
    with _lock:
        conn = _get_conn()
        rows = conn.execute("SELECT key, value FROM settings ORDER BY key ASC").fetchall()
    result = {}
    for row in rows:
        try:
            result[row["key"]] = json.loads(row["value"])
        except (TypeError, ValueError):
            continue
    return result
