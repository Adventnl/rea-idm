"""Optional platform transfer tools and an HTTP opener with scoped credentials."""

from base64 import b64encode
from pathlib import Path
from queue import Empty, Full, Queue
from subprocess import DEVNULL, PIPE, Popen
from threading import Event, Thread
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
import shutil

from .transfer import BUFFER, DownloadRedirect, TransferError, check_stop
from .http_pool import KeepAliveHTTP, KeepAliveHTTPS


def http_opener(proxy="", source="", username="", password="", referer="", cookie="", timeout=12, pool=None):
    handler = ProxyHandler({"http": proxy, "https": proxy}) if proxy else ProxyHandler()
    transports = [KeepAliveHTTP(pool), KeepAliveHTTPS(pool)] if pool is not None else []
    opener = build_opener(handler, DownloadRedirect, *transports)
    headers = {"User-Agent": "Slipstream/1.0", "Accept-Encoding": "identity"}
    original = urlsplit(source)
    credentials = b64encode(f"{username}:{password}".encode()).decode() if username else ""
    referring = urlsplit(referer)
    same_referrer = referring.scheme in {"http", "https"} and not referring.username

    def open_request(url, extra=None):
        request = Request(url, headers={**headers, **(extra or {})})
        current = urlsplit(url)
        if (original.scheme, original.netloc) == (current.scheme, current.netloc):
            if credentials:
                request.add_unredirected_header("Authorization", f"Basic {credentials}")
            if cookie:
                request.add_unredirected_header("Cookie", cookie)
            if same_referrer:
                request.add_unredirected_header("Referer", referring._replace(fragment="").geturl())
        return opener.open(request, timeout=timeout)

    return open_request


def external_transfer(job, directory, settings, credentials, stop, metadata, progress, permit, on_bytes):
    scheme = urlsplit(job.url).scheme
    media = job.media or scheme in {"mms", "mmsh", "mmst"}
    tool = "ffmpeg" if media else "curl"
    executable = shutil.which(tool)
    if not executable:
        raise TransferError(f"Install {tool} and add it to PATH to download this URL.")

    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "0.part"
    username, password = credentials
    proxy = settings.get("proxy", "")
    name = Path(job.name)
    secret = b""
    if media:
        filename = f"{name.stem or 'video'}.mkv"
        command = [executable, "-nostdin", "-hide_banner", "-loglevel", "error",
                   "-protocol_whitelist", "http,https,tcp,tls,crypto,mmsh,mmst"]
        if proxy:
            command += ["-http_proxy", proxy]
        source = "mmsh://" + job.url[len("mms://"):] if scheme == "mms" else job.url
        command += ["-rw_timeout", "12000000", "-i", source, "-map", "0:v?", "-map", "0:a?",
                    "-c", "copy", "-f", "matroska", "pipe:1"]
    else:
        filename = job.name
        command = [executable, "--disable", "--fail", "--silent", "--show-error", "--location",
                   "--max-redirs", "10", "--connect-timeout", "12", "--speed-limit", "1",
                   "--speed-time", "20", "--proto", "=http,https,ftp,ftps",
                   "--proto-redir", "=http,https,ftp,ftps"]
        if proxy:
            command += ["--proxy", proxy]
        if job.auth == "negotiate":
            command += ["--negotiate", "--user", ":"]
        elif job.auth == "ntlm":
            command.append("--ntlm")
        if username and job.auth != "negotiate":
            command += ["--config", "-"]
            escaped = (username + ":" + password).replace("\\", "\\\\").replace('"', '\\"')
            escaped = escaped.replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
            secret = f'user = "{escaped}"\n'.encode()
        if job.referer:
            command += ["--referer", job.referer]
        command += ["--", job.url]

    metadata(filename, None, None)
    progress(0, 1)
    with Popen(command, stdin=PIPE if secret else DEVNULL, stdout=PIPE, stderr=DEVNULL) as process:
        ended = Event()
        packets = Queue(maxsize=2)

        def emit(packet):
            while not ended.is_set():
                try:
                    packets.put(packet, timeout=0.25)
                    return
                except Full:
                    pass

        def read():
            try:
                while not ended.is_set() and (chunk := process.stdout.read1(BUFFER)):
                    emit(chunk)
            finally:
                emit(None)

        reader = Thread(target=read, name=f"{tool}-output")
        reader.start()
        try:
            if secret:
                with process.stdin as config:
                    config.write(secret)
            with path.open("wb") as output:
                while True:
                    check_stop(stop)
                    try:
                        chunk = packets.get(timeout=0.25)
                    except Empty:
                        continue
                    if chunk is None:
                        break
                    permit(len(chunk))
                    output.write(chunk)
                    on_bytes(len(chunk))
            result = process.wait(timeout=5)
            if result != 0:
                raise TransferError(f"{tool} stopped with exit code {result}. Check the URL and connection settings.")
        finally:
            ended.set()
            if process.poll() is None:
                process.kill()
            reader.join()
    return [path]
