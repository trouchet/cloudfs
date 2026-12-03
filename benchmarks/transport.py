"""L1: direct HTTP to the cloudfs agent, without DuckDB or CloudFS (BENCH-005B, RFC-BENCH-001 §4.1).

``AgentClient`` speaks the agent's protocol with the standard library's
``http.client`` over one keep-alive connection: ``GET /v1/stat`` and
``GET /v1/read`` with or without a ``Range`` header, authenticated with the
bearer token.  It never retries and never caches, so it measures the cost of
the transport and the agent alone; the L1 paths of ``benchmarks/paths.py``
compare it with L0 (local) and L2 (CloudFS).

It counts what it does in the counters of ``cloudfs_metrics_snapshot()``
(``http_requests_total``, ``http_attempts_total``, ``response_bytes_received``,
``range_requests_total``, ``range_bytes_requested``, ``range_bytes_received``)
and ``snapshot()`` returns them in the same ``{"schema_version", "metrics"}``
shape, so the runner derives the same per-sample metrics on L1 and L2.

The token is sent in the ``Authorization`` header only: it is in no error
message, no snapshot and no attribute other than the private ``_token``.
"""

import hashlib
import http.client
import json
import ssl
import urllib.parse

# The version of the snapshot shape this module writes (same major as cloudfs_metrics_snapshot()).
SNAPSHOT_VERSION = "1.0"
CHUNK = 1024 * 1024
TIMEOUT_S = 60

COUNTERS = (
    "http_requests_total",
    "http_attempts_total",
    "response_bytes_received",
    "range_requests_total",
    "range_bytes_requested",
    "range_bytes_received",
)


class TransportError(Exception):
    """An L1 request that failed; ``status`` is the HTTP status, or None when no response arrived."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class AgentClient:
    """One keep-alive connection to the agent at ``url`` (``http(s)://host:port``)."""

    def __init__(self, url, token, timeout=TIMEOUT_S, context=None):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"not an agent URL: {url!r}")
        self.url = f"{parsed.scheme}://{parsed.netloc}"
        self._https = parsed.scheme == "https"
        self._host = parsed.hostname
        self._port = parsed.port
        self._timeout = timeout
        self._context = context if context is not None else (ssl.create_default_context() if self._https else None)
        self._token = token
        self._conn = None
        self.counters = dict.fromkeys(COUNTERS, 0)

    # -- counters ---------------------------------------------------------------

    def reset(self):
        self.counters = dict.fromkeys(COUNTERS, 0)

    def snapshot(self):
        """The counters since the last ``reset()``, in the shape of ``cloudfs_metrics_snapshot()``."""
        return {"schema_version": SNAPSHOT_VERSION, "metrics": dict(self.counters)}

    # -- requests ---------------------------------------------------------------

    def _connection(self):
        if self._conn is None:
            if self._https:
                self._conn = http.client.HTTPSConnection(
                    self._host, self._port, timeout=self._timeout, context=self._context
                )
            else:
                self._conn = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        return self._conn

    def _open(self, endpoint, rel, headers=None):
        """Send ``GET endpoint?path=rel``; return the response once its status is 2xx (body unread)."""
        target = f"{endpoint}?{urllib.parse.urlencode({'path': '/' + rel.lstrip('/')})}"
        conn = self._connection()
        self.counters["http_requests_total"] += 1
        self.counters["http_attempts_total"] += 1
        try:
            conn.request("GET", target, headers={"Authorization": f"Bearer {self._token}", **(headers or {})})
            resp = conn.getresponse()
        except (OSError, http.client.HTTPException) as e:
            self.close()
            raise TransportError(f"GET {endpoint} {rel}: {type(e).__name__}: {e}") from None
        if not 200 <= resp.status < 300:
            detail = resp.read(200).decode("utf-8", "replace").strip()
            resp.close()
            raise TransportError(f"GET {endpoint} {rel}: HTTP {resp.status} {detail}", status=resp.status)
        return resp

    def _body(self, resp, sink):
        """Read the body in chunks into ``sink(chunk)``; return its length."""
        n = 0
        try:
            while True:
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                n += len(chunk)
                self.counters["response_bytes_received"] += len(chunk)
                sink(chunk)
        except (OSError, http.client.HTTPException) as e:
            self.close()
            raise TransportError(f"reading the response: {type(e).__name__}: {e}") from None
        return n

    def stat(self, rel):
        """``GET /v1/stat``: the agent's item (``path``, ``name``, ``size``, ``is_dir``, ...)."""
        resp = self._open("/v1/stat", rel)
        parts = []
        self._body(resp, parts.append)
        return json.loads(b"".join(parts))

    def _read(self, rel, sink, offset=None, length=None):
        headers = None
        if offset is not None:
            if length is None or length <= 0 or offset < 0:
                raise ValueError("a range read needs offset >= 0 and length > 0")
            headers = {"Range": f"bytes={offset}-{offset + length - 1}"}
        resp = self._open("/v1/read", rel, headers)
        if headers is not None:
            self.counters["range_requests_total"] += 1
            self.counters["range_bytes_requested"] += length
            if resp.status != 206:
                resp.close()
                self.close()
                raise TransportError(f"GET /v1/read {rel}: range not honoured (HTTP {resp.status})", resp.status)
        expected = resp.getheader("Content-Length")
        n = self._body(resp, sink)
        if headers is not None:
            self.counters["range_bytes_received"] += n
        if expected is not None and int(expected) != n:
            self.close()
            raise TransportError(f"GET /v1/read {rel}: {n} bytes received, Content-Length was {expected}")
        return n

    def read(self, rel, offset=None, length=None):
        """``GET /v1/read``, the whole file or ``length`` bytes from ``offset`` (a ``Range`` request)."""
        parts = []
        self._read(rel, parts.append, offset, length)
        return b"".join(parts)

    def transfer(self, rel):
        """Stat the file and stream it into SHA-256 without storing it: ``(size, sha256 hex)``."""
        size = self.stat(rel)["size"]
        digest = hashlib.sha256()
        n = self._read(rel, digest.update)
        if n != size:
            raise TransportError(f"GET /v1/read {rel}: {n} bytes received, stat said {size}")
        return n, digest.hexdigest()

    def download(self, rel, dest):
        """Stat the file and write it to ``dest``: ``(size, sha256 hex)``."""
        size = self.stat(rel)["size"]
        digest = hashlib.sha256()
        with open(dest, "wb") as f:

            def sink(chunk):
                digest.update(chunk)
                f.write(chunk)

            n = self._read(rel, sink)
        if n != size:
            raise TransportError(f"GET /v1/read {rel}: {n} bytes received, stat said {size}")
        return n, digest.hexdigest()

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None
