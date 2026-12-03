"""W2, analytical reads and range-read accounting (BENCH-007A, RFC-BENCH-001 §5 W2).

Six queries over one Parquet file of the dataset (``params.file``, a manifest
path; default: the largest Parquet file), on every access path.  They measure
whether projections and filters really reduce the bytes CloudFS transfers:

``w2-full-scan``
    Every row and column, streamed to the client: ``SELECT hash(t)`` row by
    row, folded with XOR in Python.  Its time to first row is the time until
    the first row reaches the client.
``w2-project-1`` and ``w2-project-4``
    One or four columns (``params.columns``; defaults in ``DEFAULT_COLUMNS``),
    aggregated in DuckDB.
``w2-project-all``
    Every column, aggregated in DuckDB: the same logical result as the
    full scan, without sending the rows to the client.
``w2-filter-selective``
    Every column of the rows whose ``id`` is in a range of
    ``params.selectivity`` of the rows (default 0.01) in the middle of the
    file.  ``id`` is the row number, so the row groups' statistics can skip
    every row group outside the range.
``w2-filter-empty``
    ``id < 0``: no row matches, and the statistics skip every row group.

The logical result is the row count and the XOR of DuckDB's ``hash()`` of
each projected row (``EMPTY_CHECKSUM`` for no rows).  It does not depend on the
order rows are read in, and it costs one hash per row: an MD5 per row would
make the measurement CPU-bound rather than I/O-bound.  ``hash()`` can change
between DuckDB versions, so the expected value is computed in ``setup`` with
the same query over the local dataset; the row count is the manifest's.  A
sample is checked against both, and the runner checks that every path agrees.

Per sample the workload records ``columns_projected`` and
``file_row_groups``.  On L2 the runner adds the range-read metrics
(``range_requests``, ``range_bytes_requested``, ``range_bytes_received``)
and ``transfer_fraction``, the bytes received over the file's physical size
(see ``paths.sample_metrics``).
"""

import os
import time

from benchmarks.datasets import manifest
from benchmarks.paths import quote
from benchmarks.runner.workload import Correctness, Output, QueryResult, Workload, register

# Columns of the Parquet generator (datasets/parquet.py) projected by default:
# one 64-bit integer, then an integer, a float, a dictionary-like string and a
# variable-length string.
DEFAULT_COLUMNS = {
    "w2-project-1": ["int64_01"],
    "w2-project-4": ["int64_01", "float64_05", "category_09", "text_10"],
}
DEFAULT_SELECTIVITY = 0.01
EMPTY_CHECKSUM = "empty"
# Rows fetched per call by the streamed full scan.
FETCH_BATCH = 10_000


def checksum_of(value):
    """The logical checksum of an XOR of row hashes (None when there were no rows)."""
    return EMPTY_CHECKSUM if value is None else f"{int(value):016x}"


def _ident(name):
    return '"' + name.replace('"', '""') + '"'


def _connect():
    import duckdb  # imported here so the module loads without the duckdb package

    return duckdb.connect()


class _Analytical(Workload):
    uses_access_paths = True

    def setup(self, ctx):
        entries = manifest.load(ctx.dataset)["files"]
        wanted = ctx.params.get("file")
        if wanted is not None:
            found = [f for f in entries if f["path"] == wanted and f.get("format") == "parquet"]
            if not found:
                raise ValueError(f"{self.id}: params.file {wanted!r} is not a Parquet file of the dataset's manifest")
            entry = found[0]
        else:
            candidates = [f for f in entries if f.get("format") == "parquet"]
            if not candidates:
                raise ValueError(f"{self.id}: the dataset has no Parquet file")
            entry = max(candidates, key=lambda f: (f["size"], f["path"]))
        names = [c["name"] for c in entry.get("schema", [])]
        if "id" not in names:
            raise ValueError(f"{self.id}: {entry['path']} has no id column")
        ctx.state["entry"] = entry
        ctx.state["names"] = names
        self.configure(ctx, entry, names)
        ctx.state["columns"] = self.columns(ctx)
        ctx.state["expected"] = (self.expected_rows(ctx, entry), self.expected_checksum(ctx, entry))

    def configure(self, ctx, entry, names):
        """Read and check the workload's own params."""

    def columns(self, ctx):
        """The projected columns."""
        return ctx.state["names"]

    def where(self, ctx):
        """The filter, or None."""
        return None

    def expected_rows(self, ctx, entry):
        return entry["rows"]

    def relation(self, ctx, location):
        """The projected (and filtered) rows, as SQL."""
        cols = ", ".join(_ident(c) for c in ctx.state["columns"])
        sql = f"SELECT {cols} FROM read_parquet({quote(location)})"
        cond = self.where(ctx)
        return sql + (f" WHERE {cond}" if cond else "")

    def aggregate_query(self, ctx, location):
        """Row count and XOR of the row hashes, computed in DuckDB."""
        return f"SELECT count(*), bit_xor(hash(t)) FROM ({self.relation(ctx, location)}) t"

    def query(self, ctx, location):
        """The SQL a sample runs."""
        return self.aggregate_query(ctx, location)

    def expected_checksum(self, ctx, entry):
        """The aggregate over the local dataset (hash() depends on DuckDB's version), checked against the row count."""
        path = os.path.join(os.path.abspath(ctx.dataset), *entry["path"].split("/"))
        con = _connect()
        try:
            rows, value = con.execute(self.aggregate_query(ctx, path)).fetchone()
        finally:
            con.close()
        expected = self.expected_rows(ctx, entry)
        if rows != expected:
            raise ValueError(f"{self.id}: {entry['path']} has {rows} matching rows, expected {expected}")
        return checksum_of(value)

    def execute(self, ctx, location):
        """(rows, checksum, time to first row in ns) of the query on the current path."""
        start = time.perf_counter_ns()
        cursor = ctx.path.con.execute(self.query(ctx, location))
        first = cursor.fetchmany(1)
        ttfr = time.perf_counter_ns() - start
        rest = cursor.fetchall()
        if len(first) != 1 or rest:
            raise RuntimeError(f"{self.id}: expected one result row, got {len(first) + len(rest)}")
        rows, value = first[0]
        return int(rows), checksum_of(value), ttfr

    def run_sample(self, ctx):
        entry = ctx.state["entry"]
        rows, checksum, ttfr = self.execute(ctx, ctx.path.location(entry["path"]))
        result = QueryResult(rows=rows, checksum=checksum, source_bytes=entry["size"], time_to_first_row_ns=ttfr)
        metrics = {"columns_projected": len(ctx.state["columns"])}
        row_groups = entry.get("parquet", {}).get("row_groups")
        if row_groups is not None:
            metrics["file_row_groups"] = row_groups
        return Output(result, metrics)

    def verify(self, ctx, output):
        rows, checksum = ctx.state["expected"]
        path = ctx.state["entry"]["path"]
        if output.rows != rows:
            return Correctness(False, f"{self.id} of {path}: {output.rows} rows, expected {rows}")
        if output.checksum != checksum:
            return Correctness(False, f"{self.id} of {path}: checksum {output.checksum}, expected {checksum}")
        return Correctness(True)


@register
class FullScan(_Analytical):
    id = "w2-full-scan"

    def query(self, ctx, location):
        # The rows' hashes go to the client; their XOR is aggregate_query's.
        return f"SELECT hash(t) FROM ({self.relation(ctx, location)}) t"

    def execute(self, ctx, location):
        start = time.perf_counter_ns()
        cursor = ctx.path.con.execute(self.query(ctx, location))
        batch = cursor.fetchmany(1)
        ttfr = time.perf_counter_ns() - start
        rows, value = 0, None
        while batch:
            rows += len(batch)
            for (h,) in batch:
                value = h if value is None else value ^ h
            batch = cursor.fetchmany(FETCH_BATCH)
        return rows, checksum_of(value), ttfr


class _Projection(_Analytical):
    def configure(self, ctx, entry, names):
        cols = ctx.params.get("columns", DEFAULT_COLUMNS[self.id])
        if isinstance(cols, str):
            cols = [cols]
        unknown = [c for c in cols if c not in names]
        if not cols or unknown:
            raise ValueError(f"{self.id}: params.columns {list(cols)!r} must be columns of {entry['path']}")
        ctx.state["projection"] = list(cols)

    def columns(self, ctx):
        return ctx.state["projection"]


@register
class Project1(_Projection):
    id = "w2-project-1"


@register
class Project4(_Projection):
    id = "w2-project-4"


@register
class ProjectAll(_Analytical):
    id = "w2-project-all"


@register
class FilterSelective(_Analytical):
    id = "w2-filter-selective"

    def configure(self, ctx, entry, names):
        sel = float(ctx.params.get("selectivity", DEFAULT_SELECTIVITY))
        if not 0 < sel <= 1:
            raise ValueError(f"{self.id}: params.selectivity must be in (0, 1], got {sel}")
        rows = entry["rows"]
        k = min(rows, max(1, int(rows * sel)))
        lo = (rows - k) // 2  # the range is in the middle of the file
        ctx.state["range"] = (lo, lo + k)

    def where(self, ctx):
        lo, hi = ctx.state["range"]
        return f"id >= {int(lo)} AND id < {int(hi)}"

    def expected_rows(self, ctx, entry):
        lo, hi = ctx.state["range"]
        return hi - lo


@register
class FilterEmpty(_Analytical):
    id = "w2-filter-empty"

    def where(self, ctx):
        return "id < 0"

    def expected_rows(self, ctx, entry):
        return 0
