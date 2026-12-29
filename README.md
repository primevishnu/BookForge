<p align="center">
  <img src="bookforge/assets/bookforge.png" alt="BookForge icon" width="96" height="96">
</p>

<h1 align="center">BookForge</h1>

<p align="center">
  Local-first Windows desktop e-book reader and on-demand converter — <strong>67 input formats</strong>, instant reading, SQLite-backed library &amp; bookmarks, and live <strong>0%–100%</strong> conversion tracking.
</p>

---

## Highlights

- **Direct & fast reading** — Opens books without forcing slow PDF conversions up front:
  - **PyMuPDF native:** `PDF`, `EPUB`, `KEPUB`, `iBooks`, `FB2`, `MOBI`, `AZW`, `PRC`, `TXT`, `HTML`, `XHTML`, `XPS`, `OXPS`, `SVG`
  - **Direct DjVu:** `DJVU`, `DJV` rendered page-by-page via DjVuLibre (with text extraction &amp; search)
  - **Direct comics &amp; images:** `CBZ`, `CBR`, `CB7`, `CBT`, `CBC`, image ZIPs, and single images (including WebP decoding)
  - **Fast EPUB reader prep:** Obscure / Kindle KF8 / Office formats (e.g. `AZW3`, `LIT`, `LRF`, `PDB`, `CHM`, `DOCX`, `ODT`, `RTF`, `MD`) convert to a lightweight `reader.epub` instead of slow QtWebEngine PDF rendering — e.g. a 5-book AZW3 bundle prepares in ~20s and opens 3,793 pages in 0.03s.
  - **AZW4:** Extracts the embedded PDF directly.
- **On-demand conversion** — Convert any book at will from the card, reader toolbar, or `Ctrl+K` palette to:
  `PDF` · `EPUB` · `AZW3` · `MOBI` · `DOCX` · `TXT` · `FB2` · `RTF` · `CBZ`
- **Live 0%–100% tracking** — Real-time percentages, progress bars, conversion stages, page/byte counters, and elapsed timers on library cards, in the sidebar (`In progress` / `Conversions`), in the Convert dialog, and in the reader toolbar. Supports **Cancel**, **Retry**, **Download**, and **Download original**.
- **Built-in reader** — Table of contents, full-text search, selectable text layer, zoom &amp; fit-width, dark / light / sepia themes, and exact position restore (page + scroll offset + zoom).
- **SQLite database** — Tracks books, exact reading progress, bookmarks, export jobs, and app settings (theme, sidebar state, window bounds) in `library/bookforge.db` (WAL mode, foreign keys, cascade deletes). Auto-migrates legacy `meta.json` libraries.
- **Native Windows desktop app** — Runs inside an Edge WebView2 window (`pywebview`) with a custom multi-resolution `.ico` icon, AppUserModelID taskbar identity, and a tiny C# GUI launcher (`BookForge.exe`) with zero console window.
- **Clean, readable library folders** — Stores files by original book title (never hashes):
  ```text
  library/
    bookforge.db
    <Book Title>/
      <Book Title>.<ext>          # original uploaded file
      Converted/
        <Book Title>.pdf          # on-demand exports
        <Book Title>.epub
  ```
- **Local &amp; private** — Binds to `127.0.0.1` only. Zero cloud uploads, zero telemetry, and everything (venv, converters, WebView2 cache, library) stays inside the BookForge folder.

## Supported Formats

**67 input extensions:**

| Category | Extensions |
| --- | --- |
| E-books &amp; documents (40) | `azw`, `azw3`, `azw4`, `chm`, `docm`, `docx`, `epub`, `fb2`, `fbz`, `htm`, `html`, `htmlz`, `ibooks`, `kepub`, `kf8`, `lit`, `lrf`, `markdown`, `md`, `mobi`, `odt`, `oebzip`, `pdb`, `pml`, `pmlz`, `pobi`, `prc`, `rb`, `rtf`, `shtm`, `shtml`, `snb`, `tcr`, `text`, `textile`, `txt`, `txtz`, `updb`, `xhtm`, `xhtml` |
| Comics (5) | `cb7`, `cbc`, `cbr`, `cbt`, `cbz` |
| Images (15) | `bmp`, `gif`, `jfif`, `jp2`, `jpeg`, `jpg`, `jpx`, `pbm`, `pgm`, `png`, `pnm`, `ppm`, `tif`, `tiff`, `webp` |
| Fixed-layout / Vector (3) | `oxps`, `svg`, `xps` |
| DjVu (2) | `djv`, `djvu` |
| Archives / PDF (2) | `pdf`, `zip` (EPUB, OPF bundle, single embedded book, image folder, or zipped HTML) |

A lone `.opf` only lists a book's files, so zip the whole book folder and add that. The batch command also accepts an `.opf` that sits next to its files.

**On-demand export targets (9):** `pdf`, `epub`, `azw3`, `mobi`, `docx`, `txt`, `fb2`, `rtf`, `cbz`.

**Unsupported formats:**
- DRM-protected books (BookForge does not remove DRM).
- Kindle KFX (`.kfx`, `.azw8`) and Topaz (`.azw1`, `.tpz`).
- ACE comic archives (`.cba`) — re-pack as `.cbz`.
- Legacy binary Word `.doc` and PowerPoint files.

## Requirements &amp; Setup

- **OS:** Windows 10/11 (64-bit) with Edge WebView2 Runtime (pre-installed on Windows 11).
- **Python:** 64-bit Python 3.12+.
- **Internet:** Only for first-time setup to download packages, Calibre, DjVuLibre and (if needed) 7-Zip into the local folder (nothing is installed system-wide).
- **7-Zip:** Used to unpack DjVuLibre and read `.cbr`/`.cb7` comics. Setup uses your installed copy, or downloads a portable one into `tools\`.

### First-time setup

```bat
python setup.py
```

`setup.py` creates `.venv\`, installs `PyMuPDF` and `pywebview` (`requirements.txt`), and unpacks **Calibre** and **DjVuLibre** into `tools\`. Check an existing install with:

```bat
.venv\Scripts\python.exe setup.py --check
```

### Build the native launcher (`BookForge.exe`)

Uses the built-in .NET Framework C# compiler on Windows (no Visual Studio required):

```bat
C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /target:winexe /optimize+ /nologo /r:System.Windows.Forms.dll /win32icon:bookforge\assets\bookforge.ico /out:BookForge.exe launcher\BookForgeLauncher.cs
```

To regenerate the icon assets (`bookforge.png` and `bookforge.ico` at 16–256 px) from `bookforge\assets\bookforge.svg`:

```bat
.venv\Scripts\python.exe launcher\make_icon.py
```

## Usage

### Desktop app

Double-click **`BookForge.exe`** (or run `start.bat` as a fallback). Closing the app window cleanly stops the local server and cancels any active background subprocesses.

Optional CLI flags:

```bat
.venv\Scripts\python.exe -m bookforge --browser     :: Open in Edge/Chrome --app window
.venv\Scripts\python.exe -m bookforge --no-window   :: Run server only
.venv\Scripts\python.exe -m bookforge --port 8765   :: Custom localhost port
```

### Batch convert CLI

Convert files or entire folder trees directly to PDF without opening the UI:

```bat
.venv\Scripts\python.exe -m bookforge convert "C:\Books\novel.epub" "C:\Comics" -o "C:\PDFs"
```

### Keyboard shortcuts

| Shortcut | Action |
| --- | --- |
| `Ctrl+K` | Command palette (search books, jump to page, theme, convert, bookmarks) |
| `Ctrl+B` | Toggle library sidebar |
| `Ctrl+F` | Open contents &amp; search in book |
| `Ctrl+D` / `B` | Bookmark current page (in reader) |
| `+` / `-` / `0` | Zoom in / out / fit width |
| `←` / `→` | Previous / next page |
| `Esc` | Close active dialog or exit reader |

## Project Structure

```text
BookForge/
  bookforge/
    __main__.py          # CLI entry point, batch mode, native/fallback launcher
    desktop.py           # pywebview (Edge WebView2) window, icon & bounds persistence
    server.py            # Localhost HTTP API, dual worker pools, cancellation, migration
    db.py                # Thread-safe SQLite layer (WAL, books/exports/bookmarks/settings)
    reader.py            # Unified direct reader (MuPDF, DjVuLibre, comics/images, fast EPUB)
    convert.py           # On-demand export engine & 0–100% progress streaming
    assets/              # bookforge.svg, bookforge.png, bookforge.ico
    static/              # index.html, style.css, app.js (dark/light/sepia UI, zero innerHTML)
  launcher/
    BookForgeLauncher.cs # Native WinForms GUI launcher -> BookForge.exe
    make_icon.py         # Multi-resolution PNG-in-ICO generator
  tests/
    test_server.py       # HTTP API, security, SQLite migration, bookmarks & export tests
    test_formats.py      # Format conversion test suite
    test_reader.py       # Reading, exports and responsiveness tests
    test_desktop.py      # Window bounds, downloads and setup tests
  setup.py               # Portable environment & converter bootstrapper
  requirements.txt       # PyMuPDF, pywebview
  start.bat              # Fallback batch launcher
```

## Security

- Listens strictly on `127.0.0.1` with `SO_EXCLUSIVEADDRUSE`.
- Validates `Host`, `Origin`, `Sec-Fetch-Site`, and requires `X-BookForge: 1` on mutating requests to block DNS rebinding and CSRF.
- Enforces strict path containment, `Content-Length` checks, upload timeouts/limits, and `X-Content-Type-Options: nosniff` / `Cross-Origin-Resource-Policy: same-origin` / `Content-Security-Policy: frame-ancestors 'none'`.
- Frontend uses `el()` DOM creation exclusively (zero `innerHTML`).

## Running Tests

```bat
.venv\Scripts\python.exe -m unittest -v tests.test_server
.venv\Scripts\python.exe -m unittest -v tests.test_formats
.venv\Scripts\python.exe -m unittest -v tests.test_reader
.venv\Scripts\python.exe -m unittest -v tests.test_desktop
```

## License

Personal project — check Calibre (GPLv3), DjVuLibre (GPLv2), PyMuPDF (AGPLv3 / commercial), and pywebview (BSD) licenses if redistributing bundled binaries.
