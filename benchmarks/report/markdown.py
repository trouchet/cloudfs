"""``report.md``: the Markdown report of a run (BENCH-012B, RFC-BENCH-001 §12 and §13).

``python -m benchmarks report results/<run-id> [--baseline results/<other>]``
writes ``results/<run-id>/report.md`` with the ten sections of §12, in order:

1. Environment, 2. Baselines, 3. Latency, 4. Throughput, 5. Requests and
bytes, 6. Retries and throttling, 7. Resources, 8. Integrity,
9. Limitations, 10. Comparison with previous runs.

A section without data says "Not executed in this run" and why.  The report
is a pure function of the result files (``run.json``, ``samples.jsonl``,
``environment.json``, ``resources.json``, ``faults.json`` and ``summary.json``,
which is computed the same way when it has not been written yet): it holds no
time of its own and no path of the results directory, so the same results
always give the same bytes.

Statistics come from the summary (``by_path`` for a run on access paths);
the HTTP counters of sections 5 and 6 are summed over the ``http_metrics`` of
each sample.  Numbers are median ± MAD; a comparison (``compare.py``) is made
only between equivalent runs and never declares a regression.
"""

import json
import os
import statistics

from benchmarks.report import compare

REPORT_FILE = "report.md"

SECTIONS = (
    "Environment",
    "Baselines",
    "Latency",
    "Throughput",
    "Requests and bytes",
    "Retries and throttling",
    "Resources",
    "Integrity",
    "Limitations",
    "Comparison with previous runs",
)

NOT_EXECUTED = "Not executed in this run"

LIMITATIONS = (
    "These results describe this run only: this machine, this network, this dataset and these versions. "
    "They are not official quotas of any cloud provider and not a universal capacity of CloudFS. "
    "The VFS agent stands in for a provider and has none of a provider's limits, throttling or latency; "
    "numbers from another environment are not comparable. "
    "Shared CI runners are noisy, so no number here is a pass or fail criterion."
)

SINGLE_RUN_NOTE = (
    "Each side is a single run: a difference, even one outside the spread, is not evidence of a regression "
    "or an improvement. Repeat both runs in the same environment before drawing a conclusion (RFC §13)."
)

# Counters of cloudfs_metrics_snapshot(), in the order shown.
REQUEST_COUNTERS = (
    "http_requests_total",
    "http_attempts_total",
    "http_status_total",
    "new_connections_total",
    "connection_time_us_total",
    "time_to_first_byte_us_total",
    "request_duration_us_total",
    "request_bytes_sent",
    "response_bytes_received",
    "range_requests_total",
    "range_bytes_requested",
    "range_bytes_received",
)
RETRY_COUNTERS = (
    "http_retries_total",
    "http_retries_after_status_total",
    "http_retries_after_transport_total",
    "http_429_total",
    "http_503_total",
    "http_5xx_total",
    "http_transport_errors_total",
    "retry_after_received_total",
    "retry_after_wait_ms_total",
    "backoff_wait_ms_total",
    "retry_stopped_elapsed_total",
    "retry_stopped_not_idempotent_total",
    "retry_stopped_wait_too_long_total",
)
HTTP_METRIC_PREFIXES = ("http_", "bytes_", "range_", "transfer_")

RUN_KEYS = (
    "run_id",
    "status",
    "benchmark_version",
    "cloudfs_commit_sha",
    "cloudfs_worktree_dirty",
    "versions",
    "scenario",
    "profile",
    "workload_id",
    "topology",
    "paths",
    "concurrency",
    "threads",
    "cache_state",
    "warmup_iterations",
    "samples_planned",
    "samples_recorded",
    "params",
    "config_source",
    "started_at",
    "finished_at",
)


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def number(v):
    """A number as the report prints it: integers exactly, other values with 6 significant digits."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v.is_integer() and abs(v) < 1e15:
            return str(int(v))
        if abs(v) >= 1e6:
            return f"{v:.0f}"
        return f"{v:.6g}"
    raise TypeError(f"not a number: {v!r}")


def cell(value):
    """A value as one Markdown table cell."""
    if value is None:
        return "null"
    if isinstance(value, (bool, int, float)):
        return number(value)
    if isinstance(value, str):
        return value.replace("|", "\\|").replace("\n", " ")
    if isinstance(value, list):
        return ", ".join(cell(v) for v in value) if value else "[]"
    return cell(json.dumps(value, sort_keys=True))


def flatten(doc, prefix=""):
    """``[(dotted key, leaf value)]`` of a JSON document, keys sorted; an empty object is a leaf."""
    if isinstance(doc, dict) and doc:
        out = []
        for key in sorted(doc):
            out += flatten(doc[key], f"{prefix}{key}.")
        return out
    return [(prefix[:-1], doc)]


def table(header, rows):
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join(" --- " for _ in header) + "|"]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines)


def spread(stats, scale=1.0):
    """``median ± MAD`` of a statistics object."""
    return f"{number(stats['median'] / scale)} ± {number(stats['mad'] / scale)}"


def label(path):
    return f"`{path}`" if path else "all samples"


def not_executed(why):
    return f"{NOT_EXECUTED}: {why}."


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------


def _not_aggregated(data):
    return (
        f"Statistics not aggregated: the run is `{data.classification}`; see Integrity. "
        "Only valid runs are aggregated (BENCH-012A)."
    )


def _environment(data):
    rows = [(f"`{k}`", cell(v)) for key in RUN_KEYS if key in data.run for k, v in flatten(data.run[key], f"{key}.")]
    sha = data.manifest_sha256
    rows.append(("`dataset_manifest_sha256`", cell(sha) if sha else "none (no dataset read)"))
    out = ["Run (`run.json`):", "", table(("Key", "Value"), rows), ""]
    if data.environment is None:
        out.append(f"No `{compare.ENVIRONMENT_FILE}`: the run recorded no environment.")
    else:
        env_rows = [(f"`{k}`", cell(v)) for k, v in flatten(data.environment)]
        out += [f"Environment (`{compare.ENVIRONMENT_FILE}`, RFC §7.1):", "", table(("Key", "Value"), env_rows)]
    return "\n".join(out)


def _baselines(data):
    if not data.summary.get("aggregated"):
        return _not_aggregated(data)
    groups = [(p, g) for p, g in data.groups() if p is not None]
    if not groups:
        return not_executed("the run has no access paths, so there is nothing to compare it with")
    reference_path, reference = next(((p, g) for p, g in groups if p == "local"), groups[0])
    ref_median = reference["duration_ns"]["median"]
    rows = []
    for path, group in groups:
        d = group["duration_ns"]
        ratio = number(d["median"] / ref_median) if ref_median else "n/a"
        rows.append((label(path), str(d["n"]), spread(d, 1e6), ratio))
    return "\n".join(
        [
            "The same workload and dataset through each access path (RFC §4.1). The ratio is each path's median "
            f"duration over the median of `{reference_path}`.",
            "",
            table(("Path", "n", "Duration ms (median ± MAD)", f"Ratio to `{reference_path}`"), rows),
        ]
    )


def _stats_row(path, name, stats, scale=1.0):
    def opt(key):
        return number(stats[key] / scale) if stats.get(key) is not None else "n/a"

    return (
        label(path),
        f"`{name}`",
        str(stats["n"]),
        spread(stats, scale),
        opt("p95"),
        opt("p99"),
        opt("min"),
        opt("max"),
    )


STATS_HEADER = ("Path", "Metric", "n", "Median ± MAD", "p95", "p99", "min", "max")


def _kind(name):
    if name.startswith("resources."):
        return "resources"
    if name.startswith("faults."):
        return "faults"
    if name.endswith("_ms"):
        return "latency"
    if name.endswith("_per_second") or name.endswith("_per_s"):
        return "rate"
    if name.startswith(HTTP_METRIC_PREFIXES):
        return "http"
    return "other"


def _metric_rows(data, kind):
    rows = []
    for path, group in data.groups():
        for name, stats in sorted((group.get("metrics") or {}).items()):
            if _kind(name) == kind and name != "duration_ms":
                rows.append(_stats_row(path, name, stats))
    return rows


# W5 load runs (BENCH-009A/B) have one window per level and path instead of
# per-sample statistics: Latency and Throughput read the summary's ``load``.


def _opt(v):
    return number(v) if v is not None else "n/a"


def _load_levels(data, load):
    order = {p: i for i, p in enumerate(data.paths)}
    return sorted(load.get("levels") or [], key=lambda lv: (order.get(lv.get("path"), len(order)), lv.get("level", 0)))


def _level_key(load, lv):
    """The column that names a level: its worker count (closed loop) or target rate (open loop)."""
    return _opt(lv.get("target_rate")) if load.get("mode") == "open" else _opt(lv.get("workers"))


def _level_header(load):
    return "Target rate (ops/s)" if load.get("mode") == "open" else "Workers"


def _load_latency(data, load):
    rows = []
    for lv in _load_levels(data, load):
        lat = lv.get("latency_ms") or {}
        rows.append(
            (
                label(lv.get("path")),
                _level_key(load, lv),
                _opt(lv.get("ops")),
                _opt(lat.get("p50")),
                _opt(lat.get("p95")),
                _opt(lat.get("p99")),
                _opt(lat.get("min")),
                _opt(lat.get("max")),
            )
        )
    return "\n".join(
        [
            "Milliseconds, per load level: the latency of each operation"
            + (" from its scheduled time (open loop)." if load.get("mode") == "open" else " (closed loop).")
            + " p95 needs at least 30 operations and p99 at least 100; below that they are n/a (RFC §7.2).",
            "",
            table(("Path", _level_header(load), "Ops", "p50", "p95", "p99", "min", "max"), rows),
        ]
    )


def _saturation_point(point):
    if not point:
        return "none"
    text = f"{_opt(point.get('ops_per_s'))} ops/s ({_opt(point.get('workers'))} workers"
    if point.get("target_rate") is not None:
        text += f", target {_opt(point['target_rate'])} ops/s"
    text += f", p95 {_opt(point.get('p95_ms'))} ms)"
    if point.get("why"):
        text += ": " + "; ".join(point["why"])
    return cell(text)


def _load_throughput(data, load):
    open_loop = load.get("mode") == "open"
    header = ["Path", _level_header(load)]
    if open_loop:
        header += ["Achieved rate", "Rate respected"]
    header += ["Ops/s", "Speedup", "Marginal ops/s per worker", "Error rate", "Ended by"]
    rows = []
    for lv in _load_levels(data, load):
        row = [label(lv.get("path")), _level_key(load, lv)]
        if open_loop:
            row += [_opt(lv.get("achieved_rate")), _opt(lv.get("rate_respected"))]
        row += [
            _opt(lv.get("ops_per_s")),
            _opt(lv.get("speedup")),
            _opt(lv.get("marginal_ops_per_s_per_worker")),
            _opt(lv.get("error_rate")),
            cell(lv.get("stop_reason") or lv.get("ended_by")),
        ]
        rows.append(tuple(row))
    out = [f"Load levels ({'open' if open_loop else 'closed'} loop):", "", table(header, rows)]
    if load.get("stopped"):
        out += ["", f"The load stopped early: {cell(load['stopped'])}"]
    by_path = (load.get("saturation") or {}).get("by_path") or {}
    if by_path:
        srows = []
        for path in [p for p in data.paths if p in by_path] + sorted(p for p in by_path if p not in data.paths):
            sat = by_path[path]
            srows.append(
                (
                    label(path),
                    _saturation_point(sat.get("sustainable")),
                    _saturation_point(sat.get("saturated_at")),
                    _opt(len(sat.get("not_judged") or [])),
                    _opt(sat.get("slo_p95_ms")),
                )
            )
        out += [
            "",
            "Saturation (BENCH-009B):",
            "",
            table(("Path", "Sustainable", "Saturated at", "Levels not judged", "SLO p95 ms"), srows),
        ]
    if load.get("limitation"):
        out += ["", cell(load["limitation"])]
    return "\n".join(out)


def _latency(data):
    load = data.summary.get("load")
    if load and load.get("levels"):
        return _load_latency(data, load)
    if not data.summary.get("aggregated"):
        return _not_aggregated(data)
    rows = []
    for path, group in data.groups():
        rows.append(_stats_row(path, "duration_ms", group["duration_ns"], 1e6))
    rows += _metric_rows(data, "latency")
    return "\n".join(
        [
            "Milliseconds. `duration_ms` is the timed call of each sample. p95 needs at least 30 samples and "
            "p99 at least 100; below that they are n/a (RFC §7.2).",
            "",
            table(STATS_HEADER, rows),
        ]
    )


def _throughput(data):
    load = data.summary.get("load")
    if load and load.get("levels"):
        return _load_throughput(data, load)
    if not data.summary.get("aggregated"):
        return _not_aggregated(data)
    rows = []
    for path, group in data.groups():
        t = group.get("throughput") or {}
        rows.append((label(path), cell(t.get("iterations_per_s"))))
    out = [
        "Iterations per second over the summed sample durations:",
        "",
        table(("Path", "Iterations/s"), rows),
    ]
    rates = _metric_rows(data, "rate")
    if rates:
        out += ["", "Rates measured in each sample:", "", table(STATS_HEADER, rates)]
    other = _metric_rows(data, "other")
    if other:
        out += ["", "Other workload metrics:", "", table(STATS_HEADER, other)]
    return "\n".join(out)


def _http_counters(data, names):
    """Rows ``(path, counter, total, samples, median, min, max)`` over the samples that have ``http_metrics``."""
    by_path = {}
    for s in data.samples:
        snapshot = (s.get("http_metrics") or {}).get("metrics")
        if snapshot is not None:
            by_path.setdefault(s.get("path"), []).append(snapshot)
    order = [p for p in data.paths if p in by_path] + [p for p in by_path if p not in data.paths]
    rows = []
    for path in order:
        snapshots = by_path[path]
        for name in names:
            values = [m[name] for m in snapshots if name in m]
            if values:
                rows.append(
                    (
                        label(path),
                        f"`{name}`",
                        number(sum(values)),
                        str(len(values)),
                        number(statistics.median(values)),
                        number(min(values)),
                        number(max(values)),
                    )
                )
    return rows


HTTP_HEADER = ("Path", "Counter", "Total", "Samples", "Median per sample", "min", "max")


def _requests(data):
    if not data.summary.get("aggregated"):
        return _not_aggregated(data)
    counters = _http_counters(data, REQUEST_COUNTERS)
    metrics = _metric_rows(data, "http")
    if not counters and not metrics:
        return not_executed("no sample went through CloudFS, so there are no HTTP metrics")
    out = []
    if counters:
        out += [
            "Counters of `cloudfs_metrics_snapshot()`, taken after each sample (`http_metrics`):",
            "",
            table(HTTP_HEADER, counters),
        ]
    if metrics:
        if out:
            out.append("")
        out += ["Per-sample request and byte metrics of the workload:", "", table(STATS_HEADER, metrics)]
    return "\n".join(out)


def _retries(data):
    if not data.summary.get("aggregated"):
        return _not_aggregated(data)
    counters = _http_counters(data, RETRY_COUNTERS)
    faults = data.faults
    if not counters and faults is None:
        return not_executed("no sample went through CloudFS and no fault proxy was used")
    out = []
    if counters:
        out += ["Retries, throttling and errors seen by CloudFS (`http_metrics`):", "", table(HTTP_HEADER, counters)]
    if faults is not None:
        counts = faults.get("counts") or {}
        rows = [(k, cell(counts[k])) for k in sorted(counts)]
        if out:
            out.append("")
        out += [
            f"Fault injection (`{compare.FAULTS_FILE}`): rules file SHA-256 `{cell(faults.get('sha256'))}`, "
            f"seed {cell(faults.get('seed'))}. Results under injected faults measure CloudFS's retry policy, "
            "not the capacity of any server.",
            "",
            table(("Requests", "Count"), rows),
        ]
    return "\n".join(out)


def _resources(data):
    if not data.summary.get("aggregated"):
        return _not_aggregated(data)
    rows = _metric_rows(data, "resources")
    if not rows and data.resources is None:
        return not_executed("no resource readings were recorded")
    out = []
    if rows:
        out += [
            "Per sample: peaks are the highest reading, CPU and I/O cover the sample only.",
            "",
            table(STATS_HEADER, rows),
        ]
    if data.resources is not None:
        sampler = [(f"`{k}`", cell(v)) for k, v in flatten(data.resources) if k not in ("kind", "schema_version")]
        if out:
            out.append("")
        out += [f"Sampler (`{compare.RESOURCES_FILE}`):", "", table(("Key", "Value"), sampler)]
    return "\n".join(out)


def _integrity(data):
    s = data.summary
    counts = s.get("samples") or {}
    out = [f"Classification: **{s.get('classification')}**.", ""]
    reasons = list(data.problems) + list(s.get("reasons") or [])
    if reasons:
        out += ["Reasons:", ""] + [f"- {cell(r)}" for r in reasons] + [""]
    out += [
        table(
            ("Planned", "Recorded", "Passed", "Failed", "Error rate"),
            [tuple(cell(counts.get(k)) for k in ("planned", "recorded", "passed", "failed", "error_rate"))],
        )
    ]
    results = {}
    for sample in data.samples:
        if "result" in sample:
            r = sample["result"]
            results.setdefault(sample.get("path"), set()).add((r.get("rows"), r.get("checksum")))
    if results:
        rows = []
        for path in [p for p in data.paths if p in results] + [p for p in results if p not in data.paths]:
            for rows_count, checksum in sorted(results[path], key=lambda x: json.dumps(x)):
                rows.append((label(path), cell(rows_count), f"`{cell(checksum)}`"))
        out += [
            "",
            "Logical results of the samples (each distinct value once; the paths must agree):",
            "",
            table(("Path", "Rows", "Checksum"), rows),
        ]
    return "\n".join(out)


def _limitations(data):
    out = [LIMITATIONS]
    topology = data.run.get("topology")
    if topology == "vfs-local":
        out.append("The agent ran on the same host as the client (`vfs-local`): the network is loopback.")
    elif topology == "vfs-remote":
        out.append("The agent ran on another host (`vfs-remote`): the network round-trip time is in Environment.")
    return "\n\n".join(out)


def _comparison(data, baseline):
    if baseline is None:
        return not_executed("no baseline run was given (`--baseline results/<run-id>`)")
    problems = compare.equivalence(data, baseline)
    if problems:
        return "\n".join(
            [f"Comparison with `{baseline.run_id}` refused: the runs are not equivalent.", ""]
            + [f"- {cell(p)}" for p in problems]
        )
    rows = []
    for path, name, base, mine, diff, relative, within in compare.differences(data, baseline):
        rows.append(
            (
                label(path),
                f"`{name}`",
                spread(base),
                spread(mine),
                number(diff),
                f"{relative * 100:+.1f}%" if relative is not None else "n/a",
                "within the spread" if within else "outside the spread",
            )
        )
    commit = baseline.run.get("cloudfs_commit_sha")
    return "\n".join(
        [
            f"Baseline: `{baseline.run_id}` (commit `{cell(commit)}`), equivalent in configuration, DuckDB version, "
            "dataset, topology and environment.",
            "",
            SINGLE_RUN_NOTE,
            "",
            "Difference = this run's median minus the baseline's. A difference is within the spread when its "
            "absolute value is at most the sum of the two MADs.",
            "",
            table(("Path", "Metric", "Baseline", "This run", "Difference", "Relative", "Spread"), rows),
        ]
    )


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def build(data, baseline=None):
    """The report of data (``compare.RunData``), compared with baseline when given."""
    run = data.run
    bodies = (
        _environment(data),
        _baselines(data),
        _latency(data),
        _throughput(data),
        _requests(data),
        _retries(data),
        _resources(data),
        _integrity(data),
        _limitations(data),
        _comparison(data, baseline),
    )
    out = [
        f"# Benchmark report: `{cell(data.run_id)}`",
        "",
        f"Workload `{cell(run.get('workload_id'))}`, scenario `{cell(run.get('scenario'))}`, "
        f"profile `{cell(run.get('profile'))}`, classified **{data.classification}**. "
        "Written by `python -m benchmarks report` from the result files of the run.",
    ]
    for i, (title, body) in enumerate(zip(SECTIONS, bodies)):
        out += ["", f"## {i + 1}. {title}", "", body]
    return "\n".join(out) + "\n"


def render(run_dir, baseline_dir=None):
    """The report of the run in run_dir, as a string."""
    return build(compare.load(run_dir), compare.load(baseline_dir) if baseline_dir else None)


def write_report(run_dir, baseline_dir=None, output=None):
    """Write the report (default ``run_dir/report.md``) atomically and return its path."""
    path = output or os.path.join(run_dir, REPORT_FILE)
    text = render(run_dir, baseline_dir)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)
    return path
