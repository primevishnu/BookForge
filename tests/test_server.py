import http.client
import json
import os
import shutil
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock
from urllib.parse import quote

import pymupdf

from bookforge import __main__ as cli, convert, db, reader, renderer, server
from bookforge.__main__ import already_running


class ServerTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        previous = os.environ.get("BOOKFORGE_LIBRARY")
        if previous is None:
            self.addCleanup(os.environ.pop, "BOOKFORGE_LIBRARY")
        else:
            self.addCleanup(os.environ.__setitem__, "BOOKFORGE_LIBRARY", previous)
        os.environ["BOOKFORGE_LIBRARY"] = temp
        self.library = Path(os.environ["BOOKFORGE_LIBRARY"])
        self.addCleanup(setattr, server, "LIBRARY", server.LIBRARY)
        server.LIBRARY = self.library
        self.addCleanup(db.close_all)
        self.app = self.enterContext(server.create_server(0))
        self.runner = threading.Thread(target=self.app.serve_forever, kwargs={"poll_interval": 0.01})
        self.runner.start()
        self.addCleanup(self.runner.join)
        self.addCleanup(self.app.shutdown)
        self.addCleanup(server.render_page.cache_clear)
        self.mutation = {"X-BookForge": "1"}

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.app.server_port, timeout=40)
        try:
            connection.request(method, path, body, headers or {})
            with connection.getresponse() as response:
                data = response.read()
                if response.getheader("Content-Type") == "application/json":
                    data = json.loads(data)
                return response.status, data
        finally:
            connection.close()

    def upload(self, data, name="Book.pdf"):
        return self.request("PUT", "/api/upload", data, {**self.mutation, "X-Filename": quote(name)})

    def wait_for(self, book_id, status):
        cutoff = time.monotonic() + 40
        while time.monotonic() < cutoff:
            meta = server.read_meta(book_id)
            if meta["status"] == status:
                return meta
            if meta["status"] == "failed" and status != "failed":
                self.fail(meta["error"])
            time.sleep(0.01)
        self.fail(f"Book did not become {status}: {meta}")

    def pdf(self):
        with server.MUPDF_LOCK, pymupdf.open() as doc:
            doc.new_page().insert_text((72, 72), "Hello BookForge")
            return doc.tobytes()

    def test_local_request_and_startup_probe(self):
        self.assertTrue(already_running(self.app.server_port))
        status, data = self.request("GET", "/api/books")
        self.assertEqual(status, 200)
        self.assertEqual(data["books"], [])
        self.assertIn("pdf", data["formats"])

    def test_startup_binds_and_locks_before_database_access(self):
        with mock.patch.object(db, "init") as init, mock.patch.object(server, "migrate_readable_library") as migrate:
            with mock.patch("sys.argv", ["bookforge", "--browser", "--port", str(self.app.server_port)]), \
                    mock.patch.object(cli, "open_window") as open_window:
                self.assertEqual(cli.main(), 0)
                open_window.assert_called_once_with(f"http://127.0.0.1:{self.app.server_port}/")
            with self.assertRaisesRegex(OSError, "using this library"):
                server.create_server(0)
            init.assert_not_called()
            migrate.assert_not_called()
        self.assertTrue(already_running(self.app.server_port))

    def test_connections_are_bounded(self):
        for _ in range(100):
            self.assertEqual(self.request("GET", "/api/books")[0], 200)
        self.assertEqual(len(db._conns), 1)

    def test_poll_selected_jobs_and_compact_page_sizes(self):
        first = self.upload(self.pdf())[1]["id"]
        second = self.upload(self.pdf() + b"\n")[1]["id"]
        self.wait_for(first, "ready")
        self.wait_for(second, "ready")
        db.upsert_export(first, "pdf", status="queued")
        status, data = self.request("GET", f"/api/books?ids={first}")
        self.assertEqual(status, 200)
        self.assertEqual([book["id"] for book in data["books"]], [first])
        self.assertEqual(data["books"][0]["exports"]["pdf"]["status"], "queued")
        self.assertEqual(self.request("GET", "/api/books?ids=invalid")[0], 400)
        path = f"/api/books/{first}"
        compact = self.request("GET", path + "?compact=1")[1]
        self.assertEqual([size for count, *size in compact["size_runs"] for _ in range(count)],
                         self.request("GET", path)[1]["sizes"])
        mixed = {"toc": [], "sizes": [[300, 400], [400, 300]]}
        with mock.patch.object(server, "book_info", return_value=mixed):
            self.assertEqual(self.request("GET", path + "?compact=1")[1]["sizes"], mixed["sizes"])

    def test_json_errors_and_no_second_response(self):
        for error in (pymupdf.FileDataError("bad PDF"), RuntimeError("render failed"),
                      sqlite3.OperationalError("busy"), OSError("disk full")):
            with self.subTest(error=error), mock.patch.object(server, "list_books", side_effect=error):
                status, result = self.request("GET", "/api/books")
                self.assertGreaterEqual(status, 400)
                self.assertIn(str(error), result["error"])
        status, result = self.request("DELETE", "/api/bookmarks/" + "9" * 80, headers=self.mutation)
        self.assertEqual(status, 400)
        self.assertTrue(result["error"])

        def partial(handler, *args):
            handler.send_headers(200, 10, "text/plain", ())
            handler.wfile.write(b"x")
            raise OSError("interrupted")

        with mock.patch.object(server.Handler, "route", partial):
            with self.assertRaises(http.client.IncompleteRead) as caught:
                self.request("GET", "/api/books")
            self.assertEqual(caught.exception.partial, b"x")

    def test_upload_contract_and_large_rejection(self):
        _, listing = self.request("GET", "/api/books")
        self.assertEqual(listing["formats"], sorted(convert.UPLOAD_EXTS))
        self.assertEqual(listing["unsupported"], {**convert.UNSUPPORTED, "opf": convert.OPF_UPLOAD_REASON})
        for ext, size in (("opf", 20), ("kfx", 30 << 20)):
            status, data = self.upload(b"x" * size, "Title." + ext)
            self.assertEqual(status, 400)
            self.assertIn(listing["unsupported"][ext], data["error"])

    def test_book_pdf_survives_migration_and_recovers_moved_source(self):
        for name in ("book.pdf", "Book.pdf"):
            pdf = self.pdf()
            book_id = self.upload(pdf, name)[1]["id"]
            meta = self.wait_for(book_id, "ready")
            path = f"/api/books/{book_id}"
            original = server.book_path(book_id, meta["source"])
            server.migrate_readable_library()
            self.assertTrue(original.is_file())
            self.assertNotIn("pdf", db.get_book(book_id)["exports"])
            moved = server.export_path(book_id, "pdf")
            moved.parent.mkdir(exist_ok=True)
            original.rename(moved)
            db.update_book(book_id, reader_file=f"Converted/{moved.name}", reader_kind="pdf")
            db.upsert_export(book_id, "pdf", status="ready", filename=moved.name)
            server.migrate_readable_library()
            recovered = db.get_book(book_id)
            self.assertEqual(recovered["reader_file"], meta["source"])
            self.assertEqual(recovered["reader_kind"], "mupdf")
            self.assertNotIn("pdf", recovered["exports"])
            self.assertFalse(moved.exists())
            self.assertEqual(self.request("DELETE", path + "/exports/pdf", headers=self.mutation)[0], 200)
            self.assertEqual(self.request("GET", path + "/original"), (200, pdf))

    def legacy_book(self, relative="Converted/Title.pdf"):
        book_id = "b" * 20
        folder = self.library / "Title"
        folder.mkdir()
        (folder / "Title.epub").write_bytes(b"source")
        pdf = folder / relative
        pdf.parent.mkdir(exist_ok=True)
        pdf.write_bytes(self.pdf())
        db.upsert_book(book_id, folder=folder.name, name="Title.epub", source="Title.epub",
                       format="epub", reader_kind="pdf", reader_file=relative, status="ready",
                       pages=9, progress=4)
        if relative.startswith("Converted/"):
            db.upsert_export(book_id, "pdf", status="ready", filename=pdf.name)
        return book_id, pdf

    def test_legacy_reader_independent_of_export(self):
        book_id, pdf = self.legacy_book()
        server.migrate_readable_library()
        meta = db.get_book(book_id)
        self.assertEqual((meta["reader_file"], meta["reader_kind"]), ("reader.pdf", "mupdf"))
        self.assertEqual((meta["pages"], meta["progress"]), (9, 4))
        self.assertTrue(server.book_path(book_id, "reader.pdf").samefile(pdf))
        path = f"/api/books/{book_id}"
        self.assertEqual(self.request("DELETE", path + "/exports/pdf", headers=self.mutation)[0], 200)
        self.assertFalse(pdf.exists())
        self.assertEqual(self.request("GET", path + "/page/0")[0], 200)

    def test_reader_copy_fallback_and_interrupted_migration(self):
        book_id, pdf = self.legacy_book("book.pdf")
        original = pdf.read_bytes()
        with mock.patch.object(os, "link", side_effect=OSError):
            with mock.patch.object(shutil, "copyfile", side_effect=OSError("disk full")):
                server.migrate_readable_library()  # must not stop the app from starting
                self.assertEqual(server.book_path(book_id, db.get_book(book_id)["reader_file"]).read_bytes(),
                                 original)
            server.migrate_readable_library()
        self.assertEqual(server.book_path(book_id, "reader.pdf").read_bytes(), original)
        self.assertEqual(server.export_path(book_id, "pdf").read_bytes(), original)
        self.assertFalse(pdf.exists())

    def test_cancelled_reconversion_and_reader_hints(self):
        book_id, pdf = self.legacy_book()
        original = pdf.read_bytes()
        server.migrate_readable_library()
        hint = server.book_path(book_id, "reader.pdf")

        def cancel(src, out, fmt, **kwargs):
            out.write_bytes(b"incomplete")
            kwargs["cancel_event"].set()

        with mock.patch.object(server.EXPORT_WORKERS, "submit", side_effect=lambda f, *args: f(*args)), \
                mock.patch.object(convert, "export_to", side_effect=cancel) as export:
            for fmt, force, expected in (("pdf", True, None), ("cbz", False, hint), ("pdf", False, hint)):
                if fmt == "pdf" and not force:
                    db.delete_export(book_id, fmt)
                with server.book_lock(book_id):
                    server.queue_export(book_id, fmt, force=force)
                self.assertEqual(export.call_args.kwargs["reader_hint"], expected)
                self.assertEqual(pdf.read_bytes(), original)
                self.assertEqual(db.get_book(book_id)["exports"]["pdf"]["status"], "ready")
            db.update_book(book_id, reader_file="Title.epub")
            with server.book_lock(book_id):
                server.queue_export(book_id, "txt")
            self.assertIsNone(export.call_args.kwargs["reader_hint"])

    def test_recover_missing_folder_source_and_reader_in_place(self):
        pdf = self.pdf()
        book_id = self.upload(pdf)[1]["id"]
        meta = self.wait_for(book_id, "ready")
        db.set_progress(book_id, 3, scroll_offset=0.4)
        db.add_bookmark(book_id, 3, "keep")
        folder = server.book_path(book_id)
        for missing in ("folder", "source", "reader", "ready-source"):
            if missing == "folder":
                shutil.rmtree(folder)
            elif missing == "reader":
                db.update_book(book_id, reader_file="gone.pdf")
            else:
                (folder / meta["source"]).unlink()
            if missing in ("folder", "source"):
                self.request("POST", f"/api/books/{book_id}/retry", headers=self.mutation)
                self.assertIn("missing", self.wait_for(book_id, "failed")["error"])
            self.assertEqual(self.upload(pdf, "Different.pdf"), (200, {"id": book_id}))
            restored = self.wait_for(book_id, "ready")
            self.assertEqual(restored["reader_file"], meta["source"])
            self.assertEqual((folder / restored["source"]).read_bytes(), pdf)
            self.assertEqual((restored["progress"], restored["scroll_offset"]), (3, 0.4))
            self.assertEqual(db.list_bookmarks(book_id)[0]["label"], "keep")
            self.assertEqual([p.resolve() for p in self.library.iterdir() if p.is_dir()], [folder])

    def test_simultaneous_uploads_with_same_title(self):
        files = [self.pdf(), self.pdf() + b"\n"]
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.upload, files))
        books = [self.wait_for(result["id"], "ready") for status, result in results]
        self.assertEqual(len({book["folder"] for book in books}), 2)
        for book, data in zip(books, files):
            self.assertEqual(server.book_path(book["id"], book["source"]).read_bytes(), data)

    def test_search_bypasses_reader_executor(self):
        book_id = self.upload(self.pdf())[1]["id"]
        self.wait_for(book_id, "ready")
        with mock.patch.object(server.READER_WORKER, "submit", side_effect=AssertionError):
            status, result = self.request("GET", f"/api/books/{book_id}/search?q=Hello")
            self.assertEqual(status, 200)
            self.assertEqual(result[0]["page"], 0)

    def test_warning_cleared_on_retry(self):
        warning = "1 of 3 pages could not be read"
        result = {"pages": 2, "reader_file": "Book.pdf", "reader_kind": "mupdf", "warning": warning}
        with mock.patch.object(reader, "prepare", return_value=result):
            book_id = self.upload(self.pdf())[1]["id"]
            self.assertEqual(self.wait_for(book_id, "ready")["warning"], warning)
        self.request("POST", f"/api/books/{book_id}/retry", headers=self.mutation)
        self.assertIsNone(self.wait_for(book_id, "ready")["warning"])

    def test_delete_preserves_unmanaged_files_and_locked_record(self):
        book_id = self.upload(self.pdf())[1]["id"]
        meta = self.wait_for(book_id, "ready")
        folder = server.book_path(book_id)
        source = folder / meta["source"]
        (folder / "notes.txt").write_text("mine")
        (folder / "Converted").mkdir()
        (folder / "Converted" / "mine.pdf").write_bytes(b"mine")
        (folder / "reader.epub.part").touch()
        path = f"/api/books/{book_id}"
        unlink = Path.unlink

        def locked(file, **kwargs):
            if file == source:
                raise PermissionError("File in use")
            return unlink(file, **kwargs)

        with mock.patch.object(Path, "unlink", locked):
            status, result = self.request("DELETE", path, headers=self.mutation)
            self.assertEqual(status, 500)
            self.assertIn("retry", result["error"])
            self.assertIsNotNone(db.get_book(book_id))
            self.assertTrue(source.exists())
        self.assertEqual(self.request("DELETE", path, headers=self.mutation)[0], 200)
        self.assertIsNone(db.get_book(book_id))
        self.assertFalse(source.exists())
        self.assertFalse((folder / "reader.epub.part").exists())
        self.assertEqual((folder / "notes.txt").read_text(), "mine")
        self.assertEqual((folder / "Converted" / "mine.pdf").read_bytes(), b"mine")

    def test_cancel_and_dismiss_restore_previous_output(self):
        book_id, pdf = self.legacy_book()
        server.migrate_readable_library()
        original = pdf.read_bytes()
        path = f"/api/books/{book_id}/exports/pdf"
        for state in ("queued", "converting", "failed"):
            db.upsert_export(book_id, "pdf", status=state, error="oops")
            status, data = self.request("DELETE", path, headers=self.mutation)
            self.assertEqual(status, 200)
            self.assertEqual(data, {"ok": True, "export": db.get_book(book_id)["exports"]["pdf"]})
            self.assertEqual(data["export"]["status"], "ready")
            self.assertIsNone(data["export"]["error"])
            self.assertEqual(self.request("GET", path), (200, original))
        self.assertEqual(self.request("DELETE", path, headers=self.mutation),
                         (200, {"ok": True, "export": None}))
        self.assertFalse(pdf.exists())

    def test_locked_legacy_file_does_not_stop_startup(self):
        book_id = self.upload(self.pdf(), "Locked.pdf")[1]["id"]
        self.wait_for(book_id, "ready")
        with mock.patch.object(server, "_migrate_pdf", side_effect=PermissionError("locked")):
            server.migrate_readable_library()
        self.assertEqual(self.request("GET", f"/api/books/{book_id}")[0], 200)

    def test_failed_removal_does_not_leave_jobs_running_for_ever(self):
        """Removing a book cancels its jobs. If the removal then fails, nothing may stay "converting"."""
        book_id = self.upload(self.pdf(), "Busy.pdf")[1]["id"]
        self.wait_for(book_id, "ready")
        path = f"/api/books/{book_id}"
        started, cancelled = threading.Event(), convert.ConversionError("Cancelled")

        def slow(*args, cancel_event, **kwargs):
            started.set()
            cancel_event.wait(5)
            raise cancelled

        for job, request in ((mock.patch.object(convert, "export_to", slow), "/convert?format=txt"),
                             (mock.patch.object(reader, "prepare", slow), "/retry")):
            with self.subTest(request=request), job, \
                    mock.patch.object(server, "_remove_book_files", side_effect=PermissionError("locked")):
                started.clear()
                self.assertEqual(self.request("POST", path + request, headers=self.mutation)[0], 200)
                self.assertTrue(started.wait(5))
                self.assertEqual(self.request("DELETE", path, headers=self.mutation)[0], 500)
                meta = server.read_meta(book_id)
                self.assertNotIn("txt", meta["exports"])
                self.assertIn(meta["status"], ("ready", "failed"))

    def test_late_cancelled_export_cannot_overwrite_replacement(self):
        book_id, pdf = self.legacy_book()
        server.migrate_readable_library()
        path = f"/api/books/{book_id}"
        started = threading.Event()
        resume = threading.Event()
        outputs = []

        def convert_late(src, out, fmt, **kwargs):
            outputs.append(out)
            if len(outputs) == 1:
                started.set()
                resume.wait(5)
                out.write_bytes(b"cancelled")
            else:
                out.write_bytes(b"new")

        def start_export():
            status, response = self.request("POST", path + "/convert?format=pdf&force=1", headers=self.mutation)
            self.assertEqual(status, 200)
            self.assertEqual(set(response), {"ok", "format", "export"})

        with mock.patch.object(convert, "export_to", side_effect=convert_late):
            start_export()
            try:
                self.assertTrue(started.wait(3))
                done = server.EXPORT_DONE[(book_id, "pdf")]
                status, response = self.request("DELETE", path + "/exports/pdf", headers=self.mutation)
                self.assertEqual(status, 200)
                self.assertEqual(response["export"]["status"], "ready")
                start_export()
                cutoff = time.monotonic() + 3
                while time.monotonic() < cutoff and db.get_book(book_id)["exports"]["pdf"]["status"] != "ready":
                    time.sleep(0.01)
                self.assertEqual(pdf.read_bytes(), b"new")
            finally:
                resume.set()
            self.assertTrue(done.wait(3))
        self.assertEqual(len(set(outputs)), 2)
        self.assertFalse(any(out.exists() for out in outputs))
        self.assertEqual(pdf.read_bytes(), b"new")
        self.assertNotEqual(server.book_path(book_id, "reader.pdf").read_bytes(), b"new")

    def test_cancel_preparation_invalidates_queued_worker(self):
        with mock.patch.object(server.WORKERS, "submit") as submit:
            book_id = self.upload(self.pdf())[1]["id"]
            path = f"/api/books/{book_id}/cancel"
            self.assertEqual(self.request("POST", path, headers=self.mutation), (200, {"ok": True}))
            function, *args = submit.call_args.args
            function(*args)
            self.assertEqual(self.wait_for(book_id, "failed")["error"], "Cancelled")
            self.assertEqual(self.request("POST", path, headers=self.mutation)[0], 400)

    def test_export_missing_folder_fails(self):
        book_id, pdf = self.legacy_book()
        shutil.rmtree(server.book_path(book_id))
        with mock.patch.object(server.EXPORT_WORKERS, "submit", side_effect=lambda f, *args: f(*args)):
            server.queue_export(book_id, "txt")
        entry = db.get_book(book_id)["exports"]["txt"]
        self.assertEqual(entry["status"], "failed")
        self.assertIn("missing", entry["error"])

    def test_reader_path_must_stay_in_book(self):
        book_id, pdf = self.legacy_book()
        outside = self.library / "outside.pdf"
        outside.write_bytes(pdf.read_bytes())
        meta = db.update_book(book_id, reader_file="../outside.pdf")
        with self.assertRaises(FileNotFoundError):
            server.book_info(book_id, meta)
        with self.assertRaises(FileNotFoundError):
            server.search(book_id, meta, "test")
        server.migrate_readable_library()
        self.assertEqual(db.get_book(book_id)["status"], "failed")
        self.assertTrue(outside.exists())

    def test_shutdown_cancels_pending_work_and_resume_on_restart(self):
        with mock.patch.object(server.WORKERS, "submit"):
            book_id = self.upload(self.pdf())[1]["id"]
        self.app.shutdown()
        with mock.patch.object(reader, "shutdown", wraps=reader.shutdown) as stop_reader, \
                mock.patch.object(convert, "shutdown", wraps=convert.shutdown) as stop_convert:
            server.shutdown_workers()
            stop_reader.assert_called_once()
            stop_convert.assert_called()
        for pool in (server.WORKERS, server.EXPORT_WORKERS, server.READER_WORKER):
            with self.assertRaises(RuntimeError):
                pool.submit(lambda: None)
        self.assertNotIn(book_id, server.PENDING)
        self.assertEqual(db.get_book(book_id)["status"], "queued")
        db.close_all()
        self.app.server_close()
        with server.create_server(0):
            self.wait_for(book_id, "ready")

    def test_request_origin_and_write_header(self):
        port = self.app.server_port
        with self.subTest("same origin"):
            headers = {"Host": f"localhost:{port}", "Origin": f"http://localhost:{port}",
                       "Sec-Fetch-Site": "same-origin"}
            self.assertEqual(self.request("GET", "/api/books", headers=headers)[0], 200)
        for headers in ({"Host": f"example.invalid:{port}"},
                        {"Origin": "null"},
                        {"Origin": f"http://localhost:{port}"},
                        {"Sec-Fetch-Site": "same-site"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.request("GET", "/api/books", headers=headers)[0], 403)
        self.assertEqual(self.request("PUT", "/api/upload", b"data")[0], 403)

    def test_upload_validation_leaves_library_clean(self):
        for length in ("invalid", "-1", str(server.MAX_UPLOAD + 1)):
            with self.subTest(length=length):
                headers = {**self.mutation, "X-Filename": "Book.pdf", "Content-Length": length}
                self.assertEqual(self.request("PUT", "/api/upload", b"", headers)[0], 400)
        self.assertEqual(self.upload(b"test", "file.xyz")[0], 400)
        self.assertEqual(self.upload(b"")[0], 400)
        leftovers = [p.name for p in self.library.iterdir()
                     if p.is_dir() or p.name.startswith(".upload-")]
        self.assertEqual(leftovers, [])

    def test_pdf_lifecycle(self):
        pdf = self.pdf()
        status, added = self.upload(pdf, "folder\\Café.pdf")
        self.assertEqual(status, 200)
        book_id = added["id"]
        path = f"/api/books/{book_id}"
        self.wait_for(book_id, "ready")
        self.assertEqual(self.upload(pdf), (200, added))

        status, details = self.request("GET", path)
        self.assertEqual(status, 200)
        self.assertEqual(details["name"], "Café.pdf")
        self.assertEqual(details["folder"], "Café")
        self.assertEqual(details["source"], "Café.pdf")
        self.assertEqual(details["pages"], 1)
        self.assertEqual(self.request("GET", path + "/pdf"), (200, pdf))
        self.assertEqual(self.request("GET", path + "/page/0")[1][:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(self.request("GET", path + "/text/0")[1][0][-1], "Hello BookForge")
        self.assertEqual(self.request("GET", path + "/search?q=BookForge")[1][0]["page"], 0)
        self.assertEqual(self.request("GET", path + "/page/-1")[0], 404)
        self.assertEqual(self.request("POST", path + "/progress", headers=self.mutation)[0], 400)
        self.assertEqual(self.request("POST", path + "/progress?page=0", headers=self.mutation),
                         (200, {"ok": True}))
        self.assertEqual(self.request("DELETE", path, headers=self.mutation), (200, {"ok": True}))
        self.assertEqual(self.request("GET", path + "/page/0")[0], 404)

    def test_deleted_queue_entry_does_not_process_readded_book(self):
        pdf = self.pdf()
        jobs = []
        self.addCleanup(delattr, server.WORKERS, "submit")
        self.addCleanup(server.PENDING.clear)
        server.WORKERS.submit = lambda *job: jobs.append(job)
        status, added = self.upload(pdf)
        self.assertEqual(status, 200)
        book_id = added["id"]
        path = f"/api/books/{book_id}"
        self.assertEqual(self.request("DELETE", path, headers=self.mutation)[0], 200)
        self.assertEqual(self.upload(pdf), (200, added))
        self.assertEqual(self.request("POST", path + "/retry", headers=self.mutation)[0], 200)
        old_job, new_job = jobs

        function, *args = old_job
        function(*args)
        self.assertEqual(server.read_meta(book_id)["status"], "queued")
        function, *args = new_job
        function(*args)
        self.assertEqual(server.read_meta(book_id)["status"], "ready")

    def test_distant_pages_reuse_open_book_and_limit_raster_size(self):
        with server.MUPDF_LOCK, pymupdf.open() as doc:
            for _ in range(3201):
                doc.new_page()
            doc[1799].insert_text((72, 72), "Distant page test")
            pdf = doc.tobytes()
        status, added = self.upload(pdf)
        self.assertEqual(status, 200)
        book_id = added["id"]
        path = f"/api/books/{book_id}"
        self.wait_for(book_id, "ready")
        status, details = self.request("GET", path)
        self.assertEqual(status, 200)
        self.assertEqual(len(details["sizes"]), 3201)
        process = renderer.worker.process
        status, png = self.request("GET", path + "/page/1799?w=3000")
        self.assertEqual(status, 200)
        width, height = struct.unpack_from(">II", png, 16)
        self.assertLessEqual(width * height, reader.MAX_RENDER_PIXELS * 1.002)
        self.assertEqual(self.request("GET", path + "/text/1799")[1][0][-1], "Distant page test")
        self.assertEqual(self.request("GET", path + "/page/3200")[0], 200)
        self.assertIs(process, renderer.worker.process)
        process.kill()
        process.wait(timeout=5)
        self.assertEqual(self.request("GET", path + "/page/1800")[0], 200)
        self.assertIsNot(process, renderer.worker.process)
        replacement = renderer.worker.process
        self.assertEqual(self.request("POST", path + "/close", headers=self.mutation)[0], 200)
        replacement.wait(timeout=5)
        self.assertIsNone(renderer.worker.process)
        folder = server.book_path(book_id)
        self.assertEqual(self.request("DELETE", path, headers=self.mutation)[0], 200)
        self.assertFalse(folder.exists())

    def test_scroll_zoom_bookmarks_and_settings(self):
        status, added = self.upload(self.pdf())
        self.assertEqual(status, 200)
        book_id = added["id"]
        path = f"/api/books/{book_id}"
        self.wait_for(book_id, "ready")

        status, details = self.request("GET", path)
        self.assertEqual(status, 200)
        self.assertTrue(details.get("last_opened"))

        self.assertEqual(self.request("POST", path + "/progress?page=0&scroll=0.42&zoom=1.5",
                                      headers=self.mutation), (200, {"ok": True}))
        meta = server.read_meta(book_id)
        self.assertAlmostEqual(meta["scroll_offset"], 0.42)
        self.assertAlmostEqual(meta["zoom"], 1.5)

        self.assertEqual(self.request("POST", path + "/progress?page=0&scroll=1.9",
                                      headers=self.mutation), (200, {"ok": True}))
        meta = server.read_meta(book_id)
        self.assertEqual(meta["scroll_offset"], 1.0)
        self.assertAlmostEqual(meta["zoom"], 1.5)

        self.assertEqual(self.request("POST", path + "/progress?page=0&scroll=-0.5&zoom=0",
                                      headers=self.mutation), (200, {"ok": True}))
        meta = server.read_meta(book_id)
        self.assertEqual(meta["scroll_offset"], 0.0)
        self.assertIsNone(meta["zoom"])

        self.assertEqual(self.request("POST", path + "/progress?page=0&zoom=99",
                                      headers=self.mutation), (200, {"ok": True}))
        self.assertEqual(server.read_meta(book_id)["zoom"], 4.0)

        self.assertEqual(self.request("POST", path + "/progress?page=0&zoom=",
                                      headers=self.mutation), (200, {"ok": True}))
        self.assertIsNone(server.read_meta(book_id)["zoom"])

        self.assertEqual(self.request("POST", path + "/bookmarks?page=-1",
                                      headers=self.mutation)[0], 400)
        status, bm = self.request("POST", path + "/bookmarks?page=0&label=" + quote("Chapter 1"),
                                  headers=self.mutation)
        self.assertEqual(status, 200)
        self.assertEqual(bm["page"], 0)
        self.assertEqual(bm["label"], "Chapter 1")
        bid = bm["id"]

        status, bms = self.request("GET", path + "/bookmarks")
        self.assertEqual(status, 200)
        self.assertEqual([b["id"] for b in bms], [bid])

        self.assertEqual(self.request("DELETE", f"/api/bookmarks/{bid}",
                                      headers=self.mutation), (200, {"ok": True}))
        self.assertEqual(self.request("DELETE", f"/api/bookmarks/{bid}",
                                      headers=self.mutation)[0], 404)
        self.assertEqual(self.request("DELETE", "/api/bookmarks/notanint",
                                      headers=self.mutation)[0], 400)
        self.assertEqual(self.request("GET", path + "/bookmarks"), (200, []))

        status, bm2 = self.request("POST", path + "/bookmarks?page=0&label=Cascade",
                                   headers=self.mutation)
        self.assertEqual(status, 200)
        self.assertEqual(self.request("DELETE", path, headers=self.mutation), (200, {"ok": True}))
        self.assertEqual(db.list_bookmarks(book_id), [])
        self.assertEqual(self.request("DELETE", f"/api/bookmarks/{bm2['id']}",
                                      headers=self.mutation)[0], 404)

        status, initial = self.request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertIsInstance(initial, dict)
        self.assertEqual(self.request("PUT", "/api/settings", b"{}")[0], 403)
        for bad_body in (
            b"",
            b"not json",
            b"[]",
            json.dumps({"theme": "neon"}).encode(),
            json.dumps({"window_width": True}).encode(),
            json.dumps({"unknown": 1}).encode(),
        ):
            with self.subTest(bad_body=bad_body):
                self.assertEqual(self.request("PUT", "/api/settings", bad_body, self.mutation)[0], 400)
        payload = {
            "theme": "sepia",
            "sidebar": "closed",
            "window_width": 1280,
            "window_height": 800,
            "window_x": -100,
            "window_y": None,
        }
        status, updated = self.request("PUT", "/api/settings", json.dumps(payload).encode(), self.mutation)
        self.assertEqual(status, 200)
        self.assertTrue(updated["ok"])
        for k, v in payload.items():
            self.assertEqual(updated["settings"][k], v)
        status, fetched = self.request("GET", "/api/settings")
        self.assertEqual(status, 200)
        for k, v in payload.items():
            self.assertEqual(fetched[k], v)

    def test_on_demand_export_and_original(self):
        pdf = self.pdf()
        status, added = self.upload(pdf, "Sample.pdf")
        self.assertEqual(status, 200)
        book_id = added["id"]
        path = f"/api/books/{book_id}"
        self.wait_for(book_id, "ready")

        self.assertEqual(self.request("GET", path + "/original"), (200, pdf))

        status, conv = self.request("POST", path + "/convert?format=txt", headers=self.mutation)
        self.assertEqual(status, 200)
        self.assertEqual(conv["format"], "txt")

        cutoff = time.monotonic() + 60
        export_entry = None
        while time.monotonic() < cutoff:
            meta = server.read_meta(book_id)
            export_entry = meta.get("exports", {}).get("txt")
            if export_entry and export_entry.get("status") == "ready":
                break
            if export_entry and export_entry.get("status") == "failed":
                self.fail(export_entry.get("error"))
            time.sleep(0.02)
        self.assertIsNotNone(export_entry)
        self.assertEqual(export_entry["status"], "ready")

        status, txt_bytes = self.request("GET", path + "/exports/txt")
        self.assertEqual(status, 200)
        self.assertIn(b"Hello BookForge", txt_bytes)

        self.assertEqual(self.request("DELETE", path + "/exports/txt",
                                      headers=self.mutation), (200, {"ok": True, "export": None}))
        self.assertEqual(self.request("GET", path + "/exports/txt")[0], 404)
        self.assertNotIn("txt", server.read_meta(book_id).get("exports", {}))


class MigrationTests(unittest.TestCase):
    def test_folder_uniqueness_upgrades_existing_duplicates(self):
        library = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(db.close_all)
        conn = sqlite3.connect(library / db.DB_FILENAME)
        conn.executescript(db._SCHEMA)
        for digit, folder in (("a", "Same"), ("b", "same")):
            conn.execute("INSERT INTO books(id,name,folder,source,format,status,added) "
                         "VALUES (?,?,?,'Title.pdf','pdf','ready',1)", (digit * 20, folder, folder))
        conn.commit()
        conn.close()
        db.init(library)
        books = db.list_books()
        self.assertEqual(len({b["folder"].casefold() for b in books}), 2)
        self.assertEqual(sum(b["status"] == "failed" for b in books), 1)
        with self.assertRaises(sqlite3.IntegrityError):
            db.upsert_book("c" * 20, folder="SAME")

    def test_invalid_legacy_fields_and_existing_schema(self):
        library = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(db.close_all)
        conn = sqlite3.connect(library / db.DB_FILENAME)
        conn.executescript(db._SCHEMA.replace("warning TEXT,", ""))
        conn.close()
        for digit, added in (("a", "bad"), ("b", 1234)):
            folder = library / (digit * 20)
            folder.mkdir()
            (folder / "meta.json").write_text(json.dumps({
                "id": folder.name, "source": "book.pdf", "added": added,
                "progress": [], "status": {}, "pages": 2**100, "zoom": "bad",
                "exports": {"pdf": {"size": {}, "status": []}},
            }), "utf8")
        db.init(library)
        self.assertEqual(len(db.list_books()), 2)
        first = db.get_book("a" * 20)
        self.assertGreater(first["added"], 0)
        self.assertEqual(first["progress"], 0)
        self.assertIsNone(first["warning"])
        self.assertEqual(db.get_book("b" * 20)["added"], 1234)

    def test_legacy_meta_json_migration(self):
        legacy_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(db.close_all)
        self.addCleanup(setattr, server, "LIBRARY", server.LIBRARY)

        book_id = "a" * 20
        book_dir = legacy_dir / book_id
        book_dir.mkdir(parents=True)
        with server.MUPDF_LOCK, pymupdf.open() as doc:
            doc.new_page().insert_text((72, 72), "Legacy BookForge")
            (book_dir / "source.pdf").write_bytes(doc.tobytes())
        legacy_meta = {
            "id": book_id,
            "name": "Legacy.pdf",
            "source": "source.pdf",
            "format": "pdf",
            "status": "ready",
            "added": 1700000000.0,
            "progress": 3,
            "pages": 7,
            "error": None,
            "reader_kind": "pdf",
            "reader_file": "source.pdf",
            "exports": {},
        }
        meta_path = book_dir / "meta.json"
        meta_text = json.dumps(legacy_meta)
        meta_path.write_text(meta_text, "utf-8")

        server.LIBRARY = legacy_dir
        app = self.enterContext(server.create_server(0))
        runner = threading.Thread(target=app.serve_forever, kwargs={"poll_interval": 0.01})
        runner.start()
        self.addCleanup(runner.join)
        self.addCleanup(app.shutdown)

        connection = http.client.HTTPConnection("127.0.0.1", app.server_port, timeout=5)
        try:
            connection.request("GET", "/api/books")
            with connection.getresponse() as response:
                status = response.status
                listing = json.loads(response.read())
        finally:
            connection.close()

        self.assertEqual(status, 200)
        self.assertEqual(len(listing["books"]), 1)
        migrated = listing["books"][0]
        self.assertEqual(migrated["id"], book_id)
        self.assertEqual(migrated["name"], "Legacy.pdf")
        self.assertEqual(migrated["folder"], "Legacy")
        self.assertEqual(migrated["source"], "Legacy.pdf")
        self.assertEqual(migrated["progress"], 3)
        self.assertEqual(migrated["pages"], 7)
        self.assertEqual(migrated["reader_kind"], "mupdf")
        self.assertEqual(len(server.book_info(book_id, migrated)["sizes"]), 1)
        self.assertTrue((legacy_dir / "Legacy" / "Legacy.pdf").is_file())
        self.assertEqual((legacy_dir / "Legacy" / "meta.json").read_text("utf-8"), meta_text)


if __name__ == "__main__":
    unittest.main()
