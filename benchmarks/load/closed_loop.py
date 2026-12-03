"""W5 closed-loop concurrency (BENCH-009A, RFC-BENCH-001 §5 W5).

A scenario with a ``load`` table (``benchmarks/load/settings.py``) runs its
workload as *levels* of 1, 2, 4, 8, 16... concurrent workers.  Each worker is
a separate process (``multiprocessing``, ``spawn``) with its own access path,
hence its own DuckDB database, CloudFS caches and HTTP metrics, and repeats the
workload in a closed loop: it starts its next operation as soon as the last
one ended, for ``duration_s`` or ``ops_per_worker`` operations.

A level, run once per access path, is one *measurement window*:

- the workers connect, set up and run the profile's ``warmup`` operations
  (discarded), reset their CloudFS metrics and report ready; only then does
  the window start, for all of them at once;
- each operation is timed alone (``run_sample``) and checked (``verify``, not
  timed but inside the window, so it counts against throughput) and written
  to ``ops.jsonl`` with its worker, start offset in the window and outcome:
  ``ok``, ``error`` (it raised: counted in the failure rate) or ``integrity``
  (a wrong result: the run is invalid);
- the window ends when the last operation ends; ``samples.jsonl`` gets one
  sample per level and path whose ``duration_ns`` is the window, whose
  ``http_metrics`` is the sum of the workers' snapshots over the whole window
  (not one query), and whose metrics are the window's throughput, failure
  rate, latency percentiles (only with enough operations, as in the
  aggregator) and the resources of every process (``runner``, ``agent``,
  ``worker-N`` and their sum, ``workers``).

Guardrails (error rate, p95 latency, agent and worker memory) are checked
every ``guard_interval_ms`` during a level and once at its end.  One that trips
stops the workers at once, no level above it runs, and the run records
``blocked: level i (n workers): <why>``.  A level that does not end within
``timeout_s`` is stopped the same way, and workers that do not stop within
``stop_grace_s`` are terminated and then killed: a run always ends.

An open level (``mode = "open"``, BENCH-009B) runs the same way, except that
its operations come from a schedule at a target rate through a shared queue
and their latency counts from the scheduled time (``open_loop.py``); a
``mix`` runs several workloads in one level, each operation recording its type.

What a level observes is a limit of the environment and topology of the run,
never a quota (``settings.LIMITATION``, written with every result).
"""

import dataclasses
import json
import multiprocessing
import os
import queue
import shutil
import tempfile
import time
import traceback

from benchmarks import paths
from benchmarks.datasets import manifest
from benchmarks.load import open_loop
from benchmarks.load import settings as load_settings
from benchmarks.report.aggregate import MIN_SAMPLES, percentile
from benchmarks.runner import BENCHMARK_VERSION, execute, resources, results, scenarios
from benchmarks.runner import workload
from benchmarks.runner.workload import Context, Correctness, Output, QueryResult

MiB = 1024 * 1024
_FLUSH_OPS = 256  # a worker sends its operations in batches ...
_FLUSH_S = 0.05  # ... at least this often, so the guardrails see them live
_DEAD_GRACE_S = 2.0  # a worker that exited without saying it was done


class WorkerError(RuntimeError):
    """A worker could not start or died: the run fails (it is not a measurement)."""


# ---------------------------------------------------------------------------
# Guardrails
# ---------------------------------------------------------------------------


def check_guardrails(guardrails, latencies_ns, errors, agent_rss=None, worker_rss=None):
    """Why the load must stop, or None.

    ``latencies_ns`` are the latencies of the operations so far (failed ones
    included) and ``errors`` how many of them failed; the error rate is judged
    from ``min_ops`` operations and the p95 latency from the aggregator's
    minimum for a p95.  ``agent_rss`` and ``worker_rss`` (the largest worker)
    are in bytes.
    """
    g = guardrails
    n = len(latencies_ns)
    if g.max_error_rate is not None and n and n >= g.min_ops:
        rate = errors / n
        if rate > g.max_error_rate:
            return f"error rate {rate:.3g} > max_error_rate {g.max_error_rate} after {n} operations"
    if g.max_p95_ms is not None and n >= MIN_SAMPLES["p95"]:
        p95 = percentile(latencies_ns, 95) / 1e6
        if p95 > g.max_p95_ms:
            return f"p95 latency {p95:.1f} ms > max_p95_ms {g.max_p95_ms} after {n} operations"
    if g.max_agent_rss_mib is not None and agent_rss is not None and agent_rss > g.max_agent_rss_mib * MiB:
        return f"agent RSS {agent_rss / MiB:.1f} MiB > max_agent_rss_mib {g.max_agent_rss_mib}"
    if g.max_worker_rss_mib is not None and worker_rss is not None and worker_rss > g.max_worker_rss_mib * MiB:
        return f"worker RSS {worker_rss / MiB:.1f} MiB > max_worker_rss_mib {g.max_worker_rss_mib}"
    return None


def _rss(pid):
    """Resident memory of pid in bytes, or None (cheaper than a full resources reading)."""
    if pid is None:
        return None
    try:
        with open(f"/proc/{pid}/status", encoding="ascii", errors="replace") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


# ---------------------------------------------------------------------------
# Worker process
# ---------------------------------------------------------------------------


def _operation(wl, ctx, path):
    """One operation: ``(start_ns, duration_ns, outcome, detail, rows, checksum, source_bytes)``."""
    start = time.monotonic_ns()
    try:
        output = wl.run_sample(ctx)
    except Exception as e:  # noqa: BLE001 - a failed operation is a measurement
        return start, time.monotonic_ns() - start, "error", f"{type(e).__name__}: {e}", None, None, None
    duration = time.monotonic_ns() - start
    value = output.value if isinstance(output, Output) else output
    rows = checksum = source = None
    if path is not None:
        if not isinstance(value, QueryResult):
            raise TypeError(
                f"{type(wl).__name__}.run_sample must return a QueryResult on an access path, got {value!r}"
            )
        rows, checksum, source = int(value.rows), str(value.checksum), value.source_bytes
    try:
        correctness = wl.verify(ctx, value)
    except Exception as e:  # noqa: BLE001
        return start, duration, "error", f"verify raised {type(e).__name__}: {e}", rows, checksum, source
    if isinstance(correctness, bool):
        correctness = Correctness(correctness)
    if not correctness.passed:
        return start, duration, "integrity", correctness.detail or "no detail", rows, checksum, source
    return start, duration, "ok", None, rows, checksum, source


def _worker(spec, out, start, stop):
    w = spec["worker"]
    cfg = spec["cfg"]
    ctx = Context(
        run_id=spec["run_id"],
        config=cfg,
        params=dict(spec["params"]),
        workdir=spec["workdir"],
        dataset=cfg.dataset,
        worker=w,
        workers=spec["workers"],
    )
    ctx.endpoint = spec["endpoint"]
    ctx.temp_dir = spec["temp_dir"]
    workloads = spec["workloads"]  # {operation type: workload}, one entry unless mixed
    states = {name: {} for name in workloads}
    path = None
    set_up = []
    try:
        if spec["path_id"] is not None:
            path = (spec["path_factory"] or paths.create)([spec["path_id"]])[0]
            path.open(ctx)
            ctx.path = path
        for name, wl in workloads.items():
            ctx.state = states[name]  # each mixed workload keeps its own state
            wl.setup(ctx)
            set_up.append(name)
            for _ in range(spec["warmup"]):
                op = _operation(wl, ctx, path)
                if op[2] == "integrity":
                    out.put(("warmup", w, op[3]))
        if path is not None:
            path.begin_sample()  # cold caches (cache_state = "cold") and metrics reset: the window starts here
        out.put(("ready", w, os.getpid(), path.manifest_sha256 if path is not None else None))
        if not start.wait(spec["start_timeout_s"]) or stop.is_set():
            return
        batch = []
        flushed = time.monotonic()

        def record(op_name, seq, scheduled):
            nonlocal batch, flushed
            ctx.state = states[op_name]
            batch.append((w, seq) + _operation(workloads[op_name], ctx, path) + (op_name, scheduled))
            if len(batch) >= _FLUSH_OPS or time.monotonic() - flushed >= _FLUSH_S:
                out.put(("ops", w, batch))
                batch = []
                flushed = time.monotonic()

        count = 0
        if spec["tasks"] is None:  # closed loop
            pick = open_loop.picker(spec["mix"], spec["seed"], spec["level"], w)
            while count < spec["max_ops"] and not stop.is_set():
                record(pick(), count, None)
                count += 1
        else:  # open loop: scheduled operations from the shared queue
            t0 = spec["t0"].value

            def sleep_until(t):
                while not stop.is_set() and (left := t - time.monotonic_ns()) > 0:
                    time.sleep(min(left / 1e9, 0.05))

            while not stop.is_set():
                try:
                    task = spec["tasks"].get(timeout=0.1)
                except queue.Empty:
                    continue
                if task is None:
                    break
                seq, offset, op_name = task
                open_loop.serve_one(
                    (seq, t0 + offset, op_name),
                    lambda: None if stop.is_set() else record(op_name, seq, t0 + offset),
                    time.monotonic_ns,
                    sleep_until,
                )
                count += 1
        if batch:
            out.put(("ops", w, batch))
        snapshot = path.end_sample() if path is not None else None
        out.put(("done", w, count, snapshot))
    finally:
        try:
            for name in set_up:
                ctx.state = states[name]
                workloads[name].teardown(ctx)
        finally:
            if path is not None:
                path.close()


def _worker_main(spec, out, start, stop):
    try:
        _worker(spec, out, start, stop)
    except KeyboardInterrupt:
        pass  # the runner handles Ctrl-C and stops every worker
    except BaseException:  # noqa: BLE001 - reported to the runner, which fails the run
        out.put(("fatal", spec["worker"], traceback.format_exc()))


# ---------------------------------------------------------------------------
# One level
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class Level:
    """What one level observed.

    ``ops`` holds ``(worker, seq, start_ns, duration_ns, outcome, detail, rows,
    checksum, source_bytes, op, scheduled_ns)`` with ``start_ns`` and
    ``scheduled_ns`` (None in a closed loop) on the monotonic clock, which is
    shared by every process of the machine.
    """

    workers: int
    target_rate: float = None
    tolerance: float = None
    scheduled: int = None
    t0_ns: int = 0
    ops: list = dataclasses.field(default_factory=list)
    worker_pids: list = dataclasses.field(default_factory=list)
    worker_counts: dict = dataclasses.field(default_factory=dict)
    snapshots: list = dataclasses.field(default_factory=list)
    manifest_shas: set = dataclasses.field(default_factory=set)
    warmup_failures: list = dataclasses.field(default_factory=list)
    ended_by: str = None
    stop_reason: str = None
    window_ns: int = 0
    usage: dict = dataclasses.field(default_factory=dict)
    sampler_stats: dict = None


def _latency(op):
    """From the scheduled time (open loop) or the start (closed loop) to the end of the operation."""
    return op[3] if op[10] is None else op[2] - op[10] + op[3]


def _get(q, timeout):
    try:
        return q.get(timeout=max(0.0, timeout))
    except queue.Empty:
        return None


def _fatal_line(tb):
    lines = [line for line in tb.strip().splitlines() if line.strip()]
    return lines[-1].strip() if lines else "unknown error"


def _stop_processes(procs, grace_s):
    """Wait up to grace_s for the workers to leave, then terminate, then kill: none survives."""
    deadline = time.monotonic() + max(0.0, grace_s)
    for p in procs:
        p.join(timeout=max(0.0, deadline - time.monotonic()))
    for p in procs:
        if p.is_alive():
            p.terminate()
    for p in procs:
        p.join(timeout=5)
        if p.is_alive():
            p.kill()
            p.join(timeout=5)


def run_level(
    n,
    path_id,
    cfg,
    spec_base,
    agent_pid=None,
    temp_dir=None,
    sampler_reasons=None,
    label=None,
    level_index=0,
    target_rate=None,
):
    """Run one level of ``n`` workers on access path ``path_id`` (or none); return its ``Level``.

    With a ``target_rate`` the level is an open loop: its operations are
    scheduled at that rate and served by the ``n`` workers.
    """
    load = cfg.load
    mp = multiprocessing.get_context("spawn")
    out = mp.Queue()
    start = mp.Event()
    stop = mp.Event()
    tasks = mp.Queue() if target_rate is not None else None
    t0_shared = mp.Value("q", 0) if target_rate is not None else None
    procs = []
    level = Level(workers=n, target_rate=target_rate, tolerance=load.rate_tolerance)
    label = label or f"{n} workers"
    sampler = None
    try:
        for w in range(n):
            params = dict(cfg.params)
            if load.worker_params:
                params.update(load.worker_params[w % len(load.worker_params)])
            spec = dict(
                spec_base,
                worker=w,
                workers=n,
                path_id=path_id,
                params=params,
                level=level_index,
                tasks=tasks,
                t0=t0_shared,
            )
            p = mp.Process(target=_worker_main, args=(spec, out, start, stop), name=f"w5-worker-{w}", daemon=True)
            p.start()
            procs.append(p)

        ready = {}
        deadline = time.monotonic() + load.start_timeout_s
        while len(ready) < n:
            msg = _get(out, min(0.2, deadline - time.monotonic()))
            if msg is None:
                dead = [w for w, p in enumerate(procs) if p.exitcode is not None and w not in ready]
                if dead:
                    code = procs[dead[0]].exitcode
                    raise WorkerError(f"{label}: worker {dead[0]} exited with code {code} before it was ready")
                if time.monotonic() >= deadline:
                    raise WorkerError(
                        f"{label}: {n - len(ready)} workers were not ready within "
                        f"start_timeout_s {load.start_timeout_s}"
                    )
                continue
            kind, w = msg[0], msg[1]
            if kind == "fatal":
                raise WorkerError(f"{label}: worker {w}: {_fatal_line(msg[2])}")
            if kind == "warmup":
                level.warmup_failures.append((w, msg[2]))
            elif kind == "ready":
                ready[w] = msg[2]
                level.manifest_shas.add(msg[3])
        level.worker_pids = [ready[w] for w in range(n)]

        watched = {"runner": os.getpid(), "agent": agent_pid}
        watched.update({f"worker-{w}": pid for w, pid in enumerate(level.worker_pids)})
        sampler = resources.Sampler(
            watched, temp_dir=temp_dir, interval=cfg.resource_interval_ms / 1000, reasons=sampler_reasons
        ).start()
        if tasks is not None:
            plan = open_loop.schedule(
                target_rate, load.duration_s, spec_base["mix"], spec_base["seed"], level_index, spec_base["max_ops"]
            )
            level.scheduled = len(plan)
            for task in plan:
                tasks.put(task)
            for _ in range(n):
                tasks.put(None)  # one end mark per worker
        sampler.begin()
        level.t0_ns = t0 = time.monotonic_ns()
        if t0_shared is not None:
            t0_shared.value = t0
        start.set()

        interval_ns = load.guard_interval_ms * 1_000_000
        # An open level ends when its schedule is served; a closed one after duration_s.
        stop_at = t0 + int(load.duration_s * 1e9) if load.duration_s is not None and tasks is None else None
        hard_at = t0 + int(load.timeout_s * 1e9)
        next_guard = t0 + interval_ns
        latencies, errors = [], 0
        done = {}
        dead_since = {}
        while len(done) < n:
            msg = _get(out, load.guard_interval_ms / 1000)
            if msg is not None:
                kind, w = msg[0], msg[1]
                if kind == "ops":
                    level.ops.extend(msg[2])
                    latencies.extend(_latency(op) for op in msg[2])
                    errors += sum(1 for op in msg[2] if op[4] == "error")
                elif kind == "done":
                    done[w] = msg[2]
                    if msg[3] is not None:
                        level.snapshots.append(msg[3])
                elif kind == "fatal":
                    raise WorkerError(f"{label}: worker {w}: {_fatal_line(msg[2])}")
            now = time.monotonic_ns()
            if now >= hard_at:
                stop.set()
                level.ended_by = "timeout"
                level.stop_reason = f"did not end within timeout_s {load.timeout_s}"
                break
            if not stop.is_set():
                if stop_at is not None and now >= stop_at:
                    stop.set()
                    level.ended_by = "duration"
                elif now >= next_guard:
                    next_guard = now + interval_ns
                    worker_rss = max((r for r in map(_rss, level.worker_pids) if r is not None), default=None)
                    reason = check_guardrails(load.guardrails, latencies, errors, _rss(agent_pid), worker_rss)
                    if reason:
                        stop.set()
                        level.ended_by = "guardrail"
                        level.stop_reason = reason
            for w, p in enumerate(procs):
                if w not in done and p.exitcode is not None:
                    since = dead_since.setdefault(w, time.monotonic())
                    if time.monotonic() - since > _DEAD_GRACE_S:
                        raise WorkerError(f"{label}: worker {w} exited with code {p.exitcode} during the level")
        if level.ended_by == "timeout":
            # Keep what the workers still send while they stop.
            grace_end = time.monotonic() + load.stop_grace_s
            while len(done) < n and time.monotonic() < grace_end:
                msg = _get(out, min(0.1, grace_end - time.monotonic()))
                if msg is not None and msg[0] == "ops":
                    level.ops.extend(msg[2])
                elif msg is not None and msg[0] == "done":
                    done[msg[1]] = msg[2]
        if level.ended_by is None:
            level.ended_by = "ops"

        level.usage = sampler.end()
        ends = [op[2] + op[3] for op in level.ops]
        level.window_ns = max(max(ends, default=0), time.monotonic_ns() if not ends else 0) - t0
        for w in range(n):
            level.worker_counts[w] = sum(1 for op in level.ops if op[0] == w)
        if level.stop_reason is None:
            peaks = [
                v for k, v in level.usage.items() if k.startswith("resources.worker-") and k.endswith(".rss_peak_bytes")
            ]
            level.stop_reason = check_guardrails(
                load.guardrails,
                [_latency(op) for op in level.ops],
                sum(1 for op in level.ops if op[4] == "error"),
                level.usage.get("resources.agent.rss_peak_bytes"),
                max(peaks, default=None),
            )
        return level
    finally:
        stop.set()
        start.set()  # a worker still waiting to start sees stop and leaves
        if sampler is not None:
            sampler.stop()
            level.sampler_stats = sampler.stats()
        _stop_processes(procs, load.stop_grace_s)
        for q in (out, tasks):
            if q is not None:
                q.close()
                q.cancel_join_thread()


# ---------------------------------------------------------------------------
# Level -> sample, ops
# ---------------------------------------------------------------------------


def _sum_snapshots(snapshots):
    """The workers' cloudfs_metrics_snapshot() of one window, added up (``*_max`` keys take the maximum)."""
    if not snapshots:
        return None
    total = {}
    for snap in snapshots:
        for name, value in snap.get("metrics", {}).items():
            if name.endswith("_max"):
                total[name] = max(total.get(name, value), value)
            else:
                total[name] = total.get(name, 0) + value
    return {"schema_version": str(snapshots[0].get("schema_version", "")), "metrics": total}


def _worker_totals(usage):
    """``resources.workers.<metric>``: the sum over the worker processes."""
    totals = {}
    for name, value in usage.items():
        if name.startswith("resources.worker-"):
            key = "resources.workers." + name.split(".", 2)[2]
            totals[key] = totals.get(key, 0) + value
    return totals


def _latency_metrics(prefix, latencies_ms):
    """``<prefix>_mean``, ``_max``, ``_p50`` and, with enough values, ``_p95``/``_p99`` (as the aggregator)."""
    n = len(latencies_ms)
    if not n:
        return {}
    metrics = {
        f"{prefix}_mean": sum(latencies_ms) / n,
        f"{prefix}_max": max(latencies_ms),
        f"{prefix}_p50": percentile(latencies_ms, 50),
    }
    for name, minimum in MIN_SAMPLES.items():
        if n >= minimum:  # no tail percentile without enough operations
            metrics[f"{prefix}_{name}"] = percentile(latencies_ms, int(name[1:]))
    return metrics


def level_metrics(level, path_id, snapshot, duration_s=None):
    """Numeric metrics of a level's window (RFC §7.2, §7.3, §7.6).

    Latency is measured from the scheduled time in an open loop.  An open
    level also gets ``target_rate``, ``achieved_rate`` (operations over
    ``max(duration_s, window)``), ``rate_respected`` (1 when within the rate
    tolerance) and ``start_lag_ms_*``, how late operations started.  With more
    than one operation type, ``op.<type>.*`` gives each type's count, failure
    rate and latency.
    """
    lat_ms = [_latency(op) / 1e6 for op in level.ops]
    n = len(lat_ms)
    seconds = level.window_ns / 1e9
    failed = sum(1 for op in level.ops if op[4] == "error")
    metrics = {"ops": n, "ops_failed": failed, "window_ms": level.window_ns / 1e6}
    if seconds > 0:
        metrics["ops_per_second"] = n / seconds
    if n:
        metrics["error_rate"] = failed / n
    metrics.update(_latency_metrics("latency_ms", lat_ms))
    if level.target_rate is not None:
        span = max(seconds, duration_s or 0)
        metrics["target_rate"] = level.target_rate
        metrics["scheduled_ops"] = level.scheduled or 0
        if span > 0:
            achieved = n / span
            metrics["achieved_rate"] = achieved
            metrics["rate_respected"] = int(abs(achieved - level.target_rate) <= level.tolerance * level.target_rate)
        metrics.update(_latency_metrics("start_lag_ms", [(op[2] - op[10]) / 1e6 for op in level.ops]))
    types = sorted({op[9] for op in level.ops})
    if len(types) > 1:
        for name in types:
            group = [op for op in level.ops if op[9] == name]
            metrics[f"op.{name}.ops"] = len(group)
            metrics[f"op.{name}.error_rate"] = sum(1 for op in group if op[4] == "error") / len(group)
            metrics.update(_latency_metrics(f"op.{name}.latency_ms", [_latency(op) / 1e6 for op in group]))
    if path_id is not None:
        ok = [op for op in level.ops if op[4] != "error"]
        sources = [op[8] for op in ok]
        result = QueryResult(
            rows=sum(op[6] or 0 for op in ok),
            checksum="",
            source_bytes=sum(sources) if sources and all(s is not None for s in sources) else None,
        )
        derived = paths.sample_metrics(level.window_ns, result, snapshot)
        derived.pop("duration_ms", None)  # the window is window_ms
        metrics.update(derived)
    metrics.update(level.usage)
    metrics.update(_worker_totals(level.usage))
    return metrics


def _sample(run_id, index, started_at, level_index, level, path_id, label, reasons, duration_s=None, mixed=False):
    """The sample of one level and path; appends to ``reasons`` what makes the run invalid.

    Operations of one type must agree on their logical result; the sample
    records it as ``result`` when the level has a single type, and
    ``results_by_op`` (kept for the cross-path check, not written) otherwise.
    """
    problems = []
    for w, detail in level.warmup_failures:
        problems.append(f"{label}: a warm-up operation of worker {w} failed its integrity check: {detail}")
    integrity = [op for op in level.ops if op[4] == "integrity"]
    for op in integrity[:5]:
        problems.append(f"{label}: {op[9]} operation {op[1]} of worker {op[0]} failed its integrity check: {op[5]}")
    if len(integrity) > 5:
        problems.append(f"{label}: {len(integrity) - 5} more operations failed their integrity check")
    snapshot = _sum_snapshots(level.snapshots)
    sample = {
        "schema_version": results.SCHEMA_VERSION,
        "kind": "sample",
        "run_id": run_id,
        "index": index,
        "started_at": started_at,
        "duration_ns": level.window_ns,
        "correctness": None,
        "metrics": level_metrics(level, path_id, snapshot, duration_s),
        "load": {
            "level": level_index,
            "workers": level.workers,
            "target_rate": level.target_rate,
            "window_ns": level.window_ns,
            "ops": len(level.ops),
            "ops_passed": sum(1 for op in level.ops if op[4] == "ok"),
            "ops_failed": sum(1 for op in level.ops if op[4] == "error"),
            "integrity_failures": len(integrity),
            "worker_ops": [level.worker_counts.get(w, 0) for w in range(level.workers)],
            "worker_pids": list(level.worker_pids),
            "ended_by": level.ended_by,
            "stop_reason": None,
        },
    }
    by_op = {}
    if path_id is not None:
        if len(level.manifest_shas) > 1:
            problems.append(f"{label}: workers read different dataset manifests: the run failed its integrity check")
        for op in level.ops:
            if op[4] != "error":
                by_op.setdefault(op[9], set()).add((op[6], op[7]))
        for name, outcomes in sorted(by_op.items()):
            if len(outcomes) > 1:
                found = ", ".join(f"rows={r} checksum={c}" for r, c in sorted(outcomes))
                problems.append(
                    f"{label}: {name} operations disagree on the logical result ({found}): "
                    "the run failed its integrity check"
                )
        sample["path"] = path_id
        sample["dataset_manifest_sha256"] = sorted(level.manifest_shas, key=str)[0] if level.manifest_shas else None
        if len(by_op) == 1 and not mixed:
            rows, checksum = sorted(next(iter(by_op.values())))[0]
            sample["result"] = {"rows": rows, "checksum": checksum}
        if snapshot is not None:
            sample["http_metrics"] = snapshot
    sample["correctness"] = {"passed": not problems, "detail": "; ".join(problems) or None}
    reasons.extend(problems)
    return sample, {name: sorted(outcomes)[0] for name, outcomes in by_op.items()}


def _compare_mixed(results_by_sample, label_of):
    """Reasons the operation types of a mixed run disagree across paths and levels ([] when they agree)."""
    seen = {}
    for index, by_op in results_by_sample.items():
        for name, outcome in by_op.items():
            seen.setdefault(name, {}).setdefault(outcome, []).append(label_of[index])
    reasons = []
    for name, outcomes in sorted(seen.items()):
        if len(outcomes) > 1:
            found = "; ".join(
                f"rows={r} checksum={c} ({', '.join(where)})" for (r, c), where in sorted(outcomes.items())
            )
            reasons.append(
                f"{name} operations disagree on the logical result: {found}: the run failed its integrity check"
            )
    return reasons


def _write_ops(f, run_id, index, level):
    for op in sorted(level.ops, key=lambda op: (op[2], op[0], op[1])):
        w, seq, start, duration, outcome, detail = op[:6]
        scheduled = op[10]
        doc = {
            "schema_version": results.SCHEMA_VERSION,
            "kind": "op",
            "run_id": run_id,
            "sample": index,
            "worker": w,
            "seq": seq,
            "op": op[9],
            "offset_ns": start - level.t0_ns,
            "scheduled_offset_ns": None if scheduled is None else scheduled - level.t0_ns,
            "duration_ns": duration,
            "latency_ns": _latency(op),
            "outcome": outcome,
            "detail": detail,
        }
        f.write(json.dumps(doc, sort_keys=True) + "\n")
    f.flush()


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def _write_resources(run_dir, level_stats, topology):
    doc = {
        "schema_version": "1.0",
        "kind": "resources",
        "sampler": level_stats[-1]["sampler"] if level_stats else None,
        "levels": level_stats,
        "agent_exit_status": getattr(topology, "exit_status", None),
    }
    path = os.path.join(run_dir, execute.RESOURCES_FILE)
    with open(path + ".tmp", "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(path + ".tmp", path)


def _workloads(cfg, wl):
    """``{operation type: workload}`` of the run: ``wl`` alone, or the scenario's mix (with ``w5-mix``)."""
    load = cfg.load
    mixes = getattr(wl, "mixes", False)
    if load.mix and not mixes:
        raise ValueError(
            f"the scenario's load table mixes workloads: run it with --workload {open_loop.MixWorkload.id}"
        )
    if mixes and not load.mix:
        raise ValueError(f"workload {wl.id!r} needs a mix table in the scenario's load table")
    if not mixes:
        execute.check_paths(cfg, wl)
        return {wl.id: wl}
    found = {}
    for name in load.mix_weights:
        member = workload.REGISTRY.get(name)()
        if getattr(member, "mixes", False):
            raise ValueError(f"load.mix: {name!r} cannot be mixed")
        execute.check_paths(cfg, member)
        found[name] = member
    return found


def run(cfg, wl, results_dir, provenance=None, path_factory=None):
    """Run workload ``wl`` under ``cfg.load``, level by level; return the run directory.

    The run directory has the files of a sequential run (run.json,
    samples.jsonl with one sample per level and path, environment.json,
    resources.json with one sampler per level) plus ops.jsonl.  As in
    ``execute.run``, an exception is re-raised after run.json has been
    finalised; a guardrail is not an exception: the run is then ``invalid``
    with a ``blocked:`` reason, which the aggregator classifies ``blocked``.
    ``path_factory`` must be picklable (a module-level function): the workers
    call it in their own processes.
    """
    load = cfg.load
    workloads = _workloads(cfg, wl)
    prov = (provenance or results.provenance)()
    writer = results.RunWriter(results_dir)
    path_ids = list(cfg.paths) or [None]
    doc = {
        "schema_version": results.SCHEMA_VERSION,
        "kind": "run",
        "run_id": writer.run_id,
        "benchmark_version": BENCHMARK_VERSION,
        "cloudfs_commit_sha": prov["cloudfs_commit_sha"],
        "cloudfs_worktree_dirty": prov["cloudfs_worktree_dirty"],
        "versions": dict(prov["versions"]),
        "scenario": cfg.scenario,
        "profile": cfg.profile,
        "workload_id": wl.id,
        "concurrency": max(n for n, _ in load.levels),
        "threads": cfg.threads,
        "cache_state": cfg.cache_state,
        "warmup_iterations": cfg.warmup,
        "samples_planned": len(load.levels) * len(path_ids),
        "samples_recorded": 0,
        "params": dict(cfg.params),
        "config_source": cfg.source,
        "started_at": results.now(),
        "finished_at": None,
        "status": "running",
        "invalid_reasons": [],
        "topology": cfg.topology,
        "paths": list(cfg.paths),
        "load": {
            "mode": load.mode,
            "levels": [{"workers": n, "target_rate": rate} for n, rate in load.levels],
            "settings": load.as_dict(),
            "stopped": None,
            "limitation": load_settings.LIMITATION,
        },
    }
    writer.write_run(doc)
    reasons = doc["invalid_reasons"]
    ops_file = open(os.path.join(writer.dir, results.OPS_FILE), "w", encoding="utf-8", newline="\n")
    workdir = tempfile.mkdtemp(prefix=f"bench-{writer.run_id}-")
    temp_dir = cfg.temp_dir or os.path.join(workdir, "tmp")
    os.makedirs(temp_dir, exist_ok=True)
    topology = scenarios.open_topology(cfg, workdir)
    level_stats = []
    recorded = []

    def finish():
        doc["finished_at"] = results.now()
        doc["status"] = "invalid" if reasons else "valid"
        writer.write_run(doc)
        writer.close()
        ops_file.close()

    try:
        try:
            endpoint = execute._prepare(cfg, wl, writer.dir, writer.run_id, workdir, topology)
            agent = getattr(topology, "agent", None)
            agent_pid = agent.proc.pid if agent is not None else None
            sampler_reasons = {
                "agent": (
                    "topology 'none' has no agent"
                    if topology.name == "none"
                    else "the agent runs on another host" if agent is None else None
                )
            }
            proxy = getattr(topology, "fault_proxy", None)
            spec_base = {
                "cfg": cfg,
                "run_id": writer.run_id,
                "workdir": workdir,
                "temp_dir": temp_dir,
                "endpoint": endpoint,
                "workloads": workloads,
                "mix": load.mix_weights or {wl.id: 1},
                "seed": load.seed,
                "path_factory": path_factory,
                "warmup": cfg.warmup,
                "start_timeout_s": load.start_timeout_s,
                "max_ops": load.max_ops_per_worker,
            }
            index = 0
            mixed = bool(load.mix)
            results_by_sample, label_of = {}, {}
            for li, (n, rate) in enumerate(load.levels):
                for path_id in path_ids:
                    what = f"{rate:g} ops/s, {n} workers" if rate is not None else f"{n} workers"
                    label = f"level {li} ({what})" + (f" on {path_id}" if path_id else "")
                    started_at = results.now()
                    mark = proxy.mark() if proxy is not None else None
                    level = run_level(n, path_id, cfg, spec_base, agent_pid, temp_dir, sampler_reasons, label, li, rate)
                    level_stats.append({"sample": index, "sampler": level.sampler_stats})
                    sample, results_by_sample[index] = _sample(
                        writer.run_id, index, started_at, li, level, path_id, label, reasons, load.duration_s, mixed
                    )
                    label_of[index] = label
                    if proxy is not None:
                        sample["metrics"].update({f"faults.{k}": v for k, v in proxy.counts(mark).items()})
                    if level.stop_reason is not None:
                        reason = f"blocked: {label}: {level.stop_reason}"
                        sample["load"]["stop_reason"] = reason
                        doc["load"]["stopped"] = reason
                    _write_ops(ops_file, writer.run_id, index, level)
                    writer.append_sample(sample)
                    recorded.append(sample)
                    doc["samples_recorded"] += 1
                    index += 1
                    if doc["load"]["stopped"]:
                        break
                if doc["load"]["stopped"]:
                    reasons.append(doc["load"]["stopped"])  # no level above it runs
                    break
            if cfg.paths:
                expected = manifest.sha256_file(os.path.join(cfg.dataset, manifest.MANIFEST_NAME))
                if mixed:
                    # Each operation type must agree with itself on every path and level.
                    stub = {"rows": 0, "checksum": "mixed"}
                    reasons.extend(execute._compare_paths([dict(s, result=stub) for s in recorded], expected))
                    reasons.extend(_compare_mixed(results_by_sample, label_of))
                else:
                    reasons.extend(execute._compare_paths([s for s in recorded if "result" in s], expected))
        finally:
            try:
                topology.stop()
                scenarios.write_fault_files(writer.dir, topology)
                _write_resources(writer.dir, level_stats, topology)
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
    except KeyboardInterrupt as e:
        reasons.append("interrupted")
        finish()
        e.add_note(f"benchmark run {writer.dir} was marked invalid")
        raise
    except scenarios.PreparationError as e:
        reasons.append(str(e) if "failed its integrity check" in str(e) else f"preparation failed: {e}")
        finish()
        e.add_note(f"benchmark run {writer.dir} was marked invalid")
        raise
    except BaseException as e:
        reasons.append(f"error: {type(e).__name__}: {e}")
        finish()
        e.add_note(f"benchmark run {writer.dir} was marked invalid")
        raise
    finish()
    return writer.dir
