"""HTTP transfers and resumable byte-range parts."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Condition, Event
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import json
import os
import re
import shutil
import unicodedata

BUFFER = 128 * 1024
MIN_PART = 2 * 1024 * 1024
MAX_RANGE_REQUEST = 8 * 1024 * 1024
CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")
STRONG_ETAG = re.compile(r'"[\x21\x23-\x7e\x80-\xff]*"')
WINDOWS_RESERVED = re.compile(r"(?i)(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])")


class TransferError(Exception):
    pass


class RangeChanged(TransferError):
    pass


class Paused(Exception):
    pass


class DownloadRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        try:
            url = download_url(newurl, {"http", "https"})
        except ValueError as error:
            fp.close()
            raise TransferError("The server redirected to an unsupported URL.") from error
        return super().redirect_request(request, fp, code, msg, headers, url)


def download_url(value: str, schemes=None) -> str:
    if schemes is None:
        schemes = {"http", "https", "ftp", "ftps", "mms", "mmsh", "mmst"}
    value = value.strip()
    try:
        parsed = urlsplit(value)
        parsed.port  # Validate any explicit port.
        if (
            parsed.scheme in schemes
            and parsed.hostname
            and parsed.username is None
            and not any(c.isspace() or ord(c) < 32 or c == "\\" for c in value)
        ):
            return parsed._replace(fragment="").geturl()
    except ValueError:
        pass
    raise ValueError("Enter a valid HTTP, HTTPS, FTP, or MMS URL.")


def safe_name(value: str) -> str:
    name = "".join(
        "_" if char in '<>:"/\\|?*' or unicodedata.category(char).startswith("C") else char
        for char in value
    ).strip(" .")
    if not name:
        return "download"
    if WINDOWS_RESERVED.fullmatch(name.split(".", 1)[0].rstrip()):
        name = "_" + name
    if len(name.encode()) > 180:
        suffix = Path(name).suffix
        suffix = suffix if len(suffix.encode()) <= 32 else ""
        stem = name[:-len(suffix)] if suffix else name
        name = stem.encode()[:180 - len(suffix.encode())].decode(errors="ignore").rstrip(" .") + suffix
    return name


def url_name(url: str) -> str:
    return safe_name(unquote(urlsplit(url).path.rsplit("/", 1)[-1]))


def response_name(response) -> str:
    name = response.headers.get_filename()
    if name:
        return safe_name(name.replace("\\", "/").rsplit("/", 1)[-1])
    return url_name(response.url)


def open_response(url, headers=None):
    return build_opener(DownloadRedirect).open(Request(url, headers={
        "User-Agent": "Slipstream/1.0",
        "Accept-Encoding": "identity",
        **(headers or {}),
    }), timeout=12)


def validator(headers):
    tag = headers.get("ETag")
    if tag is not None:
        return ["ETag", tag] if STRONG_ETAG.fullmatch(tag) else None
    modified = headers.get("Last-Modified")
    date = headers.get("Date")
    if modified and date:
        try:
            if parsedate_to_datetime(date) - parsedate_to_datetime(modified) >= timedelta(seconds=60):
                return ["Last-Modified", modified]
        except (TypeError, ValueError, OverflowError):
            pass
    return None


def range_tuple(response):
    match = CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))
    return tuple(map(int, match.groups())) if match else None


def content_length(response):
    raw = response.headers.get("Content-Length", "")
    return int(raw) if raw.isascii() and raw.isdigit() else None


def is_identity(response):
    return response.headers.get("Content-Encoding", "identity").lower().strip() == "identity"


def reset_parts(directory):
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True)


def check_stop(stop, cancel=None):
    if stop.is_set() or (cancel and cancel.is_set()):
        raise Paused()


def copy_response(response, path, offset, expected, on_bytes, stop, permit):
    remaining = expected
    with path.open("ab" if offset else "wb") as output:
        while remaining != 0:
            check_stop(stop)
            amount = BUFFER if remaining is None else min(remaining, BUFFER)
            chunk = response.read1(amount)
            if not chunk:
                break
            permit(len(chunk))
            output.write(chunk)
            on_bytes(len(chunk))
            if remaining is not None:
                remaining -= len(chunk)
        check_stop(stop)
    if remaining not in (None, 0):
        raise TransferError("The connection ended before all bytes arrived.")


@dataclass
class Segment:
    file: str
    start: int
    end: int
    cursor: int
    active: bool = False
    request_end: int = 0


def ranged_transfer(directory, metadata, connections, on_bytes, set_progress, stop, opener, permit):
    size = metadata["size"]
    ledger = directory / "segments.json"
    if ledger.exists():
        entries = json.loads(ledger.read_text(encoding="utf-8"))
    elif step := metadata.get("step"):
        entries = [(f"{index}.part", start, min(start + step, size))
                   for index, start in enumerate(range(0, size, step))]
    else:
        entries = [("0.part", 0, size)]
    segments = []
    for filename, start, end in entries:
        path = directory / filename
        length = path.stat().st_size if path.exists() else 0
        if length > end - start:
            path.unlink()
            length = 0
        segments.append(Segment(filename, start, end, start + length))
    set_progress(sum(part.cursor - part.start for part in segments), len(segments))

    guard = Condition()
    cancel = Event()
    url = metadata["url"]
    key, value = metadata["validator"]
    window = min(MAX_RANGE_REQUEST, max(MIN_PART, (size + connections - 1) // connections))

    def next_segment():
        ready = [part for part in segments if not part.active and part.cursor < part.end]
        if ready:
            return max(ready, key=lambda part: part.end - part.cursor)
        largest = max(segments, key=lambda part: part.end - max(part.cursor, part.request_end))
        unrequested = max(largest.cursor, largest.request_end)
        if largest.end - unrequested < MIN_PART or len(segments) >= 256:
            return None
        middle = (largest.end + unrequested) // 2
        tail = Segment(f"at-{middle}.part", middle, largest.end, middle)
        largest.end = middle
        segments.append(tail)
        # Commit the new boundaries before either worker writes into them.
        temp = ledger.with_suffix(".tmp")
        with temp.open("w", encoding="utf-8") as output:
            json.dump([(part.file, part.start, part.end) for part in segments], output)
            output.flush()
            os.fsync(output.fileno())
        temp.replace(ledger)
        return tail

    def worker():
        try:
            while True:
                with guard:
                    check_stop(stop, cancel)
                    part = next_segment()
                    if part is None:
                        if not any(segment.active for segment in segments):
                            return
                        guard.wait(0.25)
                        continue
                    part.active = True
                    start = part.cursor
                    end = min(part.end, start + window)
                    part.request_end = end
                try:
                    try:
                        response = opener(url, {"Range": f"bytes={start}-{end - 1}", "If-Range": value})
                    except HTTPError as error:
                        if error.code in {412, 416}:
                            error.close()
                            raise RangeChanged() from error
                        raise
                    with response:
                        length = content_length(response)
                        if (response.status != 206 or not is_identity(response)
                                or range_tuple(response) != (start, end - 1, size)
                                or response.headers.get(key) != value or response.url != url
                                or length not in (None, end - start)):
                            raise RangeChanged()
                        offset = start - part.start
                        with (directory / part.file).open("ab" if offset else "wb") as output:
                            while True:
                                check_stop(stop, cancel)
                                with guard:
                                    count = min(BUFFER, end - part.cursor)
                                if not count:
                                    break
                                chunk = response.read1(count)
                                if not chunk:
                                    raise TransferError("The connection ended before all bytes arrived.")
                                permit(len(chunk), cancel)
                                output.write(chunk)
                                with guard:
                                    part.cursor += len(chunk)
                                on_bytes(len(chunk))
                        if length is None and response.read1(1):
                            raise RangeChanged()
                finally:
                    with guard:
                        part.active = False
                        guard.notify_all()
        except Exception:
            cancel.set()
            with guard:
                guard.notify_all()
            raise

    with ThreadPoolExecutor(max_workers=connections) as pool:
        failures = []
        for future in as_completed([pool.submit(worker) for _ in range(connections)]):
            try:
                future.result()
            except Exception as error:
                failures.append(error)
        if failures:
            primary = next((error for error in failures if isinstance(error, RangeChanged)), None)
            raise primary or next((error for error in failures if not isinstance(error, Paused)), failures[0])
    return [directory / part.file for part in sorted(segments, key=lambda part: part.start)]


def single_transfer(response, directory, set_metadata, set_progress, on_bytes, stop, permit):
    with response:
        if response.status not in {200, 204} or not is_identity(response):
            raise TransferError("The server did not return a complete, unencoded file.")
        check_stop(stop)
        size = 0 if response.status == 204 else content_length(response)
        reset_parts(directory)
        set_metadata(response_name(response), size, None)
        set_progress(0, 1)
        path = directory / "0.part"
        copy_response(response, path, 0, size, on_bytes, stop, permit)
        return [path]


def transfer(url, directory, previous, connections, set_metadata, set_progress, on_bytes, stop,
             opener=open_response, permit=lambda amount, cancel=None: None):
    check_stop(stop)
    try:
        probe = opener(url, {"Range": "bytes=0-0"})
    except HTTPError as error:
        with error:
            if error.code != 416 or error.headers.get("Content-Range") != "bytes */0":
                raise
        return single_transfer(opener(url), directory, set_metadata, set_progress, on_bytes, stop, permit)

    if probe.status != 206:
        return single_transfer(probe, directory, set_metadata, set_progress, on_bytes, stop, permit)

    with probe:
        bounds = range_tuple(probe)
        stamp = validator(probe.headers)
        length = content_length(probe)
        if (bounds and bounds[:2] == (0, 0) and bounds[2] > 0 and stamp and is_identity(probe)
                and length in (None, 1) and len(probe.read1(1)) == 1
                and (length == 1 or not probe.read1(1))):
            size = bounds[2]
            metadata = {"url": probe.url, "size": size, "validator": stamp}
            if previous and "step" in previous and all(previous.get(key) == value for key, value in metadata.items()):
                metadata = previous
            name = response_name(probe)
        else:
            metadata = None

    check_stop(stop)
    if metadata:
        if previous != metadata or not directory.is_dir():
            reset_parts(directory)
        set_metadata(name, size, metadata)
        try:
            return ranged_transfer(directory, metadata, connections, on_bytes, set_progress, stop, opener, permit)
        except RangeChanged:
            check_stop(stop)

    return single_transfer(opener(url), directory, set_metadata, set_progress, on_bytes, stop, permit)
