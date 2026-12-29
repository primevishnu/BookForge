"""Convert a generated sample of every extension in convert.ALL_EXTS.

Run:  .venv\\Scripts\\python -m unittest discover tests -v
"""
import binascii
import io
import os
import shutil
import struct
import subprocess
import sys
import tarfile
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

from bookforge import convert  # noqa: E402

# Each conversion is its own Calibre process, so run several at once.
WORKERS = min(6, os.cpu_count() or 2)
MARK = "ZEBRAQUARTZ"
CHAPTERS = ["Alpha Chapter", "Beta Chapter", "Gamma Chapter"]
HTML = ("<html><head><meta charset='utf-8'><title>Sample</title></head><body>"
        + "".join(f"<h1>{c}</h1><p>{MARK} body of {c}. Caf\u00e9 na\u00efve.</p>" for c in CHAPTERS)
        + "</body></html>")
PLAIN = "".join(f"# {c}\n\n{MARK} body of {c}.\n\n" for c in CHAPTERS)
WINDOWS_CHM = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Help" / "mui" / "0409" / "mmc.CHM"


def run(tool, *args, cwd):
    exe = convert.find_tool(tool)
    if not exe:
        raise unittest.SkipTest(f"{tool} is not available")
    done = subprocess.run([exe, *map(str, args)], cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL)
    if done.returncode:
        raise RuntimeError(f"{tool} {args}: {(done.stdout + done.stderr).decode('utf-8', 'replace')[-2000:]}")


def zipped(path, entries):
    with zipfile.ZipFile(path, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)


def gray_jp2(size=32, boxed=True):
    """A flat grey JPEG 2000 image: one component, no wavelet levels, one empty packet."""
    def marker(code, body):
        return struct.pack(">HH", code, len(body) + 2) + body
    siz = struct.pack(">HIIIIIIIIH", 0, size, size, 0, 0, size, size, 0, 0, 1) + bytes([7, 1, 1])
    cod = bytes([0, 0, 0, 1, 0, 0, 4, 4, 0, 1])
    qcd = bytes([0x40, 8 << 3])
    packets = b"\x00"
    sot = marker(0xFF90, struct.pack(">HIBB", 0, 14 + len(packets), 0, 1))
    stream = (b"\xff\x4f" + marker(0xFF51, siz) + marker(0xFF52, cod) + marker(0xFF5C, qcd)
              + sot + b"\xff\x93" + packets + b"\xff\xd9")
    if not boxed:
        return stream

    def box(kind, body):
        return struct.pack(">I4s", len(body) + 8, kind) + body
    header = box(b"ihdr", struct.pack(">IIHBBBB", size, size, 1, 7, 7, 0, 0))
    header += box(b"colr", struct.pack(">BBBI", 1, 0, 0, 17))
    return (box(b"jP  ", b"\r\n\x87\n") + box(b"ftyp", b"jp2 \x00\x00\x00\x00jp2 ")
            + box(b"jp2h", header) + box(b"jp2c", stream))


def rar4_stored(path, files):
    """A RAR 2.9 archive with uncompressed entries (there is no free RAR compressor)."""
    def block(kind, flags, body):
        head = struct.pack("<BHH", kind, flags, 7 + len(body)) + body
        return struct.pack("<H", binascii.crc32(head) & 0xFFFF) + head
    out = b"Rar!\x1a\x07\x00" + block(0x73, 0, bytes(6))
    for name, data in files.items():
        raw = name.encode()
        body = struct.pack("<IIBIIBBHI", len(data), len(data), 2, binascii.crc32(data),
                           0x58210000, 20, 0x30, len(raw), 0x20) + raw
        out += block(0x74, 0x8000, body) + data
    path.write_bytes(out + block(0x7B, 0x4000, b""))


def azw4(path, pdf):
    """An Amazon Print Replica file: a Palm database wrapping a PDF."""
    header = b"sample".ljust(32, b"\0") + bytes(28) + b"BOOKMOBI" + bytes(8) + struct.pack(">H", 1)
    path.write_bytes(header + struct.pack(">II", len(header) + 10, 0) + bytes(2) + b"MOP!" + pdf)


def xps(path):
    font = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts" / "arial.ttf"
    ns = "http://schemas.openxmlformats.org/package/2006"
    zipped(path, {
        "[Content_Types].xml": f'<Types xmlns="{ns}/content-types">'
                               '<Default Extension="fdseq" ContentType="application/vnd.ms-package.xps-fixeddocumentsequence+xml"/></Types>',
        "_rels/.rels": f'<Relationships xmlns="{ns}/relationships"><Relationship Id="r1" '
                       'Type="http://schemas.microsoft.com/xps/2005/06/fixedrepresentation" Target="/seq.fdseq"/></Relationships>',
        "seq.fdseq": '<FixedDocumentSequence xmlns="http://schemas.microsoft.com/xps/2005/06">'
                     '<DocumentReference Source="/doc.fdoc"/></FixedDocumentSequence>',
        "doc.fdoc": '<FixedDocument xmlns="http://schemas.microsoft.com/xps/2005/06">'
                    '<PageContent Source="/page.fpage"/></FixedDocument>',
        "page.fpage": '<FixedPage xmlns="http://schemas.microsoft.com/xps/2005/06" Width="600" Height="800" xml:lang="en-US">'
                      '<Glyphs Fill="#000000" FontUri="/font.ttf" FontRenderingEmSize="24" '
                      f'OriginX="50" OriginY="100" UnicodeString="{MARK}"/></FixedPage>',
        "font.ttf": font.read_bytes(),
    })


def odt(path):
    body = "".join(f'<text:h text:outline-level="1">{c}</text:h><text:p>{MARK} body of {c}.</text:p>'
                   for c in CHAPTERS)
    ns = "urn:oasis:names:tc:opendocument:xmlns"
    head = f'xmlns:office="{ns}:office:1.0" xmlns:text="{ns}:text:1.0" office:version="1.2"'
    zipped(path, {
        "mimetype": "application/vnd.oasis.opendocument.text",
        "content.xml": f"<office:document-content {head}><office:body><office:text>{body}"
                       "</office:text></office:body></office:document-content>",
        "styles.xml": f"<office:document-styles {head}/>",
        "meta.xml": f"<office:document-meta {head}><office:meta/></office:document-meta>",
        "META-INF/manifest.xml": f'<manifest:manifest xmlns:manifest="{ns}:manifest:1.0">'
                                 '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
                                 "</manifest:manifest>",
    })


def fb2(path):
    body = "".join(f"<section><title><p>{c}</p></title><p>{MARK} body of {c}.</p></section>" for c in CHAPTERS)
    path.write_text('<?xml version="1.0" encoding="utf-8"?><FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
                    "<description><title-info><book-title>Sample</book-title></title-info></description>"
                    f"<body>{body}</body></FictionBook>", encoding="utf-8")


def docx(path):
    """A minimal Word document using the built-in heading styles."""
    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    ns = "http://schemas.openxmlformats.org"
    office = f"{ns}/officeDocument/2006/relationships"

    def para(text, style=""):
        props = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
        return f"<w:p>{props}<w:r><w:t>{text}</w:t></w:r></w:p>"
    body = "".join(para(c, "Heading1") + para(f"{MARK} body of {c}.") for c in CHAPTERS)
    zipped(path, {
        "[Content_Types].xml": f'<Types xmlns="{ns}/package/2006/content-types">'
                               '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                               '<Default Extension="xml" ContentType="application/xml"/>'
                               '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        "_rels/.rels": f'<Relationships xmlns="{ns}/package/2006/relationships"><Relationship Id="r1" '
                       f'Type="{office}/officeDocument" Target="word/document.xml"/></Relationships>',
        "word/_rels/document.xml.rels": f'<Relationships xmlns="{ns}/package/2006/relationships"><Relationship Id="r1" '
                                        f'Type="{office}/styles" Target="styles.xml"/></Relationships>',
        "word/styles.xml": f'<w:styles {w}><w:style w:type="paragraph" w:styleId="Heading1">'
                           '<w:name w:val="heading 1"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style></w:styles>',
        "word/document.xml": f"<w:document {w}><w:body>{body}</w:body></w:document>",
    })


def build_fixtures(d):
    """Create sample.<ext> files in d. Returns {ext: path or Exception}."""
    made = {}

    def make(ext, build, name=None):
        path = d / (name or f"sample.{ext}")
        try:
            build(path)
            if not path.is_file():
                raise RuntimeError("fixture was not written")
            made[ext] = path
        except Exception as error:
            made[ext] = error

    def calibre(source, *extra):
        return lambda path: run("ebook-convert", source, path, *extra, cwd=d)

    def copy(ext):
        def build(path):
            shutil.copyfile(made[ext], path)
        return build

    def text(content):
        return lambda path: path.write_text(content, encoding="utf-8")

    # Hand-written markup and text.
    for ext in ("html", "htm", "xhtml", "xhtm", "shtml", "shtm"):
        make(ext, text(HTML))
    for ext in ("txt", "text", "md", "markdown"):
        make(ext, text(PLAIN))
    make("textile", text("".join(f"h1. {c}\n\n{MARK} body of {c}.\n\n" for c in CHAPTERS)))
    make("rtf", text("{\\rtf1\\ansi " + "".join(f"{c}\\par {MARK} body.\\par " for c in CHAPTERS) + "}"))
    make("pml", text("".join(f"\\x{c}\\x\n{MARK} body of {c}.\n\\p\n" for c in CHAPTERS)))
    make("odt", odt)

    # E-book formats written by Calibre.
    source = made["html"]
    make("epub", calibre(source, "--level1-toc", "//h:h1", "--chapter", "//h:h1"))
    epub = made["epub"]
    make("docx", docx)
    make("docm", copy("docx"))
    make("fb2", fb2)
    with ThreadPoolExecutor(WORKERS) as pool:
        for ext in ("azw3", "mobi", "lit", "lrf", "rb", "snb", "tcr", "htmlz", "txtz", "pmlz"):
            pool.submit(make, ext, calibre(epub))
        pool.submit(make, "kepub", calibre(epub), "sample.kepub")
        pool.submit(make, "pdb", calibre(epub, "--format", "doc"))
    make("updb", copy("pdb"))
    make("ibooks", copy("epub"))
    for ext in ("azw", "prc", "pobi"):
        make(ext, copy("mobi"))
    make("kf8", copy("azw3"))
    make("fbz", lambda p: zipped(p, {"sample.fb2": made["fb2"].read_bytes()}))

    def oeb(path):
        folder = d / "oeb"
        run("ebook-convert", epub, folder, cwd=d)
        with zipfile.ZipFile(path, "w") as z:
            for item in folder.rglob("*"):
                if item.is_file():
                    z.write(item, item.relative_to(folder).as_posix())
    make("oebzip", oeb)

    def opf(path):
        (d / "page.html").write_text(HTML, encoding="utf-8")
        path.write_text(
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="i">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>S</dc:title>'
            '<dc:identifier id="i">1</dc:identifier></metadata><manifest>'
            '<item id="a" href="page.html" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="a"/></spine></package>', encoding="utf-8")
    make("opf", opf)
    make("chm", lambda p: shutil.copyfile(WINDOWS_CHM, p))

    pdf = pymupdf.open()
    pdf.new_page().insert_text((72, 72), MARK)
    pdf_bytes = pdf.tobytes()
    pdf.close()
    make("pdf", lambda p: p.write_bytes(pdf_bytes))
    make("azw4", lambda p: azw4(p, pdf_bytes))

    # Images.
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 120, 160), False)
    pix.set_rect(pix.irect, (30, 90, 200))
    gray = pymupdf.Pixmap(pymupdf.csGRAY, pix)
    png = pix.tobytes("png")
    make("png", lambda p: p.write_bytes(png))
    for ext in ("jpg", "jpeg", "jfif"):
        make(ext, lambda p: p.write_bytes(pix.tobytes("jpg")))
    make("ppm", lambda p: p.write_bytes(pix.tobytes("ppm")))
    make("pnm", lambda p: p.write_bytes(pix.tobytes("ppm")))
    make("pgm", lambda p: p.write_bytes(gray.tobytes("pgm")))
    make("pbm", lambda p: p.write_bytes(b"P4\n16 16\n" + b"\xaa\x55" * 16))
    make("gif", lambda p: p.write_bytes(
        b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\x00\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"))
    make("jp2", lambda p: p.write_bytes(gray_jp2()))
    make("jpx", lambda p: p.write_bytes(gray_jp2()))

    qt = d / "save_images.py"
    qt.write_text("import sys\nfrom qt.core import QImage\nimg = QImage(sys.argv[1])\n"
                  "for path in sys.argv[2:]:\n    img.save(path)\n", encoding="utf-8")
    qt_exts = ("bmp", "tif", "tiff", "webp")
    try:
        run("calibre-debug", "-e", qt, "--", made["png"], *(d / f"sample.{e}" for e in qt_exts), cwd=d)
        failure = None
    except Exception as error:
        failure = error

    def written_by_qt(path):
        if failure:
            raise failure
    for ext in qt_exts:
        make(ext, written_by_qt)

    make("svg", text('<svg xmlns="http://www.w3.org/2000/svg" width="300" height="200">'
                     f'<text x="20" y="100" font-size="24">{MARK}</text></svg>'))
    make("xps", xps)
    make("oxps", copy("xps"))

    # Comic archives: two pages each.
    pages = {"p2.png": png, "p10.png": png}
    make("cbz", lambda p: zipped(p, pages))
    make("cbr", lambda p: rar4_stored(p, pages))

    def cbt(path):
        with tarfile.open(path, "w") as t:
            for name, data in pages.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                t.addfile(info, io.BytesIO(data))
    make("cbt", cbt)

    def cb7(path):
        folder = d / "cb7pages"
        folder.mkdir()
        for name, data in pages.items():
            (folder / name).write_bytes(data)
        run("7z", "a", "-t7z", path, ".\\*", cwd=folder)
    make("cb7", cb7)
    make("cbc", lambda p: zipped(p, {"comics.txt": "b.cbz:Second\na.cbz:First\n",
                                     "a.cbz": made["cbz"].read_bytes(), "b.cbz": made["cbz"].read_bytes()}))
    make("zip", lambda p: zipped(p, pages))

    # DjVu.
    def c44(path):
        (d / "page.ppm").write_bytes(pix.tobytes("ppm"))
        run("c44", "page.ppm", path.name, cwd=d)

    def cjb2(path):
        run("cjb2", made["pbm"].name, path.name, cwd=d)
    make("djvu", c44)
    make("djv", cjb2)
    return made


def pdf_text(path):
    with pymupdf.open(path) as doc:
        return doc.page_count, "".join(page.get_text() for page in doc), doc.get_toc()


class FormatTests(unittest.TestCase):
    TEXT = {"html", "htm", "xhtml", "xhtm", "shtml", "shtm", "txt", "text", "md", "markdown", "textile",
            "rtf", "pml", "pmlz", "odt", "epub", "kepub", "ibooks", "azw3", "kf8", "fb2", "fbz", "mobi",
            "azw", "prc", "pobi", "lit", "lrf", "rb", "snb", "tcr", "htmlz", "txtz", "docx", "docm",
            "pdb", "updb", "oebzip", "opf", "pdf", "azw4", "svg", "xps", "oxps"}
    PAGES = {"cbz": 2, "cbr": 2, "cbt": 2, "cb7": 2, "cbc": 4, "zip": 2}

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="bf-test-", ignore_cleanup_errors=True)
        cls.dir = Path(cls._tmp.name)
        cls.made = build_fixtures(cls.dir)
        cls.pool = ThreadPoolExecutor(WORKERS)
        cls.jobs = {}
        for ext in sorted(convert.ALL_EXTS):
            if isinstance(cls.made.get(ext), Path):
                cls.start(cls.made[ext])

    @classmethod
    def start(cls, source):
        """Convert source in the background, once. Returns (output path, future)."""
        if source not in cls.jobs:
            out = source.parent / (source.name + ".out.pdf")
            cls.jobs[source] = out, cls.pool.submit(convert.to_pdf, source, out)
        return cls.jobs[source]

    @classmethod
    def tearDownClass(cls):
        cls.pool.shutdown(cancel_futures=True)
        cls._tmp.cleanup()

    def fixture(self, ext):
        item = self.made[ext]
        if isinstance(item, Exception):
            self.fail(f"could not build the .{ext} fixture: {item}")
        return item

    def converted(self, source):
        out, job = self.start(source)
        job.result()
        with convert.MUPDF_LOCK:
            return pdf_text(out)

    def test_every_extension_has_a_fixture(self):
        self.assertEqual(sorted(convert.ALL_EXTS - set(self.made)), [])

    def test_every_extension_converts(self):
        for ext in sorted(convert.ALL_EXTS):
            with self.subTest(ext=ext):
                if ext == "chm" and not WINDOWS_CHM.is_file():
                    self.skipTest("no sample CHM on this machine")
                pages, text, _ = self.converted(self.fixture(ext))
                self.assertGreaterEqual(pages, self.PAGES.get(ext, 1))
                if ext in self.PAGES:
                    self.assertEqual(pages, self.PAGES[ext])
                if ext in self.TEXT:
                    self.assertIn(MARK, text)
                if ext == "chm":
                    self.assertIn("MMC", text)

    def test_table_of_contents_survives(self):
        for ext in ("epub", "azw3", "mobi", "fb2", "docx", "html"):
            with self.subTest(ext=ext):
                _, _, toc = self.converted(self.fixture(ext))
                titles = [entry[1] for entry in toc]
                for chapter in CHAPTERS:
                    self.assertIn(chapter, titles)

    def test_unicode_file_names(self):
        cases = {}
        for ext in ("epub", "html", "cbz", "cbr", "cb7", "djvu", "png", "pdf"):
            cases[ext] = self.dir / f"\u0915\u093f\u0924\u093e\u092c \u00fc \u66f8 & (1).{ext}"
            shutil.copyfile(self.fixture(ext), cases[ext])
            self.start(cases[ext])
        for ext, source in cases.items():
            with self.subTest(ext=ext):
                self.assertGreaterEqual(self.converted(source)[0], 1)

    def test_double_extensions(self):
        cases = {}
        for name, ext in (("book.kepub.epub", "kepub"), ("book.fb2.zip", "fbz"), ("BOOK.EPUB", "epub")):
            (self.dir / ext).mkdir(exist_ok=True)
            cases[name] = self.dir / ext / name
            shutil.copyfile(self.fixture(ext), cases[name])
            self.start(cases[name])
        for name, source in cases.items():
            with self.subTest(name=name):
                self.assertIn(MARK, self.converted(source)[1])

    def test_zipped_books(self):
        cases = {}
        for ext in ("epub", "mobi", "fb2", "pdf", "rtf"):
            cases[ext] = self.dir / f"zipped-{ext}.zip"
            zipped(cases[ext], {f"folder/book.{ext}": self.fixture(ext).read_bytes()})
            self.start(cases[ext])
        for ext, source in cases.items():
            with self.subTest(ext=ext):
                self.assertIn(MARK, self.converted(source)[1])
        with self.subTest("epub renamed to zip"):
            source = self.dir / "really-epub.zip"
            shutil.copyfile(self.fixture("epub"), source)
            self.assertIn(MARK, self.converted(source)[1])
        with self.subTest("web page"):
            source = self.dir / "web.zip"
            zipped(source, {"index.html": HTML})
            self.assertIn(MARK, self.converted(source)[1])

    def test_comic_collection_keeps_its_listed_order(self):
        def page(width):
            pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, width, 100), False)
            pix.clear_with(200)
            one = io.BytesIO()
            with zipfile.ZipFile(one, "w") as z:
                z.writestr("p.png", pix.tobytes("png"))
            return one.getvalue()
        source = self.dir / "order.cbc"
        zipped(source, {"comics.txt": "z.cbz:First\na.cbz:Second\n", "a.cbz": page(50), "z.cbz": page(150)})
        self.converted(source)
        with pymupdf.open(self.dir / "order.cbc.out.pdf") as doc:
            widths = [p.rect.width for p in doc]
        self.assertEqual(len(widths), 2)
        self.assertGreater(widths[0], widths[1])

    def test_rar_and_7z_comics_convert_without_7zip(self):
        real = convert.find_tool
        without = lambda name: None if name == "7z" else real(name)
        for ext in ("cbr", "cb7"):
            with self.subTest(ext=ext), mock.patch.object(convert, "find_tool", without):
                out = self.dir / f"no7zip-{ext}.pdf"
                with convert.MUPDF_LOCK:  # in this process, where find_tool is patched
                    convert._to_pdf(self.fixture(ext), out)
                    self.assertEqual(pdf_text(out)[0], 2)

    def test_webp_comic_pages(self):
        page = self.fixture("webp").read_bytes()
        source = self.dir / "webp-pages.cbz"
        zipped(source, {"\u00e9 1.webp": page, "2.webp": page, "3.jpg": page})  # last one is mislabelled
        self.assertEqual(self.converted(source)[0], 3)

    def test_corrupt_files_raise_conversion_error(self):
        junk = bytes(range(256)) * 8
        cases = {}
        for ext in ("epub", "mobi", "azw3", "azw4", "lit", "lrf", "docx", "odt", "chm", "pdb", "cbz", "cbr",
                    "cb7", "cbt", "djvu", "png", "jpg", "pdf", "xps", "zip"):
            source = self.dir / f"corrupt.{ext}"
            source.write_bytes(junk)
            cases[ext] = self.start(source)
        for ext, (out, job) in cases.items():
            with self.subTest(ext=ext):
                with self.assertRaises(convert.ConversionError):
                    job.result()
                self.assertFalse(out.exists())

        self.assertEqual(list(self.dir.glob("bookforge-*.part")), [])

    def test_lone_opf_is_explained(self):
        folder = self.dir / "lonely"
        folder.mkdir()
        source = folder / "content.opf"
        shutil.copyfile(self.fixture("opf"), source)
        with self.assertRaisesRegex(convert.ConversionError, "zip"):
            convert.to_pdf(source, folder / "out.pdf")

    def test_opf_is_refused_as_an_upload_but_converts_next_to_its_files(self):
        self.assertEqual(convert.ALL_EXTS - convert.UPLOAD_EXTS, {"opf"})
        self.assertIn("zip", convert.OPF_UPLOAD_REASON.lower())
        self.assertIn(MARK, self.converted(self.fixture("opf"))[1])

    def test_opf_must_not_list_files_outside_its_folder(self):
        folder = self.dir / "climbing"
        folder.mkdir()
        original = self.fixture("opf").read_text("utf-8")
        for href in ("../page.html", "%2e%2e/page.html", (self.dir / "page.html").as_uri()):
            with self.subTest(href=href):
                source = folder / "content.opf"
                source.write_text(original.replace("page.html", href), encoding="utf-8")
                with self.assertRaisesRegex(convert.ConversionError, "outside"):
                    convert._check_opf(source)

    def test_zip_contents(self):
        cases = {
            "book": {"a.pdf": b"", "1.png": b"", "2.png": b""},
            "images": {"1.png": b"", "2.png": b"", "a.txt": b""},
            "epub": {"mimetype": b"", "META-INF/container.xml": b"", "1.png": b"", "2.png": b"", "3.png": b""},
            "opf": {"content.opf": b"", "a.html": b"", "1.png": b"", "2.png": b"", "3.png": b""},
            "web": {"index.html": b"", "__MACOSX/a.pdf": b""},
        }
        for kind, entries in cases.items():
            with self.subTest(kind=kind):
                source = self.dir / f"kind-{kind}.zip"
                zipped(source, entries)
                self.assertEqual(convert.zip_contents(source)[0], kind)

    def test_book_zipped_with_loose_images_exports_the_book(self):
        source, out = self.dir / "book-and-images.zip", self.dir / "book-and-images.cbz"
        png = self.fixture("png").read_bytes()
        zipped(source, {"a.pdf": self.fixture("pdf").read_bytes(), "1.png": png, "2.png": png})
        self.assertIn(MARK, self.converted(source)[1])
        convert.export_to(source, out, "cbz")
        with zipfile.ZipFile(out) as z:
            self.assertEqual(len(z.namelist()), 1)
            self.assertNotEqual(z.read(z.namelist()[0]), png)

    def test_only_own_temporary_files_are_touched(self):
        folder = self.dir / "parts"
        folder.mkdir()
        mine = folder / "out.pdf.part"
        mine.write_text("keep me")
        with ThreadPoolExecutor(3) as pool:
            jobs = [pool.submit(convert.to_pdf, self.fixture("pdf"), folder / "out.pdf") for _ in range(3)]
        for job in jobs:
            job.result()
        with self.assertRaises(convert.ConversionError):
            convert.to_pdf(self.dir / "missing.pdf", folder / "missing-out.pdf")
        self.assertEqual(mine.read_text(), "keep me")
        self.assertEqual({p.name for p in folder.iterdir()}, {"out.pdf", "out.pdf.part"})

    def test_print_replica_pdf_is_streamed_out_unchanged(self):
        pdf = b"%PDF-1.4" + bytes(3 << 20) + b"%%EOF"
        source, out = self.dir / "big.azw4", self.dir / "big.pdf"
        azw4(source, pdf + b"trailing")
        self.assertTrue(convert._extract_azw4_pdf(source, out))
        self.assertEqual(out.read_bytes(), pdf)
        for data in (b"", b"no pdf in here", b"%%EOF then %PDF-"):
            source.write_bytes(data)
            self.assertFalse(convert._extract_azw4_pdf(source, out))

    def test_archive_limits(self):
        zeros = bytes(5 << 20)
        cases = {"zip": self.dir / "bomb.cbz", "tar": self.dir / "bomb.cbt", "7z": self.dir / "bomb.cb7"}
        with zipfile.ZipFile(cases["zip"], "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("1.png", zeros)
        with tarfile.open(cases["tar"], "w:gz") as t:
            info = tarfile.TarInfo("1.png")
            info.size = len(zeros)
            t.addfile(info, io.BytesIO(zeros))
        (self.dir / "zeros").write_bytes(zeros)
        run("7z", "a", "-t7z", cases["7z"], "zeros", cwd=self.dir)
        for limit in ({"MAX_UNPACKED_BYTES": 1 << 20}, {"_RATIO_FREE_BYTES": 1 << 20}, {"MAX_UNPACKED_FILES": 0}):
            for kind, source in cases.items():
                with self.subTest(kind=kind, limit=limit), mock.patch.multiple(convert, **limit):
                    dest = Path(tempfile.mkdtemp(dir=self.dir))
                    with self.assertRaisesRegex(convert.ConversionError, "too (big|many)"):
                        convert._extract(source, dest)
                    self.assertEqual(list(dest.iterdir()), [])
        with self.subTest("before Calibre sees it"), mock.patch.object(convert, "MAX_UNPACKED_BYTES", 1 << 20):
            with self.assertRaisesRegex(convert.ConversionError, "too big"):
                convert._check_zip_size(cases["zip"])

    def test_nested_archives_share_one_limit(self):
        inner = io.BytesIO()
        with zipfile.ZipFile(inner, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("1.png", bytes(700_000))
        source = self.dir / "nested.cbc"
        zipped(source, {"a.cbz": inner.getvalue(), "b.cbz": inner.getvalue()})
        with mock.patch.object(convert, "MAX_UNPACKED_BYTES", 1_000_000):
            with self.assertRaisesRegex(convert.ConversionError, "too big"):
                convert._collect_comic_images(source, self.dir / "nested")

    def test_extraction_can_be_cancelled(self):
        class After:  # an event that is set once it has been asked a few times
            def __init__(self, calls):
                self.calls = calls

            def is_set(self):
                self.calls -= 1
                return self.calls < 0
        entries = {f"{n}.png": b"x" for n in range(20)}
        zipped(self.dir / "cancel.cbz", entries)
        with tarfile.open(self.dir / "cancel.cbt", "w") as t:
            for name in entries:
                info = tarfile.TarInfo(name)
                info.size = 1
                t.addfile(info, io.BytesIO(b"x"))
        for name in ("cancel.cbz", "cancel.cbt"):
            with self.subTest(name=name):
                dest = Path(tempfile.mkdtemp(dir=self.dir))
                with self.assertRaisesRegex(convert.ConversionError, "Cancelled"):
                    convert._extract(self.dir / name, dest, cancel_event=After(5))
                self.assertIn(len(list(dest.iterdir())), range(1, 10))

    def test_failing_progress_callback_does_not_hang_the_tool(self):
        def fail(info):
            raise RuntimeError("database is locked")
        script = "for n in range(20000): print(n % 100, '% working on it', sep='')"
        started = time.monotonic()
        convert._run([sys.executable, "-c", script], str(self.dir), timeout=30, on_progress=fail, parse_calibre=True)
        self.assertLess(time.monotonic() - started, 20)
        convert.to_pdf(self.fixture("pdf"), self.dir / "callback.pdf", on_progress=fail)

    def test_pages_outside_the_book_are_not_pulled_in(self):
        """Calibre follows a page's links to other local pages, wherever those are."""
        folder = self.dir / "links" / "book"
        folder.mkdir(parents=True)
        page = "<html><head><title>t</title></head><body>{}</body></html>".format
        (folder.parent / "secret.html").write_text(page("<p>TOPSECRET</p>"), encoding="utf-8")
        climb = "../" * 20 + (folder.parent / "secret.html").resolve().as_posix()[3:]
        inside = '<p>first</p><a href="two.html">2</a>'
        (folder / "two.html").write_text(page("<p>INSIDE</p>"), encoding="utf-8")
        cases = {"plain.html": inside, "relative.html": inside + '<a href="../secret.html">x</a>',
                 "encoded.htm": "<p>first</p><a href='%2e%2e/&#115;ecret.html#a'>x</a>"}
        for name, body in cases.items():
            (folder / name).write_text(page(body), encoding="utf-8")
        index = page(f'{inside}<a href="{climb}">x</a>')
        zipped(folder / "site.zip", {"index.html": index, "two.html": page("<p>INSIDE</p>")})
        zipped(folder / "book.htmlz", {"index.html": index})
        names = [*cases, "site.zip", "book.htmlz"]
        jobs = {n: self.pool.submit(convert.export_to, folder / n, folder / (n + ".out"), "txt") for n in names}
        for name, job in jobs.items():
            with self.subTest(name=name):
                job.result()
                text = (folder / (name + ".out")).read_text("utf-8")
                self.assertNotIn("TOPSECRET", text)
                if name in ("plain.html", "site.zip"):
                    self.assertIn("INSIDE", text)

    def test_shutdown_stops_jobs_and_startup_allows_new_ones(self):
        self.addCleanup(convert.startup)
        failures = []

        def job():
            try:
                convert._run([sys.executable, "-c", "import time; time.sleep(60)"], str(self.dir))
            except convert.ConversionError as error:
                failures.append(str(error))
        # The shared conversions must be finished: shutdown() stops everything.
        for _, future in list(self.jobs.values()):
            future.exception()
        thread = threading.Thread(target=job)
        thread.start()
        while not convert._CHILDREN:
            time.sleep(0.01)
        started = time.monotonic()
        convert.shutdown()
        convert.shutdown()
        self.assertLess(time.monotonic() - started, 2)
        thread.join(5)
        self.assertEqual(failures, ["Cancelled"])
        with self.assertRaisesRegex(convert.ConversionError, "Cancelled"):
            convert.to_pdf(self.fixture("pdf"), self.dir / "closed.pdf")
        convert.startup()
        convert.startup()
        convert.to_pdf(self.fixture("pdf"), self.dir / "reopened.pdf")

    def test_unsupported_types_are_explained(self):
        samples = {"book.kfx": b"CONT", "book.azw1": b"TPZ0", "book.tpz": b"TPZ0", "comic.cba": bytes(7) + b"**ACE**",
                   "disguised.azw": b"TPZ0" + bytes(100), "drm.azw3": b"\xeaDRMION\xee" + bytes(100),
                   "nothing.xyz": b""}
        for name, data in samples.items():
            with self.subTest(name=name):
                source = self.dir / name
                source.write_bytes(data)
                with self.assertRaises(convert.ConversionError) as caught:
                    convert.to_pdf(source, self.dir / "unsupported.pdf")
                self.assertGreater(len(str(caught.exception)), 20)

    def test_path_traversal_entries_stay_inside(self):
        inner = self.dir / "a" / "b" / "c"
        inner.mkdir(parents=True)
        evil = ["../evil.txt", "../../evil.txt", "..\\..\\evil.txt", "/evil.txt"]
        png = self.fixture("png").read_bytes()
        cases = {"trav.zip": {"page.png": png}, "trav.cbz": {"page.png": png}, "web-trav.zip": {"index.html": HTML}}
        temp = Path(tempfile.gettempdir())
        for name, good in cases.items():
            with self.subTest(name=name):
                source = inner / name
                zipped(source, {**good, **{e: "owned" for e in evil}})
                try:
                    convert.to_pdf(source, inner / "out.pdf")
                except convert.ConversionError:
                    pass
                self.assertEqual(list(self.dir.rglob("evil.txt")), [])
                self.assertFalse((temp / "evil.txt").exists())
        with self.subTest("tar"):
            source = inner / "trav.cbt"
            with tarfile.open(source, "w") as t:
                info = tarfile.TarInfo("../../evil.txt")
                info.size = 5
                t.addfile(info, io.BytesIO(b"owned"))
            with self.assertRaises(convert.ConversionError):
                convert.to_pdf(source, inner / "out.pdf")
            self.assertEqual(list(self.dir.rglob("evil.txt")), [])


def tearDownModule():
    shutil.rmtree(_CONFIG, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
