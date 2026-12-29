"""Unified fast reading layer for MuPDF, DjVu, and comic/image books."""
import atexit
import json
import math
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path

import pymupdf

from . import convert
from .convert import MUPDF_LOCK, ConversionError, _check_cancel, _emit

with MUPDF_LOCK:
    pymupdf.TOOLS.mupdf_display_errors(False)

LAYOUT_WIDTH = 420
LAYOUT_HEIGHT = 595
LAYOUT_FONTSIZE = 11
MAX_IN_MEMORY_BYTES = 64 * 1024 * 1024  # larger documents are read from disk while they are open
MAX_SEARCHES = 2
COVER_NAME = "bookforge-cover.png"  # not cover.png: people add their own to a book's folder
COVER_WIDTH = 480
MAX_RENDER_PIXELS = 4_000_000

DIRECT_MUPDF_EXTS = {
    "pdf", "xps", "oxps", "svg", "epub", "kepub", "ibooks", "fb2",
    "txt", "text", "html", "htm", "xhtml", "xhtm", "shtml", "shtm",
}
MOBI_TRY_DIRECT_EXTS = {"mobi", "azw", "prc"}
_MUPDF_FILETYPES = {
    "pdf": "pdf", "xps": "xps", "oxps": "oxps", "svg": "svg",
    "epub": "epub", "kepub": "epub", "ibooks": "epub",
    "fb2": "fb2", "txt": "txt", "text": "txt",
    "html": "html", "htm": "html", "xhtml": "xhtml", "xhtm": "html",
    "shtml": "html", "shtm": "html",
    "mobi": "mobi", "azw": "mobi", "prc": "mobi",
}

_CACHE_LOCK = threading.RLock()
_INFO_CACHE = OrderedDict()  # (path_str, mtime_ns, size) -> {"sizes": ..., "toc": ...}
# The active book's (file signature, MuPDF document), guarded by MUPDF_LOCK. Only the thread that
# opened it may use or close it: the server does all its MuPDF reading on one thread.
_OPEN_BOOK = None
_SEARCH_SLOTS = threading.BoundedSemaphore(MAX_SEARCHES)
_SEARCHES = {}  # cancel event -> path of the document being searched
_DJVU_LOCK = threading.Lock()
_DJVU_COPIES = {}  # file signature -> [folder with input.djvu, number of users]
_DJVU_SIZE_RE = re.compile(r"width=(\d+)\s+height=(\d+)")
_DJVU_DUMP_RE = re.compile(r"INFO\s+\[\d+\]\s+DjVu\s+(\d+)x(\d+)")


def _file_sig(path):
    st = path.stat()
    return (str(path.resolve()), st.st_mtime_ns, st.st_size)


def _cache_get(path):
    try:
        key = _file_sig(path)
    except OSError:
        return None
    with _CACHE_LOCK:
        value = _INFO_CACHE.get(key)
        if value is not None:
            _INFO_CACHE.move_to_end(key)
        return value


def _cache_put(path, value):
    try:
        key = _file_sig(path)
    except OSError:
        return
    with _CACHE_LOCK:
        _INFO_CACHE[key] = value
        _INFO_CACHE.move_to_end(key)
        while len(_INFO_CACHE) > 32:
            _INFO_CACHE.popitem(last=False)


def resolve_reader(book_dir, meta):
    """Return (reader_kind, reader_file) for a book, supporting legacy book.pdf metadata."""
    book_dir = Path(book_dir)
    kind = meta.get("reader_kind") if meta else None
    rel = meta.get("reader_file") if meta else None
    if kind in ("mupdf", "djvu", "images") and rel:
        return kind, rel
    if (book_dir / "book.pdf").is_file():
        return "mupdf", "book.pdf"
    return None, None


def _require_reader(book_dir, meta):
    kind, rel = resolve_reader(book_dir, meta)
    if not kind or not rel:
        raise FileNotFoundError("Reader file not available")
    return kind, Path(book_dir) / rel


def _mupdf_filetype(path):
    return _MUPDF_FILETYPES.get(convert.extension(path.name))


def _open_mupdf(path, filetype=None, stream=None):
    ft = filetype or _mupdf_filetype(path)
    if stream is not None:
        doc = pymupdf.open(filetype=ft, stream=stream)
    else:
        doc = pymupdf.open(path, filetype=ft) if ft else pymupdf.open(path)
    try:
        if doc.needs_pass:
            raise ConversionError("This file is password protected")
        if doc.is_reflowable:
            doc.layout(width=LAYOUT_WIDTH, height=LAYOUT_HEIGHT, fontsize=LAYOUT_FONTSIZE)
        return doc
    except BaseException:
        doc.close()
        raise


def _open_unlocked(path):
    """Open a document without locking its file, unless it is too big to hold in memory."""
    if path.stat().st_size <= MAX_IN_MEMORY_BYTES:
        with path.open("rb") as handle:
            data = handle.read(MAX_IN_MEMORY_BYTES + 1)
        if len(data) <= MAX_IN_MEMORY_BYTES:
            return _open_mupdf(path, stream=data)
    return _open_mupdf(path)


@contextmanager
def _read_mupdf(path):
    """Yield the document at path, and keep it open for the next call. One document stays open."""
    global _OPEN_BOOK
    with MUPDF_LOCK:
        signature = _file_sig(path)
        if _OPEN_BOOK is None or signature != _OPEN_BOOK[0]:
            _close_open_book()
            _OPEN_BOOK = (signature, _open_unlocked(path))
        yield _OPEN_BOOK[1]


def _close_open_book():
    global _OPEN_BOOK
    if _OPEN_BOOK is not None:
        doc, _OPEN_BOOK = _OPEN_BOOK[1], None
        doc.close()


def release(path=None):
    """Let go of path (a book folder or file), or of every book, so it can be renamed or deleted.

    Closes the open document and stops running searches. Documents over MAX_IN_MEMORY_BYTES keep
    their file open, and Windows then refuses to rename or delete the book folder. Call this on
    the thread that calls book_info, render_page and page_words. Returns True if nothing in path
    is in use any more."""
    root = Path(path).resolve() if path is not None else None

    def held(file):
        return root is None or Path(file).is_relative_to(root)

    with MUPDF_LOCK:
        if _OPEN_BOOK is not None and held(_OPEN_BOOK[0][0]):
            _close_open_book()
    with _DJVU_LOCK:
        _drop_djvu_copies(held)
    deadline = time.monotonic() + 1.5
    while True:
        with _CACHE_LOCK:
            running = [event for event, file in _SEARCHES.items() if held(file)]
        for event in running:
            event.set()
        if not running or time.monotonic() > deadline:
            return not running
        time.sleep(0.02)


# ---------------------------------------------------------------------------
# Covers: page 0 of books that are not open
# ---------------------------------------------------------------------------

def _cover_key(target):
    st = target.stat()
    return [target.name, st.st_mtime_ns, st.st_size, COVER_WIDTH]


def _first_page(doc):
    """Page 0 without laying out the rest of an e-book, which can take many seconds."""
    try:
        return doc.load_page((0, 0))
    except Exception:
        return doc[0]  # an empty first chapter


def _save_cover(book_dir, target, page):
    """Save page 0 as COVER_NAME, plus a last line of JSON that ties it to the source.
    Returns (page width, page height, PNG data)."""
    rect = page.rect
    zoom = _render_scale(rect.width, rect.height, COVER_WIDTH)
    png = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False).tobytes("png")
    part = convert._part_path(Path(book_dir) / COVER_NAME)
    try:
        about = json.dumps({"key": _cover_key(target), "w": rect.width, "h": rect.height})
        part.write_bytes(png + b"\n" + about.encode())
        os.replace(part, Path(book_dir) / COVER_NAME)
    except OSError:  # only a cache: the book may be read-only or on its way out
        part.unlink(missing_ok=True)
    return rect.width, rect.height, png


def cached_cover(book_dir, target):
    try:
        path = Path(book_dir) / COVER_NAME
        if path.is_symlink() or path.stat().st_size > 16 * 1024 * 1024:
            return None
        png, _, about = path.read_bytes().rpartition(b"\n")
        data = json.loads(about)
        if data["key"] == _cover_key(target) and png.startswith(b"\x89PNG\r\n\x1a\n"):
            return float(data["w"]), float(data["h"]), png
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _render_cover(book_dir, target, width):
    """Page 0 at up to COVER_WIDTH, from the saved cover if it is current."""
    cover = cached_cover(book_dir, target)
    with MUPDF_LOCK:
        if cover is None:
            with _open_unlocked(target) as doc:
                cover = _save_cover(book_dir, target, _first_page(doc))
        page_w, page_h, png = cover
        wanted = page_w * _render_scale(page_w, page_h, width)
        if wanted >= int.from_bytes(png[16:20]) - 1:  # the PNG's own width
            return png
        with pymupdf.open("png", png) as image:
            zoom = wanted / image[0].rect.width
            return image[0].get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False).tobytes("png")


def _render_scale(page_w, page_h, width):
    w, h = max(page_w, 1), max(page_h, 1)
    return min(width / w, 6000 / h, math.sqrt(MAX_RENDER_PIXELS / (w * h)))


# ---------------------------------------------------------------------------
# DjVu helpers
# ---------------------------------------------------------------------------

def _run_djvu(args, cwd, timeout=60):
    code, out, err = convert.capture(args, cwd=cwd, timeout=timeout)
    if code != 0:
        raise ConversionError(err.decode("utf-8", "replace").strip() or f"{Path(args[0]).stem} failed")
    return out.decode("utf-8", "replace")


def _drop_djvu_copies(wanted=lambda file: True):
    """Delete the copies nobody is using. Call with _DJVU_LOCK held."""
    for key in [key for key, (_, users) in _DJVU_COPIES.items() if not users and wanted(key[0])]:
        shutil.rmtree(_DJVU_COPIES.pop(key)[0], ignore_errors=True)


@atexit.register
def _drop_all_djvu_copies():
    with _DJVU_LOCK:
        _drop_djvu_copies()


@contextmanager
def _djvu_file(path):
    """Yield (folder, file name) for running DjVuLibre in folder: its tools can't open non-ASCII
    paths. Such a book is staged once under an ASCII name, and only the last one is kept."""
    path = Path(path).resolve()
    if str(path).isascii():
        yield path.parent, path.name
        return
    key = _file_sig(path)
    with _DJVU_LOCK:
        entry = _DJVU_COPIES.get(key)
        if entry is None:
            _drop_djvu_copies()
            folder = Path(tempfile.mkdtemp(prefix="bf-djvu-"))
            try:
                _link_or_copy(path, folder / "input.djvu")
            except BaseException:
                shutil.rmtree(folder, ignore_errors=True)
                raise
            entry = _DJVU_COPIES[key] = [folder, 0]
        entry[1] += 1
    try:
        yield entry[0], "input.djvu"
    finally:
        with _DJVU_LOCK:
            entry[1] -= 1


def _link_or_copy(src, dst):
    try:
        if src.stat().st_mode & stat.S_IWRITE:  # clearing up a link must not touch a read-only book
            return os.link(src, dst)
    except OSError:
        pass  # another drive, or a file system without hard links
    shutil.copyfile(src, dst)


def _djvu_metadata(path):
    cached = _cache_get(path)
    if cached is not None:
        return cached

    djvused = convert.find_tool("djvused")
    djvudump = convert.find_tool("djvudump")
    if not djvused:
        raise ConversionError("DjVuLibre is not installed (run setup.py)")

    with _djvu_file(path) as (cwd, name):
        count_out = _run_djvu([djvused, "-e", "n", name], cwd).strip()
        if not count_out.isdecimal() or int(count_out) <= 0:
            raise ConversionError("Could not read DjVu page count")
        count = int(count_out)

        sizes = []
        try:
            size_out = _run_djvu([djvused, "-e", "select; size", name], cwd)
            for match in _DJVU_SIZE_RE.finditer(size_out):
                sizes.append([round(float(match.group(1)), 1), round(float(match.group(2)), 1)])
        except ConversionError:
            _check_cancel(None)

        if len(sizes) != count and djvudump:
            try:
                dump_out = _run_djvu([djvudump, name], cwd)
                parsed = [[round(float(m.group(1)), 1), round(float(m.group(2)), 1)]
                          for m in _DJVU_DUMP_RE.finditer(dump_out)]
                if len(parsed) == count:
                    sizes = parsed
            except ConversionError:
                _check_cancel(None)

        if len(sizes) != count:
            sizes = [[600.0, 800.0] for _ in range(count)]

        toc = []
        try:
            outline_out = _run_djvu([djvused, "-u", "-e", "print-outline", name], cwd, timeout=30)
            toc = _parse_djvu_outline(outline_out.lstrip("\ufeff"), count)
        except ConversionError:
            _check_cancel(None)

    info = {"sizes": sizes, "toc": toc}
    _cache_put(path, info)
    return info


def _parse_sexp(text):
    """Parse DjVu S-expressions into nested Python lists/strings/ints."""
    tokens = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
        elif ch in "()":
            tokens.append(ch)
            i += 1
        elif ch == '"':
            i += 1
            buf = []
            while i < n and text[i] != '"':
                if text[i] == "\\" and i + 1 < n:
                    i += 1
                    esc = text[i]
                    if esc in "01234567":
                        octal = esc
                        j = 1
                        while j < 3 and i + 1 < n and text[i + 1] in "01234567":
                            i += 1
                            octal += text[i]
                            j += 1
                        buf.append(chr(int(octal, 8)))
                    else:
                        buf.append({"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}.get(esc, esc))
                else:
                    buf.append(text[i])
                i += 1
            i += 1  # skip closing quote
            tokens.append("".join(buf))
        else:
            start = i
            while i < n and not text[i].isspace() and text[i] not in '()"':
                i += 1
            tokens.append(text[start:i])

    def parse_at(pos):
        tok = tokens[pos]
        if tok == "(":
            items = []
            pos += 1
            while pos < len(tokens) and tokens[pos] != ")":
                item, pos = parse_at(pos)
                items.append(item)
            return items, pos + 1
        return tok, pos + 1

    if not tokens:
        return None
    node, _ = parse_at(0)
    return node


def _parse_djvu_outline(text, page_count):
    if not text.strip():
        return []
    try:
        tree = _parse_sexp(text)
    except Exception:
        return []
    if not isinstance(tree, list) or not tree or tree[0] != "bookmarks":
        return []
    toc = []

    def walk(nodes, level):
        for entry in nodes:
            if not isinstance(entry, list) or len(entry) < 2:
                continue
            title = str(entry[0])
            target = str(entry[1])
            page = 1
            match = re.match(r"^#(\d+)$", target)
            if match:
                page = max(1, min(page_count, int(match.group(1))))
            toc.append([level, title, page])
            if len(entry) > 2:
                walk(entry[2:], level + 1)

    walk(tree[1:], 1)
    return toc


def _collect_djvu_lines(node, page_h, out):
    if not isinstance(node, list) or not node:
        return
    tag = node[0]
    if tag == "line" and len(node) >= 6:
        try:
            x0, y0, x1, y1 = float(node[1]), float(node[2]), float(node[3]), float(node[4])
        except ValueError:
            return
        text_parts = []
        for item in node[5:]:
            if isinstance(item, str):
                text_parts.append(item)
            elif isinstance(item, list):
                _extract_sexp_strings(item, text_parts)
        text = " ".join(p for p in text_parts if p).strip()
        if text:
            top = max(0.0, page_h - y1)
            out.append([round(x0, 1), round(top, 1), round(max(1.0, x1 - x0), 1),
                        round(max(1.0, y1 - y0), 1), text])
        return
    for child in node[1:]:
        if isinstance(child, list):
            _collect_djvu_lines(child, page_h, out)


def _extract_sexp_strings(node, out):
    if isinstance(node, str):
        out.append(node)
    elif isinstance(node, list):
        for child in node[5:] if (len(node) >= 6 and node[0] in ("word", "line", "para", "region", "page")) else node[1:]:
            _extract_sexp_strings(child, out)


def _djvu_page_lines(path, number, page_h):
    djvutxt = convert.find_tool("djvutxt")
    if not djvutxt:
        return []
    try:
        with _djvu_file(path) as (cwd, name):
            raw = _run_djvu([djvutxt, f"-page={number + 1}", "-detail=line", name], cwd)
        if not raw.strip():
            return []
        tree = _parse_sexp(raw)
        if not isinstance(tree, list):
            return []
        # Use page height from S-expression when available so coords match text layer exactly.
        if tree and tree[0] == "page" and len(tree) >= 5:
            try:
                page_h = float(tree[4])
            except ValueError:
                pass
        lines = []
        _collect_djvu_lines(tree, page_h, lines)
        return lines
    except Exception:
        return []


def _djvu_render_page(path, number, width, page_w, page_h):
    ddjvu = convert.find_tool("ddjvu")
    if not ddjvu:
        raise ConversionError("DjVuLibre is not installed (run setup.py)")
    scale = _render_scale(page_w, page_h, width)
    size = f"-size={max(1, int(page_w * scale))}x{max(1, int(page_h * scale))}"
    with tempfile.TemporaryDirectory(prefix="bf-djvu-", ignore_cleanup_errors=True) as work:
        with _djvu_file(path) as (folder, name):
            source, ppm = folder / name, Path(work) / "page.ppm"
            if str(source).isascii():
                cwd, args = work, [str(source), ppm.name]
            else:  # the temporary folder itself has a non-ASCII name: use relative names only
                ppm = folder / f"{uuid.uuid4().hex}.ppm"
                cwd, args = folder, [name, ppm.name]
            _run_djvu([ddjvu, "-format=ppm", f"-page={number + 1}", size, *args], cwd, timeout=120)
            data = ppm.read_bytes()
            ppm.unlink(missing_ok=True)
    with MUPDF_LOCK:
        return pymupdf.Pixmap(data).tobytes("png")


# ---------------------------------------------------------------------------
# Images / comics helpers
# ---------------------------------------------------------------------------

def _load_images_manifest(target):
    """Return {"sizes", "toc", "pages": [{"file": name, "page": number inside that file}, ...]}."""
    target = Path(target)
    manifest = target / "manifest.json" if target.is_dir() else target
    cached = _cache_get(manifest)
    if cached is not None:
        return cached
    if target.is_dir():
        pages, _ = convert.reader_pages(target)
        sizes = [[round(p["w"], 1), round(p["h"], 1)] for p in pages]
    else:
        with MUPDF_LOCK:
            sizes = convert.image_sizes(target)
        pages = [{"file": target.name, "page": number} for number in range(len(sizes))]
    info = {"sizes": sizes, "toc": [], "pages": pages}
    _cache_put(manifest, info)
    return info


def _write_reader_pages(book_dir, images, originals, on_progress=None, cancel_event=None):
    """Copy images into book_dir/reader_pages with a manifest.json. originals are the files that
    images came from: a WebP page is a decoded copy. Skips and counts pages that can't be read."""
    dest = Path(book_dir) / "reader_pages"
    staging = convert._part_path(dest)
    staging.mkdir()
    try:
        total = len(images)
        digits = max(4, len(str(total)))
        pages = []
        unreadable = 0
        for idx, image in enumerate(images, 1):
            _check_cancel(cancel_event)
            try:
                sizes = convert.image_sizes(image)
            except Exception:
                unreadable += 1
            else:
                name = f"{idx - unreadable:0{digits}d}{image.suffix.lower() or '.img'}"
                shutil.copyfile(image, staging / name)
                pages += [{"file": name, "w": w, "h": h, "page": number} for number, (w, h) in enumerate(sizes)]
            _emit(on_progress, percent=40 + int(56 * idx / total), stage="Indexing comic pages", done=idx, total=total)
        if not pages:
            raise ConversionError("No readable images found")
        original = not unreadable and list(images) == list(originals)
        (staging / "manifest.json").write_text(json.dumps({"pages": pages, "original": original}), encoding="utf-8")
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        os.replace(staging, dest)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    _emit(on_progress, percent=100, stage="Complete", done=len(pages), total=len(pages))
    result = {"reader_kind": "images", "reader_file": "reader_pages", "pages": len(pages)}
    if unreadable:
        result["warning"] = f"{unreadable} of {total} pages could not be read"
    return result


def _prepare_comic_dir(book_dir, src, on_progress=None, cancel_event=None):
    """Extract comic archive into book_dir/reader_pages with manifest.json."""
    with tempfile.TemporaryDirectory(prefix="c", ignore_cleanup_errors=True) as work:
        images = convert._collect_comic_images(
            src, Path(work) / "raw", on_progress=on_progress, cancel_event=cancel_event,
            start_pct=5, end_pct=35)
        if any(convert._is_webp(img) for img in images):
            _emit(on_progress, percent=38, stage="Decoding WebP pages", done=0, total=len(images))
        decoded = convert._decode_webp(images, work, cancel_event=cancel_event)
        return _write_reader_pages(book_dir, decoded, images, on_progress, cancel_event)


def _prepare_single_image(book_dir, src, source_filename, on_progress=None, cancel_event=None):
    if convert._is_webp(src):
        with tempfile.TemporaryDirectory(prefix="c", ignore_cleanup_errors=True) as work:
            _emit(on_progress, percent=20, stage="Decoding WebP image")
            decoded = convert._decode_webp([src], work, cancel_event=cancel_event)
            return _write_reader_pages(book_dir, decoded, [src], on_progress, cancel_event)
    try:
        pages = len(convert.image_sizes(src))
    except Exception:
        raise ConversionError("Image could not be read")
    _emit(on_progress, percent=100, stage="Complete", done=pages, total=pages)
    return {"reader_kind": "images", "reader_file": source_filename, "pages": pages}


def _mupdf_result(book_dir, name, filetype=None, on_progress=None):
    """Check that MuPDF can show book_dir/name, save its cover and describe it. None if it is empty."""
    target = Path(book_dir) / name
    with _open_mupdf(target, filetype=filetype) as doc:
        pages = doc.page_count
        if pages <= 0:
            return None
        try:
            _save_cover(book_dir, target, _first_page(doc))
        except Exception:
            pass  # a first page that can't be drawn doesn't stop anyone reading the others
    _emit(on_progress, percent=100, stage="Complete", done=pages, total=pages)
    return {"reader_kind": "mupdf", "reader_file": name, "pages": pages}


def _to_reader_epub(book_dir, src, on_progress=None, cancel_event=None):
    convert._to_epub(src, Path(book_dir) / "reader.epub", on_progress=on_progress, cancel_event=cancel_event)
    return _mupdf_result(book_dir, "reader.epub", "epub", on_progress)


def _to_reader_pdf(book_dir, src, on_progress=None, cancel_event=None):
    convert._to_pdf(src, Path(book_dir) / "reader.pdf", on_progress=on_progress, cancel_event=cancel_event)
    return _mupdf_result(book_dir, "reader.pdf", "pdf", on_progress)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def prepare(book_dir, source_filename, on_progress=None, cancel_event=None):
    """Prepare a book for instant reading. Returns {reader_kind, reader_file, pages}, plus
    "warning" if part of the book could not be read."""
    book_dir = Path(book_dir).resolve()
    src = book_dir / source_filename
    if convert._check_supported(src) in convert.DJVU_EXTS:
        # Only runs DjVuLibre, and leaves the page list cached for the reader in this process.
        return _prepare(book_dir, source_filename, on_progress=on_progress, cancel_event=cancel_event)
    return convert._run_job("reader._prepare", book_dir, book_dir, source_filename,
                            on_progress=on_progress, cancel_event=cancel_event)


def _prepare(book_dir, source_filename, on_progress=None, cancel_event=None):
    """prepare(), in the worker process."""
    book_dir = Path(book_dir)
    src = book_dir / source_filename
    ext = convert._check_supported(src)
    job = {"on_progress": on_progress, "cancel_event": cancel_event}
    _check_cancel(cancel_event)
    convert._check_zip_size(src)

    # 1. Direct MuPDF formats (instant, zero conversion!)
    if ext in DIRECT_MUPDF_EXTS:
        _emit(on_progress, percent=25, stage="Opening book")
        try:
            result = _mupdf_result(book_dir, source_filename, on_progress=on_progress)
            if result:
                return result
        except ConversionError:
            raise
        except Exception:
            if ext == "pdf":
                raise ConversionError("Could not open PDF file")
        # Non-PDF MuPDF failure: fall back to fast EPUB.
        return _to_reader_epub(book_dir, src, **job)

    # 2. MOBI / AZW / PRC: try direct MuPDF, detecting empty KF8 stubs.
    if ext in MOBI_TRY_DIRECT_EXTS:
        _emit(on_progress, percent=20, stage="Opening book")
        try:
            with _open_mupdf(src) as doc:
                pages = doc.page_count
                usable = pages > 1 or (pages == 1 and any(p.get_text().strip() for p in doc))
            if usable:
                return _mupdf_result(book_dir, source_filename, on_progress=on_progress)
        except ConversionError:
            raise
        except Exception:
            pass
        return _to_reader_epub(book_dir, src, **job)

    # 3. AZW4 (Print Replica): extract embedded PDF directly if present.
    if ext == "azw4":
        try:
            with convert._part_file(book_dir / "reader.pdf") as partial:
                found = convert._extract_azw4_pdf(src, partial, **job)
                if not found or not convert._verify_pdf(partial):
                    raise ConversionError("No embedded PDF")
            return _mupdf_result(book_dir, "reader.pdf", on_progress=on_progress)
        except Exception:
            _check_cancel(cancel_event)
        return _to_reader_epub(book_dir, src, **job)

    # 4. DjVu: read directly via DjVuLibre tools (instant, no PDF conversion!).
    if ext in convert.DJVU_EXTS:
        _emit(on_progress, percent=30, stage="Indexing DjVu pages")
        info = _djvu_metadata(src)
        pages = len(info["sizes"])
        _emit(on_progress, percent=100, stage="Complete", done=pages, total=pages)
        return {"reader_kind": "djvu", "reader_file": source_filename, "pages": pages}

    # 5. Comics: extract into reader_pages/ with manifest.json (fallback to PDF if no 7z).
    if ext in convert.COMIC_EXTS:
        if convert._needs_7zip(src, ext):
            return _to_reader_pdf(book_dir, src, **job)
        return _prepare_comic_dir(book_dir, src, **job)

    # 6. Single images.
    if ext in convert.IMAGE_EXTS:
        return _prepare_single_image(book_dir, src, source_filename, **job)

    # 7. Plain .zip archives.
    if ext == "zip":
        kind, name = convert.zip_contents(src)
        if kind == "epub":
            try:
                with convert._part_file(book_dir / "reader.epub") as partial:
                    convert._copy_with_progress(src, partial, cancel_event=cancel_event)
                    convert._verify_epub(partial)
                return _mupdf_result(book_dir, "reader.epub", on_progress=on_progress)
            except Exception:
                _check_cancel(cancel_event)
        elif kind == "book":
            inner = book_dir / f"reader_source.{convert.extension(name)}"
            with convert._part_file(inner) as partial:
                convert.extract_zipped_book(src, name, partial, cancel_event)
            result = {}
            try:
                result = _prepare(book_dir, inner.name, **job)
                return result
            finally:
                if result.get("reader_file") != inner.name:
                    convert._remove(inner)
        elif kind == "images":
            return _prepare_comic_dir(book_dir, src, **job)
        return _to_reader_epub(book_dir, src, **job)

    # 8. OPF sidecar check + all remaining Calibre formats -> fast reader.epub.
    if ext == "opf":
        convert._check_opf(src)
    return _to_reader_epub(book_dir, src, **job)


def startup():
    """Accept work again after shutdown(). Shared with convert.startup()."""
    convert.startup()


def shutdown():
    """Stop searches, page rendering and DjVu tools. Shared with convert.shutdown()."""
    convert.shutdown()
    _drop_all_djvu_copies()


def page_count(book_dir, meta):
    kind, target = _require_reader(book_dir, meta)
    if kind == "mupdf":
        with MUPDF_LOCK, _open_unlocked(target) as doc:
            return doc.page_count
    if kind == "djvu":
        return len(_djvu_metadata(target)["sizes"])
    if kind == "images":
        return len(_load_images_manifest(target)["sizes"])
    return 0


def book_info(book_dir, meta):
    """Return {"sizes": [[w, h], ...], "toc": [[level, title, page], ...]}."""
    kind, target = _require_reader(book_dir, meta)
    if kind == "mupdf":
        with _read_mupdf(target) as doc:
            info = _cache_get(target)
            if info is not None:
                return info
            if doc.is_reflowable and len(doc):
                rect = doc[0].rect
                sizes = [[round(rect.width, 1), round(rect.height, 1)]] * len(doc)
            else:
                sizes = []
                for page in doc:
                    _check_cancel(None)
                    rect = page.rect
                    sizes.append([round(rect.width, 1), round(rect.height, 1)])
            info = {
                "sizes": sizes,
                "toc": [[level, title, page] for level, title, page in doc.get_toc()],
            }
            _cache_put(target, info)
            return info
    if kind == "djvu":
        info = _djvu_metadata(target)
        return {"sizes": info["sizes"], "toc": info["toc"]}
    if kind == "images":
        info = _load_images_manifest(target)
        return {"sizes": info["sizes"], "toc": []}
    raise FileNotFoundError("Unknown reader kind")


def _is_open(target):
    with MUPDF_LOCK:
        return _OPEN_BOOK is not None and _OPEN_BOOK[0] == _file_sig(target)


def render_page(book_dir, meta, number, width):
    """Render 0-indexed page as PNG bytes scaled to approximately width pixels."""
    if number < 0:
        raise IndexError(number)
    kind, target = _require_reader(book_dir, meta)
    if kind == "mupdf":
        if number == 0 and width <= COVER_WIDTH and not _is_open(target):
            return _render_cover(book_dir, target, width)
        with _read_mupdf(target) as doc:
            page = doc[number]
            rect = page.rect
            zoom = _render_scale(rect.width, rect.height, width)
            return convert.encode_page(page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False))
    if kind == "djvu":
        info = _djvu_metadata(target)
        if number >= len(info["sizes"]):
            raise IndexError(number)
        page_w, page_h = info["sizes"][number]
        return _djvu_render_page(target, number, width, page_w, page_h)
    if kind == "images":
        info = _load_images_manifest(target)
        pages = info["pages"]
        if number >= len(pages):
            raise IndexError(number)
        img_path = (target / pages[number]["file"]) if target.is_dir() else target
        with MUPDF_LOCK, pymupdf.open(img_path) as doc:
            page = doc[pages[number]["page"]]
            rect = page.rect
            zoom = min(1.0, _render_scale(rect.width, rect.height, width))
            return convert.encode_page(page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False))
    raise FileNotFoundError("Unknown reader kind")


def page_words(book_dir, meta, number):
    """Word boxes for the selectable text layer, grouped by line."""
    if number < 0:
        raise IndexError(number)
    kind, target = _require_reader(book_dir, meta)
    if kind == "mupdf":
        with _read_mupdf(target) as doc:
            page = doc[number]
            lines = {}
            rotation = page.rotation_matrix
            for x0, y0, x1, y1, word, block, line, _ in page.get_text("words"):
                box = pymupdf.Rect(x0, y0, x1, y1) * rotation
                entry = lines.setdefault((block, line), [box, []])
                entry[0] |= box
                entry[1].append(word)
            return [[round(b.x0, 1), round(b.y0, 1), round(b.width, 1), round(b.height, 1), " ".join(w)]
                    for b, w in lines.values()]
    if kind == "djvu":
        info = _djvu_metadata(target)
        if number >= len(info["sizes"]):
            raise IndexError(number)
        _, page_h = info["sizes"][number]
        return _djvu_page_lines(target, number, page_h)
    return []


def _snippets(page, rects):
    """The text around each hit. The same as page.get_textbox(), which reparses the page every time."""
    chars = [(pymupdf.Rect(char["bbox"]), char["c"], number)
             for number, line in enumerate(line for block in page.get_text(
                 "rawdict", flags=pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES)["blocks"]
                                           for line in block.get("lines", ()))
             for span in line["spans"] for char in span["chars"]]
    for rect in rects:
        area = rect + (-90, -1, 90, 1)
        text, last = [], None
        for box, char, line in chars:
            if box.x0 < area.x1 and box.x1 > area.x0 and box.y0 < area.y1 and box.y1 > area.y0:
                if last not in (None, line):
                    text.append(" ")
                text.append(char)
                last = line
        yield "".join(text).strip()


def _search_mupdf(path, needle, limit, on_progress=None):
    """search() for MuPDF documents, in a worker process with a document of its own."""
    hits = []
    with _open_unlocked(Path(path)) as doc:
        for page in doc:
            rects = page.search_for(needle)[:limit - len(hits)]
            for rect, snippet in zip(rects, _snippets(page, rects) if rects else ()):
                box = rect * page.rotation_matrix
                hits.append({
                    "page": page.number,
                    "rect": [box.x0, box.y0, box.width, box.height],
                    "text": snippet,
                })
                if len(hits) >= limit:
                    return hits
    return hits


def search(book_dir, meta, needle, limit=300):
    """Search for needle across all pages. Returns list of {page, rect, text}.

    Safe on any thread. Never uses the open document or holds MUPDF_LOCK, so pages keep loading."""
    if not needle:
        return []
    kind, target = _require_reader(book_dir, meta)
    if kind == "mupdf":
        target = target.resolve(strict=True)
        cancel = threading.Event()
        with _CACHE_LOCK:
            _SEARCHES[cancel] = target
        try:
            while not _SEARCH_SLOTS.acquire(timeout=0.1):
                _check_cancel(cancel)
            try:
                return convert._run_in_worker("reader._search_mupdf", target, needle, limit, cancel_event=cancel)
            finally:
                _SEARCH_SLOTS.release()
        except ConversionError:
            if cancel.is_set():
                raise FileNotFoundError("The book was closed")  # by release()
            raise
        finally:
            with _CACHE_LOCK:
                del _SEARCHES[cancel]
    if kind == "djvu":
        return _search_djvu(target, needle, limit)
    return []


def _search_djvu(target, needle, limit):
    djvutxt = convert.find_tool("djvutxt")
    if not djvutxt:
        return []
    info = _djvu_metadata(target)
    needle_low = needle.lower()
    hits = []
    try:
        with _djvu_file(target) as (cwd, name):
            raw = _run_djvu([djvutxt, name], cwd, timeout=120)
    except Exception:
        _check_cancel(None)
        return []
    for idx, page_text in enumerate(raw.split("\x0c")):
        if needle_low not in page_text.lower() or idx >= len(info["sizes"]):
            continue
        _check_cancel(None)
        page_w, page_h = info["sizes"][idx]
        found = [{"page": idx, "rect": [x, y, w, h], "text": text[:200]}
                 for x, y, w, h, text in _djvu_page_lines(target, idx, page_h) if needle_low in text.lower()]
        if not found:
            found = [{"page": idx, "rect": [0.0, 0.0, page_w, min(40.0, page_h)], "text": line.strip()[:200]}
                     for line in page_text.splitlines() if needle_low in line.lower()]
        hits += found
        if len(hits) >= limit:
            return hits[:limit]
    return hits
