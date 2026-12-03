"""Reference workloads of the comparison paths (BENCH-005A, RFC-BENCH-001 §4.1).

Both run on any access path (``ctx.path``, see ``benchmarks/paths.py``) and
take their file and its expected result from the dataset's manifest, so a
sample is checked against the manifest and, by the runner, against the other
paths.

``full-transfer``
    Reads one whole file (default: the largest ``binary`` file of the
    manifest) with ``read_blob`` and computes its SHA-256 in DuckDB.  The
    logical result is one row whose checksum is the file's SHA-256, which must
    equal the manifest's.
``parquet-full-scan``
    Reads every row and column of one Parquet file (default: the largest) and
    computes its logical checksum, the same expression the generator recorded
    in the manifest (``parquet.logical_checksum``).

``full-transfer`` also runs on ``raw-http`` (L1), where the file is streamed
over HTTP into SHA-256 without DuckDB; there the time to first row is the
whole transfer.

``params.file`` (the manifest path of a file) chooses another file.  The time
to first row is measured until ``fetchmany(1)`` returns; both queries are
aggregates, so their first row is also their last.
"""

import time

from benchmarks.datasets import manifest, parquet
from benchmarks.paths import quote
from benchmarks.runner.workload import Correctness, QueryResult, Workload, register


class _ManifestFileWorkload(Workload):
    """Picks a file of the manifest in ``setup`` and checks results against its entry."""

    format = None

    def setup(self, ctx):
        files = manifest.load(ctx.dataset)["files"]
        wanted = ctx.params.get("file")
        if wanted is not None:
            found = [f for f in files if f["path"] == wanted]
            if not found:
                raise ValueError(f"{self.id}: params.file {wanted!r} is not in the dataset's manifest")
            entry = found[0]
        else:
            candidates = [f for f in files if f["format"] == self.format]
            if not candidates:
                raise ValueError(f"{self.id}: the dataset has no {self.format} file")
            entry = max(candidates, key=lambda f: (f["size"], f["path"]))
        ctx.state["entry"] = entry
        ctx.state["expected"] = self.expected(entry)

    def expected(self, entry):
        raise NotImplementedError

    def query(self, location):
        raise NotImplementedError

    def run_sample(self, ctx):
        entry = ctx.state["entry"]
        start = time.perf_counter_ns()
        cursor = ctx.path.con.execute(self.query(ctx.path.location(entry["path"])))
        first = cursor.fetchmany(1)
        ttfr = time.perf_counter_ns() - start
        rest = cursor.fetchall()
        if len(first) != 1 or rest:
            raise RuntimeError(f"{self.id}: expected one result row, got {len(first) + len(rest)}")
        rows, checksum = first[0]
        return QueryResult(
            rows=int(rows), checksum=str(checksum), source_bytes=entry["size"], time_to_first_row_ns=ttfr
        )

    def verify(self, ctx, output):
        rows, checksum = ctx.state["expected"]
        path = ctx.state["entry"]["path"]
        if output.rows != rows:
            return Correctness(False, f"{path}: {output.rows} rows, manifest says {rows}")
        if output.checksum != checksum:
            return Correctness(False, f"{path}: checksum {output.checksum}, manifest says {checksum}")
        return Correctness(True)


@register
class FullTransfer(_ManifestFileWorkload):
    id = "full-transfer"
    uses_access_paths = True
    format = "binary"

    def expected(self, entry):
        return 1, entry["sha256"]

    supports_raw_http = True

    def query(self, location):
        return f"SELECT count(*), any_value(sha256(content)) FROM read_blob({quote(location)})"

    def run_sample(self, ctx):
        if ctx.path.runs_sql:
            return super().run_sample(ctx)
        # L1 (raw-http): the file streamed into SHA-256, one "row" like read_blob's.
        entry = ctx.state["entry"]
        start = time.perf_counter_ns()
        size, digest = ctx.path.transfer(entry["path"])
        elapsed = time.perf_counter_ns() - start
        return QueryResult(rows=1, checksum=digest, source_bytes=size, time_to_first_row_ns=elapsed)


@register
class ParquetFullScan(_ManifestFileWorkload):
    id = "parquet-full-scan"
    uses_access_paths = True
    format = "parquet"

    def expected(self, entry):
        if entry.get("format") != "parquet":
            raise ValueError(f"{self.id}: {entry['path']} is not a Parquet file")
        return entry["rows"], entry["parquet"]["logical_checksum"]

    def query(self, location):
        return f"SELECT count(*), {parquet.LOGICAL_CHECKSUM_EXPR} FROM read_parquet({quote(location)}) t"
