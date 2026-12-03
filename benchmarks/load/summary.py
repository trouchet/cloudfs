"""The ``load`` section of ``summary.json``: one entry per level and path of a W5 run (BENCH-009A, BENCH-009B).

Each level is a measurement window, so its statistics come from that window
alone: the latency of its operations (``ops.jsonl``), its throughput
(operations over the window), and the resources and HTTP metrics of its
sample.  Levels are compared with the first level of the same path
(``speedup``) and with the previous one (``marginal_ops_per_s_per_worker``,
the operations per second gained per worker added).

An open level also has its ``target_rate``, ``achieved_rate`` and whether it
kept the rate within the tolerance (``rate_respected``).  ``saturation``
analyses the levels of each path (``benchmarks/load/saturation.py``) against
the scenario's ``slo_p95_ms`` (or the p95 guardrail).
"""

from benchmarks.load import saturation, settings

RESOURCE_PREFIX = "resources."


def _rate(n, seconds):
    return n / seconds if seconds > 0 else None


def _latency(ops, describe):
    values = [op["latency_ns"] / 1e6 for op in ops]
    return describe(values) if values else None


def _resources(metrics):
    out, rest = {}, {}
    for name, value in metrics.items():
        if name.startswith(RESOURCE_PREFIX):
            proc, _, metric = name[len(RESOURCE_PREFIX) :].partition(".")
            if metric:
                out.setdefault(proc, {})[metric] = value
            else:
                out.setdefault("run", {})[proc] = value  # e.g. resources.temp_dir_peak_bytes
        else:
            rest[name] = value
    return out, rest


def summarize(run, samples, ops, describe):
    """The ``load`` section; ``describe`` is the aggregator's statistics function."""
    by_sample = {}
    for op in ops:
        by_sample.setdefault(op["sample"], []).append(op)
    levels = []
    first = {}
    previous = {}
    for sample in samples:
        load = sample["load"]
        mine = by_sample.get(sample["index"], [])
        window_s = load["window_ns"] / 1e9
        ops_per_s = _rate(load["ops"], window_s)
        path = sample.get("path")
        by_op = {}
        for name in sorted({op["op"] for op in mine}):
            group = [op for op in mine if op["op"] == name]
            failed = sum(1 for op in group if op["outcome"] == "error")
            by_op[name] = {
                "ops": len(group),
                "ops_failed": failed,
                "error_rate": failed / len(group),
                "ops_per_s": _rate(len(group), window_s),
                "latency_ms": _latency(group, describe),
            }
        resources, metrics = _resources(sample["metrics"])
        base = first.setdefault(path, ops_per_s)
        prev = previous.get(path)
        marginal = None
        if prev is not None and ops_per_s is not None and prev[1] is not None and load["workers"] != prev[0]:
            marginal = (ops_per_s - prev[1]) / (load["workers"] - prev[0])
        previous[path] = (load["workers"], ops_per_s)
        levels.append(
            {
                "level": load["level"],
                "path": path,
                "workers": load["workers"],
                "target_rate": load["target_rate"],
                "achieved_rate": sample["metrics"].get("achieved_rate"),
                "rate_respected": (
                    None if "rate_respected" not in sample["metrics"] else bool(sample["metrics"]["rate_respected"])
                ),
                "ended_by": load["ended_by"],
                "stop_reason": load["stop_reason"],
                "ops": load["ops"],
                "ops_failed": load["ops_failed"],
                "integrity_failures": load["integrity_failures"],
                "error_rate": load["ops_failed"] / load["ops"] if load["ops"] else None,
                "window_s": window_s,
                "ops_per_s": ops_per_s,
                "speedup": ops_per_s / base if ops_per_s is not None and base else None,
                "marginal_ops_per_s_per_worker": marginal,
                "latency_ms": _latency(mine, describe),
                "by_op": by_op,
                "resources": resources,
                "metrics": metrics,
            }
        )
    return {
        "mode": run["load"]["mode"],
        "limitation": settings.LIMITATION,
        "stopped": run["load"]["stopped"],
        "levels": levels,
        "saturation": _saturation(run["load"], levels),
    }


def _saturation(load, levels):
    """The saturation analysis of each path's levels (``-`` for a run without paths)."""
    conf = load.get("settings") or {}
    slo = conf.get("slo_p95_ms")
    if slo is None:
        slo = (conf.get("guardrails") or {}).get("max_p95_ms")
    open_loop = load["mode"] == "open"
    by_path = {}
    for lv in levels:
        lat = lv["latency_ms"] or {}
        by_path.setdefault(lv["path"] or "-", []).append(
            {
                "workers": lv["workers"],
                "target_rate": lv["target_rate"],
                "achieved_rate": lv["achieved_rate"],
                "ops_per_s": lv["ops_per_s"],
                "p95_ms": lat.get("p95"),
                "error_rate": lv["error_rate"],
            }
        )
    tolerance = conf.get("rate_tolerance", settings.DEFAULT_RATE_TOLERANCE)
    max_error_rate = (conf.get("guardrails") or {}).get("max_error_rate")
    return {
        "by_path": {
            path: saturation.analyze(group, slo, max_error_rate, tolerance, open_loop)
            for path, group in by_path.items()
        }
    }


def format_table(summary):
    """Plain-text table of the levels for the terminal, ending with the limitation text."""
    load = summary["load"]
    lines = [
        f"{'path':<12} {'workers':>7} {'target/s':>9} {'ops':>7} {'ops/s':>9} {'speedup':>7} {'p50 ms':>8} "
        f"{'p95 ms':>8} {'p99 ms':>8} {'errors':>7}  ended by"
    ]

    def num(v, fmt="{:.1f}"):
        return "-" if v is None else fmt.format(v)

    for lv in load["levels"]:
        lat = lv["latency_ms"] or {}
        lines.append(
            f"{lv['path'] or '-':<12} {lv['workers']:>7} {num(lv['target_rate'], '{:g}'):>9} {lv['ops']:>7} "
            f"{num(lv['achieved_rate'] if lv['target_rate'] is not None else lv['ops_per_s']):>9} "
            f"{num(lv['speedup'], '{:.2f}'):>7} {num(lat.get('p50')):>8} {num(lat.get('p95')):>8} "
            f"{num(lat.get('p99')):>8} {num(lv['error_rate'], '{:.1%}'):>7}  {lv['ended_by']}"
        )
    if load["stopped"]:
        lines.append(f"stopped: {load['stopped']}")
    for path, a in sorted((load.get("saturation") or {}).get("by_path", {}).items()):
        unit = "ops/s offered" if load["mode"] == "open" else "workers"
        best = a["sustainable"]
        sat = a["saturated_at"]
        lines.append(
            f"{path}: sustainable within p95 <= {a['slo_p95_ms']} ms: "
            + (
                "none"
                if best is None
                else f"{best['target_rate'] if load['mode'] == 'open' else best['workers']} "
                f"{unit} ({num(best['ops_per_s'])} ops/s)"
            )
            + (
                ""
                if sat is None
                else f"; saturated at {sat['target_rate'] if load['mode'] == 'open' else sat['workers']} "
                f"{unit}: {', '.join(sat['why'])}"
            )
            + (f"; {len(a['not_judged'])} levels with too few operations for a p95" if a["not_judged"] else "")
        )
    lines.append(load["limitation"])
    return "\n".join(lines)
