import http.client
import json
import os
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

import pymupdf

from bookforge import db, reader, server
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
        connection = http.client.HTTPConnection("127.0.0.1", self.app.server_port, timeout=5)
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
        cutoff = time.monotonic() + 5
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
        with mock.patch.object(reader, "_open_mupdf", wraps=reader._open_mupdf) as open_document:
            status, details = self.request("GET", path)
            self.assertEqual(status, 200)
            self.assertEqual(len(details["sizes"]), 3201)
            status, png = self.request("GET", path + "/page/1799?w=3000")
            self.assertEqual(status, 200)
            width, height = struct.unpack_from(">II", png, 16)
            self.assertLessEqual(width * height, reader.MAX_RENDER_PIXELS * 1.002)
            self.assertEqual(self.request("GET", path + "/text/1799")[1][0][-1], "Distant page test")
            self.assertEqual(self.request("GET", path + "/page/3200")[0], 200)
            open_document.assert_called_once()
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

        cutoff = time.monotonic() + 10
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
                                      headers=self.mutation), (200, {"ok": True}))
        self.assertEqual(self.request("GET", path + "/exports/txt")[0], 404)
        self.assertNotIn("txt", server.read_meta(book_id).get("exports", {}))


class MigrationTests(unittest.TestCase):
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
        self.assertTrue((legacy_dir / "Legacy" / "Legacy.pdf").is_file())
        self.assertEqual((legacy_dir / "Legacy" / "meta.json").read_text("utf-8"), meta_text)


if __name__ == "__main__":
    unittest.main()
