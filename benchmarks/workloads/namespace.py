"""W1, the cost of metadata (BENCH-006, RFC-BENCH-001 W1).

Each workload lists or inspects one folder of the dataset, ``params.dir`` (a
folder of the manifest), on every access path.  Without it, the recursive
workloads use ``small`` and the others the folder with the most files directly
in it (``small/flat`` in Smoke, ``small/wide`` in Standard and Stress):

``w1-stat``
    ``stat()`` of every file directly in the folder, one call per file.
``w1-ls``
    ``ls()`` of the folder: the files and folders directly in it.
``w1-ls-recursive``
    ``ls(recursive := true)``: every file and folder below it.
``w1-du``
    ``du()``: one row per folder, the folder itself included, with its file
    count and total size.
``w1-glob``
    ``glob('<dir>/*')``: the files directly in it.
``w1-glob-recursive``
    ``glob('<dir>/**')``: every file below it.

On L2 (``cloudfs-vfs``) the calls are CloudFS's table functions and DuckDB's
``glob``.  On L0 (``local``) the globs are the same SQL and the others are their
``os`` equivalents, the local baseline.  Only patterns the current code
supports are used (a last-segment ``*`` and ``**``); the patterns of #49 are a
known limitation.

The listing is checked against the manifest (its ``files`` and
``directories``, so empty folders count): every entry once, none missing, none
extra.  A duplicate or a divergence fails the sample, and the logical result
(entry count and a checksum of the sorted entries) must agree between paths.

Per sample: ``entries``, ``files``, ``files_per_second`` (files over the time
of the listing itself), and ``depth`` (the most path segments below the folder,
1 for its direct children).  On L2 the runner adds ``http_requests``,
``http_requests_per_row`` (requests per entry discovered) and
``bytes_received``; the agent's memory comes from the resource sampler.  Run
one folder per run (``params.dir``) to separate results by depth and size.
"""

import collections
import dataclasses
import hashlib
import os
import time

from benchmarks.datasets import manifest
from benchmarks.paths import quote
from benchmarks.runner.workload import Correctness, Output, QueryResult, Workload, register

# Entries per page of the agent's /v1/list (agent/main.go).
AGENT_PAGE_SIZE = 1000
DEFAULT_DIR = "small"


@dataclasses.dataclass(frozen=True)
class Entry:
    """One listed item: ``type`` is ``file``, ``directory`` or ``du`` (a du row)."""

    type: str
    rel: str  # dataset-relative, "/"-separated, no trailing slash
    size: int = None
    count: int = None

    def line(self):
        return f"{self.type}\t{self.rel}\t{self.size}\t{self.count}"


def result_of(entries, ttfr_ns=None):
    """The logical result of a listing: its entry count and a checksum of its sorted entries."""
    digest = hashlib.sha256("\n".join(sorted(e.line() for e in entries)).encode("utf-8")).hexdigest()
    return QueryResult(rows=len(entries), checksum=digest, time_to_first_row_ns=ttfr_ns)


def depth_of(entries, target):
    """The most path segments of an entry below ``target`` (1 for its direct children; 0 when empty)."""
    cut = len(target) + 1
    return max((len(e.rel[cut:].split("/")) for e in entries if e.rel != target), default=0)


def expected_entries(wid, m, target):
    """What workload ``wid`` must list for folder ``target`` of manifest ``m``, sorted."""
    prefix = target + "/"
    sizes = {f["path"]: f["size"] for f in m["files"]}
    files_below = {p: s for p, s in sizes.items() if p.startswith(prefix)}
    dirs_below = {d for d in m["directories"] if d.startswith(prefix)}

    def direct(p):
        return "/" not in p[len(prefix) :]

    if wid in ("w1-stat", "w1-glob"):
        out = [Entry("file", p, s if wid == "w1-stat" else None) for p, s in files_below.items() if direct(p)]
    elif wid == "w1-glob-recursive":
        out = [Entry("file", p) for p in files_below]
    elif wid == "w1-ls":
        out = [Entry("file", p, s) for p, s in files_below.items() if direct(p)]
        out += [Entry("directory", d) for d in dirs_below if direct(d)]
    elif wid == "w1-ls-recursive":
        out = [Entry("file", p, s) for p, s in files_below.items()] + [Entry("directory", d) for d in dirs_below]
    elif wid == "w1-du":
        out = []
        for d in [target, *dirs_below]:
            inside = [s for p, s in files_below.items() if p.startswith(d + "/")]
            out.append(Entry("du", d, sum(inside), len(inside)))
    else:
        raise ValueError(f"unknown W1 workload {wid!r}")
    return sorted(out, key=lambda e: (e.rel, e.type))


# ---------------------------------------------------------------------------
# Listing on a path
# ---------------------------------------------------------------------------


def _rel(path, text):
    """A path's listing result as a dataset-relative path."""
    if path.level == "L0":
        return os.path.relpath(text, path.root).replace(os.sep, "/")
    base = path.location("")
    if not text.startswith(base):
        raise RuntimeError(f"listed {text!r}, which is not below {base!r}")
    return text[len(base) :].rstrip("/")


def _sql(path, sql, convert):
    """Run sql on the path's connection: (entries, time to first row)."""
    start = time.perf_counter_ns()
    cursor = path.con.execute(sql)
    first = cursor.fetchmany(1)
    ttfr = time.perf_counter_ns() - start
    return [convert(row) for row in first + cursor.fetchall()], ttfr


def _local_walk(root):
    """(files with sizes, folders) below root, recursively."""
    found, dirs = [], []
    for dirpath, dirnames, filenames in os.walk(root):
        dirs += [os.path.join(dirpath, d) for d in dirnames]
        found += [(os.path.join(dirpath, f), os.path.getsize(os.path.join(dirpath, f))) for f in filenames]
    return found, dirs


class _Namespace(Workload):
    uses_access_paths = True

    def setup(self, ctx):
        m = manifest.load(ctx.dataset)
        target = str(ctx.params.get("dir", self.default_dir(m))).strip("/")
        if target not in m["directories"]:
            raise ValueError(f"{self.id}: params.dir {target!r} is not a folder of the dataset's manifest")
        ctx.state["target"] = target
        ctx.state["expected"] = expected_entries(self.id, m, target)

    recursive = False

    def default_dir(self, m):
        """``small`` for the recursive workloads; for the others, the folder with the most files directly in it."""
        if self.recursive:
            return DEFAULT_DIR
        direct = collections.Counter(f["path"].rsplit("/", 1)[0] for f in m["files"] if "/" in f["path"])
        return max(direct.items(), key=lambda kv: (kv[1], kv[0]))[0] if direct else DEFAULT_DIR

    def list(self, ctx, path, target):
        """(entries, time to first row or None) for folder ``target`` on access path ``path``."""
        raise NotImplementedError

    def run_sample(self, ctx):
        target = ctx.state["target"]
        start = time.perf_counter_ns()
        entries, ttfr = self.list(ctx, ctx.path, target)
        elapsed = (time.perf_counter_ns() - start) / 1e9
        ctx.state["listed"] = entries
        files = sum(e.count if e.type == "du" and e.rel == target else e.type == "file" for e in entries)
        metrics = {"entries": len(entries), "files": files, "depth": depth_of(entries, target)}
        if elapsed > 0:
            metrics["files_per_second"] = files / elapsed
        return Output(result_of(entries, ttfr), metrics)

    def verify(self, ctx, output):
        listed = ctx.state.get("listed", [])
        counts = collections.Counter(e.line() for e in listed)
        expected = {e.line() for e in ctx.state["expected"]}
        problems = []
        dups = sorted(line.split("\t")[1] for line, n in counts.items() if n > 1)
        if dups:
            problems.append(f"{len(dups)} duplicate entries (first: {dups[0]})")
        missing = sorted(line.split("\t")[1] for line in expected - counts.keys())
        if missing:
            problems.append(f"{len(missing)} entries missing (first: {missing[0]})")
        extra = sorted(line.split("\t")[1] for line in counts.keys() - expected)
        if extra:
            problems.append(f"{len(extra)} entries not in the manifest (first: {extra[0]})")
        if problems:
            return Correctness(False, f"{self.id} of {ctx.state['target']}: " + "; ".join(problems))
        return Correctness(True)


@register
class Stat(_Namespace):
    id = "w1-stat"

    def list(self, ctx, path, target):
        # The names come from the manifest: W1-stat measures one stat per file.
        out = []
        for rel in (e.rel for e in ctx.state["expected"]):
            if path.level == "L0":
                st = os.stat(path.location(rel))
                out.append(Entry("file" if os.path.isfile(path.location(rel)) else "directory", rel, st.st_size))
            else:
                row = path.con.execute(f"SELECT type, size FROM stat({quote(path.location(rel))})").fetchone()
                out.append(Entry(row[0], rel, row[1]))
        return out, None


@register
class Ls(_Namespace):
    id = "w1-ls"

    def list(self, ctx, path, target):
        loc = path.location(target)
        if path.level == "L0":
            out = []
            with os.scandir(loc) as it:
                for e in it:
                    rel = _rel(path, e.path)
                    out.append(Entry("directory", rel) if e.is_dir() else Entry("file", rel, e.stat().st_size))
            return out, None
        return _sql(
            path,
            f"SELECT url, type, size FROM ls({quote(loc)})",
            lambda r: Entry(r[1], _rel(path, r[0]), r[2]),
        )


@register
class LsRecursive(_Namespace):
    id = "w1-ls-recursive"
    recursive = True

    def list(self, ctx, path, target):
        loc = path.location(target)
        if path.level == "L0":
            found, dirs = _local_walk(loc)
            return [Entry("file", _rel(path, p), s) for p, s in found] + [
                Entry("directory", _rel(path, d)) for d in dirs
            ], None
        return _sql(
            path,
            f"SELECT url, type, size FROM ls({quote(loc)}, recursive := true)",
            lambda r: Entry(r[1], _rel(path, r[0]), r[2]),
        )


@register
class Du(_Namespace):
    id = "w1-du"
    recursive = True

    def list(self, ctx, path, target):
        loc = path.location(target)
        if path.level == "L0":
            found, dirs = _local_walk(loc)
            out = []
            for d in [loc, *dirs]:
                inside = [s for p, s in found if p.startswith(d + os.sep)]
                out.append(Entry("du", _rel(path, d), sum(inside), len(inside)))
            return out, None
        return _sql(
            path,
            f"SELECT directory, total_size, file_count FROM du({quote(loc)})",
            lambda r: Entry("du", _rel(path, r[0]), int(r[1]), int(r[2])),
        )


class _Glob(_Namespace):
    pattern = None

    def list(self, ctx, path, target):
        loc = path.location(f"{target}/{self.pattern}")
        return _sql(path, f"SELECT file FROM glob({quote(loc)})", lambda r: Entry("file", _rel(path, r[0])))


@register
class Glob(_Glob):
    id = "w1-glob"
    pattern = "*"


@register
class GlobRecursive(_Glob):
    id = "w1-glob-recursive"
    recursive = True
    pattern = "**"
