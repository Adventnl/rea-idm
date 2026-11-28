"""Bounded HTTP/1.1 keep-alive for the download transport."""

from collections import OrderedDict
from http.client import HTTPConnection, HTTPSConnection
from threading import Lock
from time import monotonic
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPHandler, HTTPSHandler


class ConnectionPool:
    def __init__(self, idle_limit=32, idle_seconds=20):
        self.idle = OrderedDict()
        self.idle_limit = idle_limit
        self.idle_seconds = idle_seconds
        self.lock = Lock()
        self.closed = False

    def take(self, route):
        with self.lock:
            self.expire(monotonic())
            for connection, (_, key) in reversed(self.idle.items()):
                if key == route:
                    del self.idle[connection]
                    return connection
        return None

    def put(self, route, connection):
        with self.lock:
            if self.closed:
                connection.close()
                return
            now = monotonic()
            self.expire(now)
            self.idle[connection] = (now, route)
            if len(self.idle) > self.idle_limit:
                self.idle.popitem(last=False)[0].close()

    def expire(self, now):
        while self.idle and next(iter(self.idle.values()))[0] + self.idle_seconds <= now:
            self.idle.popitem(last=False)[0].close()

    def close(self):
        with self.lock:
            self.closed = True
            for connection in self.idle:
                connection.close()
            self.idle.clear()


class PooledResponse:
    def __init__(self, response, connection, pool, route):
        self.response = response
        self.connection = connection
        self.pool = pool
        self.route = route

    def __getattr__(self, name):
        return getattr(self.response, name)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        connection, self.connection = self.connection, None
        response = self.response
        if connection is None:
            return
        # Closing a response discards its buffer. Reuse only after parsing the
        # entire HTTP message, including the terminating chunk if present.
        complete = (response.isclosed() and response.chunk_left is None
                    if response.chunked else response.length == 0)
        lengths = response.headers.get_all("Content-Length", [])
        encodings = response.headers.get_all("Transfer-Encoding", [])
        framed = len(lengths) <= 1 and (not encodings or (response.chunked and len(encodings) == 1 and not lengths))
        reusable = (connection.sock is not None and not response.will_close
                    and response.status >= 200 and complete and framed)
        response.close()
        if reusable:
            self.pool.put(self.route, connection)
        else:
            connection.close()


def open_pooled(pool, factory, request):
    headers = {key.title(): value for key, value in
               {**request.headers, **request.unredirected_hdrs}.items()}
    tunnel = request._tunnel_host
    proxy_auth = headers.get("Proxy-Authorization")
    tunnel_headers = {}
    if tunnel and proxy_auth:
        tunnel_headers["Proxy-Authorization"] = headers.pop("Proxy-Authorization")
    # Keep proxy tunnels and origin connections distinct. Never reuse a proxy
    # connection across target origins or proxy credentials.
    target = urlsplit(request.full_url).netloc
    route = (factory, request.host, tunnel, target, proxy_auth)
    connection = pool.take(route)
    while True:
        reused = connection is not None
        if not reused:
            connection = factory(request.host, timeout=request.timeout)
            if tunnel:
                connection.set_tunnel(tunnel, headers=tunnel_headers)
        try:
            if reused:
                connection.sock.settimeout(request.timeout)
            connection.request(request.get_method(), request.selector, request.data, headers)
            response = connection.getresponse()
        except OSError as error:
            connection.close()
            if reused and request.get_method() in {"GET", "HEAD"} and request.data is None:
                connection = None
                continue
            raise URLError(error) from error
        except BaseException:
            connection.close()
            raise
        response.url = request.full_url
        response.msg = response.reason
        return PooledResponse(response, connection, pool, route)


class KeepAliveHTTP(HTTPHandler):
    def __init__(self, pool):
        super().__init__()
        self.pool = pool

    def http_open(self, request):
        return open_pooled(self.pool, HTTPConnection, request)


class KeepAliveHTTPS(HTTPSHandler):
    def __init__(self, pool):
        super().__init__()
        self.pool = pool

    def https_open(self, request):
        return open_pooled(self.pool, HTTPSConnection, request)
