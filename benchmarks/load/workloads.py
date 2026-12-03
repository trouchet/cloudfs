"""W5 workloads that only make sense under load (BENCH-009A).

Reads and listings under load use the existing workloads (``full-transfer``,
``w2-*``, ``w3-*``, ``w1-*``) unchanged; this module adds concurrent writes.

``w5-write``
    Each operation writes one CSV of ``params.rows`` rows (default 1000) with
    ``COPY ... TO`` through the access path, to a new file under
    ``.bench-w5/<run-id>/`` of the dataset root.  ``params.layout`` chooses
    the tree: ``per-worker`` (default) gives every worker its own folder
    (``w<N>/<seq>.csv``), ``shared`` puts every file in one folder
    (``w<N>-<seq>.csv``).  ``verify`` (not timed) reads the file back through
    the same path and compares its SHA-256 with that of the same ``COPY``
    written to the local temporary directory in ``setup``.  ``teardown``
    removes the files where the runner can reach them (L0, and L2 on a
    ``vfs-local`` agent); on ``vfs-remote`` they stay under ``.bench-w5/`` of
    the remote agent.
"""

import hashlib
import os

from benchmarks.paths import quote
from benchmarks.runner.workload import Correctness, QueryResult, Workload, register

SCRATCH = ".bench-w5"
LAYOUTS = ("per-worker", "shared")


def _copy_sql(rows, target):
    return (
        f"COPY (SELECT i, i * 7 AS v, 'row-' || i AS s FROM range({int(rows)}) t(i) ORDER BY i) "
        f"TO {quote(target)} (FORMAT csv, HEADER true)"
    )


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


@register
class ConcurrentWrite(Workload):
    id = "w5-write"
    uses_access_paths = True

    def setup(self, ctx):
        rows = int(ctx.params.get("rows", 1000))
        layout = ctx.params.get("layout", "per-worker")
        if layout not in LAYOUTS:
            raise ValueError(f"{self.id}: params.layout must be one of {', '.join(LAYOUTS)}, got {layout!r}")
        worker = ctx.worker or 0
        base = f"{SCRATCH}/{ctx.run_id}"
        folder = f"{base}/w{worker}" if layout == "per-worker" else base
        prefix = "" if layout == "per-worker" else f"w{worker}-"
        reference = os.path.join(ctx.temp_dir, f"w5-write-reference-{worker}.csv")
        ctx.path.con.execute(_copy_sql(rows, reference))
        expected = _sha256_file(reference)
        os.remove(reference)
        ctx.state.update(rows=rows, base=base, folder=folder, prefix=prefix, expected=expected, written=[])
        local = self._local(ctx, folder)
        if local is not None:
            os.makedirs(local, exist_ok=True)

    def _local(self, ctx, rel):
        """Where ``rel`` of the dataset root is on this machine, or None (a remote agent)."""
        if ctx.path.level == "L0":
            return ctx.path.location(rel)
        root = getattr(ctx.endpoint, "root", None) if ctx.endpoint is not None else None
        return os.path.join(root, *rel.split("/")) if root else None

    def run_sample(self, ctx):
        state = ctx.state
        rel = f"{state['folder']}/{state['prefix']}{len(state['written'])}.csv"
        state["written"].append(rel)
        state["last"] = rel
        row = ctx.path.con.execute(_copy_sql(state["rows"], ctx.path.location(rel))).fetchone()
        rows = int(row[0]) if row and row[0] is not None else state["rows"]
        return QueryResult(rows=rows, checksum=state["expected"])

    def verify(self, ctx, output):
        rel = ctx.state["last"]
        row = ctx.path.con.execute(f"SELECT sha256(content) FROM read_blob({quote(ctx.path.location(rel))})").fetchone()
        if output.rows != ctx.state["rows"]:
            return Correctness(False, f"{rel}: COPY wrote {output.rows} rows, expected {ctx.state['rows']}")
        if not row or row[0] != ctx.state["expected"]:
            return Correctness(False, f"{rel}: read back SHA-256 {row and row[0]}, wrote {ctx.state['expected']}")
        return Correctness(True)

    def teardown(self, ctx):
        state = ctx.state
        if ctx.path is None or "written" not in state:
            return
        for rel in state["written"]:
            local = self._local(ctx, rel)
            if local is not None:
                try:
                    os.remove(local)
                except FileNotFoundError:
                    pass
        # Remove the folders once empty; another worker may still be using them.
        for rel in (state["folder"], state["base"], SCRATCH):
            local = self._local(ctx, rel)
            if local is not None:
                try:
                    os.rmdir(local)
                except OSError:
                    pass
