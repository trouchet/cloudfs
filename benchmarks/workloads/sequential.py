"""W3, whole-file sequential reads (BENCH-007B, RFC-BENCH-001 §5 W3).

Three workloads read one whole file of the dataset through DuckDB's readers,
on every access path:

``w3-csv``
    ``read_csv`` of a ``csv`` file, with the manifest's columns and types and a
    fixed dialect, so no sniffing differs between paths.
``w3-json``
    ``read_json`` of an ``ndjson`` or ``json`` (array) file, with the
    manifest's columns.
``w3-blob``
    ``read_blob`` of a ``binary`` file.

The file is ``params.file`` (a manifest path), or the file of the format whose
size is nearest ``params.size_mib`` (within 25%), or the largest one.  The
profiles have each format at about 1 and 16 MiB (Smoke) and 256 MiB
(Standard), and a 1 GiB binary (Stress).

The logical result is cheap to compute so that the run measures I/O rather
than CPU: for CSV and JSON, the row count and the XOR of DuckDB's ``hash()``
of every row; for a blob, one row whose checksum is its length and the
``hash()`` of its content.  ``hash()`` may change between DuckDB versions, so
the expected value is computed in ``setup`` with the same query over the local
dataset, and checked against the manifest's row count or size.

Per sample the workload records ``file_bytes``.  The runner adds MiB/s
computed from the bytes transferred (on L2 the bytes received), the requests
and bytes received, and on L2 ``open_latency_ms`` from the open counters of
the metrics snapshot; on L0 the time to first row stands for the open latency.
CPU and memory come from the resource sampler.
"""

import os
import time

from benchmarks.datasets import manifest
from benchmarks.paths import quote
from benchmarks.runner.workload import Correctness, Output, QueryResult, Workload, register

MiB = 1024 * 1024
# A file chosen by size must be within this fraction of params.size_mib.
SIZE_TOLERANCE = 0.25
EMPTY_CHECKSUM = "empty"


def _connect():
    import duckdb  # imported here so the module loads without the duckdb package

    return duckdb.connect()


def _columns(entry):
    """The manifest schema as a DuckDB ``columns`` struct literal."""
    return "{" + ", ".join(f"{quote(c['name'])}: {quote(c['type'])}" for c in entry["schema"]) + "}"


class _Sequential(Workload):
    uses_access_paths = True
    formats = ()

    def setup(self, ctx):
        entry = self.choose(manifest.load(ctx.dataset)["files"], ctx.params)
        ctx.state["entry"] = entry
        ctx.state["expected"] = self.expected(ctx, entry)

    def choose(self, entries, params):
        mine = [f for f in entries if f.get("format") in self.formats]
        kinds = "/".join(self.formats)
        if params.get("file") is not None:
            found = [f for f in mine if f["path"] == params["file"]]
            if not found:
                raise ValueError(f"{self.id}: params.file {params['file']!r} is not a {kinds} file of the manifest")
            return found[0]
        if not mine:
            raise ValueError(f"{self.id}: the dataset has no {kinds} file")
        if params.get("size_mib") is not None:
            target = float(params["size_mib"]) * MiB
            best = min(mine, key=lambda f: (abs(f["size"] - target), f["path"]))
            if target <= 0 or abs(best["size"] - target) > SIZE_TOLERANCE * target:
                raise ValueError(f"{self.id}: no {kinds} file of about {params['size_mib']} MiB in the dataset")
            return best
        return max(mine, key=lambda f: (f["size"], f["path"]))

    def reader(self, entry, location):
        """The table function that reads the file."""
        raise NotImplementedError

    def query(self, ctx, location):
        return f"SELECT count(*), bit_xor(hash(t)) FROM {self.reader(ctx.state['entry'], location)} t"

    def checksum(self, rows, value):
        return EMPTY_CHECKSUM if value is None else f"{int(value):016x}"

    def expected_rows(self, entry):
        return entry["rows"]

    def expected(self, ctx, entry):
        """(rows, checksum) of the same query over the local dataset; the rows must be the manifest's."""
        path = os.path.join(os.path.abspath(ctx.dataset), *entry["path"].split("/"))
        con = _connect()
        try:
            rows, value = con.execute(self.query(ctx, path)).fetchone()
        finally:
            con.close()
        if rows != self.expected_rows(entry):
            raise ValueError(f"{self.id}: {entry['path']} reads as {rows} rows, the manifest says {entry.get('rows')}")
        return rows, self.checksum(rows, value)

    def run_sample(self, ctx):
        entry = ctx.state["entry"]
        start = time.perf_counter_ns()
        cursor = ctx.path.con.execute(self.query(ctx, ctx.path.location(entry["path"])))
        first = cursor.fetchmany(1)
        ttfr = time.perf_counter_ns() - start
        rest = cursor.fetchall()
        if len(first) != 1 or rest:
            raise RuntimeError(f"{self.id}: expected one result row, got {len(first) + len(rest)}")
        rows, value = first[0]
        result = QueryResult(
            rows=int(rows),
            checksum=self.checksum(rows, value),
            source_bytes=entry["size"],
            time_to_first_row_ns=ttfr,
        )
        return Output(result, {"file_bytes": entry["size"]})

    def verify(self, ctx, output):
        rows, checksum = ctx.state["expected"]
        path = ctx.state["entry"]["path"]
        if output.rows != rows:
            return Correctness(False, f"{self.id} of {path}: {output.rows} rows, expected {rows}")
        if output.checksum != checksum:
            return Correctness(False, f"{self.id} of {path}: checksum {output.checksum}, expected {checksum}")
        return Correctness(True)


@register
class Csv(_Sequential):
    id = "w3-csv"
    formats = ("csv",)

    def reader(self, entry, location):
        return (
            f"read_csv({quote(location)}, header = true, delim = ',', quote = '\"', escape = '\"', "
            f"auto_detect = false, columns = {_columns(entry)})"
        )


@register
class Json(_Sequential):
    id = "w3-json"
    formats = ("ndjson", "json")

    def reader(self, entry, location):
        layout = "newline_delimited" if entry["format"] == "ndjson" else "array"
        return f"read_json({quote(location)}, format = '{layout}', columns = {_columns(entry)})"


@register
class Blob(_Sequential):
    id = "w3-blob"
    formats = ("binary",)

    def query(self, ctx, location):
        # One row whose checksum is "<length>:<hash of the content>".
        return (
            "SELECT count(*), any_value(octet_length(content)::VARCHAR || ':' || hash(content)::VARCHAR) "
            f"FROM read_blob({quote(location)})"
        )

    def checksum(self, rows, value):
        return EMPTY_CHECKSUM if value is None else str(value)

    def expected_rows(self, entry):
        return 1

    def expected(self, ctx, entry):
        rows, checksum = super().expected(ctx, entry)
        if not checksum.startswith(f"{entry['size']}:"):
            raise ValueError(
                f"{self.id}: {entry['path']} reads as {checksum.split(':')[0]} bytes, the manifest says {entry['size']}"
            )
        return rows, checksum
