"""Aggregation of a run's samples into ``summary.json`` (BENCH-012A, RFC-BENCH-001 §7.2 and §12).

``python -m benchmarks summarize results/<run-id>`` writes
``results/<run-id>/summary.json``.

Every run gets a summary, but only a run classified ``valid`` is aggregated.
The classification is:

``valid``
    The run finished, ``run.json`` says ``valid`` and it passes
    ``results.load_for_aggregation`` (schema, every sample present and passed
    its integrity check).
``invalid``
    An integrity check failed, or the result files are unreadable or do not
    validate.  This wins over the other two: data that failed its check is
    never trusted, whatever happened afterwards.
``failed``
    The workload raised, the run was interrupted, or it never finished (still
    ``running``, i.e. the process was killed).
``blocked``
    A guardrail stopped the run.  Guardrails (BENCH-009A) record a reason
    starting with ``blocked:``.

Statistics are computed over the samples of a valid run only, each with the
number of values it was computed from (``n``):

- ``median`` and ``mad`` (median absolute deviation from the median, not
  scaled to a normal distribution);
- ``p50`` always, ``p95`` only when ``n >= 30`` and ``p99`` only when
  ``n >= 100``; an omitted percentile is ``null`` and ``omitted`` says why.
  Percentiles interpolate linearly between the closest ranks (the method of
  ``numpy.percentile`` and Excel's ``PERCENTILE.INC``);
- ``mean``, ``min`` and ``max``, for reference.

``duration_ns`` describes the timed ``run_sample`` calls; ``metrics`` describes
each numeric metric the workload recorded, over the samples that have it.
``throughput`` divides the iteration count and each metric's total by the sum of
the sample durations (time spent in ``verify`` and warm-up is excluded).

A W5 load run (BENCH-009A) is summarised per level and path in ``load``
(``benchmarks/load/summary.py``), for a valid run and for one a guardrail
blocked; its top-level statistics are null.

A run on access paths (BENCH-005A) is aggregated per path, in ``by_path``:
L0 and L2 samples are never mixed into one statistic, so the top-level
``duration_ns`` and ``throughput`` are then ``null`` and ``metrics`` empty.
"""

import json
import os
import statistics

from benchmarks.runner import results, schema

SUMMARY_FILE = "summary.json"
SUMMARY_SCHEMA_VERSION = "1.2"
SUMMARY_SCHEMA_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "schema", f"summary-{SUMMARY_SCHEMA_VERSION}.json"
)

CLASSIFICATIONS = ("valid", "invalid", "failed", "blocked")

# RFC §7.2: no tail percentile without enough samples to estimate it.
MIN_SAMPLES = {"p95": 30, "p99": 100}


def load_summary_schema():
    with open(SUMMARY_SCHEMA_PATH, encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


def percentile(values, p):
    """The p-th percentile (0-100) of values, interpolating linearly between the closest ranks."""
    if not values:
        raise ValueError("percentile of no values")
    ordered = sorted(values)
    h = (len(ordered) - 1) * p / 100
    lo = int(h)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (h - lo) * (ordered[hi] - ordered[lo])


def describe(values):
    """Statistics of a non-empty list of numbers; see the module docstring."""
    if not values:
        raise ValueError("no values to describe")
    n = len(values)
    median = statistics.median(values)
    stats = {
        "n": n,
        "mean": statistics.fmean(values),
        "median": median,
        "mad": statistics.median([abs(v - median) for v in values]),
        "min": min(values),
        "max": max(values),
        "p50": percentile(values, 50),
        "p95": None,
        "p99": None,
        "omitted": {},
    }
    for name, minimum in MIN_SAMPLES.items():
        if n >= minimum:
            stats[name] = percentile(values, int(name[1:]))
        else:
            stats["omitted"][name] = f"needs at least {minimum} samples, have {n}"
    return stats


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def _is_integrity(reason):
    return "failed its integrity check" in reason


def classify(run, gate_problems):
    """``(classification, reasons)`` of a run, given the problems found by the aggregation gate."""
    status = run.get("status")
    reasons = list(run.get("invalid_reasons") or [])
    if status == "running":
        return "failed", ["status is 'running': the run never finished (killed or still in progress)"]
    if status == "valid":
        return ("invalid", gate_problems) if gate_problems else ("valid", [])
    if any(_is_integrity(r) for r in reasons):
        return "invalid", reasons
    if any(r.startswith("blocked:") for r in reasons):
        return "blocked", reasons
    if reasons:
        return "failed", reasons
    return "invalid", gate_problems or [f"status is {status!r} with no reason recorded"]


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


def _sample_counts(run, samples):
    passed = sum(1 for s in samples if s.get("correctness", {}).get("passed") is True)
    recorded = len(samples)
    return {
        "planned": run.get("samples_planned"),
        "recorded": recorded,
        "passed": passed,
        "failed": recorded - passed,
        "error_rate": (recorded - passed) / recorded if recorded else None,
    }


def _aggregate(samples):
    durations = [s["duration_ns"] for s in samples]
    by_metric = {}
    for s in samples:
        for name, value in s["metrics"].items():
            by_metric.setdefault(name, []).append(value)
    total_s = sum(durations) / 1e9
    throughput = {
        "iterations_per_s": len(durations) / total_s if total_s > 0 else None,
        "metrics_per_s": {name: (sum(v) / total_s if total_s > 0 else None) for name, v in sorted(by_metric.items())},
    }
    return describe(durations), {name: describe(v) for name, v in sorted(by_metric.items())}, throughput


def summarize(run_dir):
    """The summary document of the run in run_dir (not written; see ``write_summary``)."""
    try:
        run, samples = results.load_run(run_dir)
    except (OSError, ValueError) as e:
        run, samples, unreadable = {}, [], f"unreadable: {e}"
    else:
        unreadable = None

    gate_problems = []
    if unreadable:
        classification, reasons = "invalid", [unreadable]
    else:
        try:
            results.load_for_aggregation(run_dir)
        except results.InvalidRunError as e:
            gate_problems = e.problems
        classification, reasons = classify(run, gate_problems)

    summary = {
        "schema_version": SUMMARY_SCHEMA_VERSION,
        "kind": "summary",
        "run_id": run.get("run_id"),
        "workload_id": run.get("workload_id"),
        "scenario": run.get("scenario"),
        "profile": run.get("profile"),
        "generated_at": results.now(),
        "classification": classification,
        "reasons": reasons,
        "aggregated": classification == "valid",
        "samples": _sample_counts(run, samples),
        "duration_ns": None,
        "metrics": {},
        "throughput": None,
        "by_path": None,
        "load": None,
    }
    if run.get("load") is not None:
        # W5 (BENCH-009A): one entry per level, never mixed into one statistic.
        # A blocked run keeps the levels it ran, so the curve up to the
        # guardrail stays visible; it is still not aggregated.
        if classification in ("valid", "blocked"):
            from benchmarks.load import summary as load_summary

            summary["load"] = load_summary.summarize(run, samples, results.load_ops(run_dir), describe)
    elif summary["aggregated"]:
        if any("path" in s for s in samples):
            by_path = {}
            for s in samples:
                by_path.setdefault(s.get("path"), []).append(s)
            summary["by_path"] = {}
            for path_id, group in by_path.items():
                duration, metrics, throughput = _aggregate(group)
                summary["by_path"][path_id] = {"duration_ns": duration, "metrics": metrics, "throughput": throughput}
        else:
            summary["duration_ns"], summary["metrics"], summary["throughput"] = _aggregate(samples)
    return summary


def write_summary(run_dir):
    """Write ``summary.json`` in run_dir (atomically) and return its path."""
    summary = summarize(run_dir)
    path = os.path.join(run_dir, SUMMARY_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(summary, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)
    return path
