"""Convert books, comics, documents, and images between formats."""
import ctypes
import html
import itertools
import json
import mmap
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import deque
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from urllib.parse import unquote
from urllib.request import url2pathname

import pymupdf

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"

# MuPDF is not thread safe: every pymupdf call in the app's own process goes through this lock.
# Conversions run in a worker process (see _run_in_worker), which has a MuPDF to itself.
MUPDF_LOCK = threading.RLock()
with MUPDF_LOCK:
    pymupdf.TOOLS.mupdf_display_errors(False)

CALIBRE_EXTS = {
    "epub", "kepub", "ibooks", "oebzip", "mobi", "azw", "azw3", "azw4", "kf8", "pobi",
    "prc", "pdb", "updb", "pml", "pmlz", "lit", "lrf", "fb2", "fbz", "rb", "snb", "tcr",
    "htmlz", "html", "htm", "xhtml", "xhtm", "shtml", "shtm", "chm", "rtf", "txt", "text",
    "txtz", "md", "markdown", "textile", "docx", "docm", "odt", "opf",
}
_HTML_EXTS = {"html", "htm", "xhtml", "xhtm", "shtml", "shtm"}
COMIC_EXTS = {"cbz", "cbr", "cb7", "cbt", "cbc"}
IMAGE_EXTS = {"png", "jpg", "jpeg", "jfif", "gif", "bmp", "tif", "tiff", "jpx", "jp2", "webp", "pnm", "pbm", "pgm", "ppm"}
MUPDF_EXTS = {"xps", "oxps", "svg"}
DJVU_EXTS = {"djvu", "djv"}
ALL_EXTS = CALIBRE_EXTS | COMIC_EXTS | IMAGE_EXTS | MUPDF_EXTS | DJVU_EXTS | {"pdf", "zip"}
# An .opf only lists a book's files, so on its own it can never be read. The batch CLI still takes one
# next to its files.
UPLOAD_EXTS = ALL_EXTS - {"opf"}
OPF_UPLOAD_REASON = "An .opf file is only a table of contents. Zip the whole book folder and add the .zip instead."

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
_LINKED_ARCHIVES = {"zip", "htmlz", "epub"}  # zipped web pages, whose links Calibre may follow
_LAYOUT_WIDTH = 420
_LAYOUT_HEIGHT = 595
_LAYOUT_FONTSIZE = 11

# Limits for unpacking archives. Uploads can be 4 GB, and a comic collection is unpacked twice.
MAX_UNPACKED_BYTES = 10 * 1024 ** 3
MAX_UNPACKED_FILES = 100_000
_MAX_UNPACK_RATIO = 200  # only applied beyond _RATIO_FREE_BYTES
_RATIO_FREE_BYTES = 1024 ** 3
_SPARE_DISK_BYTES = 512 * 1024 ** 2


class ConversionError(Exception):
    pass


class _TooBig(ConversionError):
    pass


# ---------------------------------------------------------------------------
# Child processes
# ---------------------------------------------------------------------------

_CLOSING = threading.Event()
_CHILDREN = {}  # running Popen -> the job object that owns it and its descendants
_CHILDREN_LOCK = threading.Lock()
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def startup():
    """Accept work again after shutdown(). Safe to call at any time."""
    _CLOSING.clear()


def shutdown():
    """Stop every running job and its child processes, and refuse new ones until startup()."""
    with _CHILDREN_LOCK:
        _CLOSING.set()
        for proc, job in _CHILDREN.items():
            proc.stopped = True
            _kill(proc, job)


if os.name == "nt":
    class _JobLimits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [("times", ctypes.c_int64 * 2), ("flags", wintypes.DWORD),
                    ("working_set", ctypes.c_size_t * 2), ("active_processes", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("classes", wintypes.DWORD * 2),
                    ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]

    _kernel32 = ctypes.WinDLL("kernel32")
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


def _own(proc):
    """Put proc in a job object that Windows kills when this process ends, however it ends."""
    if os.name != "nt":
        return None
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    limits = _JobLimits(flags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if (_kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and _kernel32.AssignProcessToJobObject(job, int(proc._handle))):
        return job
    _kernel32.CloseHandle(job)
    return None


def _kill(proc, job):
    if job:
        _kernel32.TerminateJobObject(job, 1)
    try:
        proc.kill()
    except OSError:
        pass


def _spawn(cmd, **options):
    """Start a hidden child process that can't outlive the app and that shutdown() can stop."""
    with _CHILDREN_LOCK:
        if _CLOSING.is_set():
            raise ConversionError("Cancelled")
        proc = subprocess.Popen(cmd, creationflags=_NO_WINDOW, **options)
        proc.stopped = False
        _CHILDREN[proc] = _own(proc)
    return proc


def _finish(proc):
    """Kill whatever is left of a _spawn()ed process and its descendants, and forget it."""
    with _CHILDREN_LOCK:
        job = _CHILDREN.pop(proc, None)
        if proc.poll() is None:
            _kill(proc, job)
        if job:
            _kernel32.CloseHandle(job)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def capture(cmd, cwd=None, timeout=60):
    """Run a short tool. Returns (exit code, stdout bytes, stderr bytes)."""
    proc = _spawn(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _finish(proc)
        proc.communicate()
        raise ConversionError(f"{Path(cmd[0]).stem} took too long")
    finally:
        _finish(proc)
    if proc.stopped:
        raise ConversionError("Cancelled")
    return proc.returncode, out, err


# ---------------------------------------------------------------------------
# Worker process: runs whole jobs away from the app's MuPDF lock and GIL
# ---------------------------------------------------------------------------

_JOB_ID = uuid.uuid4().hex[:12]  # names this process's temporary files; a worker gets its own
_PART_NUMBERS = itertools.count(1)
_WORKER_CODE = ("import sys; sys.path.insert(0, sys.argv[1]); "
                "from bookforge import convert; convert._worker_main()")


def _worker_main():
    global _JOB_ID
    replies = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)  # anything a library prints must not end up between the replies
    lock = threading.Lock()

    def send(message):
        with lock:
            replies.write(json.dumps(message).encode() + b"\n")
            replies.flush()

    try:
        _JOB_ID, task, args = json.loads(sys.stdin.buffer.read())
        module, name = task.split(".")
        if module == "reader":
            from . import reader as functions
        else:
            functions = sys.modules[__name__]
        reply = {"result": getattr(functions, name)(*args, on_progress=lambda info: send({"progress": info}))}
    except BaseException as error:
        reply = {"error": str(error) or type(error).__name__}
    send(reply)
    os._exit(0)  # closing big documents one by one would only cost time


def _remove(path):
    """Delete a file or folder that a process which was just killed may hold for a moment longer."""
    for _ in range(20):
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.05)


def _run_in_worker(task, *args, on_progress=None, cancel_event=None, job_id=None):
    """Run "module.function" in a process of its own and return its result.

    One MuPDF call can take minutes, and it holds both MUPDF_LOCK and the GIL all that time. In
    this process that would freeze every page load, so only a separate process keeps the reader
    responsive. on_progress is called on the calling thread, never with MUPDF_LOCK held.
    """
    _check_cancel(cancel_event)
    temp = Path(tempfile.mkdtemp(prefix="bf-"))
    try:
        log = temp / "log.txt"
        command = [sys.executable, *(["-B"] if sys.dont_write_bytecode else []), "-P", "-c", _WORKER_CODE, str(ROOT)]
        with open(log, "wb") as errors:
            proc = _spawn(command, cwd=ROOT, env={**os.environ, "TEMP": str(temp), "TMP": str(temp)},
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors)
        messages = queue.SimpleQueue()

        def drain():
            try:
                for line in proc.stdout:
                    messages.put(line)
            finally:
                messages.put(None)

        drainer = threading.Thread(target=drain, daemon=True)
        drainer.start()
        reply = None
        try:
            try:
                with proc.stdin:
                    proc.stdin.write(json.dumps([job_id or uuid.uuid4().hex[:12], task, args], default=str).encode())
            except OSError:
                pass  # it died already: reported below
            while reply is None:
                if not proc.stopped:
                    _check_cancel(cancel_event)
                try:
                    line = messages.get(timeout=0.1)
                except queue.Empty:
                    continue
                if line is None:
                    break
                message = json.loads(line)
                if "progress" in message:
                    _emit(on_progress, **message["progress"])
                else:
                    reply = message
            if reply is not None:
                proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass  # it has answered; _finish() ends it
        finally:
            _finish(proc)
            drainer.join(timeout=5)
            proc.stdout.close()
        if reply is None:
            if proc.stopped:
                raise ConversionError("Cancelled")
            detail = log.read_text("utf-8", "replace").strip().splitlines()[-1:]
            raise ConversionError("The converter stopped unexpectedly" + "".join(f": {line[:200]}" for line in detail))
        if "error" in reply:
            raise ConversionError(reply["error"])
        return reply["result"]
    finally:
        _remove(temp)


def _run_job(task, folder, *args, on_progress=None, cancel_event=None):
    """_run_in_worker for a job that writes into folder: clears its temporary files if it is killed."""
    job_id = uuid.uuid4().hex[:12]
    try:
        return _run_in_worker(task, *args, on_progress=on_progress, cancel_event=cancel_event, job_id=job_id)
    finally:
        for leftover in Path(folder).glob(f"bookforge-{job_id}-*.part"):
            _remove(leftover)


def _part_path(out):
    """A new name next to out that nothing else uses."""
    return Path(out).with_name(f"bookforge-{_JOB_ID}-{next(_PART_NUMBERS)}.part")


@contextmanager
def _part_file(out):
    """Yield a temporary sibling of out, and move it to out if the block succeeds."""
    partial = _part_path(out)
    try:
        yield partial
        os.replace(partial, out)
    finally:
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            pass  # MuPDF can keep a file it failed to open locked: _run_job() deletes it afterwards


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
    """Report progress. A callback that fails must never break or stall the job itself."""
    if on_progress is not None:
        try:
            on_progress(info)
        except Exception:
            pass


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
    if _CLOSING.is_set() or (cancel_event is not None and cancel_event.is_set()):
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


def _inside(path, folder):
    """Whether path, with links and ".." resolved, is inside folder."""
    try:
        return Path(path).resolve().is_relative_to(Path(folder).resolve())
    except (OSError, ValueError):
        return False


def _check_opf(src):
    """An .opf only lists a book's files, so those must be next to it, and nowhere else."""
    try:
        hrefs = [e.get("href") for e in ET.parse(src).iter() if e.tag.rsplit("}", 1)[-1] == "item"]
    except ET.ParseError:
        raise ConversionError("This .opf file is damaged")
    files = [_local_target(href, src.parent) for href in hrefs if href]
    if any(path is not None and not _inside(path, src.parent) for path in files):
        raise ConversionError("This .opf file lists files outside its own folder")
    if not any(path is not None and path.is_file() for path in files):
        raise ConversionError(OPF_UPLOAD_REASON)


_HREF_RE = re.compile(r"""(href\s*=\s*)("[^"]*"|'[^']*'|[^\s"'>]+)""", re.IGNORECASE)
_HTML_LINK_DEPTH = 5  # Calibre's default for --max-levels


def _link_path(value):
    """The decoded path part of an href, or None for a link to somewhere on the web."""
    value = re.sub(r"[\t\r\n]", "", html.unescape(value.strip("\"'"))).strip()
    value = unquote(re.split("[?#]", value, maxsplit=1)[0]).replace("\\", "/")
    if value.lower().startswith("file:"):
        return value
    return None if re.match(r"[a-zA-Z][a-zA-Z0-9+.-]+:", value) else value


def _local_target(value, folder):
    """The file an href in a page inside folder points to, or None if it isn't a local file."""
    path = _link_path(value)
    if not path:
        return None
    try:
        return Path(url2pathname(path[5:])) if path.lower().startswith("file:") else Path(folder) / path
    except (OSError, ValueError):
        return None


def _html_options(src):
    """Calibre adds pages that links lead to, even from outside the book's folder. If a page has
    such a link, stop following links at that page's level."""
    root, level, seen = src.parent, [src], {src}
    for depth in range(_HTML_LINK_DEPTH):
        following = []
        for page in level:
            for _, value in _HREF_RE.findall(page.read_text("utf-8", "replace")):
                try:
                    target = _local_target(value, page.parent)
                    if target is None or not target.is_file():
                        continue
                except (OSError, ValueError):
                    continue
                if not _inside(target, root):
                    return ("--max-levels", str(depth))
                if target not in seen and extension(target.name) in _HTML_EXTS:
                    seen.add(target)
                    following.append(target)
        level = following
    return ()


def _climbs_out(value, name):
    """Whether an href in the archive entry name leads outside the archive."""
    path = _link_path(value)
    if not path:
        return False
    depth = name.replace("\\", "/").count("/")
    for part in path.split("/"):
        depth += -1 if part == ".." else part not in ("", ".")
        if depth < 0:
            return True
    return False


def _without_outside_links(src, out, cancel_event=None):
    """Zipped books: point links that climb out of the archive nowhere. Returns the file to use."""
    changed = {}
    with zipfile.ZipFile(src) as z:
        entries = z.infolist()
        for info in entries:
            _check_cancel(cancel_event)
            if info.is_dir() or extension(info.filename) not in _HTML_EXTS | {"opf"}:
                continue
            try:
                text = z.read(info).decode("latin-1")  # any encoding survives the round trip
            except (zipfile.BadZipFile, zlib.error, EOFError):
                continue  # damaged: left for Calibre to judge
            fixed = _HREF_RE.sub(lambda m: m[1] + '"#"' if _climbs_out(m[2], info.filename) else m[0], text)
            if fixed != text:
                changed[info.filename] = fixed.encode("latin-1")
        if not changed:
            return src
        with zipfile.ZipFile(out, "w") as copy:
            for info in entries:
                _check_cancel(cancel_event)
                if info.is_dir():
                    continue
                fresh = zipfile.ZipInfo(info.filename, info.date_time)
                fresh.compress_type = info.compress_type
                if info.filename in changed:
                    copy.writestr(fresh, changed[info.filename])
                else:
                    with z.open(info) as source, copy.open(fresh, "w", force_zip64=True) as target:
                        _copy_stream(source, target, cancel_event)
    return out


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


def _run(cmd, cwd, timeout=900, on_progress=None, parse_calibre=False, watch_file=None, cancel_event=None,
         check=None):
    """Run a converter, reporting its progress. check() is called about once a second and may raise."""
    _check_cancel(cancel_event)
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    # Calibre prints PDFs with Chromium, which fails when the graphics card is busy and doesn't need it.
    env["QTWEBENGINE_CHROMIUM_FLAGS"] = (env.get("QTWEBENGINE_CHROMIUM_FLAGS", "") + " --disable-gpu").strip()
    proc = _spawn(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    tail = deque(maxlen=80)
    checked_lines = 0
    saw_drm = False

    def handle(raw):
        nonlocal saw_drm, checked_lines
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            return
        tail.append(line)
        if checked_lines < 200 and not saw_drm:
            checked_lines += 1
            saw_drm = bool(_DRM_RE.search(line))
        if parse_calibre:
            _parse_calibre_line(line, on_progress)

    def drain():
        # Whatever happens here, keep reading: a full pipe would hang the child until its timeout.
        buf = b""
        while chunk := proc.stdout.read(4096):
            *lines, buf = re.split(rb"\r\n|\r|\n", buf + chunk)
            for raw in lines:
                try:
                    handle(raw)
                except Exception:
                    pass
        handle(buf)

    drainer = threading.Thread(target=drain, daemon=True)
    drainer.start()
    deadline = time.monotonic() + timeout
    next_check = 0
    last_bytes = -1
    try:
        while proc.poll() is None:
            if not proc.stopped:
                _check_cancel(cancel_event)
            now = time.monotonic()
            if now >= deadline:
                raise ConversionError(f"{Path(cmd[0]).stem} took longer than {timeout // 60} minutes")
            try:
                proc.wait(timeout=min(0.25, deadline - now))
                break
            except subprocess.TimeoutExpired:
                pass
            if now < next_check:
                continue
            next_check = now + 1
            if check is not None:
                check()
            if watch_file is not None and on_progress is not None:
                try:
                    size = os.path.getsize(watch_file)
                except OSError:
                    size = -1
                if size > 0 and size != last_bytes:
                    last_bytes = size
                    _emit(on_progress, bytes=size)
    finally:
        _finish(proc)
        drainer.join(timeout=5)
        proc.stdout.close()
    if proc.stopped:
        raise ConversionError("Cancelled")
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
    if alias in _HTML_EXTS:
        options = (*options, *_html_options(staged))
    elif alias in _LINKED_ARCHIVES and zipfile.is_zipfile(staged):
        staged = _without_outside_links(staged, Path(work) / ("linked." + alias), cancel_event)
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


class _Budget:
    """What one job may unpack in total, nested archives included."""

    def __init__(self, src, folder=None):
        self.packed = max(os.path.getsize(src), 1)
        self.room = shutil.disk_usage(folder).free - _SPARE_DISK_BYTES if folder else None
        self.files = self.bytes = 0

    def add(self, size, files=1):
        self.files += files
        self.bytes += size
        self.check(self.files, self.bytes)

    def check(self, files, size):
        if files > MAX_UNPACKED_FILES:
            raise _TooBig(f"This archive holds more than {MAX_UNPACKED_FILES:,} files, too many to open safely")
        if size > MAX_UNPACKED_BYTES or (size > _RATIO_FREE_BYTES and size > self.packed * _MAX_UNPACK_RATIO):
            raise _TooBig(f"This archive would unpack to {size / 1024 ** 3:.1f} GB or more, too big to open safely")
        if self.room is not None and size > self.room:
            raise _TooBig("There is not enough free disk space to unpack this archive")


def _check_zip_size(src):
    """Refuse a zip bomb before anything, Calibre included, unpacks it."""
    if zipfile.is_zipfile(src):
        budget = _Budget(src)
        try:
            with zipfile.ZipFile(src) as z:
                for info in z.infolist():
                    budget.add(info.file_size)
        except zipfile.BadZipFile:
            pass  # reported by whatever opens it


def _folder_size(folder):
    """Return (files, bytes) under folder."""
    files = size = 0
    for parent, _, names in os.walk(folder):
        for name in names:
            try:
                size += os.path.getsize(os.path.join(parent, name))
            except OSError:
                continue
            files += 1
    return files, size


def _extract(src, dest, cancel_event=None, budget=None):
    """Unpack an archive, refusing any entry that would land outside dest.

    A damaged entry is left incomplete so that the rest can still be read."""
    _check_cancel(cancel_event)
    dest = Path(dest)
    budget = budget or _Budget(src, dest)
    if zipfile.is_zipfile(src):
        with zipfile.ZipFile(src) as z:
            entries = z.infolist()
            for info in entries:
                budget.add(info.file_size)
            if any(info.flag_bits & 1 for info in entries):
                raise ConversionError("This archive is password protected")
            for info in entries:
                _check_cancel(cancel_event)
                try:
                    z.extract(info, dest)  # zipfile strips drive letters and ".." itself
                except (zipfile.BadZipFile, zlib.error, EOFError):
                    continue
        return
    if tarfile.is_tarfile(src):
        with tarfile.open(src) as t:
            for member in t:
                _check_cancel(cancel_event)
                budget.add(member.size if member.isfile() else 0)
                t.extract(member, dest, filter="data")
        return
    seven = find_tool("7z")
    if not seven:
        raise ConversionError("7-Zip is needed for this comic archive (7-zip.org)")
    code, listing, _ = capture([seven, "l", "-slt", "-p-", str(src)], cwd=dest, timeout=300)
    entries = listing.decode("utf-8", "replace").partition("----------")[2]
    if re.search(r"^Encrypted = \+", entries, re.MULTILINE):
        raise ConversionError("This archive is password protected")
    budget.add(sum(map(int, re.findall(r"^Size = (\d+)", entries, re.MULTILINE))),
               files=len(re.findall(r"^Path = ", entries, re.MULTILINE)))

    def check():  # the sizes an archive states can be missing or wrong
        budget.check(*_folder_size(dest))

    try:
        _run([seven, "x", "-y", "-snl-", "-p-", f"-o{dest}", str(src)], str(dest),
             cancel_event=cancel_event, check=check)
    except _TooBig:
        raise
    except ConversionError as error:
        if str(error) == "Cancelled" or not _folder_size(dest)[1]:
            raise


# A zip holding exactly one of these is that book, zipped.
_ZIPPED_BOOK_EXTS = ALL_EXTS - IMAGE_EXTS - {"zip", "html", "htm", "txt", "md"}


def zip_contents(src):
    """Say what a plain .zip is, as (kind, entry name):
    "epub", "opf" (an unpacked e-book), "book" (one zipped book), "images", or "web" pages and text."""
    if not zipfile.is_zipfile(src):
        raise ConversionError("Not a valid zip file")
    with zipfile.ZipFile(src) as z:
        names = [n for n in z.namelist() if not n.endswith("/") and "__MACOSX" not in n.split("/")]
    if "mimetype" in names and "META-INF/container.xml" in names:
        return "epub", None
    exts = [extension(n) for n in names]
    if "opf" in exts:
        return "opf", None
    books = [n for n, ext in zip(names, exts) if ext in _ZIPPED_BOOK_EXTS]
    if len(books) == 1:
        return "book", books[0]
    if exts and sum(ext in IMAGE_EXTS for ext in exts) > len(exts) / 2:
        return "images", None
    return "web", None


def _copy_stream(source, target, cancel_event=None):
    while chunk := source.read(1 << 20):
        _check_cancel(cancel_event)
        target.write(chunk)


def extract_zipped_book(src, name, target, cancel_event=None):
    with zipfile.ZipFile(src) as z:
        if z.getinfo(name).flag_bits & 1:
            raise ConversionError("This archive is password protected")
        _Budget(src, Path(target).parent).add(z.getinfo(name).file_size)
        with z.open(name) as source, open(target, "wb") as out:
            _copy_stream(source, out, cancel_event)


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
    try:
        _run([exe, "-e", str(folder / "save_png.py"), "--", str(folder / "pages.txt")],
             str(folder), cancel_event=cancel_event)
    except ConversionError as error:
        if str(error) == "Cancelled":
            raise
        # Whatever it did not write now counts as a page that can't be read.
    return images


def _png_is_damaged(path):
    """MuPDF shows a PNG with broken pixel data as a blank page, so check its checksums."""
    with open(path, "rb") as handle:
        if handle.read(8) != b"\x89PNG\r\n\x1a\n":
            return False
        pixels = False
        while len(head := handle.read(8)) == 8:
            length, kind = int.from_bytes(head[:4]), head[4:]
            data, check = handle.read(length), handle.read(4)
            if kind == b"IEND":
                break
            if kind in (b"IHDR", b"PLTE", b"IDAT") and zlib.crc32(kind + data) != int.from_bytes(check):
                return True
            pixels = pixels or kind == b"IDAT"
        return not pixels


def image_sizes(path):
    """The [width, height] of every page of an image: a TIFF can have several. Raises if unreadable."""
    if _png_is_damaged(path):
        raise ConversionError("Image could not be read")
    with pymupdf.open(path) as doc:
        sizes = [[round(float(page.rect.width), 1), round(float(page.rect.height), 1)] for page in doc]
    if not sizes:
        raise ConversionError("Image could not be read")
    return sizes


def _collect_comic_images(src, folder, on_progress=None, cancel_event=None, start_pct=5, end_pct=20):
    """Extract a comic archive (including nested comics) and return images in reading order."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    _emit(on_progress, percent=start_pct, stage="Extracting comic archive")
    budget = _Budget(src, folder)
    _extract(src, folder, cancel_event=cancel_event, budget=budget)
    nested_list = sorted((p for p in folder.rglob("*") if p.is_file() and extension(p.name) in COMIC_EXTS),
                         key=_natural)
    span = max(end_pct - start_pct, 1)
    for idx, nested in enumerate(nested_list, 1):
        _check_cancel(cancel_event)
        pct = start_pct + int(span * idx / max(len(nested_list), 1))
        _emit(on_progress, percent=pct, stage="Extracting nested comics", done=idx, total=len(nested_list))
        inner = nested.with_name(nested.name + "_pages")
        inner.mkdir(exist_ok=True)
        _extract(nested, inner, cancel_event=cancel_event, budget=budget)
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
    with pymupdf.open() as book:
        for idx, image in enumerate(images, 1):
            _check_cancel(cancel_event)
            try:
                image_sizes(image)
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


def _needs_7zip(src, ext):
    """RAR and 7z comics can only be unpacked by 7-Zip. Without it, Calibre has to convert them."""
    return (ext in {"cbr", "cb7"} and not find_tool("7z")
            and not zipfile.is_zipfile(src) and not tarfile.is_tarfile(src))


def _comic_to_pdf(src, out, work, on_progress=None, cancel_event=None, pages=None):
    ext = extension(src.name)
    if not pages and _needs_7zip(src, ext):
        # --no-process keeps the pages untouched.
        return _calibre(src, out, ext, work, out_format="pdf", options=("--no-process",),
                        on_progress=on_progress, cancel_event=cancel_event)
    images = pages or _collect_comic_images(src, Path(work) / "pages", on_progress=on_progress,
                                            cancel_event=cancel_event, start_pct=5, end_pct=15)
    _images_to_pdf(images, out, work, on_progress=on_progress, start_pct=15, end_pct=95,
                   cancel_event=cancel_event)


def _opf_to_pdf(src, out, work, on_progress=None, cancel_event=None):
    _check_opf(src)
    _calibre(src, out, "opf", work, out_format="pdf", on_progress=on_progress, cancel_event=cancel_event)


def _extract_azw4_pdf(src, out, on_progress=None, cancel_event=None):
    """Print Replica books are a PDF in a Kindle wrapper: take the PDF out unchanged."""
    _emit(on_progress, percent=20, stage="Extracting embedded PDF")
    if not os.path.getsize(src):
        return False
    with open(src, "rb") as handle:
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
            start, end = data.find(b"%PDF-"), data.rfind(b"%%EOF")
        if not 0 <= start < end:
            return False
        handle.seek(start)
        left = end + 5 - start
        with open(out, "wb") as target:
            while left > 0 and (chunk := handle.read(min(left, 1 << 20))):
                _check_cancel(cancel_event)
                target.write(chunk)
                left -= len(chunk)
    _emit(on_progress, percent=95, stage="Extracted embedded PDF")
    return True


def _azw4_to_pdf(src, out, work, on_progress=None, cancel_event=None):
    if not _extract_azw4_pdf(src, out, on_progress=on_progress, cancel_event=cancel_event):
        _calibre(src, out, "azw4", work, out_format="pdf", on_progress=on_progress, cancel_event=cancel_event)


def _djvu_page_count(djvu_path, work, cancel_event=None):
    exe = find_tool("djvused")
    if not exe:
        return 0
    _check_cancel(cancel_event)
    code, out, _ = capture([exe, "-e", "n", str(djvu_path)], cwd=work, timeout=60)
    count = out.decode("ascii", "replace").strip()
    return int(count) if code == 0 and count.isdecimal() else 0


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
    with pymupdf.open() as merged:
        for start in range(1, total + 1, batch_size):
            _check_cancel(cancel_event)
            end = min(total, start + batch_size - 1)
            chunk_pdf = Path(work) / f"djvu_{start}_{end}.pdf"
            spec = f"{start}" if start == end else f"{start}-{end}"
            _run([exe, "-format=pdf", "-quality=85", f"-page={spec}", "input.djvu", chunk_pdf.name],
                 work, timeout=900, cancel_event=cancel_event)
            with pymupdf.open(chunk_pdf) as part:
                merged.insert_pdf(part)
            chunk_pdf.unlink(missing_ok=True)
            pct = int(94 * end / total)
            _emit(on_progress, percent=pct, stage="Converting DjVu to PDF", done=end, total=total)
        _emit(on_progress, percent=96, stage="Saving PDF", done=total, total=total)
        merged.save(out, garbage=3, deflate=True)


def _open_document(src, filetype=None):
    """Open a document for a conversion, laid out like the reader shows it."""
    doc = pymupdf.open(src, filetype=filetype) if filetype else pymupdf.open(src)
    try:
        if doc.needs_pass:
            raise ConversionError("This file is password protected")
        if doc.is_reflowable:
            doc.layout(width=_LAYOUT_WIDTH, height=_LAYOUT_HEIGHT, fontsize=_LAYOUT_FONTSIZE)
        return doc
    except BaseException:
        doc.close()
        raise


def _mupdf_to_pdf(src, out, filetype=None, on_progress=None, cancel_event=None):
    _check_cancel(cancel_event)
    _emit(on_progress, percent=10, stage="Opening document")
    with _open_document(src, filetype) as doc:
        _emit(on_progress, percent=25, stage="Laying out pages")
        pages = doc.page_count
        _emit(on_progress, percent=50, stage="Rendering PDF", done=0, total=pages)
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


def _zip_to_pdf(src, out, work, on_progress=None, cancel_event=None, pages=None):
    """A plain .zip: a zipped book, a zipped web page, or a folder of page images."""
    kind, name = zip_contents(src)
    if kind == "epub":
        _convert_to_pdf(src, out, "epub", work, on_progress=on_progress, cancel_event=cancel_event)
    elif kind == "book":
        inner_ext = extension(name)
        inner = Path(work) / ("inner." + inner_ext)
        extract_zipped_book(src, name, inner, cancel_event)
        _convert_to_pdf(inner, out, inner_ext, work, on_progress=on_progress, cancel_event=cancel_event)
    elif kind == "images":
        _comic_to_pdf(src, out, work, on_progress=on_progress, cancel_event=cancel_event, pages=pages)
    else:  # Calibre reads any other zip as a zipped OEB, HTML or text book.
        _calibre(src, out, "oebzip", work, out_format="pdf", on_progress=on_progress, cancel_event=cancel_event)


def _convert_to_pdf(src, out, ext, work, on_progress=None, cancel_event=None, pages=None):
    """pages: the book's page images, if they are unpacked already."""
    _check_cancel(cancel_event)
    _check_kindle_magic(src, ext)
    _check_zip_size(src)
    if ext == "pdf":
        _copy_with_progress(src, out, on_progress=on_progress, cancel_event=cancel_event, stage="Copying PDF")
    elif ext == "azw4":
        _azw4_to_pdf(src, out, work, on_progress=on_progress, cancel_event=cancel_event)
    elif ext == "opf":
        _opf_to_pdf(src, out, work, on_progress=on_progress, cancel_event=cancel_event)
    elif ext in COMIC_EXTS:
        _comic_to_pdf(src, out, work, on_progress=on_progress, cancel_event=cancel_event, pages=pages)
    elif ext in DJVU_EXTS:
        _djvu_to_pdf(src, out, work, on_progress=on_progress, cancel_event=cancel_event)
    elif ext in IMAGE_EXTS:
        _images_to_pdf(pages or [src], out, work, on_progress=on_progress, cancel_event=cancel_event)
    elif ext in MUPDF_EXTS:
        _mupdf_to_pdf(src, out, on_progress=on_progress, cancel_event=cancel_event)
    elif ext == "zip":
        _zip_to_pdf(src, out, work, on_progress=on_progress, cancel_event=cancel_event, pages=pages)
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
    with _open_document(path, "pdf") as check:
        if not check.page_count:
            raise ConversionError("Conversion produced an empty document")
        return check.page_count


def _verify_epub(path):
    with _open_document(path, "epub") as check:
        if not check.page_count:
            raise ConversionError("Conversion produced an empty EPUB")
        return check.page_count


def _check_supported(src):
    ext = extension(src.name)
    if ext in UNSUPPORTED:
        raise ConversionError(UNSUPPORTED[ext])
    if ext not in ALL_EXTS:
        raise ConversionError(f"Unsupported file type: .{ext or '(none)'}")
    _check_kindle_magic(src, ext)
    return ext


@contextmanager
def _readable_errors(what):
    try:
        yield
    except ConversionError:
        raise
    except Exception as error:
        raise ConversionError(f"{what}: {error}")


# to_pdf, to_epub and export_to run these in a worker process, which is why they take no lock.

def _to_pdf(src, out, on_progress=None, cancel_event=None):
    src, out = Path(src), Path(out)
    ext = _check_supported(src)
    with _readable_errors("Could not convert"), _part_file(out) as partial:
        with tempfile.TemporaryDirectory(prefix="w", ignore_cleanup_errors=True) as work:
            _convert_to_pdf(src, partial, ext, work, on_progress=on_progress, cancel_event=cancel_event)
        _check_cancel(cancel_event)
        _emit(on_progress, percent=98, stage="Verifying PDF")
        pages = _verify_pdf(partial)
    _emit(on_progress, percent=100, stage="Complete", done=pages, total=pages)


def to_pdf(src, out, on_progress=None, cancel_event=None):
    """Convert src into the PDF file out. Raises ConversionError with a readable reason."""
    src, out = Path(src).resolve(), Path(out).resolve()
    with _readable_errors("Could not convert"):
        _check_supported(src)
        _run_job("convert._to_pdf", out.parent, src, out, on_progress=on_progress, cancel_event=cancel_event)


def _convert_via_pdf(src, out, ext, work, target_fmt, on_progress=None, cancel_event=None, pages=None):
    temp_pdf = Path(work) / "intermediate.pdf"
    _convert_to_pdf(src, temp_pdf, ext, work, pages=pages,
                    on_progress=_scaled_progress(on_progress, 0, 48), cancel_event=cancel_event)
    _check_cancel(cancel_event)
    _calibre(temp_pdf, out, "pdf", work, out_format=target_fmt,
             on_progress=_scaled_progress(on_progress, 48, 97), cancel_event=cancel_event)


def _is_readable_epub(path):
    try:
        return _verify_epub(path) > 0
    except Exception:
        return False


def _convert_to_calibre_target(src, out, ext, work, target_fmt, on_progress=None, cancel_event=None, pages=None):
    """Convert src into a Calibre-supported format (epub, azw3, mobi, docx, txt, fb2, rtf)."""
    _check_cancel(cancel_event)
    _check_kindle_magic(src, ext)
    _check_zip_size(src)

    if target_fmt == "epub" and ext == "epub" and _is_readable_epub(src):
        _copy_with_progress(src, out, on_progress=on_progress, cancel_event=cancel_event, stage="Copying EPUB")
        return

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
            _run([find_tool("djvutxt"), "input.djvu", "out.txt"], work,
                 timeout=900, on_progress=on_progress, cancel_event=cancel_event)
            shutil.move(Path(work) / "out.txt", out)
            _emit(on_progress, percent=95, stage="Finished extracting text")
            return
        _convert_via_pdf(src, out, ext, work, target_fmt, on_progress=on_progress, cancel_event=cancel_event)
        return

    if ext in COMIC_EXTS or ext in IMAGE_EXTS:
        if not pages and _needs_7zip(src, ext):
            _calibre(src, out, ext, work, out_format=target_fmt,
                     on_progress=on_progress, cancel_event=cancel_event)
            return
        _convert_via_pdf(src, out, ext, work, target_fmt, on_progress=on_progress,
                         cancel_event=cancel_event, pages=pages)
        return

    if ext in MUPDF_EXTS:
        _convert_via_pdf(src, out, ext, work, target_fmt, on_progress=on_progress, cancel_event=cancel_event)
        return

    if ext == "azw4":
        temp_pdf = Path(work) / "azw4.pdf"
        if _extract_azw4_pdf(src, temp_pdf, on_progress=_scaled_progress(on_progress, 0, 20),
                             cancel_event=cancel_event):
            _calibre(temp_pdf, out, "pdf", work, out_format=target_fmt,
                     on_progress=_scaled_progress(on_progress, 20, 97), cancel_event=cancel_event)
        else:
            _calibre(src, out, "azw4", work, out_format=target_fmt,
                     on_progress=on_progress, cancel_event=cancel_event)
        return

    if ext == "zip":
        kind, name = zip_contents(src)
        if kind == "epub":
            return _convert_to_calibre_target(src, out, "epub", work, target_fmt,
                                              on_progress=on_progress, cancel_event=cancel_event)
        if kind == "book":
            inner_ext = extension(name)
            inner = Path(work) / ("inner." + inner_ext)
            extract_zipped_book(src, name, inner, cancel_event)
            return _convert_to_calibre_target(inner, out, inner_ext, work, target_fmt,
                                              on_progress=on_progress, cancel_event=cancel_event)
        if kind == "images":
            return _convert_via_pdf(src, out, "cbz", work, target_fmt, on_progress=on_progress,
                                    cancel_event=cancel_event, pages=pages)
        ext = "oebzip"

    _calibre(src, out, ext, work, out_format=target_fmt,
             on_progress=on_progress, cancel_event=cancel_event)


def _to_epub(src, out, on_progress=None, cancel_event=None):
    src, out = Path(src), Path(out)
    ext = _check_supported(src)
    with _readable_errors("Could not convert to EPUB"), _part_file(out) as partial:
        with tempfile.TemporaryDirectory(prefix="w", ignore_cleanup_errors=True) as work:
            _convert_to_calibre_target(src, partial, ext, work, "epub",
                                       on_progress=on_progress, cancel_event=cancel_event)
        _check_cancel(cancel_event)
        _emit(on_progress, percent=98, stage="Verifying EPUB")
        pages = _verify_epub(partial)
    _emit(on_progress, percent=100, stage="Complete", done=pages, total=pages)
    return pages


def to_epub(src, out, on_progress=None, cancel_event=None):
    """Convert src into a fast reading-copy EPUB at out."""
    src, out = Path(src).resolve(), Path(out).resolve()
    with _readable_errors("Could not convert to EPUB"):
        _check_supported(src)
        _run_job("convert._to_epub", out.parent, src, out, on_progress=on_progress, cancel_event=cancel_event)


def _png_chunk(kind, data):
    crc = zlib.crc32(data, zlib.crc32(kind))
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)


def encode_page(pix, *, archive=False):
    """Lossless PNG for opaque RGB pages. Compress a scanline at a time without a full filtered copy."""
    if pix.n != 3 or pix.alpha or pix.stride != pix.width * 3:
        return pix.tobytes("png")
    samples = pix.samples_mv
    stride = pix.stride
    color_type = 2  # RGB
    if archive:
        # For monochrome book pages, store one channel only if all three are identical.
        step = max(1, len(samples) // 3000) * 3
        probe = samples[::step]
        if probe != samples[1::step] or probe != samples[2::step]:
            return pix.tobytes("png")
        rgb = pix.samples
        gray = rgb[::3]
        if gray != rgb[1::3] or gray != rgb[2::3]:
            return pix.tobytes("png")
        del rgb
        samples = memoryview(gray)
        stride = pix.width
        color_type = 0
    header = struct.pack(">IIBBBBB", pix.width, pix.height, 8, color_type, 0, 0, 0)
    resolution = struct.pack(">IIB", round(pix.xres / 0.0254), round(pix.yres / 0.0254), 1)
    compressor = zlib.compressobj(4 if archive else 2)
    compressed = bytearray()
    for start in range(0, len(samples), stride):
        # Filter 0 stores original pixels and skips a per-pixel predictor on the local display path.
        compressed.extend(compressor.compress(b"\0" + samples[start:start + stride]))
    compressed.extend(compressor.flush())
    return b"".join((b"\x89PNG\r\n\x1a\n", _png_chunk(b"IHDR", header),
                     _png_chunk(b"pHYs", resolution), _png_chunk(b"IDAT", compressed),
                     _png_chunk(b"IEND", b"")))


def _page_png(page):
    """One page of an image file at its own resolution."""
    info = max(page.get_image_info(), key=lambda i: i["width"] * i["height"])
    zoom = max(info["width"], info["height"]) / max(page.rect.width, page.rect.height)
    space = pymupdf.csGRAY if info["colorspace"] == 1 else pymupdf.csRGB
    return page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), colorspace=space, alpha=False).tobytes("png")


def _tiff_pages(path):
    """The pages of a multi-page TIFF as PNG data, one at a time. Yields nothing for other images."""
    with open(path, "rb") as handle:
        if handle.read(4)[:3] not in (b"II*", b"II+", b"MM\0"):
            return
    try:
        doc = pymupdf.open(path)
    except Exception:
        return  # damaged: packed as it is
    with doc:
        if doc.page_count > 1:
            for page in doc:
                yield _page_png(page)


def _pack_images_to_cbz(images, out, on_progress=None, cancel_event=None, start_pct=20, end_pct=97):
    total = len(images)
    if not total:
        raise ConversionError("No readable images found")
    digits = max(4, len(str(total)))
    span = max(end_pct - start_pct, 1)
    number = 0
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as zf:
        for idx, image in enumerate(images, 1):
            _check_cancel(cancel_event)
            first = number
            for png in _tiff_pages(image):  # comic readers only show a TIFF's first page
                _check_cancel(cancel_event)
                number += 1
                zf.writestr(f"{number:0{digits}d}.png", png)
            if number == first:
                number += 1
                zf.write(image, f"{number:0{digits}d}{image.suffix.lower() or '.img'}")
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
            _run([ddjvu, "-format=ppm", f"-page={idx}", "input.djvu", ppm.name],
                 work, timeout=300, cancel_event=cancel_event)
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
    with _open_document(src, filetype) as doc:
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
                png = encode_page(page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False), archive=True)
                zf.writestr(f"{idx + 1:0{digits}d}.png", png)
                pct = start_pct + int(span * (idx + 1) / total)
                _emit(on_progress, percent=pct, stage="Packing CBZ", done=idx + 1, total=total)


def reader_pages(folder):
    """Read a reader_pages folder's manifest. Returns (page entries, whether every page is the original)."""
    folder = Path(folder)
    try:
        data = json.loads((folder / "manifest.json").read_text("utf-8"))
        pages = [{"file": str(e["file"]), "w": float(e["w"]), "h": float(e["h"]), "page": int(e.get("page", 0))}
                 for e in data["pages"]]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ConversionError("This book's page list is damaged. Convert the book again.")
    for name in {page["file"] for page in pages}:
        if name in ("", ".", "..") or re.search(r'[\\/:]', name) or not _inside(folder / name, folder):
            raise ConversionError("This book's page list points outside the book. Convert the book again.")
    return pages, data.get("original") is True


def _hint_pages(hint):
    """The page images in a reader_pages folder, as (paths, whether they are all the originals)."""
    try:
        pages, original = reader_pages(hint)
    except (OSError, ConversionError):
        return None, False
    files = [hint / name for name in dict.fromkeys(page["file"] for page in pages)]
    return (files, original) if files and all(file.is_file() for file in files) else (None, False)


# What MuPDF renders straight from the source, exactly as the reader shows it.
_DIRECT_CBZ = {
    "pdf": "pdf", "epub": "epub", "kepub": "epub", "ibooks": "epub",
    "xps": "xps", "oxps": "oxps", "svg": "svg", "fb2": "fb2",
    "txt": "txt", "text": "txt", "html": "html", "htm": "html",
    "xhtml": "xhtml", "xhtm": "html", "shtml": "html", "shtm": "html",
}


def _to_cbz(src, out, ext, work, on_progress=None, cancel_event=None, hint=None):
    _check_cancel(cancel_event)
    _check_zip_size(src)
    job = {"on_progress": on_progress, "cancel_event": cancel_event}
    kind, name = zip_contents(src) if ext == "zip" else (None, None)
    hint_ext = extension(hint.name) if hint is not None and hint.is_file() else None

    if ext == "cbz" and zipfile.is_zipfile(src):
        return _copy_with_progress(src, out, stage="Copying CBZ", **job)

    if ext in COMIC_EXTS or kind == "images":
        # The reader's copies are only good enough if nothing was dropped or re-encoded.
        pages, original = _hint_pages(hint) if hint is not None and hint.is_dir() else (None, False)
        if pages and original:
            return _pack_images_to_cbz(pages, out, start_pct=0, **job)
        if _needs_7zip(src, ext):
            pdf = hint
            if hint_ext != "pdf":
                pdf = Path(work) / "comic.pdf"
                _calibre(src, pdf, ext, work, out_format="pdf", options=("--no-process",),
                         on_progress=_scaled_progress(on_progress, 0, 45), cancel_event=cancel_event)
            return _render_mupdf_to_cbz(pdf, out, filetype="pdf", start_pct=45, **job)
        images = _collect_comic_images(src, Path(work) / "pages", start_pct=0, end_pct=20, **job)
        return _pack_images_to_cbz(images, out, **job)

    if ext in IMAGE_EXTS:
        return _pack_images_to_cbz([src], out, start_pct=0, **job)

    if ext in DJVU_EXTS:  # a PDF made from it has lost quality
        return _render_djvu_to_cbz(src, out, work, **job)

    # The reader made its own EPUB because MuPDF can't show the source, so it has the same pages.
    if hint_ext == "epub" or (hint_ext == "pdf" and ext not in _DIRECT_CBZ):
        return _render_mupdf_to_cbz(hint, out, filetype=hint_ext, **job)

    if kind == "epub":
        return _render_mupdf_to_cbz(src, out, filetype="epub", **job)
    if kind == "book":
        inner = Path(work) / ("inner." + extension(name))
        extract_zipped_book(src, name, inner, cancel_event)
        return _to_cbz(inner, out, extension(name), work, **job)
    if ext in _DIRECT_CBZ:
        return _render_mupdf_to_cbz(src, out, filetype=_DIRECT_CBZ[ext], **job)

    # Fall back via PDF for other formats (e.g. AZW3, MOBI, DOCX, RTF, etc.).
    temp_pdf = Path(work) / "export.pdf"
    _convert_to_pdf(src, temp_pdf, ext, work,
                    on_progress=_scaled_progress(on_progress, 0, 45), cancel_event=cancel_event)
    _render_mupdf_to_cbz(temp_pdf, out, filetype="pdf", start_pct=45, **job)


def _verify_cbz(path):
    if not zipfile.is_zipfile(path):
        raise ConversionError("Conversion produced an invalid CBZ archive")
    with zipfile.ZipFile(path) as zf:
        count = sum(1 for info in zf.infolist() if not info.is_dir())
        if not count:
            raise ConversionError("Conversion produced an empty CBZ archive")
        return count


def _write_export(src, out, ext, fmt, hint, work, on_progress=None, cancel_event=None):
    """Write src as fmt to out, taking what it can from hint, the reader's copy of the book."""
    job = {"on_progress": on_progress, "cancel_event": cancel_event}
    hint_ext = extension(hint.name) if hint is not None and hint.is_file() else None
    pages = None
    if hint is not None and hint.is_dir() and (ext in COMIC_EXTS | IMAGE_EXTS or ext == "zip"):
        pages, _ = _hint_pages(hint)  # as good as the source: PNG copies of WebP pages are lossless

    if fmt == "cbz":
        _to_cbz(src, out, ext, work, hint=hint, **job)
    elif fmt == ext != "epub":
        _copy_with_progress(src, out, stage=f"Copying {fmt.upper()}", **job)
    elif fmt == hint_ext and fmt in ("pdf", "epub") and not (ext == "epub" and _is_readable_epub(src)):
        _copy_with_progress(hint, out, stage=f"Copying {fmt.upper()}", **job)
    elif fmt == "pdf":
        _convert_to_pdf(src, out, ext, work, pages=pages, **job)
    else:
        # Calibre always gets the source. Going through reader.epub is no faster, and Calibre
        # changes a book each time: its FB2 then gains a made-up cover, for example.
        _convert_to_calibre_target(src, out, ext, work, fmt, pages=pages, **job)


def _export_to(src, out, fmt, hint, on_progress=None, cancel_event=None):
    src, out = Path(src), Path(out)
    ext = _check_supported(src)
    verify = {"pdf": _verify_pdf, "epub": _verify_epub, "cbz": _verify_cbz}.get(fmt)
    for source in ([Path(hint)] if hint else []) + [None]:
        try:
            with _readable_errors(f"Could not export to {fmt.upper()}"), _part_file(out) as partial:
                with tempfile.TemporaryDirectory(prefix="w", ignore_cleanup_errors=True) as work:
                    _write_export(src, partial, ext, fmt, source, work, on_progress, cancel_event)
                _check_cancel(cancel_event)
                if not partial.is_file() or partial.stat().st_size == 0:
                    raise ConversionError(f"Conversion produced an empty {fmt.upper()} file")
                _emit(on_progress, percent=98, stage=f"Verifying {fmt.upper()}")
                count = {}
                if verify:
                    pages = verify(partial)
                    count = {"done": pages, "total": pages}
            _emit(on_progress, percent=100, stage="Complete", **count)
            return
        except ConversionError as error:
            if source is None or str(error) == "Cancelled":
                raise  # otherwise the reader's copy was no good: use the source alone


def export_to(src, out, target_fmt, on_progress=None, cancel_event=None, reader_hint=None):
    """Export src to target_fmt (one of EXPORT_FORMATS) at out with progress and cancel support.

    reader_hint is the reader's own copy of this book (reader.epub, reader.pdf or reader_pages),
    used to save time where the result is as good as from src."""
    fmt = (target_fmt or "").lower().lstrip(".")
    if fmt not in EXPORT_FORMATS:
        raise ConversionError(f"Unsupported export format: {target_fmt}")
    src, out = Path(src).resolve(), Path(out).resolve()
    hint = Path(reader_hint).resolve() if reader_hint else None
    if hint is not None and (hint == src or not hint.exists()):
        hint = None
    with _readable_errors(f"Could not export to {fmt.upper()}"):
        _check_supported(src)
        _run_job("convert._export_to", out.parent, src, out, fmt, hint,
                 on_progress=on_progress, cancel_event=cancel_event)
