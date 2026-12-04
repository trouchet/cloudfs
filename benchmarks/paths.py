"""Access paths: how a workload reaches the dataset (BENCH-005A, RFC-BENCH-001 §4.1, §7.2 and §7.3).

The cost of the CloudFS abstraction is measured by running the same workload
on the same dataset through several paths and comparing them:

``local`` (L0)
    DuckDB reads the dataset directory from the local filesystem.  No
    extension is loaded, so there are no HTTP metrics.
``cloudfs-vfs`` (L2)
    DuckDB with the CloudFS extension reads ``vfs://host:port/<file>`` from the
    agent of the run's topology (``vfs-local`` or ``vfs-remote``), which must
    serve the dataset at its root.  ``SET cloudfs_metrics = true`` is set once;
    ``cloudfs_metrics_reset()`` runs before every iteration and
    ``cloudfs_metrics_snapshot()`` after it, so each sample holds the HTTP
    metrics of that sample only.

Each path owns one DuckDB database (``con``), opened with the scenario's
``threads``.  When it opens, it reads the dataset's ``manifest.json`` through
itself and keeps its SHA-256, which every sample records: the runner checks it
is the manifest of the validated dataset, so both paths are known to read the
same data.  With ``cache_state = "cold"`` DuckDB's external file cache is off
and L2 clears the CloudFS caches before every iteration; the operating
system's page cache is not dropped.

``raw-http`` (L1, BENCH-005B)
    Direct HTTP to the agent with ``benchmarks.transport.AgentClient``: no
    DuckDB and no CloudFS, so the cost of the transport and the agent alone.
    It has no SQL engine (``runs_sql = False``): only workloads that set
    ``supports_raw_http`` (``full-transfer``) run on it.  Its own HTTP counts
    are its snapshot, in the shape of ``cloudfs_metrics_snapshot()``.
``download-then-local`` (L1+L0, BENCH-005B)
    Downloads each file a sample reads through L1 into the run's temporary
    directory, then runs the workload's SQL on the copy with a local DuckDB
    (as L0).  A file is downloaded again in every sample (the copies are
    deleted before it) and the sample records, besides the HTTP counts of the
    downloads, ``download_ms`` (time spent downloading), ``sql_ms`` (from the
    end of the last download to the end of the sample) and ``total_ms`` (the
    whole sample, by the path's clock), so ``total_ms >= download_ms +
    sql_ms``.  Only whole files can be downloaded: workloads that list
    directories or match globs do not run on it.

A new path subclasses ``AccessPath``, sets ``id`` and ``level``, implements
``location`` and, if it has HTTP metrics, ``begin_sample``/``end_sample`` (and
``path_metrics`` for metrics of its own), and is added to ``REGISTRY`` and to
``config.ACCESS_PATHS``.
"""

import hashlib
import json
import os
import shutil
import time

from benchmarks.datasets import manifest
from benchmarks.runner import environment, scenarios

MiB = 1024 * 1024

# The major version of cloudfs_metrics_snapshot() this module understands.
SNAPSHOT_MAJOR = "1"


def _duckdb_connect(config):
    import duckdb  # imported here so the runner needs duckdb only when a path is used

    return duckdb.connect(config=config)


def quote(text):
    """A SQL string literal."""
    return "'" + str(text).replace("'", "''") + "'"


class UnknownPath(KeyError):
    def __str__(self):
        return self.args[0]


class AccessPath:
    """Base class of access paths.  ``connect(config)`` returns a DuckDB connection (injectable for tests)."""

    id = None
    level = None
    # False for a path without DuckDB (raw-http): it runs only workloads with supports_raw_http.
    runs_sql = True

    def __init__(self, connect=None):
        self._connect = connect or _duckdb_connect
        self.con = None
        self.manifest_sha256 = None
        self.cold = True

    # -- lifecycle, called by the runner -------------------------------------

    def open(self, ctx):
        """Check the run can use this path, connect and read the manifest's SHA-256.  Not timed."""
        if ctx.dataset is None:
            raise scenarios.PreparationError(
                f"access path {self.id!r} needs a dataset: set the scenario's dataset to a generated dataset directory"
            )
        self.check(ctx)
        self.cold = ctx.config.cache_state == "cold"
        self.con = self._connect(self.connect_config())
        self.con.execute(f"SET threads = {int(ctx.config.threads)}")
        if self.cold:
            self.con.execute("SET enable_external_file_cache = false")
        self.prepare(ctx)
        row = self.con.execute(
            f"SELECT sha256(content) FROM read_blob({quote(self.location(manifest.MANIFEST_NAME))})"
        ).fetchone()
        self.manifest_sha256 = row[0] if row else None

    def check(self, ctx):
        """Raise PreparationError if the run cannot use this path."""

    def connect_config(self):
        return {}

    def prepare(self, ctx):
        """Configure the fresh connection."""

    def location(self, rel):
        """What DuckDB reads for the dataset file ``rel`` (a manifest path, ``/``-separated)."""
        raise NotImplementedError

    def begin_sample(self):
        """Before each iteration, not timed."""

    def end_sample(self):
        """After each iteration, not timed: the HTTP metrics snapshot of the iteration, or None."""
        return None

    def path_metrics(self):
        """After ``end_sample``: metrics of the path's own (numbers, merged into the sample's metrics)."""
        return {}

    def close(self):
        if self.con is not None:
            try:
                self.con.close()
            finally:
                self.con = None


class LocalPath(AccessPath):
    """L0: the dataset directory on the local filesystem."""

    id = "local"
    level = "L0"

    def prepare(self, ctx):
        self.root = os.path.abspath(ctx.dataset)

    def location(self, rel):
        return os.path.join(self.root, *rel.split("/"))


class CloudfsVfsPath(AccessPath):
    """L2: DuckDB + CloudFS reading ``vfs://`` from the run's agent, with per-sample HTTP metrics."""

    id = "cloudfs-vfs"
    level = "L2"

    def __init__(self, connect=None, extension=None):
        super().__init__(connect)
        self.extension = extension

    def check(self, ctx):
        if ctx.endpoint is None:
            raise scenarios.PreparationError(
                f"access path {self.id!r} needs an agent: use a scenario with topology vfs-local or vfs-remote"
            )
        self.extension = self.extension or environment.find_extension(scenarios.REPO_ROOT)
        if self.extension is None:
            raise scenarios.PreparationError(
                f"access path {self.id!r} needs the CloudFS extension: set CLOUDFS_EXTENSION or run make release"
            )

    def connect_config(self):
        return {"allow_unsigned_extensions": "true"}

    def prepare(self, ctx):
        self.base = ctx.endpoint.vfs_base
        self.con.execute(f"LOAD {quote(self.extension)}")
        self.con.execute(f"CREATE SECRET bench_vfs (TYPE vfs, TOKEN {quote(ctx.endpoint.token)})")
        self.con.execute("SET cloudfs_metrics = true")

    def location(self, rel):
        return f"{self.base}/{rel}"

    def begin_sample(self):
        if self.cold:
            self.con.execute("SELECT cloudfs_clear_cache()").fetchall()
        self.con.execute("SELECT cloudfs_metrics_reset()").fetchall()

    def end_sample(self):
        return json.loads(self.con.execute("SELECT cloudfs_metrics_snapshot()").fetchone()[0])


def _agent_client(path, ctx):
    """An L1 client of the run's agent; PreparationError without one."""
    from benchmarks import transport

    if ctx.endpoint is None:
        raise scenarios.PreparationError(
            f"access path {path.id!r} needs an agent: use a scenario with topology vfs-local or vfs-remote"
        )
    return transport.AgentClient(ctx.endpoint.url, ctx.endpoint.token)


class RawHttpPath(AccessPath):
    """L1: direct HTTP to the agent, without DuckDB; counts its own requests."""

    id = "raw-http"
    level = "L1"
    runs_sql = False

    def __init__(self, connect=None, client_factory=None):
        super().__init__(connect)
        self._client_factory = client_factory or _agent_client
        self.client = None

    def open(self, ctx):
        if ctx.dataset is None:
            raise scenarios.PreparationError(
                f"access path {self.id!r} needs a dataset: set the scenario's dataset to a generated dataset directory"
            )
        self.client = self._client_factory(self, ctx)
        self.manifest_sha256 = hashlib.sha256(self.client.read(manifest.MANIFEST_NAME)).hexdigest()

    def location(self, rel):
        return rel

    def transfer(self, rel):
        """Read the whole file ``rel`` (stat, then GET): ``(size, sha256 hex)``."""
        return self.client.transfer(rel)

    def begin_sample(self):
        self.client.reset()

    def end_sample(self):
        return self.client.snapshot()

    def close(self):
        if self.client is not None:
            try:
                self.client.close()
            finally:
                self.client = None


class DownloadThenLocalPath(AccessPath):
    """L1 then L0: downloads each file the sample reads, then runs the SQL on the local copy."""

    id = "download-then-local"
    level = "L1+L0"

    def __init__(self, connect=None, client_factory=None, clock=None):
        super().__init__(connect)
        self._client_factory = client_factory or _agent_client
        self._clock = clock or time.perf_counter_ns
        self.client = None
        self.root = None
        self._downloaded = set()
        self._reset_timers()

    def _reset_timers(self):
        self._began = self._clock()
        self._download_ns = 0
        self._last_download_end = None
        self._timings = {}

    def check(self, ctx):
        self.client = self._client_factory(self, ctx)

    def prepare(self, ctx):
        self.root = os.path.join(os.path.abspath(ctx.temp_dir or ctx.workdir), f"download-{self.id}")
        self._clear()

    def _clear(self):
        shutil.rmtree(self.root, ignore_errors=True)
        os.makedirs(self.root)
        self._downloaded.clear()

    def location(self, rel):
        if not rel or any(c in rel for c in "*?[") or rel.endswith("/"):
            raise ValueError(f"access path {self.id!r} downloads whole files only, not {rel!r}")
        local = os.path.join(self.root, *rel.split("/"))
        if rel not in self._downloaded:
            os.makedirs(os.path.dirname(local), exist_ok=True)
            start = self._clock()
            self.client.download(rel, local)
            self._last_download_end = self._clock()
            self._download_ns += self._last_download_end - start
            self._downloaded.add(rel)
        return local

    def begin_sample(self):
        self._clear()
        self.client.reset()
        self._reset_timers()

    def end_sample(self):
        end = self._clock()
        after = self._last_download_end if self._last_download_end is not None else self._began
        self._timings = {
            "download_ms": self._download_ns / 1e6,
            "sql_ms": (end - after) / 1e6,
            "total_ms": (end - self._began) / 1e6,
        }
        return self.client.snapshot()

    def path_metrics(self):
        return dict(self._timings)

    def close(self):
        try:
            super().close()
        finally:
            if self.client is not None:
                self.client.close()
                self.client = None
            if self.root is not None:
                shutil.rmtree(self.root, ignore_errors=True)


REGISTRY = {cls.id: cls for cls in (LocalPath, CloudfsVfsPath, RawHttpPath, DownloadThenLocalPath)}


def ids():
    return sorted(REGISTRY)


def get(path_id):
    try:
        return REGISTRY[path_id]
    except KeyError:
        raise UnknownPath(f"unknown access path {path_id!r} (known: {', '.join(ids())})") from None


def create(path_ids):
    """New instances of the paths, in order."""
    return [get(path_id)() for path_id in path_ids]


def parse(text):
    """``"local,cloudfs-vfs"`` -> ``("local", "cloudfs-vfs")``; UnknownPath for an unknown ID."""
    chosen = tuple(p.strip() for p in text.split(",") if p.strip())
    for path_id in chosen:
        get(path_id)
    return chosen


def sample_metrics(duration_ns, result, snapshot):
    """The per-sample metrics of RFC §7.2 and §7.3 (numbers only).

    Throughput is bytes transferred over the sample's duration, never the size
    of the SQL result: with HTTP metrics (L2) the bytes are the snapshot's
    ``response_bytes_received``; without (L0) they are the size of the files
    the sample read (``result.source_bytes``).

    With HTTP metrics the range reads are recorded too (``range_requests``,
    ``range_bytes_requested``, ``range_bytes_received``), and, when the size of
    the file read is known, ``transfer_fraction``: the bytes received over that
    physical size (W2, RFC §5).

    A sample that writes (``result.written_bytes`` set, W4) records
    ``bytes_written``; its throughput is the bytes sent (the snapshot's
    ``request_bytes_sent``, as ``bytes_sent``) or, without HTTP metrics, the
    bytes written; with HTTP metrics it records ``upload_metrics`` too.

    With HTTP metrics, ``open_latency_ms`` is the mean time CloudFS took to open
    a file in the sample (the snapshot's ``fs_open`` counters, W3, RFC §5); on
    L0 the time to first row stands for it.
    """
    seconds = duration_ns / 1e9
    metrics = {"duration_ms": duration_ns / 1e6, "rows": result.rows}
    if result.time_to_first_row_ns is not None:
        metrics["time_to_first_row_ms"] = result.time_to_first_row_ns / 1e6
    writing = result.written_bytes is not None
    if writing:
        metrics["bytes_written"] = result.written_bytes
    if snapshot is not None:
        version = str(snapshot.get("schema_version", ""))
        if version.split(".")[0] != SNAPSHOT_MAJOR:
            raise ValueError(f"cloudfs_metrics_snapshot() schema_version {version!r} is not supported")
        counters = snapshot["metrics"]
        transferred = counters["response_bytes_received"]
        if writing:
            transferred = metrics["bytes_sent"] = counters.get("request_bytes_sent", 0)
            metrics.update(upload_metrics(counters, result.written_bytes))
        metrics["bytes_received"] = transferred
        metrics["http_requests"] = counters.get("http_requests_total", 0)
        metrics["http_attempts"] = counters.get("http_attempts_total", 0)
        # Metadata requests to the agent, which the item cache saves (#203).
        metrics["stat_requests"] = counters.get("endpoint_stat_requests_total", 0)
        metrics["list_requests"] = counters.get("endpoint_list_requests_total", 0)
        if result.rows:
            metrics["http_requests_per_row"] = metrics["http_requests"] / result.rows
    else:
        transferred = result.written_bytes if writing else result.source_bytes
    if transferred is not None:
        metrics["bytes_transferred"] = transferred
        if seconds > 0:
            metrics["mib_per_second"] = transferred / MiB / seconds
    if seconds > 0:
        metrics["rows_per_second"] = result.rows / seconds
    if snapshot is not None:
        counters = snapshot["metrics"]
        metrics["range_requests"] = counters.get("range_requests_total", 0)
        metrics["range_bytes_requested"] = counters.get("range_bytes_requested", 0)
        metrics["range_bytes_received"] = counters.get("range_bytes_received", 0)
        if result.source_bytes:
            metrics["transfer_fraction"] = counters["response_bytes_received"] / result.source_bytes
        opens = counters.get("fs_open_total", 0)
        if opens:
            metrics["open_latency_ms"] = counters.get("fs_open_duration_us_total", 0) / opens / 1000
    return metrics


def upload_metrics(counters, written_bytes):
    """The upload counters of a metrics snapshot (W4, RFC §5): chunks, their mean size, finish and abort.

    ``upload_chunks`` counts the chunks the backend accepted, the final one
    included; ``upload_chunk_bytes`` is their mean size (the bytes written over
    the chunks); ``upload_finish_ms`` and ``upload_abort_ms`` are the time
    CloudFS spent finishing (the final chunk included) and aborting uploads.
    """
    chunks = counters.get("fs_upload_chunks_total", 0)
    metrics = {
        "upload_chunks": chunks,
        "upload_finishes": counters.get("fs_upload_finish_total", 0),
        "upload_finish_ms": counters.get("fs_upload_finish_duration_us_total", 0) / 1000,
        "upload_aborts": counters.get("fs_upload_abort_total", 0),
        "upload_abort_ms": counters.get("fs_upload_abort_duration_us_total", 0) / 1000,
    }
    if chunks:
        metrics["upload_chunk_bytes"] = written_bytes / chunks
    return metrics
