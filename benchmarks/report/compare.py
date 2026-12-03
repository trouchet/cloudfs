"""Comparison of two runs (BENCH-012B, RFC-BENCH-001 §12 and §13).

Two runs are compared only when they measured the same thing in the same
conditions.  ``equivalence`` lists every reason they did not; an empty list
means they may be compared.  It checks:

- both runs are classified ``valid`` (only aggregated runs have statistics);
- the configuration: workload, access paths, cache state, threads,
  concurrency and workload parameters;
- the DuckDB version;
- the dataset: the SHA-256 of the ``manifest.json`` each sample read;
- the topology (``none``, ``vfs-local`` or ``vfs-remote``);
- the environment: operating system, architecture, CPU model and logical
  cores, memory and the filesystem of the data directory.  The kernel release
  and the network round-trip time are reported but not compared: they change
  with every hosted runner image and are part of what a run measures.

``differences`` puts the statistics of two equivalent runs side by side as
median ± MAD (§13).  It gives the difference of the medians and whether it is
within the spread (``|difference| <= MAD of one + MAD of the other``), never a
verdict: one run per side cannot show a regression.
"""

import json
import os

from benchmarks.report import aggregate
from benchmarks.runner import results

ENVIRONMENT_FILE = "environment.json"
RESOURCES_FILE = "resources.json"
FAULTS_FILE = "faults.json"

CONFIGURATION_KEYS = ("workload_id", "paths", "cache_state", "threads", "concurrency", "params")
ENVIRONMENT_KEYS = ("os", "arch", "cpu.model", "cpu.logical_cores", "memory_bytes", "data_filesystem")


class RunData:
    """Everything the report reads from one run directory; a missing or unreadable file is None."""

    def __init__(self, run_dir):
        self.problems = []
        try:
            self.run, self.samples = results.load_run(run_dir)
        except (OSError, ValueError) as e:
            self.run, self.samples = {}, []
            self.problems.append(f"unreadable: {e}")
        self.environment = self._optional(run_dir, ENVIRONMENT_FILE)
        self.resources = self._optional(run_dir, RESOURCES_FILE)
        self.faults = self._optional(run_dir, FAULTS_FILE)
        summary = self._optional(run_dir, aggregate.SUMMARY_FILE)
        if summary is None or summary.get("run_id") != self.run.get("run_id"):
            # Not summarized yet (or a summary of another run): aggregate the raw results the same way.
            summary = aggregate.summarize(run_dir)
        self.summary = summary

    def _optional(self, run_dir, name):
        try:
            with open(os.path.join(run_dir, name), encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            self.problems.append(f"{name} unreadable: {e}")
            return None

    @property
    def run_id(self):
        return self.run.get("run_id") or self.summary.get("run_id")

    @property
    def classification(self):
        return self.summary.get("classification")

    @property
    def paths(self):
        """Paths in the order the run declared them, then any other path a sample has."""
        declared = list(self.run.get("paths") or [])
        extra = sorted({s["path"] for s in self.samples if s.get("path") and s["path"] not in declared})
        return declared + extra

    @property
    def manifest_sha256(self):
        """The sorted SHA-256 of the dataset manifests the samples read (empty without a dataset)."""
        return sorted({s["dataset_manifest_sha256"] for s in self.samples if s.get("dataset_manifest_sha256")})

    def groups(self):
        """``[(path or None, {"duration_ns", "metrics", "throughput"})]`` of an aggregated run, in path order."""
        if not self.summary.get("aggregated"):
            return []
        by_path = self.summary.get("by_path")
        if by_path:
            order = self.paths + sorted(p for p in by_path if p not in self.paths)
            return [(p, by_path[p]) for p in order if p in by_path]
        return [(None, {k: self.summary.get(k) for k in ("duration_ns", "metrics", "throughput")})]


def load(run_dir):
    return RunData(run_dir)


def lookup(doc, dotted):
    for part in dotted.split("."):
        if not isinstance(doc, dict):
            return None
        doc = doc.get(part)
    return doc


def _show(value):
    return json.dumps(value, sort_keys=True)


def equivalence(current, baseline):
    """Every reason current and baseline (``RunData``) may not be compared; empty when they may."""
    problems = []
    for label, data in (("this run", current), ("baseline", baseline)):
        if data.classification != "valid":
            problems.append(f"{label} {data.run_id} is not valid ({data.classification}): it has no statistics")

    def differs(what, a, b):
        if a != b:
            problems.append(f"{what} differs: {_show(a)} (this run) vs {_show(b)} (baseline)")

    for key in CONFIGURATION_KEYS:
        differs(f"configuration {key}", current.run.get(key), baseline.run.get(key))
    differs("DuckDB version", lookup(current.run, "versions.duckdb"), lookup(baseline.run, "versions.duckdb"))
    differs("dataset (manifest SHA-256)", current.manifest_sha256, baseline.manifest_sha256)
    differs("topology", current.run.get("topology"), baseline.run.get("topology"))
    for label, data in (("this run", current), ("baseline", baseline)):
        if data.environment is None:
            problems.append(f"environment of {label} {data.run_id} unknown: no {ENVIRONMENT_FILE}")
    if current.environment is not None and baseline.environment is not None:
        for key in ENVIRONMENT_KEYS:
            differs(f"environment {key}", lookup(current.environment, key), lookup(baseline.environment, key))
    return problems


def _pairs(group):
    """``{metric: stats}`` of a group, with the sample duration as ``duration_ms``."""
    out = {}
    duration = group.get("duration_ns")
    if duration:
        out["duration_ms"] = {k: duration[k] / 1e6 for k in ("median", "mad")}
    for name, stats in sorted((group.get("metrics") or {}).items()):
        if name == "duration_ms":
            continue  # the same as duration_ns, which comes first
        out[name] = stats
    return out


def differences(current, baseline):
    """Rows ``(path, metric, baseline stats, current stats, difference, relative, within_spread)``.

    Only paths and metrics present in both runs are compared.  ``relative`` is
    the difference over the baseline median, or None when that median is 0.
    """
    rows = []
    base_groups = dict(baseline.groups())
    for path, group in current.groups():
        if path not in base_groups:
            continue
        mine, theirs = _pairs(group), _pairs(base_groups[path])
        for name, stats in mine.items():
            if name not in theirs:
                continue
            base = theirs[name]
            diff = stats["median"] - base["median"]
            relative = diff / base["median"] if base["median"] else None
            within = abs(diff) <= stats["mad"] + base["mad"]
            rows.append((path, name, base, stats, diff, relative, within))
    return rows
