"""Keep captured pages and their local asset references portable."""

from hashlib import sha256
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urldefrag, urljoin
import re

from .transfer import url_name

CSS_URL = re.compile(r"""url\(\s*(['"]?)(.*?)\1\s*\)""", re.I)
ATTRIBUTES = {"href", "src", "poster", "background"}
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
        "param", "source", "track", "wbr"}


def mirror_name(url, page=False):
    name = url_name(url)
    if page and Path(name).suffix.lower() not in {".htm", ".html"}:
        name += ".html"
    return sha256(url.encode()).hexdigest()[:16] + "-" + name


def reference(base, value, mapping):
    address, fragment = urldefrag(urljoin(base, value))
    if address in mapping:
        return mapping[address] + ("#" + fragment if fragment else "")
    return value


def stylesheet(source, base, mapping):
    return CSS_URL.sub(lambda match: 'url("' + reference(base, match[2], mapping).replace('"', "%22") + '")', source)


class OfflinePage(HTMLParser):
    def __init__(self, base, mapping):
        super().__init__(convert_charrefs=False)
        self.base = base
        self.mapping = mapping
        self.parts = ['<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" '
                      'content="default-src \'self\' data:; style-src \'self\' \'unsafe-inline\'; '
                      'script-src \'none\'; form-action \'none\'; base-uri \'none\'">']
        self.style = False

    def handle_starttag(self, tag, attributes):
        if tag in {"base", "meta"}:
            return
        self.style = tag == "style"
        result = []
        for key, value in attributes:
            if value is None:
                result.append(" " + key)
                continue
            if key in ATTRIBUTES:
                value = reference(self.base, value, self.mapping)
            elif key == "style":
                value = stylesheet(value, self.base, self.mapping)
            elif key == "srcset":
                candidates = []
                for candidate in value.split(","):
                    if fields := candidate.split():
                        fields[0] = reference(self.base, fields[0], self.mapping)
                        candidates.append(" ".join(fields))
                value = ", ".join(candidates)
            result.append(f' {key}="{escape(value, quote=True)}"')
        self.parts.append(f"<{tag}{''.join(result)}>")

    def handle_endtag(self, tag):
        if tag not in VOID:
            self.parts.append(f"</{tag}>")
        if tag == "style":
            self.style = False

    def handle_data(self, data):
        self.parts.append(stylesheet(data, self.base, self.mapping) if self.style else data)

    def handle_entityref(self, name):
        self.parts.append(f"&{name};")

    def handle_charref(self, name):
        self.parts.append(f"&#{name};")


def rewrite(path, url, name, mapping):
    extension = Path(name).suffix.lower()
    if extension not in {".htm", ".html", ".css"} or path.stat().st_size > 4 * 1024 * 1024:
        return
    source = path.read_text(encoding="utf-8-sig", errors="replace")
    if extension == ".css":
        content = stylesheet(source, url, mapping)
    else:
        page = OfflinePage(url, mapping)
        page.feed(source)
        page.close()
        content = "".join(page.parts)
    path.write_text(content, encoding="utf-8")
