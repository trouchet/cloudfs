"""Saturation analysis of a W5 sweep (BENCH-009B, RFC-BENCH-001 §5 W5).

Given the levels of one access path, in the order they ran, it reports:

``sustainable``
    The highest level that met every criterion: p95 latency within
    ``slo_p95_ms``, error rate within ``max_error_rate`` (when set) and, in an
    open loop, an achieved arrival rate within ``rate_tolerance`` of its
    target.  In an open loop it is a rate (operations per second scheduled);
    in a closed loop, the throughput of the best level that met the SLO.
``saturated_at``
    The first level that missed a criterion, with why.
``not_judged``
    Levels without enough operations for a p95 (30), which cannot be judged
    on latency: they are neither sustainable nor saturated.
``marginal``
    Between consecutive levels, the throughput gained per unit of load added:
    in an open loop, achieved operations per second gained per operation per
    second offered (1.0 while the system keeps up, toward 0 when saturated); in
    a closed loop, operations per second gained per worker added.

These are observations of the environment and topology of the run, never a
quota (``settings.LIMITATION``).
"""

TOO_FEW = "too few operations for a p95"


def _judge(level, slo_p95_ms, max_error_rate, tolerance, open_loop):
    """Why the level misses the criteria ([] when it meets them)."""
    why = []
    p95 = level.get("p95_ms")
    if slo_p95_ms is not None:
        if p95 is None:
            why.append(TOO_FEW)
        elif p95 > slo_p95_ms:
            why.append(f"p95 {p95:.1f} ms > SLO {slo_p95_ms} ms")
    rate = level.get("error_rate")
    if max_error_rate is not None and rate is not None and rate > max_error_rate:
        why.append(f"error rate {rate:.3g} > {max_error_rate}")
    if open_loop:
        target, achieved = level.get("target_rate"), level.get("achieved_rate")
        if target and (achieved is None or achieved < target * (1 - tolerance)):
            why.append(f"achieved {achieved or 0:.1f} ops/s < target {target:g} ops/s - {tolerance:.0%}")
    return why


def analyze(levels, slo_p95_ms=None, max_error_rate=None, tolerance=0.1, open_loop=True):
    """The saturation analysis of ``levels``: dicts with ``workers``, ``target_rate``, ``achieved_rate``,
    ``ops_per_s``, ``p95_ms`` and ``error_rate`` (None when unknown), in the order they ran."""
    sustainable = None
    saturated = None
    not_judged = []
    for level in levels:
        why = _judge(level, slo_p95_ms, max_error_rate, tolerance, open_loop)
        if why == [TOO_FEW]:
            not_judged.append({**_point(level, open_loop), "why": why})
        elif not why and saturated is None:
            sustainable = level
        elif why and saturated is None:
            saturated = {**level, "why": why}
    marginal = []
    for prev, cur in zip(levels, levels[1:]):
        if open_loop:
            d_in = (cur.get("target_rate") or 0) - (prev.get("target_rate") or 0)
            a, b = prev.get("achieved_rate"), cur.get("achieved_rate")
        else:
            d_in = cur["workers"] - prev["workers"]
            a, b = prev.get("ops_per_s"), cur.get("ops_per_s")
        gain = (b - a) / d_in if d_in and a is not None and b is not None else None
        marginal.append({"from": _key(prev, open_loop), "to": _key(cur, open_loop), "gain": gain})
    return {
        "slo_p95_ms": slo_p95_ms,
        "max_error_rate": max_error_rate,
        "rate_tolerance": tolerance if open_loop else None,
        "sustainable": None if sustainable is None else _point(sustainable, open_loop),
        "saturated_at": None if saturated is None else {**_point(saturated, open_loop), "why": saturated["why"]},
        "not_judged": not_judged,
        "marginal": marginal,
    }


def _key(level, open_loop):
    return level.get("target_rate") if open_loop else level["workers"]


def _point(level, open_loop):
    return {
        "workers": level["workers"],
        "target_rate": level.get("target_rate"),
        "ops_per_s": level.get("achieved_rate") if open_loop else level.get("ops_per_s"),
        "p95_ms": level.get("p95_ms"),
    }
