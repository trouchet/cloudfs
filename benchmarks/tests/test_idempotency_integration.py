"""A lost response must not make CloudFS repeat a VFS write that already took effect (#88).

A small proxy between the extension and a real cloudfs-agent forwards every
request and, for the first request to one endpoint, waits for the agent's
answer and then resets the client's connection instead of passing it on.  For
the client this is a receive error after the whole request was sent: the agent
has acted, the client cannot know it.

- ``/v1/upload/finish`` is not idempotent: it is sent once, the error says why
  it was not retried, and the file is complete or, once DuckDB has removed the
  output of the failed COPY, absent; never duplicated or cut.
- ``/v1/upload/chunk?offset=N`` is replay-safe: it is sent again and the file
  is byte for byte what a local COPY writes.

Needs the extension (``$CLOUDFS_EXTENSION`` or a build of the checkout), the
``duckdb`` package, and ``$CLOUDFS_AGENT`` or Go; skipped otherwise.  CI runs it
in the VFS integration job.
"""

import collections
import hashlib
import http.client
import json
import os
import shutil
import socket
import struct
import tempfile
import threading
import unittest
from urllib.parse import urlsplit

from benchmarks.runner import environment, scenarios

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import duckdb
except ImportError:  # pragma: no cover - depends on the environment
    duckdb = None

EXTENSION = environment.find_extension(REPO_ROOT)

# Hop-by-hop or recomputed headers the proxy does not copy.
_SKIP_HEADERS = {"connection", "content-length", "expect", "host", "keep-alive", "transfer-encoding"}


def _agent_available():
    return bool(os.environ.get("CLOUDFS_AGENT")) or shutil.which("go") is not None


def _read_head(f):
    line = f.readline()
    headers = []
    while True:
        h = f.readline()
        if h in (b"\r\n", b"\n", b""):
            break
        name, _, value = h.decode("latin-1").partition(":")
        headers.append((name.strip(), value.strip()))
    return line, headers


class LossyProxy:
    """Forwards one request per connection to the agent; drops the answer to the first ``drop`` requests to ``path``."""

    def __init__(self, upstream_port, path, drop=1):
        self.upstream_port = upstream_port
        self.path = path
        self.drop = drop
        self.requests = collections.Counter()
        self.dropped = 0
        self._lock = threading.Lock()
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self):
        self._sock.close()
        self._thread.join(timeout=5)

    def _serve(self):
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        with conn:
            f = conn.makefile("rb")
            line, headers = _read_head(f)
            if not line:
                return
            method, target, _ = line.decode("latin-1").split(" ", 2)
            lower = {k.lower(): v for k, v in headers}
            if lower.get("expect", "").lower() == "100-continue":
                conn.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
            length = int(lower.get("content-length", "0"))
            body = f.read(length) if length else b""
            path = urlsplit(target).path
            with self._lock:
                self.requests[path] += 1
                drop = path == self.path and self.dropped < self.drop
                if drop:
                    self.dropped += 1

            upstream = http.client.HTTPConnection("127.0.0.1", self.upstream_port, timeout=60)
            try:
                upstream.request(
                    method, target, body=body, headers={k: v for k, v in headers if k.lower() not in _SKIP_HEADERS}
                )
                resp = upstream.getresponse()
                data = resp.read()
            finally:
                upstream.close()

            if drop:
                # The agent has answered; the client gets a reset instead.
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                return
            head = [f"HTTP/1.1 {resp.status} {resp.reason}"]
            head += [f"{k}: {v}" for k, v in resp.getheaders() if k.lower() not in _SKIP_HEADERS]
            head += [f"Content-Length: {len(data)}", "Connection: close"]
            conn.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + data)


def _sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _quote(s):
    return "'" + s.replace("'", "''") + "'"


@unittest.skipUnless(duckdb is not None, "needs the duckdb package")
@unittest.skipUnless(EXTENSION, "needs the CloudFS extension: set CLOUDFS_EXTENSION or run make release")
@unittest.skipUnless(_agent_available(), "needs $CLOUDFS_AGENT or Go to build agent/")
class LostResponseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="bench-idem-")
        cls.root = os.path.join(cls.tmp, "root")
        os.makedirs(cls.root)
        binary = scenarios.find_agent(cls.tmp)
        cls.agent = scenarios.AgentProcess(binary, cls.root, cls.tmp)
        try:
            cls.agent.wait_ready()
        except Exception:
            cls.agent.stop()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.agent.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def connect(self):
        con = duckdb.connect(config={"allow_unsigned_extensions": "true"})
        self.addCleanup(con.close)
        con.execute(f"LOAD {_quote(EXTENSION)}")
        con.execute(f"CREATE SECRET idem_vfs (TYPE vfs, TOKEN {_quote(self.agent.token)})")
        con.execute("SET cloudfs_metrics = true")
        return con

    def proxy(self, path):
        p = LossyProxy(self.agent.port, path)
        self.addCleanup(p.close)
        return p

    def reference(self, con, query, name):
        """What a local COPY of ``query`` writes."""
        path = os.path.join(self.tmp, "ref-" + name)
        con.execute(f"COPY ({query}) TO {_quote(path)}")
        return _sha256(path)

    def counter(self, con, key):
        snapshot = json.loads(con.execute("SELECT cloudfs_metrics_snapshot()").fetchone()[0])
        return snapshot["metrics"][key]

    def test_lost_finish_response_is_not_replayed(self):
        con = self.connect()
        proxy = self.proxy("/v1/upload/finish")
        query = "SELECT range AS i FROM range(1000)"
        want = self.reference(con, query, "finish.csv")

        with self.assertRaises(duckdb.Error) as caught:
            con.execute(f"COPY ({query}) TO 'vfs://127.0.0.1:{proxy.port}/finish.csv'")

        self.assertEqual(proxy.dropped, 1)
        self.assertEqual(proxy.requests["/v1/upload/finish"], 1, "the finish was sent again after it took effect")
        self.assertIn("not idempotent", str(caught.exception))
        self.assertNotIn("unknown session", str(caught.exception))
        self.assertEqual(self.counter(con, "retry_stopped_not_idempotent_total"), 1)
        # The agent finished the upload before the answer was lost.  DuckDB
        # then removes the output of the COPY that failed, so the file is
        # either gone or whole: never duplicated nor cut.
        written = os.path.join(self.root, "finish.csv")
        if os.path.exists(written):
            self.assertEqual(_sha256(written), want)

    def test_lost_chunk_response_is_replayed_safely(self):
        con = self.connect()
        proxy = self.proxy("/v1/upload/chunk")
        # About 10 MiB: one 8 MiB chunk at offset 0, then the finish.
        query = "SELECT range AS i, repeat('x', 100) AS pad FROM range(100000)"
        want = self.reference(con, query, "chunk.csv")

        con.execute(f"COPY ({query}) TO 'vfs://127.0.0.1:{proxy.port}/chunk.csv'")

        self.assertEqual(proxy.dropped, 1)
        self.assertEqual(proxy.requests["/v1/upload/chunk"], 2, "the chunk was not sent again")
        self.assertEqual(proxy.requests["/v1/upload/finish"], 1)
        self.assertEqual(self.counter(con, "retry_stopped_not_idempotent_total"), 0)
        self.assertEqual(_sha256(os.path.join(self.root, "chunk.csv")), want)


if __name__ == "__main__":
    unittest.main()
