"""A reverse proxy between CloudFS and a cloudfs-agent that injects faults (BENCH-010A).

For tests and benchmarks only, never in production.  It listens on a loopback
port and serves one request per connection: the ``RuleSet`` decides, per
request, to forward it to the agent (after an optional delay) or to answer 429
or 503 itself without forwarding, or a network fault (BENCH-010B): reset the
connection before forwarding, forward and then lose the answer, or hold the
connection past the client's timeout.  Every request is logged with the action
applied, the fault and its phase (``pre_processing``: the agent never saw it;
``post_processing``: the agent applied it), so the attempts a client made can
be checked against the log and against ``http_attempts_total``.

The upstream must be on loopback, or be exactly the VFS endpoint the caller
configured (``allowed_upstream``): the proxy never forwards anywhere else, and
only over plain HTTP.  The event loop runs in a thread of its own; ``start``
and ``stop`` are synchronous.
"""

import asyncio
import email.utils
import ipaddress
import socket
import struct
import threading
import time
import urllib.parse

from benchmarks.faultproxy.rules import endpoint_category

# Request headers not passed on: hop-by-hop, or set by the proxy.
_HOP = {"connection", "expect", "host", "keep-alive", "proxy-authorization", "proxy-connection", "te", "upgrade"}
_REASONS = {429: "Too Many Requests", 501: "Not Implemented", 502: "Bad Gateway", 503: "Service Unavailable"}


def _origin(url):
    parts = urllib.parse.urlsplit(url)
    return parts.scheme, (parts.hostname or "").lower(), parts.port


def check_upstream(upstream, allowed_upstream=None):
    """``(host, port)`` of an acceptable upstream; ValueError otherwise."""
    scheme, host, port = _origin(upstream)
    if scheme != "http" or not host or port is None:
        raise ValueError(f"fault proxy upstream must be http://host:port, got {upstream!r}")
    if allowed_upstream is not None and _origin(allowed_upstream) == (scheme, host, port):
        return host, port
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ValueError(
            f"fault proxy upstream {upstream!r} is neither on loopback nor the configured VFS endpoint; refused"
        )
    return host, port


class FaultProxy:
    def __init__(self, upstream, ruleset, allowed_upstream=None, host="127.0.0.1"):
        self.upstream_host, self.upstream_port = check_upstream(upstream, allowed_upstream)
        self.upstream = upstream.rstrip("/")
        self.ruleset = ruleset
        self.host = host
        self.port = None
        self.log = []
        self._lock = threading.Lock()
        self._loop = None
        self._server = None
        self._thread = None
        self._t0 = time.monotonic()

    @property
    def url(self):
        return f"http://{self.host}:{self.port}"

    # -- lifecycle ---------------------------------------------------------

    def start(self):
        ready = threading.Event()
        failure = []

        def run():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            try:
                self._server = self._loop.run_until_complete(asyncio.start_server(self._handle, self.host, 0))
                self.port = self._server.sockets[0].getsockname()[1]
            except Exception as e:  # noqa: BLE001 - reported to start()
                failure.append(e)
                ready.set()
                return
            ready.set()
            self._loop.run_forever()
            # End held connections (timeout faults) instead of waiting for them.
            pending = [t for t in asyncio.all_tasks(self._loop) if not t.done()]
            for task in pending:
                task.cancel()
            self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self._server.close()
            self._loop.run_until_complete(self._server.wait_closed())
            self._loop.close()

        self._thread = threading.Thread(target=run, name="faultproxy", daemon=True)
        self._thread.start()
        ready.wait()
        if failure:
            raise failure[0]
        return self

    def stop(self):
        if self._thread is None:
            return
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=10)
        self._thread = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    # -- log ---------------------------------------------------------------

    def mark(self):
        """A position in the log, for ``counts(since=...)``."""
        with self._lock:
            return len(self.log)

    def counts(self, since=0):
        with self._lock:
            entries = self.log[since:]
        return {
            "requests": len(entries),
            "forwarded": sum(e["action"] == "forwarded" for e in entries),
            "injected": sum(e["action"] == "injected" for e in entries),
            "delayed": sum(e["delay_ms"] > 0 for e in entries),
            "pre_processing": sum(e["phase"] == "pre_processing" for e in entries),
            "post_processing": sum(e["phase"] == "post_processing" for e in entries),
            "resets": sum(e["fault"] == "reset" for e in entries),
            "lost_responses": sum(e["fault"] == "lose_response" for e in entries),
            "timeouts": sum(e["fault"] == "timeout" for e in entries),
        }

    def _record(self, method, target, decision):
        with self._lock:
            entry = {
                "seq": len(self.log),
                "t_ms": round((time.monotonic() - self._t0) * 1000, 3),
                "method": method,
                "endpoint": endpoint_category(target),
                "action": "forwarded" if decision.phase in (None, "post_processing") else "injected",
                "status": None,
                "rule": decision.rule,
                "delay_ms": decision.delay_ms,
                # None when the request was forwarded and answered normally.
                "fault": None if decision.action == "forward" else decision.action,
                "phase": decision.phase,
            }
            self.log.append(entry)
        return entry

    # -- serving -----------------------------------------------------------

    @staticmethod
    def _response(status, extra=(), body=b""):
        head = [f"HTTP/1.1 {status} {_REASONS.get(status, 'Error')}"]
        head += [f"{k}: {v}" for k, v in extra]
        head += ["Content-Type: text/plain", f"Content-Length: {len(body)}", "Connection: close"]
        return ("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body

    @staticmethod
    def _reset(writer):
        """Close the client's connection with a TCP reset (RST) rather than a FIN."""
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        writer.transport.abort()

    async def _handle(self, reader, writer):
        try:
            await self._serve_one(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, asyncio.CancelledError):
                pass

    async def _serve_one(self, reader, writer):
        line = await reader.readline()
        if not line:
            return
        try:
            method, target, _ = line.decode("latin-1").rstrip("\r\n").split(" ", 2)
        except ValueError:
            writer.write(self._response(501, body=b"faultproxy: malformed request line\n"))
            return
        headers = []
        while True:
            h = await reader.readline()
            if h in (b"\r\n", b"\n", b""):
                break
            name, _, value = h.decode("latin-1").partition(":")
            headers.append((name.strip(), value.strip()))
        lower = {k.lower(): v for k, v in headers}
        length = int(lower.get("content-length", "0") or 0)
        expects = lower.get("expect", "").lower() == "100-continue"

        decision = self.ruleset.decide(method, target)
        entry = self._record(method, target, decision)

        if "chunked" in lower.get("transfer-encoding", "").lower():
            entry["status"] = 501
            writer.write(self._response(501, body=b"faultproxy: chunked request bodies are not supported\n"))
            return

        if decision.action == "reset":
            # Before the agent sees anything: it must not have applied the request.
            self._reset(writer)
            return

        if decision.action == "timeout" and decision.phase == "pre_processing":
            await asyncio.sleep(decision.hold_ms / 1000)
            return  # closed without an answer

        if decision.action == "respond":
            # Answer before the agent sees anything.  Drain a body the client
            # is already sending, so closing does not reset the connection.
            if length and not expects:
                await reader.readexactly(length)
            extra = []
            if decision.retry_after is not None:
                if decision.retry_after_format == "http-date":
                    extra.append(
                        ("Retry-After", email.utils.formatdate(time.time() + decision.retry_after, usegmt=True))
                    )
                else:
                    extra.append(("Retry-After", str(decision.retry_after)))
            entry["status"] = decision.status
            writer.write(self._response(decision.status, extra, f"faultproxy: injected {decision.status}\n".encode()))
            await writer.drain()
            return

        if decision.delay_ms:
            await asyncio.sleep(decision.delay_ms / 1000)
        if expects:
            writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            await writer.drain()
        body = await reader.readexactly(length) if length else b""
        # lose_response and a post-processing timeout let the agent apply the
        # request and read its whole answer, which the client never gets.
        withhold = decision.action in ("lose_response", "timeout")

        try:
            up_reader, up_writer = await asyncio.open_connection(self.upstream_host, self.upstream_port)
        except OSError as e:
            entry["status"] = 502
            writer.write(self._response(502, body=f"faultproxy: upstream unreachable: {e}\n".encode()))
            return
        try:
            head = [f"{method} {target} HTTP/1.1", f"Host: {self.upstream_host}:{self.upstream_port}"]
            head += [f"{k}: {v}" for k, v in headers if k.lower() not in _HOP]
            head.append("Connection: close")
            up_writer.write(("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body)
            await up_writer.drain()
            # Relay the answer as it arrives; the agent closes after it.
            first = True
            while True:
                chunk = await up_reader.read(65536)
                if not chunk:
                    break
                if first:
                    try:
                        entry["status"] = int(chunk.split(b" ", 2)[1])
                    except (IndexError, ValueError):
                        pass
                    first = False
                if not withhold:
                    writer.write(chunk)
                    await writer.drain()
        finally:
            up_writer.close()
        if decision.action == "lose_response":
            self._reset(writer)
        elif decision.action == "timeout":
            await asyncio.sleep(decision.hold_ms / 1000)
