"""Find completed downloads from other applications in a chosen folder."""

from pathlib import Path
from stat import FILE_ATTRIBUTE_REPARSE_POINT, S_ISREG
from time import monotonic
from urllib.parse import urlsplit
import ctypes
import os
import plistlib
import sys

from .transfer import download_url

PARTIAL = {".download", ".crdownload", ".part", ".partial", ".tmp", ".opdownload"}
XATTR_NOFOLLOW = 1


def file_stamp(path):
    stat = path.lstat()
    if S_ISREG(stat.st_mode) and not getattr(stat, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]
    return None


def download_source(path):
    try:
        if sys.platform == "darwin":
            # macOS exposes WhereFroms as a binary property list on the file.
            getxattr = ctypes.CDLL(None).getxattr
            getxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p,
                                 ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
            getxattr.restype = ctypes.c_ssize_t
            data = ctypes.create_string_buffer(32768)
            size = getxattr(os.fsencode(path), b"com.apple.metadata:kMDItemWhereFroms",
                            data, len(data), 0, XATTR_NOFOLLOW)
            if size <= 0:
                return None
            values = plistlib.loads(data.raw[:size], fmt=plistlib.FMT_BINARY)
            source = values[0] if isinstance(values, list) and values else ""
        elif sys.platform == "win32":
            with open(str(path) + ":Zone.Identifier", "rb") as stream:
                zone = stream.read(32768)
            text = zone.decode("utf-16" if zone.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
            fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
            source = fields.get("HostUrl", "")
        else:
            return None
        if isinstance(source, str) and len(source) <= 8192:
            url = download_url(source, {"http", "https", "ftp", "ftps"})
            return urlsplit(url)._replace(query="").geturl()
    except (OSError, ValueError, plistlib.InvalidFileException):
        pass
    return None


class CaptureFolder:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.known = None
        self.pending = {}
        self.error = False
        try:
            self.known = self.files()
        except OSError:
            self.error = True

    def files(self):
        result = {}
        for path in self.folder.iterdir():
            if path.name.startswith(".") or path.suffix.lower() in PARTIAL:
                continue
            try:
                if stamp := file_stamp(path):
                    result[path] = stamp
            except FileNotFoundError:
                continue
        return result

    def scan(self):
        try:
            files = self.files()
        except OSError:
            self.error = True
            return
        self.error = False
        if self.known is None:
            self.known = files
            return
        now = monotonic()
        self.pending = {path: value for path, value in self.pending.items() if path in files}
        for path, stamp in files.items():
            if self.known.get(path) == stamp:
                continue
            pending, since = self.pending.get(path, (None, now))
            if stamp != pending:
                self.pending[path] = (stamp, now)
            elif now - since >= 2:
                source = download_source(path)
                if source:
                    yield path, stamp, source
                elif now - since < 30:
                    # Some apps attach provenance shortly after closing the file.
                    continue
                self.known[path] = stamp
                self.pending.pop(path, None)
        self.known = {path: stamp for path, stamp in self.known.items() if path in files}
