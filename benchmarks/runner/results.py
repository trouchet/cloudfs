"""Result files of a run, provenance, and the gate the aggregator must pass through.

A run writes ``<results-dir>/<run-id>/``:

``run.json``
    One document (``kind: "run"``): what ran, with which versions, and its
    ``status``.  It is written with ``status: "running"`` before the first
    iteration and rewritten when the run ends, so a run whose process was
    killed stays ``running`` and is never mistaken for a finished one.
``samples.jsonl``
    One document per line (``kind: "sample"``), one per measured iteration,
    appended as each iteration ends.  Warm-up iterations are not written.

Both follow ``benchmarks/schema/result-<SCHEMA_VERSION>.json``; runs written
with an earlier supported version are still read.  Only runs whose status is
``valid`` may be aggregated: ``load_for_aggregation`` is the single entry
point for that and refuses anything else.
"""

import datetime
import json
import os
import re
import secrets
import subprocess

from benchmarks.datasets import manifest
from benchmarks.runner import BENCHMARK_VERSION, schema

RUN_FILE = "run.json"
SAMPLES_FILE = "samples.jsonl"
# One line per operation of a W5 load run (BENCH-009A); absent otherwise.
OPS_FILE = "ops.jsonl"
SCHEMA_VERSION = schema.SCHEMA_VERSION

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

__all__ = ["BENCHMARK_VERSION", "SCHEMA_VERSION", "InvalidRunError", "load_for_aggregation", "load_run"]


def now():
    """The current UTC time as stored in results (ISO 8601, microseconds, ``Z``)."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_run_id():
    """A sortable, unique run ID: UTC start second plus 48 random bits."""
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{secrets.token_hex(6)}"


# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------


def _git(path, *args):
    return subprocess.run(
        ["git", *args], cwd=path, capture_output=True, text=True, check=True, timeout=10
    ).stdout.strip()


def git_commit(path=REPO_ROOT):
    """``(HEAD SHA, has uncommitted changes)`` of the checkout at path, or ``(None, None)``."""
    try:
        if os.path.realpath(_git(path, "rev-parse", "--show-toplevel")) != os.path.realpath(path):
            return None, None  # path is not the root of a checkout, only inside some other one
        sha = _git(path, "rev-parse", "HEAD")
        dirty = _git(path, "status", "--porcelain", "--untracked-files=no") != ""
    except (OSError, subprocess.SubprocessError):
        return None, None
    return sha, dirty


def cloudfs_version(path=REPO_ROOT):
    """The extension version declared in ``description.yml``, or None."""
    try:
        with open(os.path.join(path, "description.yml"), encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None
    m = re.search(r"^\s+version:\s*(\S+)\s*$", text, re.MULTILINE)
    return m.group(1) if m else None


def provenance():
    """What a run records about the code it measured and the tools around it."""
    sha, dirty = git_commit()
    env = manifest.environment()
    return {
        "cloudfs_commit_sha": sha,
        "cloudfs_worktree_dirty": dirty,
        "versions": {
            "python": env["python"],
            "duckdb": env["duckdb"],
            "cloudfs": cloudfs_version(),
            "platform": env["platform"],
        },
    }


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


class RunWriter:
    """Owns one run directory, created exclusively under ``results_dir``."""

    def __init__(self, results_dir):
        os.makedirs(results_dir, exist_ok=True)
        while True:
            self.run_id = new_run_id()
            self.dir = os.path.join(results_dir, self.run_id)
            try:
                os.mkdir(self.dir)  # fails rather than reuse a directory
                break
            except FileExistsError:
                continue
        self._samples = open(os.path.join(self.dir, SAMPLES_FILE), "w", encoding="utf-8", newline="\n")

    def write_run(self, run):
        """Replace run.json atomically, so a reader never sees half a document."""
        path = os.path.join(self.dir, RUN_FILE)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(run, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)

    def append_sample(self, sample):
        self._samples.write(json.dumps(sample, sort_keys=True) + "\n")
        self._samples.flush()

    def close(self):
        self._samples.close()


# ---------------------------------------------------------------------------
# Reading and the aggregation gate
# ---------------------------------------------------------------------------


class InvalidRunError(Exception):
    """A run that must not be aggregated.  ``problems`` lists every reason."""

    def __init__(self, run_dir, problems):
        self.run_dir = run_dir
        self.problems = list(problems)
        super().__init__(f"{run_dir} cannot be aggregated:\n" + "\n".join(f"  - {p}" for p in self.problems))


def load_run(run_dir):
    """``(run, samples)`` as stored, without any check."""
    with open(os.path.join(run_dir, RUN_FILE), encoding="utf-8") as f:
        run = json.load(f)
    samples = []
    with open(os.path.join(run_dir, SAMPLES_FILE), encoding="utf-8") as f:
        for line in f:
            if line.strip():
                samples.append(json.loads(line))
    return run, samples


def load_ops(run_dir):
    """The operations of a load run (``ops.jsonl``), as stored; [] when there is none."""
    ops = []
    try:
        f = open(os.path.join(run_dir, OPS_FILE), encoding="utf-8")
    except FileNotFoundError:
        return ops
    with f:
        for line in f:
            if line.strip():
                ops.append(json.loads(line))
    return ops


def _ops_problems(run_dir, run, samples):
    """What is wrong with ops.jsonl of a load run: schema, ownership, and counts per sample."""
    try:
        ops = load_ops(run_dir)
    except (OSError, ValueError) as e:
        return [f"{OPS_FILE} unreadable: {e}"]
    problems = []
    counts = {}
    for n, op in enumerate(ops):
        problems += [f"{OPS_FILE} line {n + 1} {e}" for e in schema.result_errors(op, "op")]
        if op.get("run_id") != run.get("run_id"):
            problems.append(f"{OPS_FILE} line {n + 1}: run_id {op.get('run_id')!r} is not this run's")
        counts[op.get("sample")] = counts.get(op.get("sample"), 0) + 1
    for sample in samples:
        expected = (sample.get("load") or {}).get("ops")
        if counts.get(sample.get("index"), 0) != expected:
            problems.append(
                f"sample {sample.get('index')} counts {expected} operations, {OPS_FILE} has "
                f"{counts.get(sample.get('index'), 0)}"
            )
    return problems


def load_for_aggregation(run_dir):
    """``(run, samples)`` of a run that may be aggregated; raise InvalidRunError otherwise.

    Accepted only when run.json says ``valid``, everything validates against
    the result schema of the supported version, every sample belongs to the
    run and passed its integrity check, and no sample is missing.  The
    aggregator (BENCH-012A) must read runs through this function only.
    """
    try:
        run, samples = load_run(run_dir)
    except (OSError, ValueError) as e:
        raise InvalidRunError(run_dir, [f"unreadable: {e}"]) from e

    problems = []
    if run.get("schema_version") not in schema.SUPPORTED_VERSIONS:
        raise InvalidRunError(
            run_dir,
            [
                f"schema_version {run.get('schema_version')!r} is not supported "
                f"(supported: {', '.join(schema.SUPPORTED_VERSIONS)})"
            ],
        )
    problems += [f"run.json {e}" for e in schema.result_errors(run, "run")]
    status = run.get("status")
    if status == "running":
        problems.append("status is 'running': the run never finished (killed or still in progress)")
    elif status != "valid":
        problems.append(f"status is {status!r}: " + "; ".join(run.get("invalid_reasons") or ["no reason recorded"]))
    for n, sample in enumerate(samples):
        problems += [f"samples.jsonl line {n + 1} {e}" for e in schema.result_errors(sample, "sample")]
        if sample.get("run_id") != run.get("run_id"):
            problems.append(f"samples.jsonl line {n + 1}: run_id {sample.get('run_id')!r} is not this run's")
        if not sample.get("correctness", {}).get("passed", False):
            problems.append(f"sample {sample.get('index')} failed its integrity check")
    if [s.get("index") for s in samples] != list(range(len(samples))):
        problems.append("samples are not numbered 0..n-1 in order")
    if len(samples) != run.get("samples_planned") or len(samples) != run.get("samples_recorded"):
        problems.append(
            f"{len(samples)} samples in samples.jsonl, run.json planned {run.get('samples_planned')} "
            f"and recorded {run.get('samples_recorded')}"
        )
    if run.get("load") is not None:
        problems += _ops_problems(run_dir, run, samples)
    if problems:
        raise InvalidRunError(run_dir, problems)
    return run, samples
