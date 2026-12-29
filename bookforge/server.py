"""Local web server behind the BookForge window. Listens on 127.0.0.1 only."""
import hashlib
import json
import math
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import groupby
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit
from weakref import WeakValueDictionary

import pymupdf

from . import convert, db, reader, renderer
from .convert import MUPDF_LOCK, ConversionError

STATIC = Path(__file__).resolve().parent / "static"
ASSETS = Path(__file__).resolve().parent / "assets"
LIBRARY = Path(os.environ.get("BOOKFORGE_LIBRARY") or convert.ROOT / "library")
MAX_UPLOAD = 4 * 1024 ** 3
MAX_SETTINGS_BODY = 65536
UPLOAD_TIMEOUT = 30 * 60
UPLOAD_SLOTS = threading.BoundedSemaphore(2)
BOOK_ID = re.compile(r"[0-9a-f]{20}")
CONVERTED_DIR = "Converted"
_LEGACY_SOURCE_NAME = re.compile(r"source\.[a-z0-9]+")


def _is_safe_segment(name):
    return (isinstance(name, str) and bool(name)
            and name not in (".", "..")
            and "/" not in name and "\\" not in name
            and ":" not in name
            and not any(ord(ch) < 32 for ch in name))


def _is_safe_filename(name):
    return _is_safe_segment(name) and bool(convert.extension(name))
SETTINGS_ENUMS = {
    "theme": ("dark", "light", "sepia"),
    "sidebar": ("open", "closed"),
}
SETTINGS_INTS = {"window_width", "window_height", "window_x", "window_y"}
META_LOCK = threading.RLock()
BOOK_LOCKS = WeakValueDictionary()
_DB_INITIALIZED_FOR = None

# Lock order: acquire book_lock(book_id) before META_LOCK, never the reverse.
PENDING = {}
PREPARE_PENDING = PENDING
PREPARE_ACTIVE = {}
PREPARE_CANCEL = {}
PREPARE_DONE = {}

EXPORT_PENDING = {}
EXPORT_ACTIVE = {}
EXPORT_CANCEL = {}
EXPORT_DONE = {}

STOPPING = threading.Event()


def _new_workers():
    return (ThreadPoolExecutor(max_workers=2), ThreadPoolExecutor(max_workers=2),
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="bookforge-reader"))


WORKERS, EXPORT_WORKERS, READER_WORKER = _new_workers()


def book_lock(book_id):
    with META_LOCK:
        lock = BOOK_LOCKS.get(book_id)
        if lock is None:
            lock = threading.RLock()
            BOOK_LOCKS[book_id] = lock
        return lock


def _book_folder_name(book_id):
    _ensure_db()
    meta = db.get_book(book_id)
    folder = (meta.get("folder") if meta else None) or book_id
    if not _is_safe_segment(folder):
        raise FileNotFoundError(book_id)
    return folder


def book_path(book_id, filename=None):
    if not BOOK_ID.fullmatch(book_id):
        raise FileNotFoundError(book_id)
    lib_root = LIBRARY.resolve()
    folder = _book_folder_name(book_id)
    base = lib_root / folder
    if base.resolve().parent != lib_root or base.resolve() != base:
        raise FileNotFoundError(book_id)
    if filename is None:
        return base
    rel = Path(filename)
    if rel.anchor or not rel.parts or any(not _is_safe_segment(p) for p in rel.parts):
        raise FileNotFoundError(book_id)
    path = base / rel
    try:
        path.resolve().relative_to(base.resolve())
    except ValueError:
        raise FileNotFoundError(book_id)
    return path


def export_dir(book_id):
    base = book_path(book_id)
    path = base / CONVERTED_DIR
    if path.resolve().parent != base.resolve() or path.resolve() != path:
        raise FileNotFoundError(book_id)
    return path


def _legacy_export_path(book_id, fmt):
    info = convert.EXPORT_FORMATS.get(fmt)
    if not info:
        raise ValueError(f"Unsupported export format: {fmt}")
    ext = info["ext"].lstrip(".")
    base = book_path(book_id, "exports")
    path = base / f"{fmt}.{ext}"
    if path.resolve().parent != base.resolve():
        raise FileNotFoundError(fmt)
    return path


def export_path(book_id, fmt, filename=None):
    info = convert.EXPORT_FORMATS.get(fmt)
    if not info:
        raise ValueError(f"Unsupported export format: {fmt}")
    ext = info["ext"].lstrip(".")
    base = export_dir(book_id)
    if filename and _is_safe_segment(filename):
        target_name = filename
    else:
        meta = db.get_book(book_id)
        exports = meta.get("exports") if meta and isinstance(meta.get("exports"), dict) else {}
        entry = exports.get(fmt) if isinstance(exports.get(fmt), dict) else None
        if entry and entry.get("filename") and _is_safe_segment(entry["filename"]):
            target_name = entry["filename"]
        elif meta:
            target_name = _export_filename(meta.get("name"), fmt)
        else:
            target_name = f"{fmt}.{ext}"
    path = base / target_name
    if path.resolve().parent != base.resolve():
        raise FileNotFoundError(fmt)
    return path


def _find_existing_export_file(book_id, fmt, entry=None):
    candidates = [export_path(book_id, fmt, entry.get("filename") if entry else None)]
    candidates.append(_legacy_export_path(book_id, fmt))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def _ensure_db():
    global _DB_INITIALIZED_FOR
    resolved = LIBRARY.resolve()
    if _DB_INITIALIZED_FOR != resolved:
        with META_LOCK:
            resolved = LIBRARY.resolve()
            if _DB_INITIALIZED_FOR != resolved:
                db.init(LIBRARY)
                _DB_INITIALIZED_FOR = resolved


def read_meta(book_id):
    if not BOOK_ID.fullmatch(book_id):
        raise FileNotFoundError(book_id)
    _ensure_db()
    with META_LOCK:
        meta = db.get_book(book_id)
        if meta is None:
            raise FileNotFoundError(book_id)
        return meta


def write_meta(book_id, **changes):
    if not BOOK_ID.fullmatch(book_id):
        raise FileNotFoundError(book_id)
    _ensure_db()
    with META_LOCK:
        existing = db.get_book(book_id)
        if existing is None:
            return db.upsert_book(book_id, **changes)
        return db.update_book(book_id, **changes)


def write_export_meta(book_id, fmt, **changes):
    if not BOOK_ID.fullmatch(book_id):
        raise FileNotFoundError(book_id)
    _ensure_db()
    with META_LOCK:
        return db.upsert_export(book_id, fmt, **changes)


def delete_export_meta(book_id, fmt):
    if not BOOK_ID.fullmatch(book_id):
        raise FileNotFoundError(book_id)
    _ensure_db()
    with META_LOCK:
        return db.delete_export(book_id, fmt)


def _export_filename(name, fmt):
    ext = convert.EXPORT_FORMATS[fmt]["ext"].lstrip(".")
    stem = db.clean_stem(name or "book")
    return f"{stem}.{ext}"


def _progress_changes(state, info, fields):
    important = False
    changes = {}
    if "percent" in info and info["percent"] != state["percent"]:
        state["percent"] = info["percent"]
        changes[fields["percent"]] = info["percent"]
        important = True
    if "stage" in info and info["stage"] != state["stage"]:
        state["stage"] = info["stage"]
        changes[fields["stage"]] = info["stage"]
        important = True
    for key in ("done", "total", "bytes"):
        if key in info and info[key] != state[key]:
            state[key] = info[key]
            changes[fields[key]] = info[key]
    if not changes:
        return None
    now = time.monotonic()
    if not important and now - state["written_at"] < 0.4:
        return None
    state["written_at"] = now
    changes[fields["updated"]] = time.time()
    return changes


def _cancel_prepare(book_id):
    with META_LOCK:
        PENDING.pop(book_id, None)
        PREPARE_ACTIVE.pop(book_id, None)
        cancel_event = PREPARE_CANCEL.pop(book_id, None)
        done_event = PREPARE_DONE.pop(book_id, None)
        if cancel_event is not None:
            cancel_event.set()
        return done_event


def _cancel_export(book_id, fmt):
    key = (book_id, fmt)
    with META_LOCK:
        EXPORT_PENDING.pop(key, None)
        EXPORT_ACTIVE.pop(key, None)
        cancel_event = EXPORT_CANCEL.pop(key, None)
        done_event = EXPORT_DONE.pop(key, None)
        if cancel_event is not None:
            cancel_event.set()
        return done_event


def _cancel_book_exports(book_id):
    done_events = []
    with META_LOCK:
        for mapping in (EXPORT_PENDING, EXPORT_ACTIVE):
            for key in [k for k in mapping if k[0] == book_id]:
                mapping.pop(key, None)
        for key in [k for k in EXPORT_CANCEL if k[0] == book_id]:
            event = EXPORT_CANCEL.pop(key, None)
            if event is not None:
                event.set()
        for key in [k for k in EXPORT_DONE if k[0] == book_id]:
            event = EXPORT_DONE.pop(key, None)
            if event is not None:
                done_events.append(event)
    return done_events


def _wait_events(events, timeout=1.5):
    deadline = time.monotonic() + timeout
    for event in events:
        if event is None:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        event.wait(timeout=remaining)


def cancel_all(timeout=2.0):
    done_events = []
    with META_LOCK:
        PENDING.clear()
        PREPARE_ACTIVE.clear()
        for key in list(PREPARE_CANCEL):
            event = PREPARE_CANCEL.pop(key, None)
            if event is not None:
                event.set()
        for key in list(PREPARE_DONE):
            event = PREPARE_DONE.pop(key, None)
            if event is not None:
                done_events.append(event)
        EXPORT_PENDING.clear()
        EXPORT_ACTIVE.clear()
        for key in list(EXPORT_CANCEL):
            event = EXPORT_CANCEL.pop(key, None)
            if event is not None:
                event.set()
        for key in list(EXPORT_DONE):
            event = EXPORT_DONE.pop(key, None)
            if event is not None:
                done_events.append(event)
    _wait_events(done_events, timeout=timeout)


def shutdown_workers(timeout=2.0):
    STOPPING.set()
    with META_LOCK:
        events = [*PREPARE_DONE.values(), *EXPORT_DONE.values()]
        cancel_all(timeout=0)
    for pool in (WORKERS, EXPORT_WORKERS, READER_WORKER):
        pool.shutdown(wait=False, cancel_futures=True)
    reader.shutdown()
    convert.shutdown()
    _wait_events(events, timeout=timeout)


def queue_conversion(book_id):
    # Caller holds the book lock. A worker may start after this ID has been deleted and re-added.
    with META_LOCK:
        if STOPPING.is_set():
            return
        if book_id not in PENDING:
            old_cancel = PREPARE_CANCEL.pop(book_id, None)
            if old_cancel is not None:
                old_cancel.set()
            PREPARE_ACTIVE.pop(book_id, None)
            ticket = object()
            PENDING[book_id] = ticket
            WORKERS.submit(process, book_id, ticket)


def process(book_id, ticket):
    book_dir = None
    source = None
    cancel_event = None
    done_event = None
    with book_lock(book_id):
        with META_LOCK:
            if PENDING.get(book_id) is not ticket:
                return
            del PENDING[book_id]
            if db.get_book(book_id) is None:
                return
            cancel_event = threading.Event()
            done_event = threading.Event()
            PREPARE_ACTIVE[book_id] = ticket
            PREPARE_CANCEL[book_id] = cancel_event
            PREPARE_DONE[book_id] = done_event
        try:
            meta = read_meta(book_id)
            book_dir = book_path(book_id)
            source = meta.get("source") or ""
            if not _is_safe_filename(source) or not book_path(book_id, source).is_file():
                raise ConversionError("Original file is missing. Add the same file again to restore this book.")
            started = time.time()
            write_meta(book_id, status="converting", error=None, warning=None, conv_percent=0,
                       conv_stage="Starting", conv_started=started, conv_updated=started,
                       conv_done=None, conv_total=None, conv_bytes=None)
        except Exception as error:
            with META_LOCK:
                active = PREPARE_ACTIVE.get(book_id) is ticket and not cancel_event.is_set()
                if active and db.get_book(book_id) is not None:
                    write_meta(book_id, status="failed", error=str(error), conv_updated=time.time())
                if PREPARE_ACTIVE.get(book_id) is ticket:
                    PREPARE_ACTIVE.pop(book_id, None)
                    PREPARE_CANCEL.pop(book_id, None)
                    PREPARE_DONE.pop(book_id, None)
            done_event.set()
            return

    state = {"percent": 0, "stage": "Starting", "done": None, "total": None,
             "bytes": None, "written_at": 0.0}
    fields = {"percent": "conv_percent", "stage": "conv_stage", "done": "conv_done",
              "total": "conv_total", "bytes": "conv_bytes", "updated": "conv_updated"}

    def on_progress(info):
        if cancel_event.is_set() or not book_dir.is_dir():
            return
        changes = _progress_changes(state, info, fields)
        if not changes:
            return
        with META_LOCK:
            if (cancel_event.is_set() or PREPARE_ACTIVE.get(book_id) is not ticket
                    or not book_dir.is_dir() or db.get_book(book_id) is None):
                return
            db.update_book(book_id, **changes)

    try:
        result = reader.prepare(book_dir, source, on_progress=on_progress, cancel_event=cancel_event)
        with book_lock(book_id):
            with META_LOCK:
                if (cancel_event.is_set() or PREPARE_ACTIVE.get(book_id) is not ticket
                        or db.get_book(book_id) is None):
                    return
                if not (book_dir / source).is_file():
                    raise ConversionError("Original file is missing. Add the same file again.")
                pages = int(result["pages"])
                reader_kind = result["reader_kind"]
                reader_file = result["reader_file"]
                render_page.cache_clear()
                db.update_book(book_id, status="ready", error=None, pages=pages, warning=result.get("warning"),
                               reader_kind=reader_kind, reader_file=reader_file,
                               conv_percent=100, conv_stage=None, conv_done=pages,
                               conv_total=pages, conv_updated=time.time())
    except Exception as error:
        with book_lock(book_id):
            with META_LOCK:
                cancelled = (cancel_event.is_set()
                             or (isinstance(error, ConversionError) and str(error).strip().lower() == "cancelled"))
                if (not cancelled and PREPARE_ACTIVE.get(book_id) is ticket
                        and db.get_book(book_id) is not None):
                    db.update_book(book_id, status="failed", error=str(error), conv_updated=time.time())
    finally:
        with META_LOCK:
            if PREPARE_ACTIVE.get(book_id) is ticket:
                PREPARE_ACTIVE.pop(book_id, None)
                PREPARE_CANCEL.pop(book_id, None)
                PREPARE_DONE.pop(book_id, None)
            # Cancelled by a removal that then failed: do not leave the book "converting" for ever.
            if (cancel_event.is_set() and not STOPPING.is_set() and book_id not in PENDING
                    and book_id not in PREPARE_ACTIVE):
                book = db.get_book(book_id)
                if book and book["status"] == "converting":
                    db.update_book(book_id, status="failed", error="Cancelled", conv_updated=time.time())
        done_event.set()


def queue_export(book_id, fmt, force=False, resume=False):
    # Caller holds the book lock.
    if fmt not in convert.EXPORT_FORMATS:
        raise ValueError(f"Unsupported export format: {fmt}")
    meta = read_meta(book_id)
    exports = meta.get("exports") if isinstance(meta.get("exports"), dict) else {}
    existing = exports.get(fmt) if isinstance(exports.get(fmt), dict) else None
    key = (book_id, fmt)
    with META_LOCK:
        if resume and (key in EXPORT_PENDING or key in EXPORT_ACTIVE):
            return existing
    if not resume and existing:
        if existing.get("status") in ("queued", "converting"):
            return existing
        if not force and existing.get("status") == "ready" and _find_existing_export_file(book_id, fmt, existing).is_file():
            return existing
    now = time.time()
    entry = {
        "format": fmt,
        "status": "queued",
        "percent": 0,
        "stage": "Queued",
        "started": None,
        "updated": now,
        "done": None,
        "total": None,
        "bytes": None,
        "size": None,
        "error": None,
        "filename": (existing or {}).get("filename") or _export_filename(meta.get("name"), fmt),
    }
    write_export_meta(book_id, fmt, **entry)
    with META_LOCK:
        if STOPPING.is_set():
            return entry
        old_cancel = EXPORT_CANCEL.pop(key, None)
        if old_cancel is not None:
            old_cancel.set()
        EXPORT_ACTIVE.pop(key, None)
        ticket = object()
        EXPORT_PENDING[key] = ticket
        EXPORT_WORKERS.submit(process_export, book_id, fmt, ticket, force)
    return entry


def _export_source(book_id, meta):
    source = meta.get("source")
    if isinstance(source, str) and _is_safe_filename(source):
        src = book_path(book_id, source)
        if src.is_file():
            return src
    rf = meta.get("reader_file")
    if isinstance(rf, str) and rf.lower().endswith(".pdf"):
        cand = book_path(book_id, rf)
        if cand.is_file():
            return cand
    legacy = book_path(book_id, "book.pdf")
    if legacy.is_file():
        return legacy
    raise ConversionError("Source file not found")


def _cleanup_file(path):
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def process_export(book_id, fmt, ticket, force=False):
    key = (book_id, fmt)
    book_dir = None
    src = None
    out = None
    staged = None
    cancel_event = None
    done_event = None
    with book_lock(book_id):
        with META_LOCK:
            if EXPORT_PENDING.get(key) is not ticket:
                return
            del EXPORT_PENDING[key]
            if db.get_book(book_id) is None:
                return
            cancel_event = threading.Event()
            done_event = threading.Event()
            EXPORT_ACTIVE[key] = ticket
            EXPORT_CANCEL[key] = cancel_event
            EXPORT_DONE[key] = done_event
        try:
            meta = read_meta(book_id)
            book_dir = book_path(book_id)
            if not book_dir.is_dir():
                raise ConversionError("Book folder is missing. Add the same file again to restore this book.")
            src = _export_source(book_id, meta)
            out_dir = export_dir(book_id)
            out_dir.mkdir(parents=True, exist_ok=True)
            out = export_path(book_id, fmt)
            staged = out.with_name(f".export-{uuid.uuid4().hex}{out.suffix}")
            hint = None
            if meta.get("reader_file"):
                candidate = book_path(book_id, meta["reader_file"])
                rebuild_pdf = (force and fmt == "pdf" and candidate.suffix.lower() == ".pdf"
                               and convert.extension(src.name) in convert.CALIBRE_EXTS - {"azw4"} | {"zip"})
                if not rebuild_pdf and candidate != src and candidate.exists():
                    hint = candidate
            started = time.time()
            write_export_meta(book_id, fmt, format=fmt, status="converting",
                              percent=0, stage="Starting", started=started, updated=started,
                              done=None, total=None, bytes=None, size=None, error=None,
                              filename=out.name)
        except Exception as error:
            with META_LOCK:
                if (not cancel_event.is_set() and EXPORT_ACTIVE.get(key) is ticket
                        and db.get_book(book_id) is not None):
                    write_export_meta(book_id, fmt, status="failed", error=str(error), updated=time.time())
                if EXPORT_ACTIVE.get(key) is ticket:
                    EXPORT_ACTIVE.pop(key, None)
                    EXPORT_CANCEL.pop(key, None)
                    EXPORT_DONE.pop(key, None)
            done_event.set()
            return

    state = {"percent": 0, "stage": "Starting", "done": None, "total": None,
             "bytes": None, "written_at": 0.0}
    fields = {"percent": "percent", "stage": "stage", "done": "done",
              "total": "total", "bytes": "bytes", "updated": "updated"}

    def on_progress(info):
        if cancel_event.is_set() or not book_dir.is_dir():
            return
        changes = _progress_changes(state, info, fields)
        if not changes:
            return
        with META_LOCK:
            if (cancel_event.is_set() or EXPORT_ACTIVE.get(key) is not ticket
                    or not book_dir.is_dir() or db.get_book(book_id) is None):
                return
            write_export_meta(book_id, fmt, **changes)

    try:
        convert.export_to(src, staged, fmt, on_progress=on_progress, cancel_event=cancel_event,
                          reader_hint=hint)
        with book_lock(book_id), META_LOCK:
            if cancel_event.is_set() or EXPORT_ACTIVE.get(key) is not ticket:
                return
            if not staged.is_file():
                raise ConversionError("Export produced no file")
            size = staged.stat().st_size
            os.replace(staged, out)
            write_export_meta(book_id, fmt, status="ready", percent=100, stage=None,
                              size=size, bytes=size, error=None, updated=time.time())
    except Exception as error:
        with book_lock(book_id), META_LOCK:
            if not cancel_event.is_set() and EXPORT_ACTIVE.get(key) is ticket:
                write_export_meta(book_id, fmt, status="failed", error=str(error), updated=time.time())
    finally:
        _cleanup_file(staged)
        _cleanup_file(staged.with_name(staged.name + ".part"))
        with book_lock(book_id), META_LOCK:
            # Shutdown clears the ticket. Explicit deletion also removes the row.
            if (cancel_event.is_set() and not STOPPING.is_set() and key not in EXPORT_PENDING
                    and EXPORT_ACTIVE.get(key) in (None, ticket)):
                book = db.get_book(book_id)
                if book and fmt in book["exports"]:
                    if out.is_file():
                        _restore_export(book_id, fmt, out)
                    else:
                        db.delete_export(book_id, fmt)
            if EXPORT_ACTIVE.get(key) is ticket:
                EXPORT_ACTIVE.pop(key, None)
                EXPORT_CANCEL.pop(key, None)
                EXPORT_DONE.pop(key, None)
        done_event.set()


def _reader_exists(book_id, meta):
    relative = meta.get("reader_file") or "book.pdf"
    try:
        path = book_path(book_id, relative)
    except (FileNotFoundError, ValueError):
        return False
    return path.is_file() or (meta.get("reader_kind") == "images" and (path / "manifest.json").is_file())


def add_book(temp_path, filename, digest):
    book_id = digest[:20]
    _ensure_db()
    with book_lock(book_id):
        with META_LOCK:
            if STOPPING.is_set():
                raise ConversionError("BookForge is shutting down.")
            existing = db.get_book(book_id)
            ext = convert.extension(filename)
            stem = db.clean_stem(filename, ext=ext)
            if existing:
                folder = book_path(book_id)
                source = existing["source"]
                if not _is_safe_filename(source):
                    source = f"{stem}.{ext}"
                if (existing["status"] != "failed" and book_path(book_id, source).is_file()
                        and (existing["status"] != "ready" or _reader_exists(book_id, existing))):
                    return book_id
                # Preserve the original title, folder, annotations and reading position.
                folder.mkdir(exist_ok=True)
                filename = existing["name"]
            else:
                folder = LIBRARY.resolve() / db.unique_folder(LIBRARY, stem)
                folder.mkdir()
                source = f"{stem}.{ext}"
            os.replace(temp_path, folder / source)
            db.upsert_book(book_id, name=filename, folder=folder.name, source=source, format=ext,
                           status="queued", pages=0, error=None, warning=None,
                           reader_kind=None, reader_file=None,
                           conv_percent=0, conv_stage="Queued", conv_started=None,
                           conv_updated=time.time(), conv_done=None, conv_total=None, conv_bytes=None)
        queue_conversion(book_id)
    return book_id


def list_books(ids=None):
    _ensure_db()
    with META_LOCK:
        return db.list_books(ids)


def _cache_tag(meta):
    return (meta.get("reader_kind") or "", meta.get("reader_file") or "",
            meta.get("added") or 0, meta.get("pages") or 0, meta.get("conv_updated") or 0)


def _reader_folder(book_id, meta):
    book_path(book_id, meta.get("reader_file") or "book.pdf")
    return book_path(book_id)


def _read_book(operation, book_id, meta, *args):
    folder = _reader_folder(book_id, meta)
    kind, filename = reader.resolve_reader(folder, meta)
    if kind in ("mupdf", "images"):
        if kind == "mupdf" and operation is reader.render_page and args == (0, reader.COVER_WIDTH):
            cached = reader.cached_cover(folder, folder / filename)
            if cached:
                return cached[2]
        descriptor = {"reader_kind": kind, "reader_file": filename}
        return READER_WORKER.submit(renderer.worker.call, operation, folder, descriptor, *args).result()
    return operation(folder, meta, *args)


@lru_cache(maxsize=12)
def render_page(book_id, cache_tag, number, width):
    meta = read_meta(book_id)
    return _read_book(reader.render_page, book_id, meta, number, width)


def book_info(book_id, meta):
    return _read_book(reader.book_info, book_id, meta)


def _compact_layout(info):
    """Send runs of identical page sizes when smaller than the original list."""
    sizes = info["sizes"]
    runs = []
    for size, group in groupby(sizes):
        runs.append([sum(1 for _ in group), *size])
        if len(runs) > max(1, len(sizes) // 2):
            return info
    return {"size_runs": runs, "pages": len(sizes), "toc": info["toc"]}


def page_words(book_id, meta, number):
    return _read_book(reader.page_words, book_id, meta, number)


def search(book_id, meta, needle, limit=300):
    return reader.search(_reader_folder(book_id, meta), meta, needle, limit)


def _content_disposition(filename):
    safe_name = "".join(ch for ch in filename if ord(ch) >= 32 and ch not in ('"', "\\", "/")) or "book"
    return f"attachment; filename*=UTF-8''{quote(safe_name, safe='')}"


def _resolve_pdf_download(book_id, meta):
    exports = meta.get("exports") if isinstance(meta.get("exports"), dict) else {}
    pdf_entry = exports.get("pdf") if isinstance(exports.get("pdf"), dict) else None
    if pdf_entry and pdf_entry.get("status") == "ready":
        candidate = _find_existing_export_file(book_id, "pdf", pdf_entry)
        if candidate.is_file():
            return candidate
    for rel in (meta.get("reader_file"), meta.get("source"), "book.pdf", "source.pdf", "reader.pdf"):
        if isinstance(rel, str) and rel.lower().endswith(".pdf"):
            candidate = book_path(book_id, rel)
            if candidate.is_file():
                return candidate
    raise FileNotFoundError(book_id)


def _link_or_copy(src, dst):
    """Publish only a complete copy. Never modify an existing hard link in place."""
    if dst.is_file() and dst.samefile(src):
        return
    temp = dst.with_name(f".reader-{uuid.uuid4().hex}")
    try:
        try:
            os.link(src, temp)
        except OSError:
            shutil.copyfile(src, temp)
        os.replace(temp, dst)
    finally:
        _cleanup_file(temp)


def _migrate_pdf(book_id, meta, stem):
    source = meta["source"]
    legacy = book_path(book_id, "book.pdf")
    converted = export_path(book_id, "pdf", f"{stem}.pdf")
    rel = meta.get("reader_file") or ""
    if source.casefold() == "book.pdf":
        original = book_path(book_id, source)
        if not original.exists() and converted.is_file():
            # Older versions mistook the original for a conversion. Keep both
            # names valid until the reader and export records have been repaired.
            _link_or_copy(converted, original)
            db.update_book(book_id, reader_file=source, reader_kind="mupdf")
            db.delete_export(book_id, "pdf")
            _cleanup_file(converted)
        elif original.is_file() and (not rel or rel.casefold() != source.casefold()):
            db.update_book(book_id, reader_file=source, reader_kind="mupdf")
        return

    if rel and Path(rel).suffix.lower() == ".pdf" and Path(rel).parent != Path("."):
        current = book_path(book_id, rel)
    elif not rel or rel.casefold() == "book.pdf":
        current = legacy if legacy.is_file() else converted
    else:
        current = None
    if current and current.is_file():
        if source.casefold() == "reader.pdf":
            reader_name = source
        else:
            reader_name = "reader.pdf"
            _link_or_copy(current, book_path(book_id, reader_name))
        db.update_book(book_id, reader_kind="mupdf", reader_file=reader_name)
    if legacy.is_file() and not converted.exists():
        converted.parent.mkdir(exist_ok=True)
        _link_or_copy(legacy, converted)
        size = converted.stat().st_size
        db.upsert_export(book_id, "pdf", status="ready", percent=100, stage=None,
                         size=size, bytes=size, error=None, filename=converted.name,
                         updated=time.time())
        _cleanup_file(legacy)


def migrate_readable_library():
    """Rename hash folders, source.<ext>, and exports/<fmt>.<ext> to clean book titles."""
    _ensure_db()
    lib_root = LIBRARY.resolve()
    for book in db.list_books():
        book_id = book["id"]
        with book_lock(book_id):
            meta = db.get_book(book_id)
            if meta is None:
                continue
            ext = meta.get("format") or convert.extension(meta.get("name") or "")
            if ext and not re.fullmatch("[a-zA-Z0-9]+", ext):
                ext = ""
            stem = db.clean_stem(meta.get("name") or book_id, ext=ext)
            if meta["reader_kind"] == "pdf":
                rel = meta["reader_file"]
                if not rel and meta["source"].lower().endswith(".pdf"):
                    rel = meta["source"]
                meta = db.update_book(book_id, reader_kind="mupdf", reader_file=rel)
            old_folder = meta.get("folder") or book_id
            try:
                old_dir = book_path(book_id)
                for field in ("source", "reader_file"):
                    if meta[field]:
                        book_path(book_id, meta[field])
                export_dir(book_id)
                book_path(book_id, "exports")
            except (FileNotFoundError, ValueError):
                db.update_book(book_id, status="failed", error="Invalid stored book path.")
                continue
            if (not old_dir.is_dir() and (lib_root / book_id).is_dir()
                    and (lib_root / book_id).resolve() == lib_root / book_id):
                old_folder = book_id
                old_dir = lib_root / book_id
            if not old_dir.is_dir():
                continue

            new_folder = old_folder
            if old_folder == book_id and old_folder != stem:
                new_folder = db.unique_folder(lib_root, stem, current_folder=old_folder, exclude_id=book_id)
            target_dir = lib_root / new_folder
            if new_folder != old_folder:
                try:
                    os.rename(old_dir, target_dir)
                except OSError:
                    new_folder = old_folder
                    target_dir = old_dir

            updates = {}
            if meta.get("folder") != new_folder:
                updates["folder"] = new_folder

            # Rename source.<ext> -> <stem>.<ext>
            source = meta.get("source") or ""
            if _LEGACY_SOURCE_NAME.fullmatch(source) and ext:
                desired_source = f"{stem}.{ext}"
                src_old = target_dir / source
                src_new = target_dir / desired_source
                if src_old.is_file() and not src_new.exists():
                    try:
                        os.rename(src_old, src_new)
                        updates["source"] = desired_source
                        if meta.get("reader_file") == source:
                            updates["reader_file"] = desired_source
                    except OSError:
                        pass

            if updates:
                try:
                    meta = db.update_book(book_id, **updates)
                except Exception:
                    if "source" in updates:
                        os.rename(src_new, src_old)
                    if new_folder != old_folder:
                        os.rename(target_dir, old_dir)
                    raise
            try:
                _migrate_pdf(book_id, meta, stem)
            except OSError:
                pass  # locked or no disk space: the old files still work, so try again next time

            # Move exports/<fmt>.<ext> -> Converted/<stem>.<ext>
            conv_dir = export_dir(book_id)
            old_exports_dir = book_path(book_id, "exports")
            exports = meta.get("exports") if isinstance(meta.get("exports"), dict) else {}
            for fmt, entry in list(exports.items()):
                if fmt not in convert.EXPORT_FORMATS or not isinstance(entry, dict):
                    continue
                if entry.get("status") != "ready":
                    continue
                fmt_ext = convert.EXPORT_FORMATS[fmt]["ext"].lstrip(".")
                desired_name = f"{stem}.{fmt_ext}"
                old_file = old_exports_dir / f"{fmt}.{fmt_ext}"
                new_file = conv_dir / desired_name
                if old_file.is_file() and not new_file.exists():
                    try:
                        conv_dir.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(old_file), str(new_file))
                        db.upsert_export(book_id, fmt, filename=desired_name, size=new_file.stat().st_size)
                    except OSError:
                        pass
                elif new_file.is_file() and entry.get("filename") != desired_name:
                    db.upsert_export(book_id, fmt, filename=desired_name, size=new_file.stat().st_size)
            if old_exports_dir.is_dir():
                try:
                    if not any(old_exports_dir.iterdir()):
                        old_exports_dir.rmdir()
                except OSError:
                    pass


def _restore_export(book_id, fmt, out):
    size = out.stat().st_size
    return write_export_meta(book_id, fmt, status="ready", percent=100, stage=None,
                             size=size, bytes=size, error=None, updated=time.time())


def _release_reader(book_id):
    """Release the child document and the main process's search and DjVu handles."""
    folder = book_path(book_id)
    READER_WORKER.submit(renderer.worker.call, reader.release, folder).result(timeout=10)
    if reader.release(folder) is False:
        raise OSError("Book is still being searched.")


def _remove_book_files(book_id, meta):
    folder = book_path(book_id)
    if not folder.is_dir():
        return
    _release_reader(book_id)
    managed = {"reader.pdf", "reader.epub", "book.pdf", "meta.json", reader.COVER_NAME}
    for key in ("reader_file", "source"):
        if meta[key] and _is_safe_segment(meta[key]):
            managed.add(meta[key])
    for fmt, entry in meta["exports"].items():
        if fmt in convert.EXPORT_FORMATS:
            _find_existing_export_file(book_id, fmt, entry).unlink(missing_ok=True)
    for name in (CONVERTED_DIR, "exports", "reader_pages", "reader_pages.tmp"):
        directory = book_path(book_id, name)
        if not directory.is_dir():
            continue
        for child in directory.iterdir():
            if (child.is_file() and (child.suffix in (".part", ".tmp")
                    or re.fullmatch(r"\.export-[0-9a-f]{32}\.\w+", child.name)
                    or name.startswith("reader_pages") and (
                        child.name == "manifest.json" or child.stem.isdigit()
                        and convert.extension(child.name) in convert.IMAGE_EXTS | {"img"}))):
                child.unlink()
        if not any(directory.iterdir()):
            directory.rmdir()
    for leftover in folder.glob("bookforge-*.part"):  # an unpacked comic from a killed job
        if leftover.is_dir() and leftover.resolve() == leftover:
            shutil.rmtree(leftover)
    # Delete the original last, so a locked output leaves it available for retry.
    source = book_path(book_id, meta["source"]) if _is_safe_filename(meta["source"]) else None
    for child in folder.iterdir():
        if child != source and child.is_file() and (
                child.name in managed or child.suffix in (".part", ".tmp")
                or child.stem == "reader_source" and convert.extension(child.name) in convert.ALL_EXTS):
            child.unlink()
    if source:
        source.unlink(missing_ok=True)
    if not any(folder.iterdir()):
        folder.rmdir()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "BookForge"
    timeout = 30

    def log_message(self, *args):
        pass

    def handle(self):
        try:
            super().handle()
        except ConnectionError:
            pass

    def send(self, status, body=b"", content_type="application/json", headers=()):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_headers(status, len(body), content_type, headers)
        self.wfile.write(body)

    def send_headers(self, status, length, content_type, headers):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        for name, value in headers:
            self.send_header(name, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.response_started = True
        self.end_headers()

    def trusted(self):
        """Stop other websites from driving the app (DNS rebinding and cross-site posts)."""
        port = self.server.server_address[1]
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0] not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return False
        origins = self.headers.get_all("Origin", [])
        if origins and origins != [f"http://{hosts[0]}"]:
            return False
        site = self.headers.get_all("Sec-Fetch-Site", [])
        if site and site not in (["same-origin"], ["none"]):
            return False
        # Cross-origin requests carrying this header require a preflight.
        return self.command == "GET" or self.headers.get_all("X-BookForge") == ["1"]

    def validate_request(self):
        if not self.trusted():
            self.close_connection = True
            self.send(403, {"error": "forbidden"})
            return False
        lengths = self.headers.get_all("Content-Length", [])
        if (self.headers.get_all("Transfer-Encoding") or len(lengths) > 1
                or lengths and not re.fullmatch(r"[0-9]{1,10}", lengths[0])):
            self.close_connection = True
            self.send(400, {"error": "invalid request body length"})
            return False
        self.body_length = int(lengths[0]) if lengths else 0
        max_body = MAX_SETTINGS_BODY if self.path.partition("?")[0] == "/api/settings" else MAX_UPLOAD
        if self.body_length and (self.command != "PUT" or self.body_length > max_body):
            self.close_connection = True
            self.send(400, {"error": "unexpected or oversized request body"})
            return False
        return True

    def handle_expect_100(self):
        return self.validate_request() and super().handle_expect_100()

    def handle_one(self):
        self.response_started = False
        try:
            if STOPPING.is_set():
                self.close_connection = True
                return self.send(503, {"error": "BookForge is shutting down."})
            if not self.validate_request():
                return
            url = urlsplit(self.path)
            if not self.path.startswith("/") or url.netloc:
                raise ValueError("invalid request path")
            query = {k: v[0] for k, v in parse_qs(url.query, keep_blank_values=True, max_num_fields=64).items()}
            parts = [p for p in url.path.split("/") if p]
            self.route(parts, query)
        except Exception as error:
            self.close_connection = True
            if self.response_started:
                return
            message = str(error).strip() or "BookForge could not complete this request."
            if isinstance(error, (FileNotFoundError, IndexError, pymupdf.FileNotFoundError)):
                status, message = 404, "not found"
            elif isinstance(error, (ValueError, ConversionError, OverflowError, pymupdf.FileDataError)):
                status = 400
            else:
                status = 500
            self.send(status, {"error": message})

    do_GET = do_POST = do_PUT = do_DELETE = handle_one

    def route(self, parts, query):
        method = self.command
        if method == "GET" and not parts:
            return self.send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        if method == "GET" and parts in (["app.js"], ["style.css"]):
            kind = "text/javascript" if parts[0].endswith(".js") else "text/css"
            return self.send(200, (STATIC / parts[0]).read_bytes(), kind + "; charset=utf-8")
        if method == "GET" and parts == ["favicon.ico"]:
            icon = ASSETS / "bookforge.ico"
            if not icon.is_file():
                raise FileNotFoundError("favicon.ico")
            return self.send(200, icon.read_bytes(), "image/x-icon",
                             [("Cache-Control", "private, max-age=86400")])
        if method == "GET" and parts == ["icon.png"]:
            icon = ASSETS / "bookforge.png"
            if not icon.is_file():
                raise FileNotFoundError("icon.png")
            return self.send(200, icon.read_bytes(), "image/png",
                             [("Cache-Control", "private, max-age=86400")])
        if method == "GET" and parts == ["api", "settings"]:
            _ensure_db()
            return self.send(200, db.get_all_settings())
        if method == "PUT" and parts == ["api", "settings"]:
            return self.update_settings()
        if method == "GET" and parts == ["api", "books"]:
            if "ids" in query:
                ids = query["ids"].split(",")
                if len(ids) > 100 or not all(BOOK_ID.fullmatch(item) for item in ids):
                    raise ValueError("Invalid book list")
                return self.send(200, {"books": list_books(ids), "now": time.time()})
            return self.send(200, {
                "books": list_books(),
                "formats": sorted(convert.UPLOAD_EXTS),
                "unsupported": {**convert.UNSUPPORTED, "opf": convert.OPF_UPLOAD_REASON},
                "exportFormats": [{"id": k, **v} for k, v in convert.EXPORT_FORMATS.items()],
                "now": time.time(),
            })
        if method == "PUT" and parts == ["api", "upload"]:
            return self.upload()
        if method == "DELETE" and len(parts) == 3 and parts[:2] == ["api", "bookmarks"]:
            if not re.fullmatch(r"[0-9]+", parts[2]):
                raise ValueError("invalid bookmark id")
            bid = int(parts[2])
            _ensure_db()
            if not db.delete_bookmark(bid):
                raise FileNotFoundError(parts[2])
            return self.send(200, {"ok": True})

        if len(parts) >= 3 and parts[:2] == ["api", "books"] and BOOK_ID.fullmatch(parts[2]):
            book_id, rest = parts[2], parts[3:]
            return self.route_book(method, book_id, rest, query)
        self.close_connection = True
        self.send(404, {"error": "not found"})

    def route_book(self, method, book_id, rest, query):
        if method == "POST" and rest == ["close"]:
            meta = read_meta(book_id)
            folder = _reader_folder(book_id, meta)
            READER_WORKER.submit(renderer.worker.close_book, folder)
            return self.send(200, {"ok": True})

        if method == "DELETE" and not rest:
            return self.delete_book(book_id)

        if method == "DELETE" and len(rest) == 2 and rest[0] == "exports":
            return self.delete_export(book_id, rest[1])

        if method == "POST" and rest == ["progress"]:
            with book_lock(book_id):
                read_meta(book_id)
                page = int(query.get("page", ""))
                if page < 0:
                    raise ValueError("invalid page")
                progress_kwargs = {}
                if "scroll" in query:
                    raw_scroll = query["scroll"].strip()
                    if raw_scroll != "":
                        scroll = float(raw_scroll)
                        if not math.isfinite(scroll):
                            raise ValueError("invalid scroll")
                        progress_kwargs["scroll_offset"] = min(max(scroll, 0.0), 1.0)
                if "zoom" in query:
                    raw_zoom = query["zoom"].strip()
                    if raw_zoom == "" or raw_zoom == "0":
                        progress_kwargs["zoom"] = None
                    else:
                        zoom = float(raw_zoom)
                        if not math.isfinite(zoom):
                            raise ValueError("invalid zoom")
                        progress_kwargs["zoom"] = None if zoom == 0.0 else min(max(zoom, 0.4), 4.0)
                db.set_progress(book_id, page, **progress_kwargs)
            return self.send(200, {"ok": True})

        if method == "GET" and rest == ["bookmarks"]:
            with book_lock(book_id):
                read_meta(book_id)
                bookmarks = db.list_bookmarks(book_id)
            return self.send(200, bookmarks)

        if method == "POST" and rest == ["bookmarks"]:
            with book_lock(book_id):
                read_meta(book_id)
                page = int(query.get("page", ""))
                if page < 0:
                    raise ValueError("invalid page")
                label = query.get("label", "").strip()[:200]
                bookmark = db.add_bookmark(book_id, page, label=label)
            return self.send(200, bookmark)

        if method == "POST" and rest == ["cancel"]:
            with book_lock(book_id):
                if read_meta(book_id)["status"] not in ("queued", "converting"):
                    raise ValueError("No preparation is running.")
                _cancel_prepare(book_id)
                db.update_book(book_id, status="failed", error="Cancelled", conv_updated=time.time())
            return self.send(200, {"ok": True})

        if method == "POST" and rest == ["retry"]:
            with book_lock(book_id):
                read_meta(book_id)
                _release_reader(book_id)
                now = time.time()
                render_page.cache_clear()
                write_meta(book_id, status="queued", error=None, warning=None, conv_percent=0, conv_stage="Queued",
                           conv_started=None, conv_updated=now, conv_done=None, conv_total=None, conv_bytes=None)
                queue_conversion(book_id)
            return self.send(200, {"ok": True})

        if method == "POST" and rest == ["convert"]:
            fmt = query.get("format", "").strip().lower()
            if fmt not in convert.EXPORT_FORMATS:
                return self.send(400, {"error": f"Unsupported export format: {fmt or '(none)'}"})
            force = query.get("force") == "1"
            with book_lock(book_id):
                entry = queue_export(book_id, fmt, force=force)
            return self.send(200, {"ok": True, "format": fmt, "export": entry})

        if method == "POST" and rest == ["open-folder"]:
            with book_lock(book_id):
                read_meta(book_id)
                target = export_dir(book_id) if query.get("converted") == "1" else book_path(book_id)
                if not target.is_dir():
                    target = book_path(book_id)
            if os.name == "nt" and target.is_dir():
                subprocess.Popen(["explorer.exe", str(target)])
            return self.send(200, {"ok": True, "path": str(target)})

        if method == "GET" and rest == ["original"]:
            with book_lock(book_id):
                meta = read_meta(book_id)
                source = meta.get("source")
                if not isinstance(source, str) or not _is_safe_filename(source):
                    raise FileNotFoundError(book_id)
                path = book_path(book_id, source)
                handle = path.open("rb")
            name = source
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            return self.send_file(handle, mime, name)

        if method == "GET" and rest == ["pdf"]:
            with book_lock(book_id):
                meta = read_meta(book_id)
                path = _resolve_pdf_download(book_id, meta)
                handle = path.open("rb")
            stem = db.clean_stem(meta.get("name") or "book")
            return self.send_file(handle, "application/pdf", f"{stem}.pdf")

        if method == "GET" and len(rest) == 2 and rest[0] == "exports":
            fmt = rest[1]
            if fmt not in convert.EXPORT_FORMATS:
                return self.send(404, {"error": "not found"})
            with book_lock(book_id):
                meta = read_meta(book_id)
                exports = meta.get("exports") if isinstance(meta.get("exports"), dict) else {}
                entry = exports.get(fmt) if isinstance(exports.get(fmt), dict) else None
                if not entry or entry.get("status") != "ready":
                    raise FileNotFoundError(fmt)
                path = _find_existing_export_file(book_id, fmt, entry)
                handle = path.open("rb")
            mime = convert.EXPORT_FORMATS[fmt]["mime"]
            filename = entry.get("filename") or _export_filename(meta.get("name"), fmt)
            return self.send_file(handle, mime, filename)

        if method == "GET":
            with book_lock(book_id):
                meta = read_meta(book_id)
                if meta.get("status") != "ready":
                    return self.send(404, {"error": "not found"})
                if not rest:
                    db.set_progress(book_id, meta.get("progress", 0), touch_opened=True)
                    meta = read_meta(book_id)
            if not rest:
                info = book_info(book_id, meta)
                if query.get("compact") == "1":
                    info = _compact_layout(info)
                return self.send(200, {**meta, **info})
            if rest == ["search"]:
                needle = query.get("q", "").strip()
                return self.send(200, search(book_id, meta, needle) if needle else [])
            if len(rest) == 2 and rest[0] in ("page", "text"):
                number = int(rest[1])
                if number < 0:
                    raise IndexError
                if rest[0] == "text":
                    return self.send(200, page_words(book_id, meta, number))
                width = min(max(int(query.get("w") or 900), 100), 3000)
                return self.send(200, render_page(book_id, _cache_tag(meta), number, width), "image/png",
                                 [("Cache-Control", "private, max-age=86400")])

        return self.send(404, {"error": "not found"})

    def update_settings(self):
        if self.body_length <= 0 or self.body_length > MAX_SETTINGS_BODY:
            raise ValueError("invalid settings body length")
        raw = self.rfile.read(self.body_length)
        if len(raw) != self.body_length:
            raise ValueError("request body interrupted")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("invalid JSON body") from error
        if not isinstance(payload, dict):
            raise ValueError("settings must be a JSON object")
        validated = {}
        for key, value in payload.items():
            if key in SETTINGS_ENUMS:
                if not isinstance(value, str) or value not in SETTINGS_ENUMS[key]:
                    raise ValueError(f"invalid value for {key}")
                validated[key] = value
            elif key in SETTINGS_INTS:
                if value is None:
                    validated[key] = None
                elif isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError(f"invalid value for {key}")
                else:
                    validated[key] = value
            else:
                raise ValueError(f"unknown setting: {key}")
        _ensure_db()
        with META_LOCK:
            for key, value in validated.items():
                db.set_setting(key, value)
            settings = db.get_all_settings()
        return self.send(200, {"ok": True, "settings": settings})

    def delete_book(self, book_id):
        with book_lock(book_id):
            meta = read_meta(book_id)
            events = [_cancel_prepare(book_id), *_cancel_book_exports(book_id)]
        _wait_events(events, timeout=5)
        with book_lock(book_id):
            with META_LOCK:
                if (read_meta(book_id)["added"] != meta["added"]
                        or book_id in PENDING or book_id in PREPARE_ACTIVE
                        or any(key[0] == book_id for key in (*EXPORT_PENDING, *EXPORT_ACTIVE))):
                    raise ValueError("This book has changed. Try removing it again.")
            if any(event and not event.is_set() for event in events):
                raise OSError("Book is still in use. Try removing it again.")
            try:
                _remove_book_files(book_id, meta)
            except OSError as error:
                raise OSError(f"Could not remove book files. Close any open files and retry. {error}") from error
            db.delete_book(book_id)
            render_page.cache_clear()
        return self.send(200, {"ok": True})

    def delete_export(self, book_id, fmt):
        if fmt not in convert.EXPORT_FORMATS:
            return self.send(404, {"error": "not found"})
        restored = None
        with book_lock(book_id):
            entry = read_meta(book_id)["exports"].get(fmt)
            _cancel_export(book_id, fmt)
            if entry:
                out = _find_existing_export_file(book_id, fmt, entry)
                if entry["status"] != "ready" and out.is_file():
                    restored = _restore_export(book_id, fmt, out)
                else:
                    out.unlink(missing_ok=True)
                    delete_export_meta(book_id, fmt)
        return self.send(200, {"ok": True, "export": restored})

    def reject_upload(self, status, reason):
        # Some clients finish sending before reading the response. Closing with
        # unread bytes can reset their socket and discard the error on Windows.
        self.close_connection = True
        self.send(status, {"error": reason})
        remaining = min(self.body_length, 64 << 20)
        deadline = time.monotonic() + 3
        while remaining and time.monotonic() < deadline:
            self.connection.settimeout(max(0.01, deadline - time.monotonic()))
            chunk = self.rfile.read1(min(remaining, 1 << 20))
            if not chunk:
                break
            remaining -= len(chunk)

    def upload(self):
        length = self.body_length
        names = self.headers.get_all("X-Filename", [])
        name = unquote(names[0]).replace("\\", "/").rsplit("/", 1)[-1] if len(names) == 1 else ""
        ext = convert.extension(name)
        if not length or not name or any(ord(char) < 32 for char in name) or ext not in convert.UPLOAD_EXTS:
            reason = (convert.OPF_UPLOAD_REASON if ext == "opf"
                      else convert.UNSUPPORTED.get(ext, "unsupported or empty"))
            return self.reject_upload(400, f"Cannot add {name or 'file'}: {reason}")
        if not UPLOAD_SLOTS.acquire(blocking=False):
            return self.reject_upload(503, "Too many uploads in progress. Try again shortly.")
        temp = LIBRARY / f".upload-{uuid.uuid4().hex}"
        digest = hashlib.sha256(convert.extension(name).encode())
        deadline = time.monotonic() + UPLOAD_TIMEOUT
        try:
            with temp.open("xb") as target:
                while length:
                    if time.monotonic() >= deadline:
                        raise ValueError("upload timed out")
                    chunk = self.rfile.read1(min(length, 1 << 20))
                    if not chunk:
                        raise ValueError("upload interrupted")
                    target.write(chunk)
                    digest.update(chunk)
                    length -= len(chunk)
            self.send(200, {"id": add_book(temp, name, digest.hexdigest())})
        finally:
            try:
                temp.unlink(missing_ok=True)
            finally:
                UPLOAD_SLOTS.release()

    def send_file(self, handle, content_type, filename):
        with handle:
            length = os.fstat(handle.fileno()).st_size
            self.send_headers(200, length, content_type,
                              [("Content-Disposition", _content_disposition(filename))])
            shutil.copyfileobj(handle, self.wfile, length=1 << 20)


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = False
    allow_reuse_port = False

    library_lock = None

    def lock_library(self):
        LIBRARY.mkdir(parents=True, exist_ok=True)
        handle = (LIBRARY / ".bookforge.lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            handle.close()
            raise OSError(f"Another BookForge instance is using this library: {LIBRARY}") from error
        self.library_lock = handle

    def server_close(self):
        try:
            super().server_close()
        finally:
            if self.library_lock is not None:
                if not STOPPING.is_set():
                    READER_WORKER.submit(renderer.worker.close).result()
                render_page.cache_clear()
                self.library_lock.close()
                self.library_lock = None

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def create_server(port=8765):
    global _DB_INITIALIZED_FOR, WORKERS, EXPORT_WORKERS, READER_WORKER
    server = LocalServer(("127.0.0.1", port), Handler)
    try:
        server.lock_library()
        if STOPPING.is_set():
            WORKERS, EXPORT_WORKERS, READER_WORKER = _new_workers()
            STOPPING.clear()
        reader.startup()
        convert.startup()
        db.init(LIBRARY)
        _DB_INITIALIZED_FOR = LIBRARY.resolve()
        migrate_readable_library()
        cutoff = time.time() - 86400
        for leftover in LIBRARY.glob(".upload-*"):
            if leftover.is_file() and leftover.stat().st_mtime < cutoff:
                leftover.unlink(missing_ok=True)
        for book in list_books():  # Resume work interrupted by closing the app.
            book_id = book["id"]
            if book.get("status") == "ready" and not _reader_exists(book_id, book):
                db.update_book(book_id, status="failed",
                               error="Reader file is missing. Retry or add the same file again.")
            if book.get("status") in ("queued", "converting", "preparing"):
                with book_lock(book_id):
                    queue_conversion(book_id)
            exports = book.get("exports")
            if isinstance(exports, dict):
                for fmt, entry in list(exports.items()):
                    if (fmt in convert.EXPORT_FORMATS
                            and isinstance(entry, dict)
                            and entry.get("status") in ("queued", "converting")):
                        with book_lock(book_id):
                            queue_export(book_id, fmt, resume=True)
    except Exception:
        if server.library_lock is not None:
            db.close_all()
            _DB_INITIALIZED_FOR = None
        server.server_close()
        raise
    return server
