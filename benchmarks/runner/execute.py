"""Execution of one run: warm-up, measured samples, integrity, result files.

The loop is sequential (``concurrency = 1``); closed-loop workers come with
BENCH-009A.  Only ``run_sample`` is timed, with the monotonic
``time.perf_counter_ns``; ``verify`` and the writing of the sample are not.
"""

import numbers
import shutil
import tempfile
import time

from benchmarks.runner import BENCHMARK_VERSION, results
from benchmarks.runner.workload import Context, Correctness, Output


def _iterate(wl, ctx):
    """One iteration: ``(duration_ns, metrics, correctness)``."""
    start = time.perf_counter_ns()
    output = wl.run_sample(ctx)
    duration = time.perf_counter_ns() - start

    if isinstance(output, Output):
        value, metrics = output.value, dict(output.metrics)
    else:
        value, metrics = output, {}
    for name, metric in metrics.items():
        if isinstance(metric, bool) or not isinstance(metric, numbers.Real):
            raise TypeError(f"metric {name!r} must be a number, got {metric!r}")

    correctness = wl.verify(ctx, value)
    if isinstance(correctness, bool):
        correctness = Correctness(correctness)
    if not isinstance(correctness, Correctness):
        raise TypeError(f"{type(wl).__name__}.verify must return a Correctness, got {correctness!r}")
    return duration, metrics, correctness


def _describe(correctness):
    return correctness.detail or "no detail"


def run(cfg, wl, results_dir, provenance=None):
    """Run workload instance ``wl`` under ``cfg``; return the run directory.

    The run is marked ``invalid`` if any iteration (warm-up included) fails
    its integrity check, or if the run is interrupted or a workload method
    raises; in the latter two cases the exception propagates after run.json
    has been finalised and ``teardown`` has run.
    """
    prov = (provenance or results.provenance)()
    writer = results.RunWriter(results_dir)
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
        "concurrency": cfg.concurrency,
        "threads": cfg.threads,
        "cache_state": cfg.cache_state,
        "warmup_iterations": cfg.warmup,
        "samples_planned": cfg.samples,
        "samples_recorded": 0,
        "params": dict(cfg.params),
        "config_source": cfg.source,
        "started_at": results.now(),
        "finished_at": None,
        "status": "running",
        "invalid_reasons": [],
    }
    writer.write_run(doc)
    reasons = doc["invalid_reasons"]
    workdir = tempfile.mkdtemp(prefix=f"bench-{writer.run_id}-")
    ctx = Context(run_id=writer.run_id, config=cfg, params=dict(cfg.params), workdir=workdir)

    def finish():
        doc["finished_at"] = results.now()
        doc["status"] = "invalid" if reasons else "valid"
        writer.write_run(doc)
        writer.close()

    try:
        try:
            wl.setup(ctx)
            for i in range(cfg.warmup):
                _, _, correctness = _iterate(wl, ctx)
                if not correctness.passed:
                    reasons.append(f"warm-up iteration {i} failed its integrity check: {_describe(correctness)}")
            for i in range(cfg.samples):
                started_at = results.now()
                duration, metrics, correctness = _iterate(wl, ctx)
                writer.append_sample(
                    {
                        "schema_version": results.SCHEMA_VERSION,
                        "kind": "sample",
                        "run_id": writer.run_id,
                        "index": i,
                        "started_at": started_at,
                        "duration_ns": duration,
                        "correctness": {
                            "passed": bool(correctness.passed),
                            "detail": None if correctness.detail is None else str(correctness.detail),
                        },
                        "metrics": metrics,
                    }
                )
                doc["samples_recorded"] += 1
                if not correctness.passed:
                    reasons.append(f"sample {i} failed its integrity check: {_describe(correctness)}")
        finally:
            try:
                wl.teardown(ctx)
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
    except KeyboardInterrupt as e:
        reasons.append("interrupted")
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
