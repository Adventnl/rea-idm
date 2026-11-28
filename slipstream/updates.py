"""Check a release feed without installing downloaded code."""

from urllib.parse import urlsplit
from urllib.error import URLError
import json
import re

from . import __version__
from .network import http_opener


def version(value):
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", str(value))
    return tuple(map(int, match.groups())) if match else None


def check(feed, proxy):
    if not feed:
        raise ValueError("Set an HTTPS release feed in Options.")
    try:
        with http_opener(proxy)(feed, {"Accept": "application/json"}) as response:
            if urlsplit(response.url).scheme != "https":
                raise ValueError("The release feed must stay on HTTPS.")
            source = response.read(1024 * 1024 + 1)
    except URLError as error:
        raise ValueError("Could not reach the release feed.") from error
    if len(source) > 1024 * 1024:
        raise ValueError("The release feed is larger than 1 MiB.")
    data = json.loads(source)
    if not isinstance(data, dict):
        raise ValueError("The release feed did not return a release.")
    tag = data.get("tag_name", data.get("version"))
    link = data.get("html_url", data.get("url", ""))
    if not version(tag) or not isinstance(link, str) or urlsplit(link).scheme != "https":
        raise ValueError("The release feed did not provide a version and HTTPS URL.")
    return {"current": __version__, "version": tag, "url": link, "notes": str(data.get("body", ""))[:8000],
            "available": not data.get("prerelease") and version(tag) > version(__version__)}
