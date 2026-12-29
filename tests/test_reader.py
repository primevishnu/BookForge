"""Reading layer: every reader kind, exports, and staying responsive while conversions run.

Run:  .venv\\Scripts\\python -m unittest tests.test_reader -v
"""
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Keep Calibre's settings inside a throwaway folder instead of the user profile.
_CONFIG = tempfile.mkdtemp(prefix="bf-calibre-config-")
os.environ["CALIBRE_CONFIG_DIRECTORY"] = _CONFIG

import pymupdf  # noqa: E402

from bookforge import convert, reader  # noqa: E402

WORKERS = 6
MARK = "ZEBRAQUARTZ"


def png(width=60, height=80, shade=200):
    with convert.MUPDF_LOCK:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, width, height), False)
        pix.clear_with(shade)
        return pix.tobytes("png")


def tiff(shades, width=60, height=80):
    """A grey TIFF with one page per shade."""
    out, size = b"II*\0" + struct.pack("<I", 8 + width * height), width * height
    for number, shade in enumerate(shades, 1):
        start = len(out)
        tags = [(256, 4, width), (257, 4, height), (258, 3, 8), (259, 3, 1), (262, 3, 1), (273, 4, start),
                (277, 3, 1), (278, 4, height), (279, 4, size)]
        out += bytes([shade]) * size + struct.pack("<H", len(tags))
        out += b"".join(struct.pack("<HHII", tag, kind, 1, value) for tag, kind, value in tags)
        out += struct.pack("<I", len(out) + 4 + size if number < len(shades) else 0)
    return out


def pdf(pages, lines=1):
    with convert.MUPDF_LOCK, pymupdf.open() as doc:
        for number in range(pages):
            doc.new_page().insert_text((40, 40), [f"{MARK} page {number}"] + ["Lorem ipsum dolor sit amet " * 3] * (lines - 1),
                                       fontsize=8)
        return doc.tobytes()


def epub(path, chapters=3):
    items = "".join(f'<item id="c{n}" href="c{n}.xhtml" media-type="application/xhtml+xml"/>' for n in range(chapters))
    spine = "".join(f'<itemref idref="c{n}"/>' for n in range(chapters))
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml",
                   '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="c.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr("c.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="i">'
                            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Sample</dc:title>'
                            f'<dc:identifier id="i">1</dc:identifier><dc:language>en</dc:language></metadata><manifest>{items}'
                            f'</manifest><spine>{spine}</spine></package>')
        for n in range(chapters):
            z.writestr(f"c{n}.xhtml", '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>x</title></head>'
                                      f"<body><h1>Chapter {n}</h1><p>{MARK} body of {n}.</p></body></html>")


def png_width(data):
    return struct.unpack_from(">I", data, 16)[0]


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="bf-reader-", ignore_cleanup_errors=True)))
        self.addCleanup(reader.release)

    def book(self, name, data):
        """Create a book folder holding one file. Returns (folder, what prepare() said)."""
        folder = Path(tempfile.mkdtemp(dir=self.dir))
        if callable(data):
            data(folder / name)
        else:
            (folder / name).write_bytes(data)
        result = reader.prepare(folder, name)
        self.assertEqual(list(folder.glob("*.part")), [])
        return folder, result

    def shade(self, folder, meta, number):
        with convert.MUPDF_LOCK:
            return pymupdf.Pixmap(reader.render_page(folder, meta, number, 60)).pixel(20, 20)[0]

    # -- reader kinds -------------------------------------------------------

    def test_display_and_archive_png_preserve_every_pixel(self):
        with convert.MUPDF_LOCK:
            pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 131, 157), False)
            pix.clear_with(217)
            for color in [(14, 14, 14), (14, 15, 14)]:
                pix.set_pixel(29, 7, color)
                for archive in (False, True):
                    data = convert.encode_page(pix, archive=archive)
                    result = pymupdf.Pixmap(data)
                    if result.n == 1:
                        result = pymupdf.Pixmap(pymupdf.csRGB, result)
                    self.assertEqual(result.samples, pix.samples)

    def test_mupdf_books(self):
        for name, data in {"a.pdf": pdf(3), "a.epub": epub, "a.txt": MARK.encode()}.items():
            with self.subTest(name=name):
                folder, meta = self.book(name, data)
                self.assertEqual((meta["reader_kind"], meta["reader_file"]), ("mupdf", name))
                self.assertNotIn("warning", meta)
                info = reader.book_info(folder, meta)
                self.assertEqual(len(info["sizes"]), meta["pages"])
                self.assertEqual(png_width(reader.render_page(folder, meta, meta["pages"] - 1, 300)), 300)
                self.assertIn(MARK, json.dumps(reader.page_words(folder, meta, 0)))
                hits = reader.search(folder, meta, MARK.lower())
                self.assertEqual(hits[0]["page"], 0)
                self.assertEqual(len(hits[0]["rect"]), 4)
                self.assertIn(MARK, hits[0]["text"])
                self.assertEqual(reader.search(folder, meta, "not in there"), [])

    def test_zipped_books_leave_no_copy_behind(self):
        def zipped(name, data):
            def write(path):
                with zipfile.ZipFile(path, "w") as z:
                    z.writestr("folder/" + name, data)
                    z.writestr("1.png", png())
                    z.writestr("2.png", png())
            return write
        folder, meta = self.book("a.zip", zipped("a.pdf", pdf(3)))
        self.assertEqual((meta["reader_file"], meta["pages"]), ("reader_source.pdf", 3))
        folder, meta = self.book("b.zip", zipped("b.rtf", b"{\\rtf1 " + MARK.encode() + b"}"))
        self.assertEqual({p.name for p in folder.iterdir()}, {"b.zip", "reader.epub", reader.COVER_NAME})

    def test_djvu_book_on_a_non_ascii_path_is_staged_once(self):
        exe = convert.find_tool("c44")
        if not exe:
            self.skipTest("DjVuLibre is not available")
        work = self.dir / "\u092a\u0941\u0938\u094d\u0924\u0915 \u00e9"
        work.mkdir()
        with convert.MUPDF_LOCK:
            pix = pymupdf.Pixmap(png(200, 300))
            (self.dir / "page.ppm").write_bytes(pix.tobytes("ppm"))
        subprocess.run([exe, "page.ppm", "page.djvu"], cwd=self.dir, check=True, stdin=subprocess.DEVNULL)
        shutil.move(self.dir / "page.djvu", work / "b\u00f6ok.djvu")
        with mock.patch.object(reader, "_link_or_copy", wraps=reader._link_or_copy) as staged:
            meta = reader.prepare(work, "b\u00f6ok.djvu")
            self.assertEqual((meta["reader_kind"], meta["pages"]), ("djvu", 1))
            self.assertEqual(len(reader.book_info(work, meta)["sizes"]), 1)
            with ThreadPoolExecutor(4) as pool:
                pages = list(pool.map(lambda _: reader.render_page(work, meta, 0, 100), range(4)))
            self.assertEqual({png_width(page) for page in pages}, {100})
            reader.page_words(work, meta, 0)
            reader.search(work, meta, "x")
            staged.assert_called_once()
        copies = [folder for folder, _ in reader._DJVU_COPIES.values()]
        self.assertEqual(len(copies), 1)
        reader.release(work)
        self.assertFalse(copies[0].exists())
        self.assertTrue((work / "b\u00f6ok.djvu").is_file())

    def test_multi_page_tiff(self):
        folder, meta = self.book("scan.tif", tiff([40, 120, 220]))
        self.assertEqual((meta["reader_kind"], meta["reader_file"], meta["pages"]), ("images", "scan.tif", 3))
        self.assertEqual(len(reader.book_info(folder, meta)["sizes"]), 3)
        self.assertEqual([self.shade(folder, meta, n) for n in range(3)], [40, 120, 220])
        with self.assertRaises(IndexError):
            reader.render_page(folder, meta, 3, 60)
        convert.export_to(folder / "scan.tif", folder / "scan.pdf", "pdf")
        convert.export_to(folder / "scan.tif", folder / "scan.cbz", "cbz")
        with convert.MUPDF_LOCK, pymupdf.open(folder / "scan.pdf") as doc:
            self.assertEqual(doc.page_count, 3)
        with zipfile.ZipFile(folder / "scan.cbz") as z, convert.MUPDF_LOCK:
            pages = [pymupdf.Pixmap(z.read(name)) for name in z.namelist()]
            self.assertEqual([(p.width, p.height, p.pixel(5, 5)[0]) for p in pages],
                             [(60, 80, shade) for shade in (40, 120, 220)])

    def test_comic_with_tiff_and_damaged_pages(self):
        good = png()
        broken = bytearray(png(300, 300))
        broken[len(broken) // 2] ^= 255  # MuPDF opens this, then shows a blank page

        def comic(path):
            with zipfile.ZipFile(path, "w") as z:
                for name, data in {"1.png": good, "2.tif": tiff([40, 220]), "3.png": b"junk" * 50,
                                   "4.webp": b"RIFF\0\0\0\0WEBPjunk", "5.png": bytes(broken), "6.jpg": b"",
                                   "7.png": good}.items():
                    z.writestr(name, data)
        folder, meta = self.book("comic.cbz", comic)
        self.assertEqual((meta["reader_kind"], meta["reader_file"], meta["pages"]), ("images", "reader_pages", 4))
        self.assertEqual(meta["warning"], "4 of 7 pages could not be read")
        self.assertEqual([self.shade(folder, meta, n) for n in range(4)], [200, 40, 220, 200])
        # A reader copy with pages missing must not be exported in place of the original.
        cbz = folder / "out.cbz"
        convert.export_to(folder / "comic.cbz", cbz, "cbz", reader_hint=folder / "reader_pages")
        self.assertEqual(cbz.read_bytes(), (folder / "comic.cbz").read_bytes())

    def test_page_with_a_bad_checksum_does_not_lose_the_comic(self):
        def comic(path):
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("1.png", png())
                z.writestr("2.png", png(300, 300, 99))
            data = bytearray(path.read_bytes())
            data[data.index(png(300, 300, 99)) + 200] ^= 255
            path.write_bytes(data)
        _, meta = self.book("crc.cbz", comic)
        self.assertEqual((meta["pages"], meta["warning"]), (1, "1 of 2 pages could not be read"))

    def test_manifest_can_not_leave_the_book(self):
        (self.dir / "secret.png").write_bytes(png())
        pages = self.dir / "book" / "reader_pages"
        pages.mkdir(parents=True)
        meta = {"reader_kind": "images", "reader_file": "reader_pages"}
        for name in ("../../secret.png", "..\\..\\secret.png", str(self.dir / "secret.png"), "C:secret.png", ".."):
            with self.subTest(name=name):
                (pages / "manifest.json").write_text(json.dumps({"pages": [{"file": name, "w": 9, "h": 9}]}))
                reader._INFO_CACHE.clear()
                with self.assertRaisesRegex(convert.ConversionError, "outside"):
                    reader.render_page(pages.parent, meta, 0, 100)

    # -- the open document and covers --------------------------------------

    def test_large_document_stays_open_until_released(self):
        folder, meta = self.book("a.pdf", pdf(5))
        with (mock.patch.object(reader, "MAX_IN_MEMORY_BYTES", 10),
              mock.patch.object(reader, "_open_mupdf", wraps=reader._open_mupdf) as opened):
            reader.book_info(folder, meta)
            for number in range(5):
                reader.render_page(folder, meta, number, 900)
                reader.page_words(folder, meta, number)
            opened.assert_called_once()
            self.assertTrue(reader.release(self.dir / "another"))
            self.assertIsNotNone(reader._OPEN_BOOK)
            self.assertTrue(reader.release(folder))
            self.assertIsNone(reader._OPEN_BOOK)
            shutil.rmtree(folder)

    def test_small_document_does_not_lock_its_folder(self):
        folder, meta = self.book("a.pdf", pdf(2))
        reader.book_info(folder, meta)
        reader.render_page(folder, meta, 1, 900)
        folder.rename(folder.with_name("renamed"))
        shutil.rmtree(folder.with_name("renamed"))

    def test_release_stops_a_search(self):
        folder, meta = self.book("a.pdf", pdf(2500, 40))
        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(reader.search, folder, meta, "not in there")
            while not convert._CHILDREN:
                time.sleep(0.01)
            self.assertTrue(reader.release(folder))
            with self.assertRaises(FileNotFoundError):
                job.result()

    def test_cover_comes_from_disk_and_follows_the_source(self):
        folder, meta = self.book("a.epub", epub)
        with mock.patch.object(reader, "_open_mupdf", side_effect=AssertionError("opened the book")):
            cover = reader.render_page(folder, meta, 0, 340)
        self.assertEqual(png_width(cover), 340)
        (folder / reader.COVER_NAME).unlink()
        self.assertEqual(reader.render_page(folder, meta, 0, 340), cover)
        self.assertTrue((folder / reader.COVER_NAME).is_file())
        reader.book_info(folder, meta)
        self.assertEqual(png_width(reader.render_page(folder, meta, 0, 340)), 340)
        reader.release()
        (folder / "a.epub").write_bytes(b"")
        epub(folder / "a.epub", chapters=1)
        with mock.patch.object(reader, "_open_mupdf", wraps=reader._open_mupdf) as opened:
            reader.render_page(folder, meta, 0, 340)
            opened.assert_called_once()

    # -- exports ------------------------------------------------------------

    def test_exports_to_every_format(self):
        folder, _ = self.book("a.epub", epub)
        magic = {"pdf": b"%PDF", "epub": b"PK", "azw3": None, "mobi": None, "docx": b"PK", "txt": None,
                 "fb2": b"<?xml", "rtf": b"{\\rtf", "cbz": b"PK"}
        self.assertEqual(set(magic), set(convert.EXPORT_FORMATS))
        progress = {fmt: [] for fmt in magic}
        with ThreadPoolExecutor(WORKERS) as pool:
            jobs = {fmt: pool.submit(convert.export_to, folder / "a.epub", folder / f"out.{fmt}", fmt,
                                     on_progress=progress[fmt].append) for fmt in magic}
        for fmt, job in jobs.items():
            with self.subTest(fmt=fmt):
                job.result()
                data = (folder / f"out.{fmt}").read_bytes()
                self.assertTrue(data.startswith(magic[fmt] or b""))
                if fmt in ("azw3", "mobi"):
                    self.assertEqual(data[60:68], b"BOOKMOBI")
                if fmt in ("txt", "fb2", "rtf"):
                    self.assertIn(MARK.encode(), data)
                self.assertEqual(progress[fmt][-1]["percent"], 100)
        self.assertEqual(list(folder.glob("*.part")), [])

    def test_reader_hints(self):
        folder = self.dir
        with convert.MUPDF_LOCK:
            page = png()
        with zipfile.ZipFile(folder / "comic.cbt", "w") as z:  # zip data, whatever its name says
            z.writestr("b.png", page)
        (folder / "source.fb2").write_text("<FictionBook/>")
        (folder / "source.rtf").write_text("{\\rtf1 " + MARK + "}")
        (folder / "bad.pdf").write_bytes(b"not a pdf")
        (folder / "reader.pdf").write_bytes(pdf(3))
        epub(folder / "reader.epub", 2)
        meta = reader.prepare(folder, "comic.cbt")
        hint = folder / meta["reader_file"]

        def export(name, fmt, hint):
            """Export with Calibre and unpacking switched off. Returns the output's bytes."""
            out = folder / "out"
            blocked = mock.patch.multiple(convert, _calibre=mock.Mock(side_effect=AssertionError("Calibre ran")),
                                          _extract=mock.Mock(side_effect=AssertionError("unpacked")))
            with convert.MUPDF_LOCK, blocked:  # in this process, where the patches are
                convert._export_to(folder / name, out, fmt, hint)
            return out.read_bytes()

        self.assertTrue(json.loads((hint / "manifest.json").read_text())["original"])
        export("comic.cbt", "cbz", hint)
        with zipfile.ZipFile(folder / "out") as z:
            self.assertEqual([z.read(name) for name in z.namelist()], [page])
        self.assertTrue(export("comic.cbt", "pdf", hint).startswith(b"%PDF"))
        self.assertEqual(export("source.rtf", "epub", folder / "reader.epub"), (folder / "reader.epub").read_bytes())
        self.assertEqual(export("source.rtf", "pdf", folder / "reader.pdf"), (folder / "reader.pdf").read_bytes())
        export("source.rtf", "cbz", folder / "reader.epub")
        with self.subTest("Calibre formats use the source"), self.assertRaisesRegex(Exception, "Calibre ran"):
            export("source.rtf", "docx", folder / "reader.epub")
        with self.subTest("a damaged hint is ignored"), self.assertRaisesRegex(Exception, "Calibre ran"):
            export("source.rtf", "pdf", folder / "bad.pdf")
        with self.subTest("a cut-down page folder is not exported as the comic"):
            manifest = json.loads((hint / "manifest.json").read_text())
            (hint / "manifest.json").write_text(json.dumps({**manifest, "original": False}))
            with self.assertRaisesRegex(Exception, "unpacked"):
                export("comic.cbt", "cbz", hint)

    # -- responsiveness -----------------------------------------------------

    def test_pages_load_while_jobs_run(self):
        folder, meta = self.book("open.pdf", pdf(40))
        reader.book_info(folder, meta)
        big = self.dir / "big"
        big.mkdir()
        (big / "long.pdf").write_bytes(pdf(1500, 60))
        # One MuPDF call converts a whole SVG, so nothing can be done between its pages.
        (big / "single.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" width="900" height="900">' + "".join(
            f'<path d="M{n % 900} {n // 900} q 5 9 {n % 70} {n % 50} t 9 9" stroke="#00{n % 90 + 10}00"/>'
            for n in range(150_000)) + "</svg>")
        cancel, locked = threading.Event(), []

        def progress(info):
            free = []
            probe = threading.Thread(target=lambda: free.append(convert.MUPDF_LOCK.acquire(timeout=5)
                                                                and convert.MUPDF_LOCK.release() is None))
            probe.start()
            probe.join()
            locked.append(not free[0])
        jobs = [
            lambda: convert.export_to(big / "long.pdf", big / "long.cbz", "cbz", cancel_event=cancel),
            lambda: convert.to_pdf(big / "single.svg", big / "single.pdf", on_progress=progress, cancel_event=cancel),
            lambda: reader.prepare(big, "long.pdf", cancel_event=cancel),
            lambda: reader.search(big, {"reader_kind": "mupdf", "reader_file": "long.pdf"}, "not in there"),
        ]
        with ThreadPoolExecutor(len(jobs)) as pool:
            running = [pool.submit(job) for job in jobs]
            times, started, number = [], time.monotonic(), 0
            while time.monotonic() - started < 12 and not running[0].done():
                begun = time.monotonic()
                reader.render_page(folder, meta, number % 40, 900 + number % 7)
                times.append(time.monotonic() - begun)
                number += 1
                time.sleep(0.02)
            cancel.set()
            for job in running:
                error = job.exception(timeout=180)  # the search is not cancelled, and the machine may be busy
                self.assertIn(str(error or "Cancelled"), "Cancelled")
        self.assertGreater(len(times), 20)
        self.assertLess(max(times), 1.0, f"slowest page load: {max(times):.2f} s of {len(times)}")
        self.assertTrue(locked)
        self.assertFalse(any(locked), "MUPDF_LOCK was held during on_progress")
        self.assertEqual(list(big.glob("*.part")), [])

    def test_worker_does_not_outlive_the_app(self):
        (self.dir / "long.pdf").write_bytes(pdf(1500, 60))
        script = ("import sys; sys.path.insert(0, sys.argv[1]); from bookforge import convert; "
                  "convert.export_to(sys.argv[2], sys.argv[2] + '.cbz', 'cbz')")
        app = subprocess.Popen([sys.executable, "-B", "-c", script, str(ROOT), str(self.dir / "long.pdf")],
                               stdin=subprocess.DEVNULL)
        self.addCleanup(app.wait)
        self.addCleanup(app.kill)
        deadline = time.monotonic() + 20
        while not (parts := [p for p in self.dir.glob("*.part") if p.stat().st_size > 100_000]):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        # Only the app process itself, as a crash or Task Manager would end it.
        subprocess.run(["taskkill", "/F", "/PID", str(app.pid)], check=True, capture_output=True)
        deadline = time.monotonic() + 5
        while True:
            try:
                return parts[0].unlink()  # Windows refuses while the worker has it open
            except PermissionError:
                self.assertLess(time.monotonic(), deadline, "the worker is still running")
                time.sleep(0.05)

    def test_a_crashing_worker_is_reported(self):
        with mock.patch.object(convert, "_WORKER_CODE", "import sys; sys.exit('out of cheese')"):
            with self.assertRaisesRegex(convert.ConversionError, "stopped unexpectedly: out of cheese"):
                convert.to_pdf(__file__.replace(".py", ".txt"), self.dir / "out.pdf")


def tearDownModule():
    shutil.rmtree(_CONFIG, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
