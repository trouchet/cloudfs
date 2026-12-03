"""W4, uploads (BENCH-008A, RFC-BENCH-001 §5 W4).

Each workload writes one file with ``COPY ... TO`` on every access path, and
the file's SHA-256 is its logical result:

``w4-upload``
    A sequential upload of ``params.size_mib`` MiB (default 1; 0 writes an
    empty file): lines of 1023 hexadecimal characters and a newline, written
    as a header-less CSV of one column, so the file is exactly that size and
    its content is known in advance (``raw_digest``).  The RFC sizes are 1,
    16, 128 and 512 MiB; the larger two are run by hand.
``w4-copy-parquet``
    ``COPY`` of a generated table of ``params.rows`` rows (default 1 000 000)
    to Parquet.  The expected file is the same ``COPY`` to a local file,
    made in ``setup``.

With ``params.overwrite = true`` the destination already exists before each
sample, larger and with other bytes, so the sample overwrites it (DuckDB
then writes a temporary file and moves it over the destination); otherwise
the sample creates it.

The paths are read-only views of the dataset, so the file is written in a
scratch folder of the dataset, ``.bench-w4/<run id>/<path id>/``: on L0 on the
local disk, on L2 through the agent, which serves the dataset.  Each sample
starts with that folder holding nothing but the prepared destination, and
``teardown`` removes the scratch folder.  On L2 the file is checked on the
agent's ``--root`` directly, so the workloads need ``vfs-local`` (the RFC's
check through L1 for a remote agent waits for BENCH-005B).

After each sample, untimed, the file is read back from disk: the sample's
result is ``<size>:<SHA-256>`` and it passes only if that is the expected
content and the folder holds the destination alone (no partial or temporary
file).  On L2 it also needs CloudFS to have finished exactly one upload and
aborted none (``fs_upload_finish_total``, ``fs_upload_abort_total``), so an
upload that did not complete never counts as a success.

Per sample the workload records ``file_bytes``.  The runner adds
``bytes_written`` and MiB/s from the bytes sent (on L2 ``bytes_sent``, the
snapshot's ``request_bytes_sent``) and, on L2, the chunk count and mean chunk
size, the time spent finishing the upload and the aborts
(``paths.upload_metrics``).  The resource sampler records the peak memory of
the client and the agent and the peak size of the temporary folder, which is
DuckDB's ``temp_directory`` (where CloudFS spools uploads to backends that
need the size up front).
"""

import dataclasses
import hashlib
import os
import shutil

from benchmarks.paths import quote
from benchmarks.runner.workload import Correctness, Output, QueryResult, Workload, register

MiB = 1024 * 1024
LINE_BYTES = 1024  # one line of w4-upload's content, its newline included
SCRATCH = ".bench-w4"
DEFAULT_ROWS = 1_000_000


def _connect():
    import duckdb  # imported here so the module loads without the duckdb package

    return duckdb.connect()


def raw_query(rows):
    """``rows`` lines of 1023 hexadecimal characters: the MD5 of the line number, repeated."""
    return f"SELECT left(repeat(md5(i::VARCHAR), 32), {LINE_BYTES - 1}) AS line FROM range({int(rows)}) t(i)"


def raw_digest(rows):
    """``(size, sha256)`` of what ``raw_query(rows)`` writes as a header-less CSV, computed without DuckDB."""
    digest = hashlib.sha256()
    for i in range(rows):
        digest.update((hashlib.md5(str(i).encode()).hexdigest() * 32)[: LINE_BYTES - 1].encode() + b"\n")
    return rows * LINE_BYTES, digest.hexdigest()


def sha256_file(path):
    """``(size, sha256)`` of a file, read in 1 MiB blocks."""
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(MiB), b""):
            digest.update(block)
            size += len(block)
    return size, digest.hexdigest()


def result_text(size, sha):
    return f"{size}:{sha}"


def scratch_root(dataset, run_id):
    return os.path.join(os.path.abspath(dataset), SCRATCH, run_id)


def remove_scratch(dataset, run_id):
    """Remove the run's scratch folder, and ``.bench-w4`` when nothing else is in it."""
    shutil.rmtree(scratch_root(dataset, run_id), ignore_errors=True)
    try:
        os.rmdir(os.path.join(os.path.abspath(dataset), SCRATCH))
    except OSError:
        pass  # another run's folder, or already gone


def check_writable_paths(ctx, wid):
    """ValueError unless every file the workload writes can be checked on this host's disk."""
    if ctx.endpoint is not None and not ctx.endpoint.root:
        raise ValueError(
            f"{wid}: checks the files it writes on the agent's root, so it needs topology vfs-local "
            f"(a remote agent would be checked through L1, BENCH-005B)"
        )


class Scratch:
    """The current path's scratch folder: its location for the path and on the local disk."""

    def __init__(self, ctx):
        self.rel = f"{SCRATCH}/{ctx.run_id}/{ctx.path.id}"
        location = ctx.path.location(self.rel)
        if "://" not in location:
            self.disk = location
        else:
            self.disk = os.path.join(ctx.endpoint.root, *self.rel.split("/"))
        self.path = ctx.path

    def location(self, name):
        return self.path.location(f"{self.rel}/{name}")

    def file(self, name):
        return os.path.join(self.disk, name)

    def listing(self):
        """Every file and folder below the scratch folder, relative to it, sorted."""
        found = []
        for parent, dirs, names in os.walk(self.disk):
            rel = os.path.relpath(parent, self.disk)
            for name in dirs + names:
                found.append(name if rel == "." else f"{rel}/{name}".replace(os.sep, "/"))
        return sorted(found)

    def clear(self):
        """Create the folder if needed and empty it."""
        os.makedirs(self.disk, exist_ok=True)
        for name in os.listdir(self.disk):
            full = os.path.join(self.disk, name)
            if os.path.isdir(full) and not os.path.islink(full):
                shutil.rmtree(full)
            else:
                os.remove(full)


class _Writing(Workload):
    """Base of the W4 workloads: a scratch folder per path, the temp_directory, the scratch removed at the end."""

    uses_access_paths = True

    def setup(self, ctx):
        check_writable_paths(ctx, self.id)
        ctx.state["configured"] = set()

    def scratch(self, ctx):
        scratch = Scratch(ctx)
        if ctx.path.id not in ctx.state["configured"]:
            # Uploads CloudFS spools go to DuckDB's temp_directory, whose peak size is sampled.
            os.makedirs(ctx.temp_dir, exist_ok=True)
            ctx.path.con.execute(f"SET temp_directory = {quote(ctx.temp_dir)}")
            ctx.state["configured"].add(ctx.path.id)
        return scratch

    def teardown(self, ctx):
        if ctx.dataset is not None:
            remove_scratch(ctx.dataset, ctx.run_id)


class _Upload(_Writing):
    target_name = None
    copy_options = None

    def setup(self, ctx):
        super().setup(ctx)
        self.overwrite = bool(ctx.params.get("overwrite", False))
        ctx.state["expected"] = self.expected(ctx)

    def query(self, ctx):
        raise NotImplementedError

    def expected(self, ctx):
        """``(size, sha256)`` of the file a sample must leave."""
        raise NotImplementedError

    def target(self, ctx):
        return Scratch(ctx).file(self.target_name)

    def prepare_sample(self, ctx):
        scratch = self.scratch(ctx)
        scratch.clear()
        if self.overwrite:
            # Larger than the new content and with other bytes, so a stale byte would show.
            size = ctx.state["expected"][0] + MiB
            with open(scratch.file(self.target_name), "wb") as f:
                for done in range(0, size, MiB):
                    f.write(b"\xa5" * min(MiB, size - done))

    def run_sample(self, ctx):
        location = Scratch(ctx).location(self.target_name)
        ctx.path.con.execute(f"COPY ({self.query(ctx)}) TO {quote(location)} ({self.copy_options})").fetchall()
        return QueryResult(rows=1, checksum="unchecked", written_bytes=0)

    def complete_sample(self, ctx, output, snapshot):
        scratch = Scratch(ctx)
        target = scratch.file(self.target_name)
        if os.path.isfile(target):
            size, sha = sha256_file(target)
        else:
            size, sha = 0, "missing"
        counters = (snapshot or {}).get("metrics")
        ctx.state["last"] = {
            "listing": scratch.listing(),
            "finishes": None if counters is None else counters.get("fs_upload_finish_total", 0),
            "aborts": None if counters is None else counters.get("fs_upload_abort_total", 0),
        }
        result = dataclasses.replace(output, checksum=result_text(size, sha), written_bytes=size)
        return Output(result, {"file_bytes": size})

    def verify(self, ctx, output):
        size, sha = ctx.state["expected"]
        last = ctx.state.get("last", {})
        if output.checksum != result_text(size, sha):
            return Correctness(
                False,
                f"{self.id}: the file written is {output.checksum}, expected {result_text(size, sha)} "
                f"(size:SHA-256)",
            )
        if last.get("listing") != [self.target_name]:
            return Correctness(
                False, f"{self.id}: the scratch folder holds {last.get('listing')}, expected only {self.target_name}"
            )
        if last.get("finishes") is not None and (last["finishes"] != 1 or last["aborts"] != 0):
            return Correctness(
                False,
                f"{self.id}: CloudFS finished {last['finishes']} and aborted {last['aborts']} uploads, "
                f"expected 1 and 0",
            )
        return Correctness(True)


@register
class Upload(_Upload):
    id = "w4-upload"
    target_name = "upload.bin"
    copy_options = "FORMAT csv, HEADER false"
    default_size_mib = 1

    def rows_for(self, params):
        """Lines for ``params.size_mib`` (default 1); ValueError unless a whole, non-negative number of KiB."""
        mib = params.get("size_mib", self.default_size_mib)
        if isinstance(mib, bool) or not isinstance(mib, (int, float)) or mib < 0:
            raise ValueError(f"{self.id}: params.size_mib must be a number >= 0, got {mib!r}")
        rows = mib * MiB / LINE_BYTES
        if rows != int(rows):
            raise ValueError(f"{self.id}: params.size_mib must be a whole number of KiB, got {mib!r}")
        return int(rows)

    def setup(self, ctx):
        self.rows = self.rows_for(ctx.params)
        super().setup(ctx)

    def query(self, ctx):
        return raw_query(self.rows)

    def expected(self, ctx):
        return raw_digest(self.rows)


@register
class CopyParquet(_Upload):
    id = "w4-copy-parquet"
    target_name = "copy.parquet"
    copy_options = "FORMAT parquet, ROW_GROUP_SIZE 122880"

    def setup(self, ctx):
        rows = ctx.params.get("rows", DEFAULT_ROWS)
        if isinstance(rows, bool) or not isinstance(rows, int) or rows < 0:
            raise ValueError(f"{self.id}: params.rows must be an integer >= 0, got {rows!r}")
        self.rows = rows
        super().setup(ctx)

    def query(self, ctx):
        return f"SELECT i, i * 2 AS j, md5(i::VARCHAR) AS h FROM range({self.rows}) t(i)"

    def expected(self, ctx):
        """The same COPY to a local file (DuckDB writes the same bytes whatever the thread count)."""
        path = os.path.join(ctx.workdir, f"w4-expected-{self.target_name}")
        con = _connect()
        try:
            con.execute(f"COPY ({self.query(ctx)}) TO {quote(path)} ({self.copy_options})")
        finally:
            con.close()
        try:
            return sha256_file(path)
        finally:
            os.remove(path)
