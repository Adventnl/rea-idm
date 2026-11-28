"""Launch the local Slipstream interface."""

from contextlib import contextmanager
from functools import partial
from time import monotonic
from urllib.parse import quote
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
import argparse
import hmac
import json
import os
import secrets
import shutil
import sys
import webbrowser

from .browser_host import forward, install, write_json
from .manager import Manager

ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/language.js": ("language.js", "text/javascript; charset=utf-8"),
}
WEB_ROOT = Path(__file__).with_name("web")
MAX_BODY = 1024 * 1024


class LocalHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, manager, token, **kwargs):
        self.manager = manager
        self.token = token
        super().__init__(*args, **kwargs)

    def log_message(self, format, *args):
        pass

    def reply(self, status, data, content_type="application/json; charset=utf-8"):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "connect-src 'self'; img-src 'self'; base-uri 'none'; "
                         "frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def allowed(self, require_token=True):
        host = f"127.0.0.1:{self.server.server_port}"
        origin = self.headers.get("Origin")
        same_host = self.headers.get("Host") == host
        same_origin = origin is None or origin == f"http://{host}"
        authorized = not require_token or hmac.compare_digest(
            self.headers.get("X-Slipstream-Key", "").encode(), self.token.encode()
        )
        if same_host and same_origin and authorized:
            return True
        self.reply(403, {"error": "Open Slipstream from its launcher to reconnect."})
        return False

    def do_GET(self):
        route = urlsplit(self.path).path
        asset = ASSETS.get(route)
        if route.startswith("/exports/"):
            if self.allowed(require_token=False):
                self.export_file(route.removeprefix("/exports/"))
            return
        if not self.allowed(require_token=not asset):
            return
        if asset:
            filename, content_type = asset
            self.reply(200, (WEB_ROOT / filename).read_bytes(), content_type)
        elif route == "/api/state":
            self.reply(200, self.manager.snapshot())
        else:
            self.reply(404, {"error": "Page unavailable."})

    def export_file(self, key):
        with self.manager.lock:
            grant = self.manager.exports.get(key)
        if not grant or grant[0] < monotonic():
            self.reply(404, {"error": "This file export has expired."})
            return
        path = Path(grant[1])
        try:
            source = path.open("rb")
        except OSError:
            self.reply(404, {"error": "The file was moved or deleted."})
            return
        with source:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(path.name))
            self.send_header("Content-Length", str(os.fstat(source.fileno()).st_size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            try:
                shutil.copyfileobj(source, self.wfile, 128 * 1024)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_POST(self):
        if not self.allowed():
            return
        if self.headers.get_content_type() != "application/json":
            self.reply(415, {"error": "Expected a JSON request."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                raise ValueError("Request size is out of bounds.")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object.")
            route = urlsplit(self.path).path
            if route == "/api/downloads":
                self.reply(201, {"id": self.manager.add(data)})
                return
            if route in {"/api/batch", "/api/browser"}:
                entries = data.get("entries")
                self.reply(201, {"ids": self.manager.add_batch(entries, browser=route == "/api/browser")})
                return
            if route == "/api/queues":
                self.reply(200, {"id": self.manager.queue_action(data)})
                return
            if route == "/api/projects":
                self.reply(200, {"id": self.manager.project_action(data)})
                return
            if route == "/api/discover":
                self.reply(200, {"links": self.manager.preview(data)})
                return
            if route == "/api/browser-setup":
                folder = install(self.manager.data_dir, data.get("browser"))
                self.reply(200, {"folder": str(folder)})
                return
            if route == "/api/job":
                self.manager.update_job(data.get("id"), data)
            elif route == "/api/appearance":
                self.manager.configure_appearance(data)
            elif route == "/api/updates":
                self.reply(200, self.manager.check_update())
                return
            elif route == "/api/export":
                with self.manager.lock:
                    job_id = data.get("id")
                    job = self.manager.jobs.get(job_id) if isinstance(job_id, str) else None
                    if not job or job.state != "completed" or not job.target:
                        raise ValueError("Select a completed download.")
                    now = monotonic()
                    exports = self.manager.exports
                    for key in [key for key, grant in exports.items() if grant[0] < now]:
                        del exports[key]
                    if len(exports) >= 256:
                        del exports[next(iter(exports))]
                    key = secrets.token_urlsafe(24)
                    exports[key] = (now + 300, job.target)
                self.reply(200, {"path": "/exports/" + key})
                return
            elif route == "/api/settings":
                self.manager.configure(data)
            elif route == "/api/action":
                action = data.get("action")
                job_id = data.get("id")
                if not isinstance(action, str) or (job_id is not None and not isinstance(job_id, str)):
                    raise ValueError("Choose a valid action.")
                self.manager.act(action, job_id)
            elif route == "/api/folder":
                self.manager.open_folder()
            else:
                self.reply(404, {"error": "Action unavailable."})
                return
            self.reply(200, {})
        except (ValueError, UnicodeError) as error:
            self.reply(400, {"error": str(error)})
        except OSError as error:
            self.reply(500, {"error": f"Could not complete the action. {error.strerror or error}"})


def data_directory():
    home = Path.home()
    if sys.platform == "win32":
        return Path(os.getenv("LOCALAPPDATA", home / "AppData" / "Local")) / "Slipstream"
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Slipstream"
    return Path(os.getenv("XDG_DATA_HOME", home / ".local" / "share")) / "slipstream"


@contextmanager
def instance_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "instance.lock").open("ab") as lock:
        try:
            if sys.platform == "win32":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError("Slipstream is already running for this data folder.") from error
        yield


def main():
    parser = argparse.ArgumentParser(description="Slipstream local download manager")
    parser.add_argument("--data-dir", type=Path, default=data_directory())
    parser.add_argument("--download-dir", type=Path, default=Path.home() / "Downloads",
                        help="default folder for a new queue")
    parser.add_argument("--port", type=int, default=0, help="local port to listen on")
    parser.add_argument("--no-browser", action="store_true", help="print the local link without opening it")
    parser.add_argument("--add", metavar="URL", nargs="+", help="send URLs to the running app")
    parser.add_argument("--setup-browser", choices=("chrome", "edge", "firefox", "chromium", "opera", "safari"))
    args = parser.parse_args()
    directory = args.data_dir.expanduser().resolve()
    try:
        if args.setup_browser:
            print(install(directory, args.setup_browser))
            return
        if args.add:
            result = forward(directory, {"entries": [{"url": url} for url in args.add]})
            if "error" in result:
                raise ValueError(result["error"])
            print(f"Added {len(result['ids'])} download(s).")
            return
        with instance_lock(directory):
            manager = Manager(args.data_dir.expanduser().resolve(), args.download_dir.expanduser().resolve())
            try:
                token = secrets.token_urlsafe(32)
                handler = partial(LocalHandler, manager=manager, token=token)
                with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
                    url = f"http://127.0.0.1:{server.server_port}/#{token}"
                    runtime = directory / "browser.json"
                    write_json(runtime, {"port": server.server_port, "token": token})
                    try:
                        print(f"Slipstream is running at {url}", flush=True)
                        if not args.no_browser:
                            webbrowser.open(url)
                        server.serve_forever()
                    finally:
                        runtime.unlink(missing_ok=True)
            except KeyboardInterrupt:
                pass
            finally:
                manager.close()
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"Slipstream could not start. {error}\n")


if __name__ == "__main__":
    main()
