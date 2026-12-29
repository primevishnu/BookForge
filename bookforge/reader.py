"""Unified fast reading layer for MuPDF, DjVu, and comic/image books."""
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import zipfile
from contextlib import contextmanager
from pathlib import Path

import pymupdf

from . import convert
from .convert import MUPDF_LOCK, ConversionError

with MUPDF_LOCK:
    pymupdf.TOOLS.mupdf_display_errors(False)

LAYOUT_WIDTH = 420
LAYOUT_HEIGHT = 595
LAYOUT_FONTSIZE = 11
MAX_CACHED_DOCUMENT_BYTES = 64 * 1024 * 1024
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
_INFO_CACHE = {}  # (path_str, mtime_ns, size) -> {"sizes": ..., "toc": ...}
_OPEN_BOOK = None  # The active book's (file signature, MuPDF document), guarded by MUPDF_LOCK.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DJVU_SIZE_RE = re.compile(r"width=(\d+)\s+height=(\d+)")
_DJVU_DUMP_RE = re.compile(r"INFO\s+\[\d+\]\s+DjVu\s+(\d+)x(\d+)")


def _emit(on_progress, **info):
    if on_progress is not None:
        on_progress(info)


def _check_cancel(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise ConversionError("Cancelled")


def _file_sig(path):
    st = path.stat()
    return (str(path.resolve()), st.st_mtime_ns, st.st_size)


def _cache_get(path):
    try:
        key = _file_sig(path)
    except OSError:
        return None
    with _CACHE_LOCK:
        return _INFO_CACHE.get(key)


def _cache_put(path, value):
    try:
        key = _file_sig(path)
    except OSError:
        return
    with _CACHE_LOCK:
        if len(_INFO_CACHE) > 64:
            _INFO_CACHE.clear()
        _INFO_CACHE[key] = value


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


@contextmanager
def _read_mupdf(path, *, keep_open=False):
    global _OPEN_BOOK
    with MUPDF_LOCK:
        signature = _file_sig(path)
        if _OPEN_BOOK is not None and signature == _OPEN_BOOK[0]:
            yield _OPEN_BOOK[1]
            return
        if keep_open:
            if _OPEN_BOOK is not None:
                _OPEN_BOOK[1].close()
                _OPEN_BOOK = None
            if signature[2] <= MAX_CACHED_DOCUMENT_BYTES:
                # Opening from memory lets Windows rename or delete books while the reader is open.
                with path.open("rb") as handle:
                    data = handle.read(MAX_CACHED_DOCUMENT_BYTES + 1)
                if len(data) <= MAX_CACHED_DOCUMENT_BYTES:
                    doc = _open_mupdf(path, stream=data)
                    _OPEN_BOOK = (signature, doc)
                    yield doc
                    return
        with _open_mupdf(path) as doc:
            yield doc


def _render_scale(page_w, page_h, width):
    w, h = max(page_w, 1), max(page_h, 1)
    return min(width / w, 6000 / h, math.sqrt(MAX_RENDER_PIXELS / (w * h)))


# ---------------------------------------------------------------------------
# DjVu helpers
# ---------------------------------------------------------------------------

def _run_djvu(args, cwd=None, timeout=60, binary=False):
    res = subprocess.run(
        args, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
        text=not binary, encoding=None if binary else "utf-8",
        errors=None if binary else "replace", timeout=timeout,
        creationflags=_NO_WINDOW)
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", "replace") if binary else (res.stderr or "")
        raise ConversionError(err.strip() or f"{Path(args[0]).stem} failed")
    return res.stdout


def _djvu_cmd_target(path):
    """Return (cwd, filename) so DjVuLibre tools handle paths safely on Windows."""
    path = Path(path).resolve()
    if str(path).isascii():
        return str(path.parent), path.name
    return None, None


def _djvu_metadata(path):
    cached = _cache_get(path)
    if cached is not None:
        return cached

    djvused = convert.find_tool("djvused")
    djvudump = convert.find_tool("djvudump")
    if not djvused:
        raise ConversionError("DjVuLibre is not installed (run setup.py)")

    cwd, name = _djvu_cmd_target(path)
    temp_ctx = None
    try:
        if cwd is None:
            temp_ctx = tempfile.TemporaryDirectory(prefix="bf-djvu-", ignore_cleanup_errors=True)
            cwd, name = temp_ctx.name, "input.djvu"
            shutil.copyfile(path, Path(cwd) / name)

        count_out = _run_djvu([djvused, "-e", "n", name], cwd=cwd, timeout=60).strip()
        if not count_out.isdecimal() or int(count_out) <= 0:
            raise ConversionError("Could not read DjVu page count")
        count = int(count_out)

        sizes = []
        try:
            size_out = _run_djvu([djvused, "-e", "select; size", name], cwd=cwd, timeout=60)
            for match in _DJVU_SIZE_RE.finditer(size_out):
                sizes.append([round(float(match.group(1)), 1), round(float(match.group(2)), 1)])
        except ConversionError:
            pass

        if len(sizes) != count and djvudump:
            try:
                dump_out = _run_djvu([djvudump, name], cwd=cwd, timeout=60)
                parsed = [[round(float(m.group(1)), 1), round(float(m.group(2)), 1)]
                          for m in _DJVU_DUMP_RE.finditer(dump_out)]
                if len(parsed) == count:
                    sizes = parsed
            except ConversionError:
                pass

        if len(sizes) != count:
            sizes = [[600.0, 800.0] for _ in range(count)]

        toc = []
        try:
            outline_out = _run_djvu([djvused, "-u", "-e", "print-outline", name], cwd=cwd, timeout=30)
            toc = _parse_djvu_outline(outline_out.lstrip("\ufeff"), count)
        except ConversionError:
            pass

        info = {"sizes": sizes, "toc": toc}
        _cache_put(path, info)
        return info
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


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
    cwd, name = _djvu_cmd_target(path)
    temp_ctx = None
    try:
        if cwd is None:
            temp_ctx = tempfile.TemporaryDirectory(prefix="bf-djvu-", ignore_cleanup_errors=True)
            cwd, name = temp_ctx.name, "input.djvu"
            shutil.copyfile(path, Path(cwd) / name)
        raw = _run_djvu([djvutxt, f"-page={number + 1}", "-detail=line", name], cwd=cwd, timeout=60)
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
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


def _djvu_render_page(path, number, width, page_w, page_h):
    ddjvu = convert.find_tool("ddjvu")
    if not ddjvu:
        raise ConversionError("DjVuLibre is not installed (run setup.py)")
    scale = _render_scale(page_w, page_h, width)
    width = max(1, int(page_w * scale))
    est_h = max(1, int(page_h * scale))
    with tempfile.TemporaryDirectory(prefix="bf-djvu-", ignore_cleanup_errors=True) as work:
        cwd, name = _djvu_cmd_target(path)
        if cwd is None:
            staged = Path(work) / "input.djvu"
            shutil.copyfile(path, staged)
            src_arg = str(staged)
        else:
            src_arg = str(Path(cwd) / name)
        ppm = Path(work) / "page.ppm"
        _run_djvu([ddjvu, "-format=ppm", f"-page={number + 1}", f"-size={width}x{est_h}", src_arg, str(ppm)],
                  cwd=work, timeout=120, binary=True)
        with MUPDF_LOCK:
            pix = pymupdf.Pixmap(str(ppm))
            try:
                return pix.tobytes("png")
            finally:
                pix = None


# ---------------------------------------------------------------------------
# Images / comics helpers
# ---------------------------------------------------------------------------

def _load_images_manifest(target):
    """Return list of {"file": Path, "w": float, "h": float}."""
    target = Path(target)
    if target.is_dir():
        manifest = target / "manifest.json"
        cached = _cache_get(manifest)
        if cached is not None:
            return cached
        data = json.loads(manifest.read_text("utf-8"))
        pages = [{"file": e["file"], "w": float(e["w"]), "h": float(e["h"])} for e in data["pages"]]
        info = {"sizes": [[round(p["w"], 1), round(p["h"], 1)] for p in pages], "toc": [], "pages": pages}
        _cache_put(manifest, info)
        return info
    # Single image file
    cached = _cache_get(target)
    if cached is not None:
        return cached
    with MUPDF_LOCK:
        with pymupdf.open(target) as img:
            rect = img[0].rect
            w, h = round(rect.width, 1), round(rect.height, 1)
    info = {"sizes": [[w, h]], "toc": [], "pages": [{"file": target.name, "w": w, "h": h}]}
    _cache_put(target, info)
    return info


def _prepare_comic_dir(book_dir, src, on_progress=None, cancel_event=None):
    """Extract comic archive into book_dir/reader_pages with manifest.json."""
    dest = Path(book_dir) / "reader_pages"
    staging = Path(book_dir) / "reader_pages.tmp"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="bf-comic-", ignore_cleanup_errors=True) as work:
            raw_dir = Path(work) / "raw"
            images = convert._collect_comic_images(
                src, raw_dir, on_progress=on_progress, cancel_event=cancel_event,
                start_pct=5, end_pct=35)
            if not images:
                raise ConversionError("No readable images found")
            if any(convert._is_webp(img) for img in images):
                _emit(on_progress, percent=38, stage="Decoding WebP pages", done=0, total=len(images))
            decoded = convert._decode_webp(images, work, cancel_event=cancel_event)
            total = len(decoded)
            digits = max(4, len(str(total)))
            pages = []
            for idx, img_path in enumerate(decoded, 1):
                _check_cancel(cancel_event)
                try:
                    with MUPDF_LOCK:
                        with pymupdf.open(img_path) as doc:
                            if not doc.page_count:
                                continue
                            rect = doc[0].rect
                            w, h = round(float(rect.width), 1), round(float(rect.height), 1)
                except Exception:
                    continue
                suffix = img_path.suffix.lower() or ".img"
                rel_name = f"{len(pages) + 1:0{digits}d}{suffix}"
                shutil.copyfile(img_path, staging / rel_name)
                pages.append({"file": rel_name, "w": w, "h": h})
                pct = 40 + int(56 * idx / total)
                _emit(on_progress, percent=pct, stage="Indexing comic pages", done=idx, total=total)
            if not pages:
                raise ConversionError("No readable images found")
            (staging / "manifest.json").write_text(json.dumps({"pages": pages}), encoding="utf-8")
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        os.replace(staging, dest)
        _emit(on_progress, percent=100, stage="Complete", done=len(pages), total=len(pages))
        return {"reader_kind": "images", "reader_file": "reader_pages", "pages": len(pages)}
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _prepare_single_image(book_dir, src, source_filename, on_progress=None, cancel_event=None):
    _check_cancel(cancel_event)
    if convert._is_webp(src):
        dest = Path(book_dir) / "reader_pages"
        staging = Path(book_dir) / "reader_pages.tmp"
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        try:
            with tempfile.TemporaryDirectory(prefix="bf-webp-", ignore_cleanup_errors=True) as work:
                _emit(on_progress, percent=20, stage="Decoding WebP image")
                decoded = convert._decode_webp([src], work, cancel_event=cancel_event)
                out_img = staging / "0.png"
                shutil.copyfile(decoded[0], out_img)
            with MUPDF_LOCK:
                with pymupdf.open(out_img) as doc:
                    rect = doc[0].rect
                    w, h = round(float(rect.width), 1), round(float(rect.height), 1)
            (staging / "manifest.json").write_text(
                json.dumps({"pages": [{"file": "0.png", "w": w, "h": h}]}), encoding="utf-8")
            if dest.exists():
                shutil.rmtree(dest, ignore_errors=True)
            os.replace(staging, dest)
            _emit(on_progress, percent=100, stage="Complete", done=1, total=1)
            return {"reader_kind": "images", "reader_file": "reader_pages", "pages": 1}
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    with MUPDF_LOCK:
        with pymupdf.open(src) as doc:
            if not doc.page_count:
                raise ConversionError("Image could not be read")
    _emit(on_progress, percent=100, stage="Complete", done=1, total=1)
    return {"reader_kind": "images", "reader_file": source_filename, "pages": 1}


def _to_reader_epub(book_dir, src, on_progress=None, cancel_event=None):
    out = Path(book_dir) / "reader.epub"
    convert.to_epub(src, out, on_progress=on_progress, cancel_event=cancel_event)
    with MUPDF_LOCK:
        with _open_mupdf(out, filetype="epub") as doc:
            pages = doc.page_count
    if pages <= 0:
        raise ConversionError("Conversion produced an empty EPUB")
    return {"reader_kind": "mupdf", "reader_file": "reader.epub", "pages": pages}


def _to_reader_pdf(book_dir, src, on_progress=None, cancel_event=None):
    out = Path(book_dir) / "reader.pdf"
    convert.to_pdf(src, out, on_progress=on_progress, cancel_event=cancel_event)
    with MUPDF_LOCK:
        with _open_mupdf(out, filetype="pdf") as doc:
            pages = doc.page_count
    if pages <= 0:
        raise ConversionError("Conversion produced an empty PDF")
    return {"reader_kind": "mupdf", "reader_file": "reader.pdf", "pages": pages}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def prepare(book_dir, source_filename, on_progress=None, cancel_event=None):
    """Prepare a book for instant reading. Returns {reader_kind, reader_file, pages}."""
    book_dir = Path(book_dir).resolve()
    src = book_dir / source_filename
    ext = convert.extension(source_filename)

    if ext in convert.UNSUPPORTED:
        raise ConversionError(convert.UNSUPPORTED[ext])
    if ext not in convert.ALL_EXTS:
        raise ConversionError(f"Unsupported file type: .{ext or '(none)'}")
    convert._check_kindle_magic(src, ext)
    _check_cancel(cancel_event)

    # 1. Direct MuPDF formats (instant, zero conversion!)
    if ext in DIRECT_MUPDF_EXTS:
        ft = _MUPDF_FILETYPES.get(ext)
        _emit(on_progress, percent=25, stage="Opening book")
        try:
            with MUPDF_LOCK:
                with _open_mupdf(src, filetype=ft) as doc:
                    pages = doc.page_count
            if pages > 0:
                _emit(on_progress, percent=100, stage="Complete", done=pages, total=pages)
                return {"reader_kind": "mupdf", "reader_file": source_filename, "pages": pages}
        except ConversionError:
            raise
        except Exception:
            if ext == "pdf":
                raise ConversionError("Could not open PDF file")
        # Non-PDF MuPDF failure: fall back to fast EPUB.
        return _to_reader_epub(book_dir, src, on_progress=on_progress, cancel_event=cancel_event)

    # 2. MOBI / AZW / PRC: try direct MuPDF, detecting empty KF8 stubs.
    if ext in MOBI_TRY_DIRECT_EXTS:
        _emit(on_progress, percent=20, stage="Opening book")
        try:
            with MUPDF_LOCK:
                with _open_mupdf(src, filetype="mobi") as doc:
                    pages = doc.page_count
                    is_stub = pages == 1 and not any(p.get_text().strip() for p in doc)
            if pages > 0 and not is_stub:
                _emit(on_progress, percent=100, stage="Complete", done=pages, total=pages)
                return {"reader_kind": "mupdf", "reader_file": source_filename, "pages": pages}
        except ConversionError:
            raise
        except Exception:
            pass
        return _to_reader_epub(book_dir, src, on_progress=on_progress, cancel_event=cancel_event)

    # 3. AZW4 (Print Replica): extract embedded PDF directly if present.
    if ext == "azw4":
        out_pdf = book_dir / "reader.pdf"
        partial = out_pdf.with_name(out_pdf.name + ".part")
        try:
            if convert._extract_azw4_pdf(src, partial, on_progress=on_progress):
                pages = convert._verify_pdf(partial)
                os.replace(partial, out_pdf)
                _emit(on_progress, percent=100, stage="Complete", done=pages, total=pages)
                return {"reader_kind": "mupdf", "reader_file": "reader.pdf", "pages": pages}
        except Exception:
            partial.unlink(missing_ok=True)
        return _to_reader_epub(book_dir, src, on_progress=on_progress, cancel_event=cancel_event)

    # 4. DjVu: read directly via DjVuLibre tools (instant, no PDF conversion!).
    if ext in convert.DJVU_EXTS:
        _emit(on_progress, percent=30, stage="Indexing DjVu pages")
        info = _djvu_metadata(src)
        pages = len(info["sizes"])
        _emit(on_progress, percent=100, stage="Complete", done=pages, total=pages)
        return {"reader_kind": "djvu", "reader_file": source_filename, "pages": pages}

    # 5. Comics: extract into reader_pages/ with manifest.json (fallback to PDF if no 7z).
    if ext in convert.COMIC_EXTS:
        if (ext in {"cbr", "cb7"} and not convert.find_tool("7z")
                and not zipfile.is_zipfile(src) and not convert.tarfile.is_tarfile(src)):
            return _to_reader_pdf(book_dir, src, on_progress=on_progress, cancel_event=cancel_event)
        return _prepare_comic_dir(book_dir, src, on_progress=on_progress, cancel_event=cancel_event)

    # 6. Single images.
    if ext in convert.IMAGE_EXTS:
        return _prepare_single_image(book_dir, src, source_filename,
                                     on_progress=on_progress, cancel_event=cancel_event)

    # 7. Plain .zip archives.
    if ext == "zip":
        if not zipfile.is_zipfile(src):
            raise ConversionError("Not a valid zip file")
        with zipfile.ZipFile(src) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
            if "mimetype" in names and "META-INF/container.xml" in names:
                try:
                    with MUPDF_LOCK:
                        with _open_mupdf(src, filetype="epub") as doc:
                            pages = doc.page_count
                    if pages > 0:
                        reader_epub = book_dir / "reader.epub"
                        shutil.copyfile(src, reader_epub)
                        _emit(on_progress, percent=100, stage="Complete", done=pages, total=pages)
                        return {"reader_kind": "mupdf", "reader_file": "reader.epub", "pages": pages}
                except Exception:
                    pass
                return _to_reader_epub(book_dir, src, on_progress=on_progress, cancel_event=cancel_event)
            exts = [convert.extension(n) for n in names]
            if "opf" in exts:
                return _to_reader_epub(book_dir, src, on_progress=on_progress, cancel_event=cancel_event)
            books = [n for n in names
                     if convert.extension(n) in convert.ALL_EXTS - convert.IMAGE_EXTS - {"zip", "html", "htm", "txt", "md"}]
            if len(books) == 1:
                inner_ext = convert.extension(books[0])
                inner_name = f"reader_source.{inner_ext}"
                inner_path = book_dir / inner_name
                with z.open(books[0]) as source, open(inner_path, "wb") as target:
                    shutil.copyfileobj(source, target)
                return prepare(book_dir, inner_name, on_progress=on_progress, cancel_event=cancel_event)
            if exts and sum(e in convert.IMAGE_EXTS for e in exts) > len(exts) / 2:
                return _prepare_comic_dir(book_dir, src, on_progress=on_progress, cancel_event=cancel_event)
        return _to_reader_epub(book_dir, src, on_progress=on_progress, cancel_event=cancel_event)

    # 8. OPF sidecar check + all remaining Calibre formats -> fast reader.epub.
    if ext == "opf":
        convert._check_opf(src)
    return _to_reader_epub(book_dir, src, on_progress=on_progress, cancel_event=cancel_event)


def page_count(book_dir, meta):
    kind, target = _require_reader(book_dir, meta)
    if kind == "mupdf":
        with MUPDF_LOCK, _open_mupdf(target) as doc:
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
        with _read_mupdf(target, keep_open=True) as doc:
            info = _cache_get(target)
            if info is not None:
                return info
            if doc.is_reflowable and len(doc):
                rect = doc[0].rect
                sizes = [[round(rect.width, 1), round(rect.height, 1)]] * len(doc)
            else:
                sizes = [[round(p.rect.width, 1), round(p.rect.height, 1)] for p in doc]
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


def render_page(book_dir, meta, number, width):
    """Render 0-indexed page as PNG bytes scaled to approximately width pixels."""
    if number < 0:
        raise IndexError(number)
    kind, target = _require_reader(book_dir, meta)
    if kind == "mupdf":
        with _read_mupdf(target) as doc:
            page = doc[number]
            rect = page.rect
            zoom = _render_scale(rect.width, rect.height, width)
            return page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False).tobytes("png")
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
            page = doc[0]
            rect = page.rect
            zoom = min(1.0, _render_scale(rect.width, rect.height, width))
            return page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False).tobytes("png")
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
            for x0, y0, x1, y1, word, block, line, _ in page.get_text("words"):
                box = pymupdf.Rect(x0, y0, x1, y1) * page.rotation_matrix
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


def search(book_dir, meta, needle, limit=300):
    """Search for needle across all pages. Returns list of {page, rect, text}."""
    if not needle:
        return []
    kind, target = _require_reader(book_dir, meta)
    hits = []
    if kind == "mupdf":
        with _read_mupdf(target) as doc:
            for page in doc:
                for rect in page.search_for(needle):
                    box = rect * page.rotation_matrix
                    snippet = page.get_textbox(rect + (-90, -1, 90, 1)).replace("\n", " ").strip()
                    hits.append({
                        "page": page.number,
                        "rect": [box.x0, box.y0, box.width, box.height],
                        "text": snippet,
                    })
                    if len(hits) >= limit:
                        return hits
        return hits
    if kind == "djvu":
        djvutxt = convert.find_tool("djvutxt")
        if not djvutxt:
            return []
        info = _djvu_metadata(target)
        needle_low = needle.lower()
        cwd, name = _djvu_cmd_target(target)
        temp_ctx = None
        try:
            if cwd is None:
                temp_ctx = tempfile.TemporaryDirectory(prefix="bf-djvu-", ignore_cleanup_errors=True)
                cwd, name = temp_ctx.name, "input.djvu"
                shutil.copyfile(target, Path(cwd) / name)
            raw = _run_djvu([djvutxt, name], cwd=cwd, timeout=120)
        except Exception:
            return []
        finally:
            if temp_ctx is not None:
                temp_ctx.cleanup()
        pages_text = raw.split("\x0c")
        for idx, page_text in enumerate(pages_text):
            if needle_low not in page_text.lower() or idx >= len(info["sizes"]):
                continue
            page_w, page_h = info["sizes"][idx]
            lines = _djvu_page_lines(target, idx, page_h)
            matched_line = False
            for x, y, w, h, line_text in lines:
                if needle_low in line_text.lower():
                    matched_line = True
                    hits.append({
                        "page": idx,
                        "rect": [x, y, w, h],
                        "text": line_text[:200],
                    })
                    if len(hits) >= limit:
                        return hits
            if not matched_line:
                for line in page_text.splitlines():
                    if needle_low in line.lower():
                        hits.append({
                            "page": idx,
                            "rect": [0.0, 0.0, page_w, min(40.0, page_h)],
                            "text": line.strip()[:200],
                        })
                        if len(hits) >= limit:
                            return hits
        return hits
    return []
