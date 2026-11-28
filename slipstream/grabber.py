"""Discover links and assets from a bounded set of pages."""

from collections import deque
from html.parser import HTMLParser
from pathlib import PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit
from urllib.error import HTTPError

from .mirror import CSS_URL
from .transfer import download_url, open_response

MAX_LINKS = 500
MAX_PAGES = 40
MAX_HTML = 2 * 1024 * 1024


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.base = ""
        self.links = []

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "base" and not self.base:
            self.base = attrs.get("href") or ""
            return
        key = "href" if tag in {"a", "area", "link"} else "src"
        if tag in {"a", "area", "link", "img", "script", "audio", "video", "source", "track", "iframe", "embed"}:
            if attrs.get(key):
                self.links.append((attrs[key], tag in {"a", "area", "iframe"}, "download" in attrs))
        if tag == "video" and attrs.get("poster"):
            self.links.append((attrs["poster"], False, False))
        if tag in {"img", "source"} and attrs.get("srcset"):
            for candidate in attrs["srcset"].split(","):
                if fields := candidate.split():
                    self.links.append((fields[0], False, False))


def origin(url):
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def discover(url, depth=0, extensions="", include_pages=False, stop=None, opener=open_response):
    root = download_url(url, {"http", "https"})
    suffixes = set(extensions.lower().replace(",", " ").replace(".", "").split())
    pages = deque([(root, 0)])
    visited, files = set(), {}
    root_origin = None
    styles = set()
    while pages and len(visited) < MAX_PAGES and len(files) < MAX_LINKS:
        if stop and stop.is_set():
            break
        current, level = pages.popleft()
        if current in visited:
            continue
        visited.add(current)
        try:
            with opener(current) as response:
                location = response.url
                root_origin = root_origin or origin(location)
                if include_pages and current in styles:
                    if origin(location) == root_origin and response.headers.get_content_type() == "text/css":
                        css = response.read(MAX_HTML).decode("utf-8", errors="replace")
                        for match in CSS_URL.finditer(css):
                            try:
                                asset = download_url(urljoin(location, match[2]), {"http", "https"})
                            except ValueError:
                                continue
                            files.setdefault(asset, False)
                            if len(files) >= MAX_LINKS:
                                break
                    continue
                if origin(location) != root_origin or response.headers.get_content_type() not in {
                    "text/html", "application/xhtml+xml",
                }:
                    if level == 0:
                        raise ValueError("The URL did not return an HTML page.")
                    continue
                source = response.read(MAX_HTML + 1)
                if len(source) > MAX_HTML:
                    if level == 0:
                        raise ValueError("The page is larger than 2 MiB.")
                    continue
                page = Page()
                encoding = response.headers.get_content_charset() or "utf-8"
                try:
                    page.feed(source.decode(encoding, errors="replace"))
                except LookupError:
                    page.feed(source.decode("utf-8", errors="replace"))
        except HTTPError as error:
            error.close()
            if level == 0:
                raise
            continue

        if include_pages:
            files[location] = True
        base = urljoin(location, page.base)
        for raw, navigation, attachment in page.links:
            try:
                link = download_url(urljoin(base, raw), {"http", "https", "ftp"})
            except ValueError:
                continue
            extension = PurePosixPath(unquote(urlsplit(link).path)).suffix.lower().lstrip(".")
            looks_like_page = navigation and not attachment and extension in {"", "html", "htm", "php", "asp", "aspx"}
            if looks_like_page and level < depth and origin(link) == root_origin and len(pages) < MAX_LINKS:
                pages.append((link, level + 1))
            if include_pages and extension == "css" and origin(link) == root_origin and link not in styles:
                styles.add(link)
                pages.append((link, level + 1))
            if (not suffixes or extension in suffixes) and (not looks_like_page or depth == 0):
                files.setdefault(link, looks_like_page)
                if len(files) >= MAX_LINKS:
                    break

    return [{"url": link, "page": is_page} for link, is_page in files.items()]
