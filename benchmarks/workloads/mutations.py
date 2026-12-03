"""W4, mutations and clean-up after a failed upload (BENCH-008B, RFC-BENCH-001 §5 W4).

DuckDB has no SQL to move or delete a file, so each workload reaches
CloudFS's ``MoveFile`` and ``RemoveFile`` through the ``COPY`` that calls
them, on every access path, in the scratch folder of the W4 uploads
(``upload.Scratch``, checked on the local disk, so ``vfs-local`` on L2):

``w4-move``
    ``COPY ... TO`` with ``USE_TMP_FILE``: DuckDB writes the content
    (``params.size_mib`` MiB, default 64 KiB, of ``w4-upload``'s known
    content) to a temporary file next to the destination, then moves it there.
    The sample passes if the origin (the temporary file) is gone and the
    destination holds the origin's content, by SHA-256; on L2 if CloudFS moved
    exactly one file.
``w4-delete``
    Deletes every file below a folder: ``params.files`` files (default 16),
    one per sub-folder, are written to the folder before each sample, untimed,
    and the sample is a ``COPY`` of no rows with ``PARTITION_BY`` and
    ``OVERWRITE``, for which DuckDB lists the folder and removes each file.  It
    passes if no file is left; on L2 if CloudFS removed each one.  DuckDB
    removes the files, not the folders, and nothing in SQL moves or removes a
    folder, so folders are out of reach.
``w4-abort``
    A ``COPY`` whose query fails with ``error()`` on a late row, after
    ``params.size_mib`` MiB (default 16; more than one 8 MiB chunk), so the
    upload is aborted after some chunks were sent.  After the abort the
    destination must not exist and nothing may be left: no file in the
    scratch folder (the agent writes an upload in place, so a session left
    open would show as a partial destination) and no ``cloudfs_upload_*``
    spool file in the client's ``temp_directory``.  ``residual_files`` counts
    them (expected 0) and any residual fails the sample; on L2 CloudFS must
    have aborted the upload (``fs_upload_abort_total``) after at least one
    chunk, and finished none.

On L2, ``moves``, ``move_ms``, ``removes`` and ``remove_ms`` come from the
metrics snapshot (``mutation_metrics``), next to the runner's request counts
and, for the workloads that upload, ``paths.upload_metrics``.
"""

import os

from benchmarks.paths import quote
from benchmarks.runner.workload import Correctness, Output, QueryResult, register
from benchmarks.workloads import upload

ABORT_MARKER = "w4-abort planned failure"
ABORT_CLEAN = "aborted destination:absent residual:0"
SPOOL_PREFIX = "cloudfs_upload_"
CHUNK_MIB = 8  # the agent's chunk size


def mutation_metrics(counters):
    """The move and remove counters of a metrics snapshot: calls and the time CloudFS spent in them."""
    return {
        "moves": counters.get("fs_move_file_total", 0),
        "move_ms": counters.get("fs_move_file_duration_us_total", 0) / 1000,
        "removes": counters.get("fs_remove_file_total", 0),
        "remove_ms": counters.get("fs_remove_file_duration_us_total", 0) / 1000,
    }


def _counters(snapshot):
    return None if snapshot is None else snapshot["metrics"]


@register
class Move(upload.Upload):
    id = "w4-move"
    target_name = "moved.bin"
    copy_options = "FORMAT csv, HEADER false, USE_TMP_FILE true"
    default_size_mib = 1 / 16

    def complete_sample(self, ctx, output, snapshot):
        output = super().complete_sample(ctx, output, snapshot)
        counters = _counters(snapshot)
        if counters is None:
            ctx.state["last"]["moves"] = None
            return output
        extra = mutation_metrics(counters)
        ctx.state["last"]["moves"] = extra["moves"]
        return Output(output.value, {**output.metrics, **extra})

    def verify(self, ctx, output):
        correctness = super().verify(ctx, output)
        if not correctness.passed:
            return correctness
        moves = ctx.state["last"].get("moves")
        if moves is not None and moves != 1:
            return Correctness(False, f"{self.id}: CloudFS moved {moves} files, expected 1")
        return Correctness(True)


@register
class Delete(upload._Writing):
    id = "w4-delete"
    folder = "dir"
    default_files = 16

    def setup(self, ctx):
        files = ctx.params.get("files", self.default_files)
        if isinstance(files, bool) or not isinstance(files, int) or files < 1:
            raise ValueError(f"{self.id}: params.files must be an integer >= 1, got {files!r}")
        self.files = files
        super().setup(ctx)

    def prepare_sample(self, ctx):
        scratch = self.scratch(ctx)
        scratch.clear()
        for k in range(self.files):
            part = scratch.file(f"{self.folder}/p={k}")
            os.makedirs(part, exist_ok=True)
            with open(os.path.join(part, "data_0.csv"), "w", encoding="utf-8", newline="\n") as f:
                f.write(f"i\n{k}\n")

    def run_sample(self, ctx):
        location = upload.Scratch(ctx).location(self.folder)
        ctx.path.con.execute(
            f"COPY (SELECT 0 AS p, 0 AS i WHERE false) TO {quote(location)} "
            "(FORMAT csv, PARTITION_BY (p), OVERWRITE true)"
        ).fetchall()
        return QueryResult(rows=0, checksum="unchecked")

    def complete_sample(self, ctx, output, snapshot):
        scratch = upload.Scratch(ctx)
        left = [n for n in scratch.listing() if os.path.isfile(scratch.file(n))]
        counters = _counters(snapshot)
        extra = {} if counters is None else mutation_metrics(counters)
        ctx.state["last"] = {"left": left, "removes": extra.get("removes")}
        result = QueryResult(rows=0, checksum=f"files_left:{len(left)}")
        return Output(result, {"files_deleted": self.files - len(left), **extra})

    def verify(self, ctx, output):
        last = ctx.state["last"]
        if last["left"]:
            return Correctness(False, f"{self.id}: files left after the delete: {last['left']}")
        if last["removes"] is not None and last["removes"] != self.files:
            return Correctness(False, f"{self.id}: CloudFS removed {last['removes']} files, expected {self.files}")
        return Correctness(True)


@register
class Abort(upload._Writing):
    id = "w4-abort"
    target_name = "aborted.bin"
    default_size_mib = 16

    def rows_for(self, params):
        """Lines written before the failure: ``params.size_mib`` (default 16), more than one chunk."""
        mib = params.get("size_mib", self.default_size_mib)
        if isinstance(mib, bool) or not isinstance(mib, (int, float)) or mib <= CHUNK_MIB:
            raise ValueError(
                f"{self.id}: params.size_mib must be more than {CHUNK_MIB} (one chunk) so the upload is aborted "
                f"after some chunks, got {mib!r}"
            )
        rows = mib * upload.MiB / upload.LINE_BYTES
        if rows != int(rows):
            raise ValueError(f"{self.id}: params.size_mib must be a whole number of KiB, got {mib!r}")
        return int(rows)

    def setup(self, ctx):
        self.rows = self.rows_for(ctx.params)
        super().setup(ctx)

    def query(self, ctx):
        # The last row fails; every row before it is written first.
        return (
            f"SELECT CASE WHEN i < {self.rows} THEN left(repeat(md5(i::VARCHAR), 32), {upload.LINE_BYTES - 1}) "
            f"ELSE error({quote(ABORT_MARKER)}) END AS line FROM range({self.rows + 1}) t(i)"
        )

    def spool_files(self, ctx):
        try:
            return {n for n in os.listdir(ctx.temp_dir) if n.startswith(SPOOL_PREFIX)}
        except FileNotFoundError:
            return set()

    def prepare_sample(self, ctx):
        self.scratch(ctx).clear()
        ctx.state["spool_before"] = self.spool_files(ctx)

    def run_sample(self, ctx):
        location = upload.Scratch(ctx).location(self.target_name)
        try:
            ctx.path.con.execute(
                f"COPY ({self.query(ctx)}) TO {quote(location)} (FORMAT csv, HEADER false, USE_TMP_FILE false)"
            ).fetchall()
            ctx.state["aborted"] = False
        except Exception as e:  # noqa: BLE001 - only the planned failure is expected
            if ABORT_MARKER not in str(e):
                raise
            ctx.state["aborted"] = True
        return QueryResult(rows=0, checksum="unchecked", written_bytes=0)

    def complete_sample(self, ctx, output, snapshot):
        scratch = upload.Scratch(ctx)
        listing = scratch.listing()
        spooled = sorted(self.spool_files(ctx) - ctx.state["spool_before"])
        present = os.path.exists(scratch.file(self.target_name))
        residual = len(listing) + len(spooled)
        counters = _counters(snapshot)
        ctx.state["last"] = {
            "listing": listing,
            "spooled": spooled,
            "counters": counters,
        }
        checksum = (
            f"{'aborted' if ctx.state['aborted'] else 'completed'} "
            f"destination:{'present' if present else 'absent'} residual:{residual}"
        )
        extra = {} if counters is None else mutation_metrics(counters)
        return Output(QueryResult(rows=0, checksum=checksum, written_bytes=0), {"residual_files": residual, **extra})

    def verify(self, ctx, output):
        last = ctx.state["last"]
        if output.checksum != ABORT_CLEAN:
            return Correctness(
                False,
                f"{self.id}: {output.checksum}, expected {ABORT_CLEAN} "
                f"(left in the scratch folder: {last['listing']}; spooled on the client: {last['spooled']})",
            )
        counters = last["counters"]
        if counters is not None:
            aborts = counters.get("fs_upload_abort_total", 0)
            finishes = counters.get("fs_upload_finish_total", 0)
            chunks = counters.get("fs_upload_chunks_total", 0)
            if aborts != 1 or finishes != 0 or chunks < 1:
                return Correctness(
                    False,
                    f"{self.id}: CloudFS aborted {aborts} and finished {finishes} uploads after {chunks} chunks, "
                    f"expected 1 abort, no finish and at least one chunk",
                )
        return Correctness(True)
