from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from time import monotonic, sleep, time
from unittest.mock import patch
from urllib.error import HTTPError
import re
import sys
import unittest

from slipstream.manager import Manager
from slipstream.network import http_opener

BODY = bytes(range(251)) * 36_000
UPDATED = BODY[::-1]


@contextmanager
def serving(handler, **attributes):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        for key, value in attributes.items():
            setattr(server, key, value)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        path = self.path
        pages = {
            "/site/": ('text/html', b'<link rel="stylesheet" href="site.css"><a href="next.html">Next</a>'
                                   b'<img src="image.png"><a href="/plain">File</a>'),
            "/site/next.html": ('text/html', b'<a href="/site/">Home</a>'),
            "/site/site.css": ('text/css', b'img { background: url(image.png) }'),
            "/site/image.png": ('image/png', b'image payload'),
        }
        if path in pages:
            kind, content = pages[path]
            with self.server.guard:
                tag = self.server.tag
                if path == "/site/image.png" and tag == '"v2"':
                    content = b'new image payload'
            fresh = self.headers.get("If-None-Match") != tag
            self.send_response(200 if fresh else 304)
            self.send_header("Content-Type", kind)
            self.send_header("ETag", tag)
            self.send_header("Content-Length", str(len(content) if fresh else 0))
            self.end_headers()
            if fresh:
                self.wfile.write(content)
            return
        if path == "/basic" and self.headers.get("Authorization") != "Basic YWxpY2U6c2VjcmV0":
            self.send_error(401)
            return
        if path == "/missing":
            self.send_error(404)
            return
        if path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/range")
            self.end_headers()
            return

        header = self.headers.get("Range")
        condition = self.headers.get("If-Range")
        with self.server.guard:
            self.server.requests.append((path, header, condition))
            payload, tag = self.server.payload, self.server.tag

        match = re.fullmatch(r"bytes=(\d+)-(\d+)", header or "")
        supports_range = path != "/plain"
        use_range = supports_range and match and (condition is None or condition == tag)
        if path == "/ignore-ranges" and condition:
            use_range = False
        if path == "/empty":
            if header:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */0")
                self.end_headers()
                return
            payload = b""

        start, end = (int(value) for value in match.groups()) if use_range else (0, len(payload) - 1)
        self.send_response(206 if use_range else 200)
        size = end - start + 1
        if use_range:
            reported_start = start + 1 if path == "/bad-range" and condition else start
            self.send_header("Content-Range", f"bytes {reported_start}-{end}/{len(payload)}")
        if path != "/no-validator":
            self.send_header("ETag", tag)
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''safe%20name.bin")
        self.send_header("Content-Length", str(size))
        self.end_headers()

        if path == "/short" and condition:
            end = start + 32767
        try:
            for index in range(start, end + 1, 32_768):
                self.wfile.write(payload[index:min(end + 1, index + 32_768)])
                if path == "/slow":
                    sleep(0.012)
        except (BrokenPipeError, ConnectionResetError):
            pass


class DownloadsTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.downloads = self.root / "downloads"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        self.server.guard = Lock()
        self.server.requests = []
        self.server.payload = BODY
        self.server.tag = '"v1"'
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.start_manager()
        self.addCleanup(self.close_manager)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def start_manager(self):
        self.manager = Manager(self.root / "data", self.downloads)

    def close_manager(self):
        if self.manager:
            self.manager.close()
            self.manager = None

    def add(self, path, **settings):
        return self.manager.add({"url": f"http://127.0.0.1:{self.server.server_port}{path}", **settings})

    def wait(self, job_id, check, timeout=8):
        end = monotonic() + timeout
        while monotonic() < end:
            job = next(job for job in self.manager.snapshot()["jobs"] if job["id"] == job_id)
            if check(job):
                return job
            sleep(0.025)
        self.fail(f"Condition not reached. Last job state: {job}")

    def status(self, job_id, state):
        return self.wait(job_id, lambda job: job["state"] == state)

    def completed(self, job_id, expected=BODY):
        job = self.status(job_id, "completed")
        file = Path(job["target"])
        self.assertEqual(file.read_bytes(), expected)
        return file

    def captures(self):
        with self.server.guard:
            return list(self.server.requests)

    def test_parallel_transfer_and_collision(self):
        self.downloads.mkdir()
        original = self.downloads / "safe name.bin"
        original.write_bytes(b"existing")
        job = self.add("/redirect")
        self.assertEqual(self.completed(job).name, "safe name (1).bin")
        self.assertEqual(original.read_bytes(), b"existing")
        parts = [header for path, header, tag in self.captures() if path == "/range" and tag == '"v1"']
        self.assertGreater(len(set(parts)), 1)
        self.assertFalse(list(self.downloads.glob(".slipstream-*.part")))

    def test_range_requests_and_later_jobs_reuse_http11_connections(self):
        requests = []

        class KeepAliveFixture(Fixture):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                requests.append((self.client_address, self.headers.get("Range"), self.path))
                super().do_GET()

        with serving(KeepAliveFixture, payload=BODY, tag='"v1"', guard=Lock(), requests=[]) as server:
            url = f"http://127.0.0.1:{server.server_port}/range"
            self.manager.configure({**self.manager.settings, "connections": 1})
            self.completed(self.manager.add({"url": url}))
            self.assertEqual(len(requests), 3)
            self.assertEqual(requests[0][1], "bytes=0-0")
            self.assertEqual(len({client for client, *_ in requests}), 1)
            self.completed(self.manager.add({"url": url, "name": "second.bin"}))
            self.assertEqual(len(requests), 6)
            self.assertEqual(len({client for client, *_ in requests}), 1)
            self.close_manager()

    def test_keep_alive_discards_partial_responses_and_retries_idle_disconnect(self):
        requests = []

        class HTTP11(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_GET(self):
                requests.append(self.client_address)
                self.send_response(304 if self.path == "/unchanged" else 200)
                if self.path == "/chunked":
                    self.send_header("Transfer-Encoding", "chunked")
                elif self.path != "/unchanged":
                    self.send_header("Content-Length", "5")
                self.end_headers()
                if self.path == "/chunked":
                    self.wfile.write(b"5\r\nhello\r\n0\r\n\r\n")
                elif self.path != "/unchanged":
                    self.wfile.write(b"hello")
                if self.path == "/drop":
                    self.close_connection = True

        with serving(HTTP11) as server:
            url = f"http://127.0.0.1:{server.server_port}"
            opener = http_opener(pool=self.manager.http)
            with opener(url + "/chunked") as response:
                self.assertEqual(response.read(), b"hello")
            with self.assertRaises(HTTPError) as error:
                opener(url + "/unchanged")
            self.assertEqual(error.exception.code, 304)
            error.exception.close()
            with opener(url + "/partial") as response:
                self.assertEqual(response.read(1), b"h")
            self.assertEqual(len(set(requests)), 1)
            with opener(url + "/drop") as response:
                self.assertEqual(response.read(), b"hello")
            self.assertNotEqual(requests[-2], requests[-1])
            with opener(url + "/plain") as response:
                self.assertEqual(response.read(), b"hello")
            self.assertNotEqual(requests[-2], requests[-1])
            self.close_manager()

    def test_capture_imports_only_new_finished_files_and_preserves_them(self):
        folder = self.root / "capture"
        folder.mkdir()
        (folder / "existing.zip").write_bytes(b"existing")
        partial = folder / "incoming.crdownload"
        partial.write_bytes(b"partial")
        local = folder / "notes.txt"
        source = "https://example.test/download.zip"
        with patch("slipstream.capture.download_source",
                   side_effect=lambda path: source if path.suffix == ".zip" else None):
            self.manager.configure({**self.manager.settings, "capture_folder": str(folder)})
            local.write_bytes(b"local file")
            target = partial.with_name("incoming.zip")
            partial.write_bytes(b"finished")
            partial.rename(target)
            until = monotonic() + 6
            while not (jobs := self.manager.snapshot()["jobs"]) and monotonic() < until:
                sleep(0.1)
            self.assertEqual(len(jobs), 1)
            job = jobs[0]
            self.assertEqual((job["target"], job["url"], job["state"], job["received"]),
                             (str(target), source, "completed", 8))
            self.manager.queues["main"]["sync"] = True
            self.manager.queue_action({"id": "main", "action": "start"})
            self.assertEqual(self.status(job["id"], "completed")["target"], str(target))
            self.manager.act("remove_completed")
            self.assertEqual(target.read_bytes(), b"finished")
            sleep(1.2)
            self.assertEqual(self.manager.snapshot()["jobs"], [])


    def test_resume_after_reopening_continues_a_partial_range(self):
        job = self.add("/slow")
        self.wait(job, lambda item: item["received"] > 100_000)
        self.manager.act("pause", job)
        paused = self.status(job, "paused")
        self.assertGreater(paused["received"], 0)
        self.close_manager()
        self.start_manager()
        self.assertEqual(self.status(job, "paused")["received"], paused["received"])
        before = len(self.captures())
        self.manager.act("resume", job)
        self.completed(job)
        requests = self.captures()[before:]
        self.assertTrue(any(header and tag and int(header[6:].split("-")[0]) % (2 * 1024 * 1024)
                            for _, header, tag in requests))

    def test_server_changes_representation_before_resume(self):
        job = self.add("/slow")
        self.wait(job, lambda item: item["received"] > 100_000)
        self.manager.act("pause", job)
        self.status(job, "paused")
        with self.server.guard:
            self.server.payload, self.server.tag = UPDATED, '"v2"'
        self.manager.act("resume", job)
        self.completed(job, UPDATED)

    def test_single_connection_fallbacks_and_empty_response(self):
        for path in ("/plain", "/no-validator", "/ignore-ranges", "/bad-range", "/empty"):
            with self.subTest(path=path):
                job_id = self.add(path, name=path.lstrip("/") + ".bin")
                self.completed(job_id, b"" if path == "/empty" else BODY)
        self.assertIn(("/no-validator", None, None), self.captures())
        self.assertIn(("/bad-range", None, None), self.captures())

    def test_scheduled_job_and_failures(self):
        scheduled = self.add("/plain", start_at=time() + 120)
        self.status(scheduled, "queued")
        self.manager.act("pause_all")
        self.status(scheduled, "paused")
        self.assertEqual(self.captures(), [])
        self.manager.act("resume", scheduled)
        path = self.completed(scheduled)
        self.manager.act("remove", scheduled)
        self.assertTrue(path.is_file())
        self.assertEqual(self.manager.snapshot()["jobs"], [])
        self.assertIn("HTTP 404", self.status(self.add("/missing"), "failed")["error"])
        self.assertIn("before all bytes", self.status(self.add("/short"), "failed")["error"])

    def test_named_queue_holds_and_releases_entries(self):
        queue = self.manager.queue_action({"action": "save", "id": "", "name": "Later", "enabled": False})
        held = self.add("/plain", queue=queue, name="held.bin")
        self.status(held, "queued")
        sleep(0.6)
        self.assertEqual(self.captures(), [])
        self.manager.act("resume", held)
        self.completed(held)
        self.assertFalse(next(item["enabled"] for item in self.manager.snapshot()["queues"] if item["id"] == queue))
        second = self.add("/plain", queue=queue, name="second.bin")
        self.manager.queue_action({"id": queue, "action": "start"})
        path = self.completed(second)
        self.manager.act("remove_completed")
        self.assertTrue(path.is_file())
        self.assertFalse(self.manager.snapshot()["jobs"])

    def test_site_mirror_rewrites_links_and_updates_in_place(self):
        site = f"http://127.0.0.1:{self.server.server_port}/site/"
        links = self.manager.preview({"url": site, "extensions": "png"})
        self.assertEqual(links, [{"url": site + "image.png", "page": False}])
        project = self.manager.project_action({
            "action": "save", "id": "", "url": site, "depth": 1, "mirror": True,
            "extensions": "png css",
        })
        self.manager.project_action({"id": project, "action": "start"})

        def wait_project(previous=0):
            end = monotonic() + 8
            while monotonic() < end:
                state = self.manager.snapshot()
                items = {job["url"]: job for job in state["jobs"] if job["project"] == project}
                completed = items and all(item["state"] == "completed" for item in items.values())
                record = next(item for item in state["projects"] if item["id"] == project)
                if completed and (record.get("last_run") or 0) > previous and len(items) == 4:
                    return items, record["last_run"]
                sleep(0.025)
            self.fail(f"Grabber did not finish: {state}")

        items, last_run = wait_project()
        page = Path(items[site]["target"])
        image = Path(items[site + "image.png"]["target"])
        css = Path(items[site + "site.css"]["target"])
        self.assertIn('src="' + image.name + '"', page.read_text())
        self.assertIn('url("' + image.name + '")', css.read_text())
        self.assertEqual(image.read_bytes(), b"image payload")
        with self.server.guard:
            self.server.tag = '"v2"'
        self.manager.project_action({"id": project, "action": "start"})
        updated, _ = wait_project(last_run)
        self.assertEqual(Path(updated[site + "image.png"]["target"]), image)
        self.assertEqual(image.read_bytes(), b"new image payload")

    def test_synchronizing_queue_updates_completed_download(self):
        key = self.manager.queue_action({
            "action": "save", "id": "", "name": "Sync", "enabled": True, "sync": True,
        })
        job = self.add("/site/image.png", queue=key)
        path = self.completed(job, expected=b"image payload")
        with self.server.guard:
            self.server.tag = '"v2"'
        self.manager.queue_action({"action": "start", "id": key})
        updated = self.wait(job, lambda item: item["state"] == "completed" and item["received"] > 13)
        self.assertEqual(Path(updated["target"]), path)
        self.assertEqual(path.read_bytes(), b"new image payload")

    def test_authentication_is_scoped_and_ephemeral(self):
        job = self.add("/basic", username="alice", password="secret")
        self.completed(job)
        self.assertNotIn("secret", self.manager.state_file.read_text())
        response = self.status(self.add("/basic"), "failed")
        self.assertIn("HTTP 401", response["error"])

    def test_cancel_active_transfer_clears_partial_data(self):
        job = self.add("/slow")
        self.wait(job, lambda item: item["received"] > 100_000)
        self.manager.act("cancel", job)
        until = monotonic() + 5
        while monotonic() < until and self.manager.snapshot()["jobs"]:
            sleep(0.02)
        self.assertEqual(self.manager.snapshot()["jobs"], [])
        self.assertFalse((self.manager.data_dir / "parts" / job).exists())

    def test_quota_can_be_raised_while_a_transfer_waits(self):
        settings = self.manager.snapshot()["settings"]
        self.manager.configure({**settings, "quota": 1})
        job = self.add("/slow")
        self.wait(job, lambda item: item["received"] > 500_000)
        sleep(0.4)
        stalled = self.status(job, "downloading")
        self.assertLessEqual(stalled["received"], 1024 * 1024)
        self.manager.configure({**settings, "quota": 0})
        self.completed(job)

    def test_failed_scanner_blocks_publication(self):
        settings = self.manager.snapshot()["settings"]
        settings["scanner"] = [sys.executable, "-c", "raise SystemExit(4)"]
        self.manager.configure(settings)
        failed = self.status(self.add("/plain"), "failed")
        self.assertIn("scanner returned code 4", failed["error"])
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_publication_recovered_after_a_crash(self):
        job_id = self.add("/plain", start_at=time() + 120)
        self.downloads.mkdir()
        job = self.manager.jobs[job_id]
        job.stage.write_bytes(BODY)
        import os
        target = self.downloads / "final.bin"
        os.link(job.stage, target)
        with self.manager.lock:
            job.state = "saving"
            job.target = str(target)
            job.received = len(BODY)
            self.manager.save()
        self.close_manager()
        self.start_manager()
        self.assertEqual(self.completed(job_id), target)
        self.assertFalse(job.stage.exists())


if __name__ == "__main__":
    unittest.main()
