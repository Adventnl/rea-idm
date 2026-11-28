"""Persistent download queue and file publication."""

from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import Event, RLock, Thread
from time import monotonic, time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from uuid import uuid4
import json
import os
import shutil
import subprocess
import sys

from .capture import CaptureFolder, file_stamp
from .grabber import discover
from .http_pool import ConnectionPool
from .limits import Limits
from .mirror import mirror_name, rewrite
from .network import external_transfer, http_opener
from .updates import check

from .transfer import Paused, TransferError, check_stop, download_url, safe_name, transfer, url_name

ACTIVE = {"downloading", "pausing", "saving"}
MAX_JOBS = 4
MAX_CONNECTIONS = 8


@dataclass
class Job:
    id: str
    url: str
    folder: str
    name: str
    created: float
    start_at: float | None = None
    custom_name: str = ""
    state: str = "queued"
    size: int | None = None
    received: int = 0
    part_count: int = 0
    metadata: dict | None = None
    target: str | None = None
    error: str | None = None
    queue: str = "main"
    category: str = ""
    description: str = ""
    updated: float | None = None
    rate_limit: int = 0
    completion: str = "none"
    auth: str = "basic"
    referer: str = ""
    media: bool = False
    project: str = ""
    source_stamp: dict | None = None
    published_stat: list | None = None
    mirror_path: str = ""
    cancelled: bool = False
    start_now: bool = False
    refreshing: bool = False
    captured: bool = False

    @property
    def stage(self):
        return Path(self.folder) / f".slipstream-{self.id}.part"


@dataclass
class Worker:
    stop: Event
    thread: Thread
    samples: deque = field(default_factory=lambda: deque(maxlen=1024))
    sample_time: float = field(default_factory=monotonic)
    sample_bytes: int = 0


class Manager:
    def __init__(self, data_dir: Path, download_dir: Path):
        self.data_dir = data_dir
        self.state_file = data_dir / "queue.json"
        self.lock = RLock()
        self.wake = Event()
        self.closing = False
        self.http = ConnectionPool()
        self.pending: dict[str, Worker] = {}
        self.settings = {
            "folder": str(download_dir), "jobs": 2, "connections": 4, "rate": 0,
            "quota": 0, "proxy": "", "scanner": [], "disconnect": [], "update_feed": "", "capture_folder": "",
            "categories": {
                "Archives": "zip rar 7z tar gz bz2 xz",
                "Documents": "pdf txt doc docx xls xlsx ppt pptx epub csv",
                "Music": "mp3 flac wav aac m4a ogg opus",
                "Programs": "exe msi dmg pkg appimage deb rpm",
                "Video": "mp4 mkv mov avi webm m4v mpeg m3u8 mpd",
                "Images": "jpg jpeg png gif webp svg avif ico",
            },
        }
        self.queues = {"main": {"id": "main", "name": "Main queue", "enabled": True}}
        self.projects = {}
        self.project_workers = {}
        self.credentials = {}
        self.cookies = {}
        self.exports = {}
        self.appearance = {}
        self.release = None
        self.release_checked = 0
        self.update_worker = None
        self.usage_saved = time()
        self.limits = Limits({})
        self.jobs: dict[str, Job] = {}
        data_dir.mkdir(parents=True, exist_ok=True)
        if self.state_file.exists():
            state = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.settings.update(state["settings"])
            self.jobs = {job["id"]: Job(**job) for job in state["jobs"]}
            self.queues.update(state.get("queues", {}))
            self.projects = state.get("projects", {})
            self.appearance = state.get("appearance", {})
            self.release = state.get("release")
            self.release_checked = state.get("release_checked", 0)
            self.limits = Limits(state.get("usage", {}))
            for project in self.projects.values():
                if project.get("state") == "scanning":
                    project["state"] = "paused"
        self.recover()
        capture_folder = self.settings["capture_folder"]
        self.capture = CaptureFolder(capture_folder) if capture_folder else None
        self.scheduler = Thread(target=self.dispatch, name="download-queue")
        self.scheduler.start()

    def parts(self, job):
        return self.data_dir / "parts" / job.id

    def recover(self):
        for job in self.jobs.values():
            if job.cancelled:
                shutil.rmtree(self.parts(job), ignore_errors=True)
                self.clean_stage(job)
                continue
            if job.state == "saving" and job.target and job.stage.exists():
                try:
                    if job.stage.samefile(job.target):
                        job.state = "completed"
                        job.name = Path(job.target).name
                        job.size = job.received = job.stage.stat().st_size
                        job.published_stat = fingerprint(job.stage)
                except FileNotFoundError:
                    pass
            if job.state in ACTIVE:
                job.state = "paused"
            if job.state != "completed":
                if not (job.refreshing or job.project):
                    job.target = None
                job.received = sum(part.stat().st_size for part in self.parts(job).glob("*.part"))
                if not job.metadata:
                    job.received = 0
                    shutil.rmtree(self.parts(job), ignore_errors=True)
            self.clean_stage(job)
            if job.state == "completed":
                shutil.rmtree(self.parts(job), ignore_errors=True)
        self.jobs = {key: job for key, job in self.jobs.items() if not job.cancelled}
        self.save()

    def save(self):
        temp = self.state_file.with_suffix(".tmp")
        with temp.open("w", encoding="utf-8") as output:
            json.dump({"settings": self.settings, "jobs": [asdict(job) for job in self.jobs.values()],
                       "queues": self.queues, "projects": self.projects, "usage": self.limits.snapshot(),
                       "appearance": self.appearance, "release": self.release, "release_checked": self.release_checked},
                      output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        temp.replace(self.state_file)
        self.usage_saved = time()

    def snapshot(self):
        with self.lock:
            now = monotonic()
            jobs = []
            for job in reversed(self.jobs.values()):
                item = {key: value for key, value in vars(job).items() if key != "metadata"}
                worker = self.pending.get(job.id)
                item["resumable"] = job.metadata is not None
                item["category_manual"] = job.category
                item["category"] = job.category or self.category(job.name)
                item["rate"] = 0
                if worker and job.state == "downloading":
                    while worker.samples and worker.samples[0][0] < now - 4:
                        worker.samples.popleft()
                    if worker.samples:
                        before, previous = worker.samples[0]
                        item["rate"] = max(0, int((job.received - previous) / max(now - before, 0.25)))
                jobs.append(item)
            return {"settings": dict(self.settings), "jobs": jobs,
                    "capture_error": bool(self.capture and self.capture.error),
                    "platform": sys.platform,
                    "queues": [dict(queue) for queue in self.queues.values()],
                    "projects": [dict(project) for project in self.projects.values()],
                    "appearance": dict(self.appearance),
                    "release": {key: value for key, value in self.release.items() if key != "notes"} if self.release else None}

    def category(self, name):
        suffix = Path(name).suffix.lower().lstrip(".")
        return next((label for label, extensions in self.settings["categories"].items()
                     if suffix in extensions.split()), "Other")

    def new_job(self, data):
        value = bounded_text(data.get("url", ""), 8192)
        name = bounded_text(data.get("name", ""), 512)
        url = download_url(value)
        name = safe_name(name) if name.strip() else ""
        start_at = schedule_time(data.get("start_at"))
        queue = data.get("queue", "main")
        if not isinstance(queue, str) or queue not in self.queues:
            raise ValueError("Choose an existing queue.")
        category = bounded_text(data.get("category", ""), 50)
        if category and category not in self.settings["categories"]:
            raise ValueError("Choose an existing category.")
        folder = folder_path(data["folder"]) if data.get("folder") else self.settings["folder"]
        auth = data.get("auth", "basic")
        if auth not in ("basic", "ntlm", "negotiate"):
            raise ValueError("Choose a supported authentication method.")
        referer = data.get("referer", "")
        if referer:
            referer = download_url(bounded_text(referer, 8192), {"http", "https"})
        job = Job(uuid4().hex, url, folder, name or url_name(url), time(), start_at,
                  custom_name=name, queue=queue, category=category,
                  description=bounded_text(data.get("description", ""), 1000),
                  rate_limit=integer(data.get("rate_limit", 0), 0, 2_000_000, "speed limit"),
                  completion=completion(data.get("completion", "none")), auth=auth, referer=referer,
                  media=data.get("media") is True)
        if data.get("hold") is True:
            job.state = "paused"
        credentials = (bounded_text(data.get("username", ""), 512), bounded_text(data.get("password", ""), 2048))
        return job, credentials

    def add_batch(self, entries, browser=False):
        if not isinstance(entries, list) or not 1 <= len(entries) <= 500:
            raise ValueError("Add between 1 and 500 URLs at a time.")
        if not all(isinstance(item, dict) for item in entries):
            raise ValueError("Each download must contain a URL.")
        cookies = [bounded_text(item.get("cookie", ""), 8192) for item in entries] if browser else []
        if any("\r" in cookie or "\n" in cookie or not cookie.isascii() for cookie in cookies):
            raise ValueError("The browser sent an unsupported cookie value.")
        if browser and len(entries) == 1 and entries[0].get("automatic") is True:
            self.verify_browser_download(entries[0], cookies[0])
        with self.lock:
            records = [self.new_job(data) for data in entries]
            for job, credentials in records:
                self.jobs[job.id] = job
                if any(credentials):
                    self.credentials[job.id] = credentials
            for (job, _), cookie in zip(records, cookies):
                if cookie:
                    self.cookies[job.id] = cookie
            try:
                self.save()
            except OSError:
                for job, _ in records:
                    self.jobs.pop(job.id)
                    self.credentials.pop(job.id, None)
                    self.cookies.pop(job.id, None)
                raise
            self.wake.set()
        return [job.id for job, _ in records]

    def verify_browser_download(self, data, cookie):
        url = download_url(bounded_text(data.get("url", ""), 8192), {"http", "https"})
        referer = bounded_text(data.get("referer", ""), 8192)
        if referer:
            referer = download_url(referer, {"http", "https"})
        opener = http_opener(self.settings["proxy"], url, referer=referer, cookie=cookie, timeout=4, pool=self.http)
        try:
            with opener(url, {"Range": "bytes=0-0"}) as response:
                media_type = response.headers.get_content_type()
                if (media_type in {"text/html", "application/xhtml+xml"}
                        and response.headers.get_content_disposition() != "attachment"):
                    raise ValueError("The browser download requires its original request.")
        except HTTPError as error:
            error.close()
            if error.code != 416 or error.headers.get("Content-Range") != "bytes */0":
                raise ValueError("Slipstream could not open this download. Continue in the browser.") from error
        except (OSError, URLError) as error:
            raise ValueError("Slipstream could not open this download. Continue in the browser.") from error

    def add(self, data):
        return self.add_batch([data])[0]

    def configure(self, data):
        settings = {
            "folder": folder_path(data.get("folder")),
            "jobs": integer(data.get("jobs"), 1, MAX_JOBS, "simultaneous downloads"),
            "connections": integer(data.get("connections"), 1, MAX_CONNECTIONS, "connections"),
            "rate": integer(data.get("rate", 0), 0, 2_000_000, "speed limit"),
            "quota": integer(data.get("quota", 0), 0, 2_000_000, "hourly quota"),
            "proxy": bounded_text(data.get("proxy", ""), 2048),
            "scanner": command_arguments(data.get("scanner", [])),
            "disconnect": command_arguments(data.get("disconnect", [])),
            "update_feed": bounded_text(data.get("update_feed", ""), 2048),
        }
        if settings["proxy"]:
            settings["proxy"] = download_url(settings["proxy"], {"http", "https", "ftp", "socks4", "socks5", "socks5h"})
        if settings["update_feed"]:
            settings["update_feed"] = download_url(settings["update_feed"], {"https"})
        if "categories" in data:
            categories = data["categories"]
            if not isinstance(categories, dict) or len(categories) > 32:
                raise ValueError("Enter up to 32 categories.")
            settings["categories"] = {
                bounded_text(label, 50): bounded_text(extensions, 512).lower().replace(",", " ").replace(".", "")
                for label, extensions in categories.items() if label.strip()
            }
        Path(settings["folder"]).mkdir(parents=True, exist_ok=True)
        if "capture_folder" in data:
            capture_folder = bounded_text(data["capture_folder"], 8192).strip()
            settings["capture_folder"] = folder_path(capture_folder) if capture_folder else ""
        with self.lock:
            old_settings = self.settings
            capture = self.capture
            if "capture_folder" in settings and settings["capture_folder"] != old_settings["capture_folder"]:
                capture = CaptureFolder(settings["capture_folder"]) if settings["capture_folder"] else None
                if capture and capture.error:
                    raise ValueError("Choose a readable download capture folder.")
            self.settings = {**self.settings, **settings}
            previous_update = self.release, self.release_checked
            if old_settings["update_feed"] != settings["update_feed"]:
                self.release, self.release_checked = None, 0
            try:
                self.save()
            except OSError:
                self.settings = old_settings
                self.release, self.release_checked = previous_update
                raise
            self.capture = capture
            self.wake.set()

    def capture_downloads(self, capture):
        for path, stamp, source in capture.scan():
            with self.lock:
                if self.capture is not capture or self.closing:
                    return
                try:
                    if file_stamp(path) != stamp or any(job.target == str(path) for job in self.jobs.values()):
                        continue
                    now = time()
                    job = Job(uuid4().hex, source, str(path.parent), path.name, now,
                              state="completed", size=stamp[2], received=stamp[2], target=str(path),
                              updated=now, published_stat=stamp, captured=True)
                    self.jobs[job.id] = job
                    try:
                        self.save()
                    except OSError:
                        self.jobs.pop(job.id)
                        capture.error = True
                        return
                except OSError:
                    continue

    def configure_appearance(self, data):
        appearance = {}
        for key, accepted in {
            "theme": {"system", "light", "dark"}, "skin": {"icons", "compact", "text"},
            "language": {"en", "es", "fr", "zh-CN"},
        }.items():
            value = data.get(key)
            if value is not None:
                if not isinstance(value, str) or value not in accepted:
                    raise ValueError("Choose a supported appearance setting.")
                appearance[key] = value
        for key in ("toolbar", "columns", "hiddenTools", "hiddenColumns"):
            if key in data:
                appearance[key] = command_arguments(data[key])
        appearance["hideCategories"] = data.get("hideCategories") is True
        with self.lock:
            old = self.appearance
            self.appearance = appearance
            try:
                self.save()
            except OSError:
                self.appearance = old
                raise

    def check_update(self):
        with self.lock:
            feed, proxy = self.settings["update_feed"], self.settings["proxy"]
        result = check(feed, proxy)
        with self.lock:
            if self.settings["update_feed"] == feed:
                self.release, self.release_checked = result, time()
                self.save()
        return result

    def automatic_update(self):
        try:
            self.check_update()
        except (OSError, ValueError):
            with self.lock:
                self.release_checked = time() - 6 * 86400
        finally:
            with self.lock:
                self.update_worker = None

    def queue_action(self, data):
        with self.lock:
            key = data.get("id", "main")
            action = data.get("action")
            queue = self.queues.get(key) if isinstance(key, str) else None
            if action == "save":
                if key and queue is None:
                    raise ValueError("Choose an existing queue.")
                if not key and len(self.queues) >= 32:
                    raise ValueError("Keep up to 32 queues.")
                key = key or uuid4().hex
                start_at = schedule_time(data.get("start_at"))
                stop_at = schedule_time(data.get("stop_at"))
                if start_at and stop_at and stop_at <= start_at:
                    raise ValueError("The stop time must follow the start time.")
                self.queues[key] = {
                    "id": key, "name": bounded_text(data.get("name", ""), 60).strip() or "Queue",
                    "enabled": data.get("enabled") is True, "start_at": start_at, "stop_at": stop_at,
                    "waiting": bool(start_at and start_at > time()), "sync": data.get("sync") is True,
                    "repeat": integer(data.get("repeat", 0), 0, 525600, "repeat interval"),
                    "completion": completion(data.get("completion", "none")),
                    "armed": bool(queue and queue.get("armed")),
                }
            elif queue is None:
                raise ValueError("Choose an existing queue.")
            elif action == "start":
                queue.update(enabled=True, start_at=None, waiting=False)
                for job in self.jobs.values():
                    if job.queue == key:
                        self.ready_queue_job(job, queue, manual=True)
            elif action == "stop":
                queue.update(enabled=False, armed=False)
                for job in self.jobs.values():
                    if job.queue == key and job.state == "downloading":
                        self.pause(job)
            elif action == "delete" and key != "main":
                if any(project["queue"] == key for project in self.projects.values()):
                    raise ValueError("Move or delete Grabber projects using this queue first.")
                if any(job.queue == key and job.state in ACTIVE for job in self.jobs.values()):
                    raise ValueError("Stop this queue before deleting it.")
                for job in self.jobs.values():
                    if job.queue == key:
                        if job.state == "queued" and not queue.get("enabled"):
                            job.state = "paused"
                        job.queue = "main"
                del self.queues[key]
            else:
                raise ValueError("Choose a valid queue action.")
            self.save()
            self.wake.set()
            return key

    def preview(self, data):
        url = bounded_text(data.get("url", ""), 8192)
        try:
            return discover(url, integer(data.get("depth", 0), 0, 3, "page depth"),
                            bounded_text(data.get("extensions", ""), 512), data.get("mirror") is True,
                            opener=http_opener(self.settings["proxy"], url, pool=self.http))
        except HTTPError as error:
            raise ValueError(f"The page returned HTTP {error.code}.") from error
        except URLError as error:
            raise ValueError(f"Could not load the page. {error.reason}") from error

    def project_action(self, data):
        with self.lock:
            key = data.get("id", "")
            action = data.get("action")
            project = self.projects.get(key) if isinstance(key, str) else None
            if action == "save":
                if key and not project:
                    raise ValueError("Choose an existing project.")
                if key in self.project_workers:
                    raise ValueError("Stop the project before editing it.")
                if not key and len(self.projects) >= 32:
                    raise ValueError("Keep up to 32 Grabber projects.")
                queue = data.get("queue", "main")
                if not isinstance(queue, str) or queue not in self.queues:
                    raise ValueError("Choose an existing queue.")
                url = download_url(bounded_text(data.get("url", ""), 8192), {"http", "https"})
                key = key or uuid4().hex
                start_at = schedule_time(data.get("start_at"))
                stop_at = schedule_time(data.get("stop_at"))
                if start_at and stop_at and stop_at <= start_at:
                    raise ValueError("The stop time must follow the start time.")
                self.projects[key] = {
                    "id": key, "name": bounded_text(data.get("name", ""), 60).strip() or urlsplit(url).hostname,
                    "url": url, "depth": integer(data.get("depth", 0), 0, 3, "page depth"),
                    "extensions": bounded_text(data.get("extensions", ""), 512),
                    "mirror": data.get("mirror") is True, "queue": queue,
                    "start_at": start_at, "stop_at": stop_at,
                    "repeat": integer(data.get("repeat", 0), 0, 525600, "repeat interval"), "state": "scheduled",
                }
            elif project is None:
                raise ValueError("Choose an existing project.")
            elif action == "start":
                self.queues[project["queue"]]["enabled"] = True
                project.update(start_at=time(), state="scheduled")
            elif action in {"stop", "delete"}:
                worker = self.project_workers.get(key)
                if worker:
                    worker[0].set()
                for job in self.jobs.values():
                    if job.project == key:
                        self.pause(job)
                if action == "delete":
                    del self.projects[key]
                else:
                    project.update(state="paused", start_at=None, stop_at=None)
            else:
                raise ValueError("Choose a valid Grabber action.")
            self.save()
            self.wake.set()
            return key

    def pause(self, job):
        if job.state == "queued":
            job.state = "paused"
        elif job.state == "downloading":
            job.state = "pausing"
            self.pending[job.id].stop.set()

    def act(self, action, job_id=None):
        with self.lock:
            if action == "remove_completed":
                for key, job in list(self.jobs.items()):
                    if job.state == "completed" and key not in self.pending:
                        del self.jobs[key]
            elif action == "pause_all":
                for job in self.jobs.values():
                    self.pause(job)
            else:
                job = self.jobs.get(job_id)
                if job is None:
                    raise ValueError("This download is no longer in the list.")
                if action == "pause":
                    self.pause(job)
                elif action == "resume" and job.state in {"paused", "failed", "queued"}:
                    job.state = "queued"
                    job.start_at = None
                    job.start_now = True
                    job.error = None
                elif action == "cancel" and job.state == "downloading":
                    job.cancelled = True
                    self.pause(job)
                elif action in {"remove", "cancel"} and job.state not in {"downloading", "pausing", "saving"}:
                    shutil.rmtree(self.parts(job), ignore_errors=True)
                    self.clean_stage(job)
                    self.jobs.pop(job.id)
                    self.credentials.pop(job.id, None)
                    self.cookies.pop(job.id, None)
                elif action == "reveal" and job.state == "completed" and job.target:
                    self.open_folder(Path(job.target))
                    return
                elif action == "open" and job.state == "completed" and job.target:
                    self.open_file(Path(job.target))
                    return
                else:
                    raise ValueError("This action is unavailable for the current download state.")
            self.save()
            self.wake.set()

    def update_job(self, job_id, data):
        with self.lock:
            job = self.jobs.get(job_id) if isinstance(job_id, str) else None
            if not job:
                raise ValueError("This download is no longer in the list.")
            queue = data.get("queue", job.queue)
            category = bounded_text(data.get("category", job.category), 50)
            if not isinstance(queue, str) or queue not in self.queues:
                raise ValueError("Choose an existing queue.")
            if category and category not in self.settings["categories"]:
                raise ValueError("Choose an existing category.")
            note = bounded_text(data.get("description", job.description), 1000)
            limit = integer(data.get("rate_limit", job.rate_limit), 0, 2_000_000, "speed limit")
            after = completion(data.get("completion", job.completion))
            username = bounded_text(data.get("username", ""), 512)
            password = bounded_text(data.get("password", ""), 2048)
            if username or password:
                self.credentials[job.id] = (username, password)
            job.queue, job.category, job.description, job.rate_limit, job.completion = queue, category, note, limit, after
            self.save()
            self.wake.set()

    @staticmethod
    def open_file(file):
        if not file.is_file():
            raise ValueError("The file was moved or deleted.")
        Manager.open_file_or_folder(file)

    def open_folder(self, file=None):
        if file:
            if not file.is_file():
                raise ValueError("The file was moved or deleted.")
            folder = file.parent
        else:
            with self.lock:
                folder = Path(self.settings["folder"])
            folder.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            if file:
                subprocess.Popen(["explorer.exe", f"/select,{file}"])
            else:
                os.startfile(folder)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(file)] if file else ["open", str(folder)])
        else:
            subprocess.Popen(["xdg-open", str(folder)])

    @staticmethod
    def ready_queue_job(job, queue, manual=False):
        if job.state == "completed" and queue.get("sync") and not job.project and not job.captured:
            job.refreshing = True
            job.state, job.start_at, job.error = "queued", None, None
        elif job.state in {"paused", "failed"} or (manual and job.state == "queued"):
            job.state, job.start_at, job.error = "queued", None, None

    def schedule(self, now):
        changed = False
        for queue in self.queues.values():
            entries = [job for job in self.jobs.values() if job.queue == queue["id"]]
            start, stop = due_times(queue, now)
            if start > stop:
                queue.update(enabled=True, waiting=False)
                for job in entries:
                    self.ready_queue_job(job, queue)
                changed = True
            elif stop:
                queue.update(enabled=False, armed=False)
                for job in entries:
                    if job.state == "downloading":
                        self.pause(job)
                changed = True
            if queue.get("armed") and entries and not any(job.state in ACTIVE for job in entries):
                queue["armed"] = False
                if not any(job.state in {"failed", "paused"} for job in entries):
                    self.finish_action(queue.get("completion", "none"), self.settings["folder"], queue)
                changed = True

        for key, project in self.projects.items():
            occupied = key in self.project_workers or len(self.project_workers) >= 2
            start, stop = due_times(project, now)
            if start > stop and occupied:
                project["start_at"] = start
                changed |= bool(stop)
            elif stop and stop >= start:
                worker = self.project_workers.get(key)
                if worker:
                    worker[0].set()
                for job in self.jobs.values():
                    if job.project == key:
                        self.pause(job)
                project["state"] = "paused"
                changed = True
            elif start:
                event = Event()
                worker = Thread(target=self.run_project, args=(dict(project), event), name=f"grabber-{key[:8]}")
                self.project_workers[key] = (event, worker)
                project.update(state="scanning", error=None)
                worker.start()
                changed = True
            elif project.get("state") == "queued":
                statuses = {job.state for job in self.jobs.values() if job.project == key}
                if not statuses.intersection(ACTIVE):
                    project["state"] = "failed" if "failed" in statuses else (
                        "paused" if "paused" in statuses else "completed"
                    )
                    changed = True
        if changed:
            self.save()

    def run_project(self, project, stop):
        key = project["id"]
        try:
            results = discover(project["url"], project["depth"], project["extensions"], project["mirror"],
                               stop, http_opener(self.settings["proxy"], project["url"], pool=self.http))
            with self.lock:
                check_stop(stop)
                known = {job.url: job for job in self.jobs.values() if job.project == key}
                for item in results:
                    url = item["url"]
                    if job := known.get(url):
                        if job.state not in ACTIVE:
                            job.state = "queued"
                            job.error = None
                        continue
                    job, _ = self.new_job({"url": url, "queue": project["queue"]})
                    job.project = key
                    if project["mirror"]:
                        job.folder = str(Path(job.folder) / "Grabber" / (safe_name(project["name"]) + "-" + key[:8]))
                        job.mirror_path = mirror_name(url, item["page"])
                    self.jobs[job.id] = job
                self.projects[key].update(state="queued", count=len(results), last_run=time())
        except Paused:
            pass
        except Exception as error:
            with self.lock:
                if key in self.projects and not stop.is_set():
                    self.projects[key].update(state="failed", error=str(error))
        finally:
            with self.lock:
                self.project_workers.pop(key, None)
                self.save()
                self.wake.set()

    def finish_action(self, action, folder, record):
        try:
            if action == "open_folder" and Path(folder).is_dir():
                self.open_file_or_folder(Path(folder))
            elif action == "disconnect":
                command = self.settings["disconnect"]
                if not command:
                    raise ValueError("Set a disconnect command in Options.")
                subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            elif action == "shutdown":
                command = ["shutdown", "/s", "/t", "60"] if sys.platform == "win32" else ["shutdown", "-h", "+1"]
                subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, ValueError) as error:
            if isinstance(record, dict):
                record["error"] = str(error)
            else:
                record.error = str(error)

    @staticmethod
    def open_file_or_folder(path):
        if sys.platform == "win32":
            os.startfile(path)
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])

    def dispatch(self):
        next_capture = 0
        while True:
            with self.lock:
                if self.closing:
                    return
                slots = self.settings["jobs"] - len(self.pending)
                now = time()
                self.schedule(now)
                if self.settings["quota"] and self.pending and now - self.usage_saved > 60:
                    self.save()
                if self.settings["update_feed"] and not self.update_worker and now - self.release_checked >= 7 * 86400:
                    self.update_worker = Thread(target=self.automatic_update, name="release-check", daemon=True)
                    self.update_worker.start()
                for job in self.jobs.values():
                    if slots <= 0:
                        break
                    if job.id in self.pending or job.state != "queued" or (job.start_at is not None and job.start_at > now):
                        continue
                    queue = self.queues[job.queue]
                    if not job.start_now and (not queue.get("enabled") or queue.get("waiting")):
                        continue
                    stop = Event()
                    worker = Thread(target=self.run, args=(job, stop, self.settings["connections"]),
                                    name=f"transfer-{job.id[:8]}")
                    job.state = "downloading"
                    job.updated = now
                    job.start_now = False
                    queue["armed"] = True
                    self.pending[job.id] = Worker(stop, worker)
                    worker.start()
                    slots -= 1
                capture = self.capture
            if capture and monotonic() >= next_capture:
                self.capture_downloads(capture)
                next_capture = monotonic() + 1
            self.wake.wait(0.5)
            self.wake.clear()

    def run(self, job, stop, connections):
        def metadata(name, size, representation):
            with self.lock:
                job.name = job.custom_name or name
                job.size = size
                job.metadata = representation
                self.save()

        def progress(received, parts):
            with self.lock:
                job.received, job.part_count = received, parts
                worker = self.pending[job.id]
                worker.samples.clear()
                worker.sample_time, worker.sample_bytes = monotonic(), received
                worker.samples.append((worker.sample_time, worker.sample_bytes))

        def on_bytes(amount):
            with self.lock:
                job.received += amount
                worker = self.pending[job.id]
                now = monotonic()
                if now - worker.sample_time >= 0.25:
                    worker.samples.append((worker.sample_time, worker.sample_bytes))
                    worker.sample_time, worker.sample_bytes = now, job.received

        local_limits = Limits({})

        def job_limits():
            return job.rate_limit * 1024, 0

        def global_limits():
            settings = self.settings
            return settings["rate"] * 1024, settings["quota"] * 1024 * 1024

        def permit(amount, cancel=None):
            if job.rate_limit:
                local_limits.acquire(amount, job_limits, stop, cancel)
            self.limits.acquire(amount, global_limits, stop, cancel)

        failure = None
        try:
            with self.lock:
                settings = dict(self.settings)
                credentials = self.credentials.get(job.id, ("", ""))
                cookie = self.cookies.get(job.id, "")
            proxy = settings["proxy"]
            scheme = urlsplit(job.url).scheme
            opener = http_opener(proxy, job.url, *credentials, job.referer, cookie, pool=self.http)
            use_external = scheme not in {"http", "https"} or job.media or job.auth != "basic" or (
                proxy and urlsplit(proxy).scheme not in {"http", "https"}
            )
            previous_target = Path(job.target) if job.target else None
            if ((job.project or job.refreshing) and not use_external and job.source_stamp and previous_target
                    and fingerprint(previous_target) == job.published_stat):
                try:
                    with opener(job.url, job.source_stamp):
                        pass
                except HTTPError as error:
                    if error.code != 304:
                        raise
                    error.close()
                    with self.lock:
                        check_stop(stop)
                        job.state = "completed"
                        job.refreshing = False
                        job.error = None
                    return
            observed = {}

            def tracked_open(url, headers=None):
                response = opener(url, headers)
                if response.headers.get("ETag"):
                    observed["If-None-Match"] = response.headers["ETag"]
                if response.headers.get("Last-Modified"):
                    observed["If-Modified-Since"] = response.headers["Last-Modified"]
                return response

            folder = self.parts(job)
            if use_external:
                parts = external_transfer(job, folder, settings, credentials, stop, metadata, progress, permit, on_bytes)
            else:
                for attempt in range(3):
                    try:
                        parts = transfer(job.url, folder, job.metadata, connections, metadata, progress,
                                         on_bytes, stop, tracked_open, permit)
                        break
                    except (HTTPError, URLError, TimeoutError, ConnectionError) as error:
                        if isinstance(error, HTTPError) and error.code not in {408, 429, 500, 502, 503, 504}:
                            raise
                        if attempt == 2:
                            raise
                        if isinstance(error, HTTPError):
                            error.close()
                        stop.wait(0.5 * 2 ** attempt)
                        check_stop(stop)
            job.source_stamp = observed or None
            self.publish(job, parts, stop)
            self.finish_action(job.completion, job.folder, job)
        except Paused:
            pass
        except Exception as error:
            if isinstance(error, HTTPError):
                error.close()
                failure = f"The server returned HTTP {error.code}."
            elif isinstance(error, URLError):
                failure = f"Could not connect. {error.reason}"
            elif isinstance(error, TimeoutError):
                failure = "The server took too long to respond."
            elif isinstance(error, (OSError, TransferError)):
                failure = str(error)
            else:
                failure = f"The transfer stopped. {error}"
        finally:
            with self.lock:
                if job.state != "completed":
                    job.state = "paused" if stop.is_set() or failure is None else "failed"
                    job.error = failure if job.state == "failed" else None
                    if not (job.project or job.refreshing):
                        job.target = None
                    if not job.metadata:
                        job.received = 0
                        shutil.rmtree(self.parts(job), ignore_errors=True)
                    self.clean_stage(job)
                self.pending.pop(job.id)
                if job.cancelled:
                    shutil.rmtree(self.parts(job), ignore_errors=True)
                    self.jobs.pop(job.id, None)
                    self.credentials.pop(job.id, None)
                if job.state == "completed" or job.cancelled:
                    self.credentials.pop(job.id, None)
                    self.cookies.pop(job.id, None)
                try:
                    self.save()
                finally:
                    self.wake.set()

    def publish(self, job, parts, stop):
        with self.lock:
            check_stop(stop)
            job.state = "saving"
        folder = Path(job.folder)
        folder.mkdir(parents=True, exist_ok=True)
        with job.stage.open("xb") as output:
            for path in parts:
                with path.open("rb") as source:
                    while chunk := source.read(1024 * 1024):
                        check_stop(stop)
                        output.write(chunk)
            output.flush()
            os.fsync(output.fileno())

        if job.mirror_path:
            with self.lock:
                mapping = {item.url: item.mirror_path for item in self.jobs.values()
                           if item.project == job.project and item.mirror_path}
            rewrite(job.stage, job.url, job.mirror_path, mapping)
            with job.stage.open("rb") as output:
                os.fsync(output.fileno())

        scanner = self.settings["scanner"]
        if scanner:
            command = [argument.replace("{file}", str(job.stage)) for argument in scanner]
            if not any("{file}" in argument for argument in scanner):
                command.append(str(job.stage))
            with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as scan:
                deadline = monotonic() + 120
                try:
                    while True:
                        check_stop(stop)
                        try:
                            result = scan.wait(timeout=0.25)
                            break
                        except subprocess.TimeoutExpired:
                            if monotonic() >= deadline:
                                raise TransferError("The configured scanner timed out.")
                finally:
                    if scan.poll() is None:
                        scan.kill()
                if result:
                    raise TransferError(f"The configured scanner returned code {result}.")
        original = Path(job.mirror_path or job.name)
        with self.lock:
            check_stop(stop)
            old = Path(job.target) if (job.project or job.refreshing) and job.target else None
            if old and job.published_stat and fingerprint(old) == job.published_stat:
                self.save()
                # Keep the stage link available for crash recovery during replacement.
                replacement = job.stage.with_suffix(".replace")
                os.link(job.stage, replacement)
                try:
                    replacement.replace(old)
                finally:
                    replacement.unlink(missing_ok=True)
                self.mark_published(job, old)
                return
            for index in range(10000):
                name = original.name if index == 0 else f"{original.stem} ({index}){original.suffix}"
                target = folder / name
                if target.exists():
                    continue
                job.target = str(target)
                self.save()
                try:
                    # Linking publishes the complete file atomically without replacing a collision.
                    os.link(job.stage, target)
                except FileExistsError:
                    continue
                self.mark_published(job, target)
                return
            raise TransferError("Too many files share this name. Choose a different download folder.")

    def mark_published(self, job, target):
        job.name = target.name
        job.state = "completed"
        job.refreshing = False
        job.size = job.received
        job.published_stat = fingerprint(target)
        self.save()
        self.clean_stage(job)
        shutil.rmtree(self.parts(job), ignore_errors=True)

    @staticmethod
    def clean_stage(job):
        try:
            job.stage.unlink(missing_ok=True)
            job.stage.with_suffix(".replace").unlink(missing_ok=True)
        except OSError:
            pass

    def close(self):
        with self.lock:
            self.closing = True
            workers = list(self.pending.values())
            projects = list(self.project_workers.values())
            update_worker = self.update_worker
            for stop, _ in projects:
                stop.set()
            for worker in workers:
                worker.stop.set()
            self.wake.set()
        self.scheduler.join()
        for worker in workers:
            worker.thread.join()
        for _, thread in projects:
            thread.join()
        if update_worker:
            update_worker.join()
        self.http.close()


def bounded_text(value, limit):
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise ValueError(f"Enter text up to {limit} characters.")
    return value


def integer(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"Enter a {label} between {low} and {high}.")
    return value


def due_times(record, now):
    interval = record.get("repeat", 0) * 60

    def due(key):
        moment = record.get(key)
        if not moment or moment > now:
            return 0
        latest = moment + int((now - moment) // interval) * interval if interval else moment
        record[key] = latest + interval if interval else None
        return latest

    return due("start_at"), due("stop_at")


def schedule_time(value):
    if value is not None and (type(value) not in {int, float} or not 0 < value < 253402300800):
        raise ValueError("Enter a valid schedule time.")
    return value


def folder_path(value):
    path = Path(bounded_text(value, 8192).strip()).expanduser()
    if not path.is_absolute():
        raise ValueError("Enter an absolute folder path.")
    return str(path)


def completion(value):
    if value not in ("none", "open_folder", "disconnect", "shutdown"):
        raise ValueError("Choose a valid completion action.")
    return value


def command_arguments(values):
    if not isinstance(values, list) or len(values) > 32:
        raise ValueError("Enter a command as an array of arguments.")
    return [bounded_text(value, 4096) for value in values]


def fingerprint(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]
