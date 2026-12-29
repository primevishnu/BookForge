"""Convert books, comics, documents, and images between formats."""
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import deque
from pathlib import Path
from urllib.parse import unquote

import pymupdf

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"

# MuPDF is not thread safe: every pymupdf call in this process goes through this lock.
MUPDF_LOCK = threading.RLock()
with MUPDF_LOCK:
    pymupdf.TOOLS.mupdf_display_errors(False)

CALIBRE_EXTS = {
    "epub", "kepub", "ibooks", "oebzip", "mobi", "azw", "azw3", "azw4", "kf8", "pobi",
    "prc", "pdb", "updb", "pml", "pmlz", "lit", "lrf", "fb2", "fbz", "rb", "snb", "tcr",
    "htmlz", "html", "htm", "xhtml", "xhtm", "shtml", "shtm", "chm", "rtf", "txt", "text",
    "txtz", "md", "markdown", "textile", "docx", "docm", "odt", "opf",
}
COMIC_EXTS = {"cbz", "cbr", "cb7", "cbt", "cbc"}
IMAGE_EXTS = {"png", "jpg", "jpeg", "jfif", "gif", "bmp", "tif", "tiff", "jpx", "jp2", "webp", "pnm", "pbm", "pgm", "ppm"}
MUPDF_EXTS = {"xps", "oxps", "svg"}
DJVU_EXTS = {"djvu", "djv"}
ALL_EXTS = CALIBRE_EXTS | COMIC_EXTS | IMAGE_EXTS | MUPDF_EXTS | DJVU_EXTS | {"pdf", "zip"}

# What MuPDF can still open by itself if Calibre is missing or fails.
MUPDF_FALLBACK = {"epub": "epub", "kepub": "epub", "ibooks": "epub", "mobi": "mobi", "azw": "mobi",
                  "prc": "mobi", "azw3": "mobi", "fb2": "fb2", "txt": "txt", "text": "txt",
                  "html": "html", "htm": "html", "xhtml": "xhtml"}

# Formats offered for on-demand export, in display order.
EXPORT_FORMATS = {
    "pdf":  {"label": "PDF",  "ext": "pdf",  "mime": "application/pdf", "desc": "Fixed-layout document"},
    "epub": {"label": "EPUB", "ext": "epub", "mime": "application/epub+zip", "desc": "Standard e-book"},
    "azw3": {"label": "AZW3", "ext": "azw3", "mime": "application/octet-stream", "desc": "Modern Kindle"},
    "mobi": {"label": "MOBI", "ext": "mobi", "mime": "application/x-mobipocket-ebook", "desc": "Legacy Kindle"},
    "docx": {"label": "DOCX", "ext": "docx", "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "desc": "Word document"},
    "txt":  {"label": "TXT",  "ext": "txt",  "mime": "text/plain; charset=utf-8", "desc": "Plain text"},
    "fb2":  {"label": "FB2",  "ext": "fb2",  "mime": "application/x-fictionbook+xml", "desc": "FictionBook"},
    "rtf":  {"label": "RTF",  "ext": "rtf",  "mime": "application/rtf", "desc": "Rich text"},
    "cbz":  {"label": "CBZ",  "ext": "cbz",  "mime": "application/vnd.comicbook+zip", "desc": "Comic archive"},
}

# Formats people may try that nothing bundled here can read: say why.
_KFX = ("Kindle KFX books can't be converted: Calibre needs a third-party plugin for them, "
        "which BookForge does not include.")
_TOPAZ = "Kindle Topaz books (.azw1, .tpz) can't be converted: no free converter reads the format."
UNSUPPORTED = {
    "kfx": _KFX, "azw8": _KFX, "azw1": _TOPAZ, "tpz": _TOPAZ,
    "cba": "ACE comic archives (.cba) can't be opened. Re-pack the pages as a .cbz (zip) file.",
}
_KINDLE_EXTS = {"azw", "azw3", "azw4", "kf8", "mobi", "prc", "pobi"}
_PDF_OPTIONS = (
    "--paper-size", "a5", "--pdf-page-numbers",
    "--pdf-page-margin-left", "36", "--pdf-page-margin-right", "36",
    "--pdf-page-margin-top", "36", "--pdf-page-margin-bottom", "36",
)
_CALIBRE_ALIASES = {
    "kepub": "epub", "ibooks": "epub", "kf8": "azw3", "pobi": "mobi", "updb": "pdb",
    "text": "txt", "xhtml": "html", "xhtm": "html", "shtml": "html", "shtm": "html",
    "docm": "docx", "oebzip": "zip",
}
_LAYOUT_WIDTH = 420
_LAYOUT_HEIGHT = 595
_LAYOUT_FONTSIZE = 11


class ConversionError(Exception):
    pass


def find_tool(name):
    hit = next(TOOLS.rglob(name + ".exe"), None) if TOOLS.is_dir() else None
    if hit:
        return str(hit)
    found = shutil.which(name)
    if found:
        return found
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        for folder in ("Calibre2", "DjVuLibre", "7-Zip"):
            candidate = Path(base or "") / folder / (name + ".exe")
            if base and candidate.is_file():
                return str(candidate)
    return None


def extension(name):
    lower = name.lower()
    if lower.endswith(".fb2.zip"):
        return "fbz"
    if lower.endswith(".kepub.epub"):
        return "kepub"
    return Path(lower).suffix.lstrip(".")


_PROGRESS_RE = re.compile(r"^\s*(\d{1,3})%\s*(.*)$")
_RENDERING_RE = re.compile(r"^Rendering\s+\d+\s+HTML\s+files", re.IGNORECASE)
_CREATING_RE = re.compile(r"^Creating\s+(?:PDF|EPUB|AZW3|MOBI|DOCX|TXT|FB2|RTF|OEB|HTML|LIT|LRF|PDB)\b", re.IGNORECASE)
_DRM_RE = re.compile(r"DRMError|has DRM|DRM[- ]?(protected|locked|encrypted)", re.IGNORECASE)


def _emit(on_progress, **info):
    if on_progress is not None:
        on_progress(info)


def _scaled_progress(on_progress, start, end):
    if on_progress is None:
        return None
    span = max(end - start, 1)

    def forward(info):
        mapped = dict(info)
        if "percent" in info and info["percent"] is not None:
            pct = max(0, min(100, int(info["percent"])))
            mapped["percent"] = start + int(span * pct / 100)
        on_progress(mapped)

    return forward


def _check_cancel(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise ConversionError("Cancelled")


def _check_kindle_magic(src, ext):
    if ext not in _KINDLE_EXTS:
        return
    with open(src, "rb") as handle:
        magic = handle.read(8)
    if magic.startswith(b"TPZ"):
        raise ConversionError(_TOPAZ)
    if magic.startswith(b"\xeaDRMION"):
        raise ConversionError("This book is DRM protected. BookForge does not remove DRM.")
    if magic.startswith(b"CONT"):
        raise ConversionError(_KFX)


def _check_opf(src):
    """An .opf only lists a book's files, so those must be next to it."""
    try:
        hrefs = [e.get("href") for e in ET.parse(src).iter() if e.tag.rsplit("}", 1)[-1] == "item"]
    except ET.ParseError:
        raise ConversionError("This .opf file is damaged")
    if not any(h and (src.parent / unquote(h)).is_file() for h in hrefs):
        raise ConversionError("An .opf file is only a table of contents. Zip the whole book "
                              "folder and add the .zip instead.")


def _kill_tree(proc):
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=10)
            return
        except Exception:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _parse_calibre_line(line, on_progress):
    match = _PROGRESS_RE.match(line)
    if match:
        pct = max(0, min(100, int(match.group(1))))
        stage = match.group(2).strip().rstrip(".") or None
        info = {"percent": pct}
        if stage:
            info["stage"] = stage
        _emit(on_progress, **info)
        return
    if _RENDERING_RE.match(line) or _CREATING_RE.match(line):
        _emit(on_progress, stage=line.strip().rstrip("."))
    elif line.startswith(("Building file list", "Detecting structure", "Flattening CSS",
                          "Merging user specified metadata", "Removed ", "Merged ")):
        _emit(on_progress, stage=line.strip().rstrip("."))


def _run(cmd, cwd, timeout=900, on_progress=None, parse_calibre=False, watch_file=None, cancel_event=None):
    _check_cancel(cancel_event)
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    proc = subprocess.Popen(
        cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    tail = deque(maxlen=80)
    checked_lines = 0
    saw_drm = False

    def drain():
        nonlocal saw_drm, checked_lines
        buf = b""
        while True:
            chunk = proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            parts = re.split(rb"\r\n|\r|\n", buf)
            buf = parts.pop()
            for raw in parts:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                tail.append(line)
                if checked_lines < 200 and not saw_drm:
                    checked_lines += 1
                    if _DRM_RE.search(line):
                        saw_drm = True
                if parse_calibre:
                    _parse_calibre_line(line, on_progress)
        if buf:
            line = buf.decode("utf-8", "replace").strip()
            if line:
                tail.append(line)
                if not saw_drm and _DRM_RE.search(line):
                    saw_drm = True
                if parse_calibre:
                    _parse_calibre_line(line, on_progress)

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    last_bytes = -1
    poll_interval = 0.25 if cancel_event is not None else 1.0
    try:
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                _kill_tree(proc)
                reader.join(timeout=5)
                raise ConversionError("Cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_tree(proc)
                reader.join(timeout=5)
                raise ConversionError(f"{Path(cmd[0]).stem} took longer than {timeout // 60} minutes")
            try:
                proc.wait(timeout=min(poll_interval, remaining))
            except subprocess.TimeoutExpired:
                if watch_file is not None and on_progress is not None:
                    try:
                        size = os.path.getsize(watch_file)
                    except OSError:
                        size = -1
                    if size > 0 and size != last_bytes:
                        last_bytes = size
                        _emit(on_progress, bytes=size)
    finally:
        if proc.poll() is None:
            _kill_tree(proc)
        reader.join(timeout=5)
        if proc.stdout:
            proc.stdout.close()
    _check_cancel(cancel_event)
    if proc.returncode != 0:
        if saw_drm:
            raise ConversionError("This book is DRM protected. BookForge does not remove DRM.")
        raise ConversionError(tail[-1] if tail else f"{Path(cmd[0]).stem} failed")


def _calibre(src, out, ext, work, out_format="pdf", options=(), on_progress=None, cancel_event=None):
    _check_cancel(cancel_event)
    exe = find_tool("ebook-convert")
    if not exe:
        raise ConversionError("Calibre is not installed (run setup.py)")
    # Calibre picks its input plugin from the file name, so give it the one it knows.
    alias = _CALIBRE_ALIASES.get(ext, ext)
    staged = src
    if extension(src.name) != alias or src.suffix.lower() != "." + alias:
        staged = Path(work) / ("input." + alias)
        shutil.copyfile(src, staged)
    result = Path(work) / f"out.{out_format}"
    args = [exe, str(staged), str(result)]
    if out_format == "pdf":
        args.extend(_PDF_OPTIONS)
    if options:
        args.extend(options)
    _emit(on_progress, percent=0, stage=f"Starting Calibre ({out_format.upper()})")
    _run(args, work, timeout=1800, on_progress=on_progress, parse_calibre=True,
         watch_file=result, cancel_event=cancel_event)
    shutil.move(result, out)


def _natural(name):
    return [int(p) if p.isdecimal() else p.lower() for p in re.split(r"(\d+)", str(name))]


def _extract(src, dest, cancel_event=None):
    """Unpack an archive, refusing any entry that would land outside dest."""
    _check_cancel(cancel_event)
    dest = Path(dest)
    if zipfile.is_zipfile(src):
        with zipfile.ZipFile(src) as z:
            z.extractall(dest)  # zipfile strips drive letters and ".." itself
        return
    if tarfile.is_tarfile(src):
        with tarfile.open(src) as t:
            t.extractall(dest, filter="data")
        return
    seven = find_tool("7z")
    if not seven:
        raise ConversionError("7-Zip is needed for this comic archive (7-zip.org)")
    _run([seven, "x", "-y", "-snl-", "-p-", f"-o{dest}", str(src)], str(dest), cancel_event=cancel_event)


def _is_webp(path):
    with open(path, "rb") as handle:
        head = handle.read(12)
    return head[:4] == b"RIFF" and head[8:] == b"WEBP"


# Runs inside Calibre's own Python, which strips assert statements.
_SAVE_PNG = """import sys
from qt.core import QImage
with open(sys.argv[1], encoding="utf-8") as listing:
    for line in listing.read().splitlines():
        source, target = line.split("|")
        QImage(source).save(target)
"""


def _decode_webp(images, work, cancel_event=None):
    """MuPDF can't read WebP, so have Calibre turn those pages into PNG, all in one go."""
    _check_cancel(cancel_event)
    webp = [i for i, image in enumerate(images) if _is_webp(image)]
    exe = webp and find_tool("calibre-debug")
    if not exe:
        return images
    folder = Path(work) / "webp"
    folder.mkdir(parents=True, exist_ok=True)
    images = list(images)
    lines = []
    for i in webp:
        _check_cancel(cancel_event)
        # Short ASCII copies keep odd characters in page names out of the listing.
        source, target = folder / f"{i}.webp", folder / f"{i}.png"
        shutil.copyfile(images[i], source)
        lines.append(f"{source}|{target}")
        images[i] = target
    (folder / "pages.txt").write_text("\n".join(lines), encoding="utf-8")
    (folder / "save_png.py").write_text(_SAVE_PNG, encoding="utf-8")
    _run([exe, "-e", str(folder / "save_png.py"), "--", str(folder / "pages.txt")],
         str(folder), cancel_event=cancel_event)
    return images


def _collect_comic_images(src, folder, on_progress=None, cancel_event=None, start_pct=5, end_pct=20):
    """Extract a comic archive (including nested comics) and return images in reading order."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    _emit(on_progress, percent=start_pct, stage="Extracting comic archive")
    _extract(src, folder, cancel_event=cancel_event)
    nested_list = sorted((p for p in folder.rglob("*") if p.is_file() and extension(p.name) in COMIC_EXTS),
                         key=_natural)
    span = max(end_pct - start_pct, 1)
    for idx, nested in enumerate(nested_list, 1):
        _check_cancel(cancel_event)
        pct = start_pct + int(span * idx / max(len(nested_list), 1))
        _emit(on_progress, percent=pct, stage="Extracting nested comics", done=idx, total=len(nested_list))
        inner = nested.with_name(nested.name + "_pages")
        inner.mkdir(exist_ok=True)
        _extract(nested, inner, cancel_event=cancel_event)
    # A collection's comics.txt ("file.cbz:Title" per line) gives the reading order.
    listing, order = folder / "comics.txt", {}
    if listing.is_file():
        for line in listing.read_text("utf-8-sig", "replace").splitlines():
            name = line.rsplit(":", 1)[0].strip().lower()
            if name:
                order.setdefault(name, len(order))

    def position(page):
        top = page.relative_to(folder).parts[0].lower().removesuffix("_pages")
        return order.get(top, len(order)), _natural(page)

    return sorted(
        (p for p in folder.rglob("*")
         if p.is_file() and extension(p.name) in IMAGE_EXTS and "__MACOSX" not in p.parts),
        key=position)


def _images_to_pdf(images, out, work, on_progress=None, start_pct=0, end_pct=96, cancel_event=None):
    total = len(images)
    if not total:
        raise ConversionError("No readable images found")
    if any(_is_webp(img) for img in images):
        _emit(on_progress, percent=start_pct, stage="Decoding WebP images", done=0, total=total)
    images = _decode_webp(images, work, cancel_event=cancel_event)
    span = max(end_pct - start_pct, 1)
    with MUPDF_LOCK:
        book = pymupdf.open()
        try:
            for idx, image in enumerate(images, 1):
                _check_cancel(cancel_event)
                try:
                    with pymupdf.open(image) as img:
                        data = img.convert_to_pdf()
                    with pymupdf.open("pdf", data) as page:
                        book.insert_pdf(page)
                except Exception:
                    continue  # one damaged page should not lose the whole comic
                pct = start_pct + int(span * idx / max(total, 1))
                _emit(on_progress, percent=pct, stage="Building PDF pages", done=idx, total=total)
            if not book.page_count:
                raise ConversionError("No readable images found")
            _emit(on_progress, percent=max(end_pct, 96), stage="Saving PDF", done=total, total=total)
            book.save(out, garbage=3, deflate=True)
        finally:
            book.close()


def _comic_to_pdf(src, out, work, on_progress=None, cancel_event=None):
    ext = extension(src.name)
    if (ext in {"cbr", "cb7"} and not find_tool("7z")
            and not zipfile.is_zipfile(src) and not tarfile.is_tarfile(src)):
        # Calibre reads RAR and 7z comics itself; --no-process keeps the pages untouched.
        return _calibre(src, out, ext, work, out_format="pdf", options=("--no-process",),
                        on_progress=on_progress, cancel_event=cancel_event)
    folder = Path(work) / "pages"
    images = _collect_comic_images(src, folder, on_progress=on_progress, cancel_event=cancel_event,
                                   start_pct=5, end_pct=15)
    _images_to_pdf(images, out, work, on_progress=on_progress, start_pct=15, end_pct=95,
                   cancel_event=cancel_event)


def _opf_to_pdf(src, out, work, on_progress=None, cancel_event=None):
    _check_opf(src)
    _calibre(src, out, "opf", work, out_format="pdf", on_progress=on_progress, cancel_event=cancel_event)


def _extract_azw4_pdf(src, out, on_progress=None):
    """Print Replica books are a PDF in a Kindle wrapper: take the PDF out unchanged."""
    _emit(on_progress, percent=20, stage="Extracting embedded PDF")
    data = src.read_bytes()
    start, end = data.find(b"%PDF-"), data.rfind(b"%%EOF")
    if 0 <= start < end:
        out.write_bytes(data[start:end + 5])
        _emit(on_progress, percent=95, stage="Extracted embedded PDF")
        return True
    return False


def _azw4_to_pdf(src, out, work, on_progress=None, cancel_event=None):
    if not _extract_azw4_pdf(src, out, on_progress=on_progress):
        _calibre(src, out, "azw4", work, out_format="pdf", on_progress=on_progress, cancel_event=cancel_event)


def _djvu_page_count(djvu_path, work, cancel_event=None):
    exe = find_tool("djvused")
    if not exe:
        return 0
    _check_cancel(cancel_event)
    try:
        res = subprocess.run(
            [exe, "-e", "n", str(djvu_path)], cwd=work,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if res.returncode == 0:
            val = res.stdout.strip()
            if val.isdecimal():
                return int(val)
    except Exception:
        pass
    return 0


def _djvu_to_pdf(src, out, work, on_progress=None, cancel_event=None):
    exe = find_tool("ddjvu")
    if not exe:
        raise ConversionError("DjVuLibre is not installed (run setup.py)")
    staged = Path(work) / "input.djvu"
    shutil.copyfile(src, staged)
    total = _djvu_page_count(staged, work, cancel_event=cancel_event)
    if total <= 2:
        result = Path(work) / "out.pdf"
        _emit(on_progress, percent=10, stage="Converting DjVu to PDF")
        _run([exe, "-format=pdf", "-quality=85", "input.djvu", "out.pdf"], work,
             timeout=1800, on_progress=on_progress, watch_file=result, cancel_event=cancel_event)
        shutil.move(result, out)
        return

    # Batch pages so progress advances smoothly from 0..95% and cancel is immediate.
    batch_size = max(1, min(10, (total + 19) // 20))
    _emit(on_progress, percent=0, stage="Converting DjVu to PDF", done=0, total=total)
    with MUPDF_LOCK:
        merged = pymupdf.open()
        try:
            for start in range(1, total + 1, batch_size):
                _check_cancel(cancel_event)
                end = min(total, start + batch_size - 1)
                chunk_pdf = Path(work) / f"djvu_{start}_{end}.pdf"
                spec = f"{start}" if start == end else f"{start}-{end}"
                _run([exe, "-format=pdf", "-quality=85", f"-page={spec}", "input.djvu", str(chunk_pdf)],
                     work, timeout=900, cancel_event=cancel_event)
                with pymupdf.open(chunk_pdf) as part:
                    merged.insert_pdf(part)
                chunk_pdf.unlink(missing_ok=True)
                pct = int(94 * end / total)
                _emit(on_progress, percent=pct, stage="Converting DjVu to PDF", done=end, total=total)
            _emit(on_progress, percent=96, stage="Saving PDF", done=total, total=total)
            merged.save(out, garbage=3, deflate=True)
        finally:
            merged.close()


def _mupdf_to_pdf(src, out, filetype=None, on_progress=None, cancel_event=None):
    _check_cancel(cancel_event)
    with MUPDF_LOCK:
        _emit(on_progress, percent=10, stage="Opening document")
        with pymupdf.open(src, filetype=filetype) if filetype else pymupdf.open(src) as doc:
            if doc.needs_pass:
                raise ConversionError("This file is password protected")
            if doc.is_reflowable:
                _emit(on_progress, percent=25, stage="Laying out pages")
                doc.layout(width=_LAYOUT_WIDTH, height=_LAYOUT_HEIGHT, fontsize=_LAYOUT_FONTSIZE)
            _check_cancel(cancel_event)
            _emit(on_progress, percent=50, stage="Rendering PDF", done=0, total=doc.page_count)
            data = doc.convert_to_pdf()
            toc = doc.get_toc()
        _check_cancel(cancel_event)
        _emit(on_progress, percent=85, stage="Saving PDF")
        with pymupdf.open("pdf", data) as pdf:
            if toc:
                pdf.set_toc(toc)
            pdf.save(out, garbage=3, deflate=True)


def _copy_with_progress(src, dst, on_progress=None, cancel_event=None, stage="Copying file"):
    total = os.path.getsize(src)
    copied = 0
    _emit(on_progress, percent=0, stage=stage, bytes=0)
    with open(src, "rb") as reader, open(dst, "wb") as writer:
        while True:
            _check_cancel(cancel_event)
            chunk = reader.read(1 << 20)
            if not chunk:
                break
            writer.write(chunk)
            copied += len(chunk)
            pct = int(96 * copied / total) if total > 0 else 96
            _emit(on_progress, percent=pct, stage=stage, bytes=copied)


def _zip_to_pdf(src, out, work, on_progress=None, cancel_event=None):
    """A plain .zip: a zipped book, a zipped web page, or a folder of page images."""
    if not zipfile.is_zipfile(src):
        raise ConversionError("Not a valid zip file")
    with zipfile.ZipFile(src) as z:
        names = [n for n in z.namelist() if not n.endswith("/")]
        if "mimetype" in names and "META-INF/container.xml" in names:
            return _convert_to_pdf(src, out, "epub", work, on_progress=on_progress, cancel_event=cancel_event)
        exts = [extension(n) for n in names]
        if "opf" in exts:
            return _calibre(src, out, "oebzip", work, out_format="pdf",
                            on_progress=on_progress, cancel_event=cancel_event)
        books = [n for n in names if extension(n) in ALL_EXTS - IMAGE_EXTS - {"zip", "html", "htm", "txt", "md"}]
        if len(books) == 1:
            inner_ext = extension(books[0])
            inner = Path(work) / ("inner." + inner_ext)
            with z.open(books[0]) as source, open(inner, "wb") as target:
                shutil.copyfileobj(source, target)
            return _convert_to_pdf(inner, out, inner_ext, work, on_progress=on_progress, cancel_event=cancel_event)
        if exts and sum(e in IMAGE_EXTS for e in exts) > len(exts) / 2:
            return _comic_to_pdf(src, out, work, on_progress=on_progress, cancel_event=cancel_event)
    # Calibre treats any other zip as a zipped HTML or text book.
    return _calibre(src, out, "oebzip", work, out_format="pdf", on_progress=on_progress, cancel_event=cancel_event)


def _convert_to_pdf(src, out, ext, work, on_progress=None, cancel_event=None):
    _check_cancel(cancel_event)
    _check_kindle_magic(src, ext)
    if ext == "pdf":
        _copy_with_progress(src, out, on_progress=on_progress, cancel_event=cancel_event, stage="Copying PDF")
    elif ext == "azw4":
        _azw4_to_pdf(src, out, work, on_progress=on_progress, cancel_event=cancel_event)
    elif ext == "opf":
        _opf_to_pdf(src, out, work, on_progress=on_progress, cancel_event=cancel_event)
    elif ext in COMIC_EXTS:
        _comic_to_pdf(src, out, work, on_progress=on_progress, cancel_event=cancel_event)
    elif ext in DJVU_EXTS:
        _djvu_to_pdf(src, out, work, on_progress=on_progress, cancel_event=cancel_event)
    elif ext in IMAGE_EXTS:
        _images_to_pdf([src], out, work, on_progress=on_progress, cancel_event=cancel_event)
    elif ext in MUPDF_EXTS:
        _mupdf_to_pdf(src, out, on_progress=on_progress, cancel_event=cancel_event)
    elif ext == "zip":
        _zip_to_pdf(src, out, work, on_progress=on_progress, cancel_event=cancel_event)
    else:
        try:
            _calibre(src, out, ext, work, out_format="pdf", on_progress=on_progress, cancel_event=cancel_event)
        except ConversionError as error:
            if ext not in MUPDF_FALLBACK or "DRM" in str(error) or str(error) == "Cancelled":
                raise
            try:
                _mupdf_to_pdf(src, out, MUPDF_FALLBACK[ext], on_progress=on_progress, cancel_event=cancel_event)
            except ConversionError as inner:
                if str(inner) == "Cancelled":
                    raise
                raise error
            except Exception:
                raise error


def _verify_pdf(path):
    with MUPDF_LOCK:
        # Opened from memory: a failed open by name can leave the file locked on Windows.
        with pymupdf.open("pdf", path.read_bytes()) as check:
            if check.needs_pass:
                raise ConversionError("This PDF is password protected")
            if not check.page_count:
                raise ConversionError("Conversion produced an empty document")
            return check.page_count


def _verify_epub(path):
    with MUPDF_LOCK:
        with pymupdf.open("epub", path.read_bytes()) as check:
            if check.needs_pass:
                raise ConversionError("This EPUB is password protected")
            if check.is_reflowable:
                check.layout(width=_LAYOUT_WIDTH, height=_LAYOUT_HEIGHT, fontsize=_LAYOUT_FONTSIZE)
            if not check.page_count:
                raise ConversionError("Conversion produced an empty EPUB")
            return check.page_count


def to_pdf(src, out, on_progress=None, cancel_event=None):
    """Convert src into the PDF file out. Raises ConversionError with a readable reason."""
    src, out = Path(src).resolve(), Path(out).resolve()
    ext = extension(src.name)
    if ext in UNSUPPORTED:
        raise ConversionError(UNSUPPORTED[ext])
    if ext not in ALL_EXTS:
        raise ConversionError(f"Unsupported file type: .{ext or '(none)'}")
    partial = out.with_name(out.name + ".part")
    try:
        _check_cancel(cancel_event)
        with tempfile.TemporaryDirectory(prefix="bookforge-", ignore_cleanup_errors=True) as work:
            _convert_to_pdf(src, partial, ext, work, on_progress=on_progress, cancel_event=cancel_event)
        _check_cancel(cancel_event)
        _emit(on_progress, percent=98, stage="Verifying PDF")
        pages = _verify_pdf(partial)
        os.replace(partial, out)
        _emit(on_progress, percent=100, stage="Complete", done=pages, total=pages)
    except ConversionError:
        raise
    except Exception as error:
        raise ConversionError(f"Could not convert: {error}")
    finally:
        partial.unlink(missing_ok=True)


def _convert_via_pdf(src, out, ext, work, target_fmt, on_progress=None, cancel_event=None):
    temp_pdf = Path(work) / "intermediate.pdf"
    _convert_to_pdf(src, temp_pdf, ext, work,
                    on_progress=_scaled_progress(on_progress, 0, 48), cancel_event=cancel_event)
    _check_cancel(cancel_event)
    _calibre(temp_pdf, out, "pdf", work, out_format=target_fmt,
             on_progress=_scaled_progress(on_progress, 48, 97), cancel_event=cancel_event)


def _convert_to_calibre_target(src, out, ext, work, target_fmt, on_progress=None, cancel_event=None):
    """Convert src into a Calibre-supported format (epub, azw3, mobi, docx, txt, fb2, rtf)."""
    _check_cancel(cancel_event)
    _check_kindle_magic(src, ext)

    if target_fmt == "epub" and ext == "epub":
        _copy_with_progress(src, out, on_progress=on_progress, cancel_event=cancel_event, stage="Copying EPUB")
        try:
            _verify_epub(out)
            return
        except ConversionError:
            pass

    if ext == "opf":
        _check_opf(src)
        _calibre(src, out, "opf", work, out_format=target_fmt,
                 on_progress=on_progress, cancel_event=cancel_event)
        return

    if ext in DJVU_EXTS:
        if target_fmt == "txt" and find_tool("djvutxt"):
            staged = Path(work) / "input.djvu"
            shutil.copyfile(src, staged)
            _emit(on_progress, percent=10, stage="Extracting text from DjVu")
            _run([find_tool("djvutxt"), "input.djvu", str(out)], work,
                 timeout=900, on_progress=on_progress, cancel_event=cancel_event)
            _emit(on_progress, percent=95, stage="Finished extracting text")
            return
        _convert_via_pdf(src, out, ext, work, target_fmt, on_progress=on_progress, cancel_event=cancel_event)
        return

    if ext in COMIC_EXTS or ext in IMAGE_EXTS:
        if (ext in {"cbr", "cb7"} and not find_tool("7z")
                and not zipfile.is_zipfile(src) and not tarfile.is_tarfile(src)):
            _calibre(src, out, ext, work, out_format=target_fmt,
                     on_progress=on_progress, cancel_event=cancel_event)
            return
        _convert_via_pdf(src, out, ext, work, target_fmt, on_progress=on_progress, cancel_event=cancel_event)
        return

    if ext in MUPDF_EXTS:
        _convert_via_pdf(src, out, ext, work, target_fmt, on_progress=on_progress, cancel_event=cancel_event)
        return

    if ext == "azw4":
        temp_pdf = Path(work) / "azw4.pdf"
        if _extract_azw4_pdf(src, temp_pdf, on_progress=_scaled_progress(on_progress, 0, 20)):
            _calibre(temp_pdf, out, "pdf", work, out_format=target_fmt,
                     on_progress=_scaled_progress(on_progress, 20, 97), cancel_event=cancel_event)
        else:
            _calibre(src, out, "azw4", work, out_format=target_fmt,
                     on_progress=on_progress, cancel_event=cancel_event)
        return

    if ext == "zip":
        if not zipfile.is_zipfile(src):
            raise ConversionError("Not a valid zip file")
        with zipfile.ZipFile(src) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
            if "mimetype" in names and "META-INF/container.xml" in names:
                return _convert_to_calibre_target(src, out, "epub", work, target_fmt,
                                                  on_progress=on_progress, cancel_event=cancel_event)
            exts = [extension(n) for n in names]
            if "opf" in exts:
                return _calibre(src, out, "oebzip", work, out_format=target_fmt,
                                on_progress=on_progress, cancel_event=cancel_event)
            books = [n for n in names if extension(n) in ALL_EXTS - IMAGE_EXTS - {"zip", "html", "htm", "txt", "md"}]
            if len(books) == 1:
                inner_ext = extension(books[0])
                inner = Path(work) / ("inner." + inner_ext)
                with z.open(books[0]) as source, open(inner, "wb") as target:
                    shutil.copyfileobj(source, target)
                return _convert_to_calibre_target(inner, out, inner_ext, work, target_fmt,
                                                  on_progress=on_progress, cancel_event=cancel_event)
            if exts and sum(e in IMAGE_EXTS for e in exts) > len(exts) / 2:
                return _convert_via_pdf(src, out, "cbz", work, target_fmt,
                                        on_progress=on_progress, cancel_event=cancel_event)
        _calibre(src, out, "oebzip", work, out_format=target_fmt,
                 on_progress=on_progress, cancel_event=cancel_event)
        return

    _calibre(src, out, ext, work, out_format=target_fmt,
             on_progress=on_progress, cancel_event=cancel_event)


def to_epub(src, out, on_progress=None, cancel_event=None):
    """Convert src into a fast reading-copy EPUB at out."""
    src, out = Path(src).resolve(), Path(out).resolve()
    ext = extension(src.name)
    if ext in UNSUPPORTED:
        raise ConversionError(UNSUPPORTED[ext])
    if ext not in ALL_EXTS:
        raise ConversionError(f"Unsupported file type: .{ext or '(none)'}")
    _check_kindle_magic(src, ext)
    partial = out.with_name(out.name + ".part")
    try:
        _check_cancel(cancel_event)
        with tempfile.TemporaryDirectory(prefix="bookforge-", ignore_cleanup_errors=True) as work:
            _convert_to_calibre_target(src, partial, ext, work, "epub",
                                       on_progress=on_progress, cancel_event=cancel_event)
        _check_cancel(cancel_event)
        _emit(on_progress, percent=98, stage="Verifying EPUB")
        pages = _verify_epub(partial)
        os.replace(partial, out)
        _emit(on_progress, percent=100, stage="Complete", done=pages, total=pages)
    except ConversionError:
        raise
    except Exception as error:
        raise ConversionError(f"Could not convert to EPUB: {error}")
    finally:
        partial.unlink(missing_ok=True)


def _pack_images_to_cbz(images, out, on_progress=None, cancel_event=None, start_pct=20, end_pct=97):
    total = len(images)
    if not total:
        raise ConversionError("No readable images found")
    digits = max(4, len(str(total)))
    span = max(end_pct - start_pct, 1)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as zf:
        for idx, image in enumerate(images, 1):
            _check_cancel(cancel_event)
            suffix = image.suffix.lower() or ".img"
            arcname = f"{idx:0{digits}d}{suffix}"
            zf.write(image, arcname)
            pct = start_pct + int(span * idx / total)
            _emit(on_progress, percent=pct, stage="Packing CBZ", done=idx, total=total)


def _render_djvu_to_cbz(src, out, work, on_progress=None, cancel_event=None):
    ddjvu = find_tool("ddjvu")
    if not ddjvu:
        raise ConversionError("DjVuLibre is not installed (run setup.py)")
    staged = Path(work) / "input.djvu"
    shutil.copyfile(src, staged)
    total = _djvu_page_count(staged, work, cancel_event=cancel_event)
    if total <= 0:
        raise ConversionError("Could not read DjVu page count")
    digits = max(4, len(str(total)))
    _emit(on_progress, percent=0, stage="Rendering DjVu pages", done=0, total=total)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as zf:
        for idx in range(1, total + 1):
            _check_cancel(cancel_event)
            ppm = Path(work) / f"page_{idx}.ppm"
            _run([ddjvu, "-format=ppm", f"-page={idx}", "input.djvu", str(ppm)],
                 work, timeout=300, cancel_event=cancel_event)
            with MUPDF_LOCK:
                pix = pymupdf.Pixmap(str(ppm))
                # Cap overly large scans to keep CBZ size sensible.
                if pix.width > 1800:
                    with pymupdf.open(ppm) as img:
                        zoom = 1800 / max(img[0].rect.width, 1)
                        png = img[0].get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False).tobytes("png")
                else:
                    png = pix.tobytes("png")
                pix = None
            ppm.unlink(missing_ok=True)
            zf.writestr(f"{idx:0{digits}d}.png", png)
            pct = int(96 * idx / total)
            _emit(on_progress, percent=pct, stage="Packing CBZ", done=idx, total=total)


def _render_mupdf_to_cbz(src, out, filetype=None, on_progress=None, cancel_event=None,
                         start_pct=0, end_pct=96, target_width=1400):
    span = max(end_pct - start_pct, 1)
    with MUPDF_LOCK:
        with pymupdf.open(src, filetype=filetype) if filetype else pymupdf.open(src) as doc:
            if doc.needs_pass:
                raise ConversionError("This document is password protected")
            if doc.is_reflowable:
                doc.layout(width=_LAYOUT_WIDTH, height=_LAYOUT_HEIGHT, fontsize=_LAYOUT_FONTSIZE)
            total = doc.page_count
            if not total:
                raise ConversionError("Document has no pages")
            digits = max(4, len(str(total)))
            _emit(on_progress, percent=start_pct, stage="Rendering pages to CBZ", done=0, total=total)
            with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as zf:
                for idx in range(total):
                    _check_cancel(cancel_event)
                    page = doc[idx]
                    zoom = min(target_width / max(page.rect.width, 1), 6000 / max(page.rect.height, 1))
                    png = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False).tobytes("png")
                    zf.writestr(f"{idx + 1:0{digits}d}.png", png)
                    pct = start_pct + int(span * (idx + 1) / total)
                    _emit(on_progress, percent=pct, stage="Packing CBZ", done=idx + 1, total=total)


def _to_cbz(src, out, ext, work, on_progress=None, cancel_event=None, reader_hint=None):
    _check_cancel(cancel_event)
    if ext in COMIC_EXTS:
        if (ext in {"cbr", "cb7"} and not find_tool("7z")
                and not zipfile.is_zipfile(src) and not tarfile.is_tarfile(src)):
            temp_pdf = Path(work) / "comic.pdf"
            _calibre(src, temp_pdf, ext, work, out_format="pdf", options=("--no-process",),
                     on_progress=_scaled_progress(on_progress, 0, 45), cancel_event=cancel_event)
            _render_mupdf_to_cbz(temp_pdf, out, filetype="pdf", on_progress=on_progress,
                                 cancel_event=cancel_event, start_pct=45, end_pct=96)
            return
        images = _collect_comic_images(src, Path(work) / "pages", on_progress=on_progress,
                                       cancel_event=cancel_event, start_pct=0, end_pct=20)
        _pack_images_to_cbz(images, out, on_progress=on_progress, cancel_event=cancel_event,
                            start_pct=20, end_pct=97)
        return

    if ext in IMAGE_EXTS:
        _pack_images_to_cbz([src], out, on_progress=on_progress, cancel_event=cancel_event,
                            start_pct=0, end_pct=97)
        return

    if ext == "zip" and zipfile.is_zipfile(src):
        with zipfile.ZipFile(src) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
            exts = [extension(n) for n in names]
            if exts and sum(e in IMAGE_EXTS for e in exts) > len(exts) / 2:
                images = _collect_comic_images(src, Path(work) / "pages", on_progress=on_progress,
                                               cancel_event=cancel_event, start_pct=0, end_pct=20)
                _pack_images_to_cbz(images, out, on_progress=on_progress, cancel_event=cancel_event,
                                    start_pct=20, end_pct=97)
                return

    if reader_hint is not None and reader_hint.is_dir():
        manifest = reader_hint / "manifest.json"
        if manifest.is_file():
            import json
            data = json.loads(manifest.read_text("utf-8"))
            images = [reader_hint / entry["file"] for entry in data.get("pages", [])
                      if (reader_hint / entry["file"]).is_file()]
            if images:
                _pack_images_to_cbz(images, out, on_progress=on_progress, cancel_event=cancel_event,
                                    start_pct=0, end_pct=97)
                return

    if reader_hint is not None and reader_hint.is_file():
        hint_ext = extension(reader_hint.name)
        if hint_ext in {"pdf", "epub"}:
            _render_mupdf_to_cbz(reader_hint, out, filetype=hint_ext, on_progress=on_progress,
                                 cancel_event=cancel_event, start_pct=0, end_pct=96)
            return

    if ext in DJVU_EXTS:
        _render_djvu_to_cbz(src, out, work, on_progress=on_progress, cancel_event=cancel_event)
        return

    direct_ft = {
        "pdf": "pdf", "epub": "epub", "kepub": "epub", "ibooks": "epub",
        "xps": "xps", "oxps": "oxps", "svg": "svg", "fb2": "fb2",
        "txt": "txt", "text": "txt", "html": "html", "htm": "html",
        "xhtml": "xhtml", "xhtm": "html", "shtml": "html", "shtm": "html",
    }.get(ext)
    if direct_ft:
        _render_mupdf_to_cbz(src, out, filetype=direct_ft, on_progress=on_progress,
                             cancel_event=cancel_event, start_pct=0, end_pct=96)
        return

    # Fall back via PDF for other formats (e.g. AZW3, MOBI, DOCX, RTF, etc.).
    temp_pdf = Path(work) / "export.pdf"
    _convert_to_pdf(src, temp_pdf, ext, work,
                    on_progress=_scaled_progress(on_progress, 0, 45), cancel_event=cancel_event)
    _render_mupdf_to_cbz(temp_pdf, out, filetype="pdf", on_progress=on_progress,
                         cancel_event=cancel_event, start_pct=45, end_pct=96)


def _verify_cbz(path):
    if not zipfile.is_zipfile(path):
        raise ConversionError("Conversion produced an invalid CBZ archive")
    with zipfile.ZipFile(path) as zf:
        count = sum(1 for info in zf.infolist() if not info.is_dir())
        if not count:
            raise ConversionError("Conversion produced an empty CBZ archive")
        return count


def export_to(src, out, target_fmt, on_progress=None, cancel_event=None, reader_hint=None):
    """Export src to target_fmt (one of EXPORT_FORMATS) at out with progress and cancel support."""
    fmt = (target_fmt or "").lower().lstrip(".")
    if fmt not in EXPORT_FORMATS:
        raise ConversionError(f"Unsupported export format: {target_fmt}")
    src, out = Path(src).resolve(), Path(out).resolve()
    hint = Path(reader_hint).resolve() if reader_hint else None
    ext = extension(src.name)
    if ext in UNSUPPORTED:
        raise ConversionError(UNSUPPORTED[ext])
    if ext not in ALL_EXTS:
        raise ConversionError(f"Unsupported file type: .{ext or '(none)'}")
    _check_kindle_magic(src, ext)

    if fmt == "pdf":
        if hint is not None and hint.is_file() and extension(hint.name) == "pdf":
            partial = out.with_name(out.name + ".part")
            try:
                _copy_with_progress(hint, partial, on_progress=on_progress,
                                    cancel_event=cancel_event, stage="Copying PDF")
                _check_cancel(cancel_event)
                _emit(on_progress, percent=98, stage="Verifying PDF")
                pages = _verify_pdf(partial)
                os.replace(partial, out)
                _emit(on_progress, percent=100, stage="Complete", done=pages, total=pages)
                return
            except ConversionError:
                raise
            except Exception as error:
                raise ConversionError(f"Could not export PDF: {error}")
            finally:
                partial.unlink(missing_ok=True)
        return to_pdf(src, out, on_progress=on_progress, cancel_event=cancel_event)

    partial = out.with_name(out.name + ".part")
    try:
        _check_cancel(cancel_event)
        with tempfile.TemporaryDirectory(prefix="bookforge-", ignore_cleanup_errors=True) as work:
            if fmt == "cbz":
                _to_cbz(src, partial, ext, work, on_progress=on_progress,
                        cancel_event=cancel_event, reader_hint=hint)
            elif fmt == ext:
                _copy_with_progress(src, partial, on_progress=on_progress,
                                    cancel_event=cancel_event, stage=f"Copying {fmt.upper()}")
            elif fmt == "epub" and hint is not None and hint.is_file() and extension(hint.name) == "epub":
                _copy_with_progress(hint, partial, on_progress=on_progress,
                                    cancel_event=cancel_event, stage="Copying EPUB")
            else:
                _convert_to_calibre_target(src, partial, ext, work, fmt,
                                           on_progress=on_progress, cancel_event=cancel_event)

        _check_cancel(cancel_event)
        if not partial.is_file() or partial.stat().st_size == 0:
            raise ConversionError(f"Conversion produced an empty {fmt.upper()} file")
        _emit(on_progress, percent=98, stage=f"Verifying {fmt.upper()}")
        done = total = None
        if fmt == "epub":
            done = total = _verify_epub(partial)
        elif fmt == "cbz":
            done = total = _verify_cbz(partial)
        os.replace(partial, out)
        extra = {"done": done, "total": total} if done is not None else {}
        _emit(on_progress, percent=100, stage="Complete", **extra)
    except ConversionError:
        raise
    except Exception as error:
        raise ConversionError(f"Could not export to {fmt.upper()}: {error}")
    finally:
        partial.unlink(missing_ok=True)
