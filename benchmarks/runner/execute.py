"""Execution of one run: warm-up, measured samples, integrity, result files.

The loop is sequential (``concurrency = 1``); closed-loop workers come with
BENCH-009A.  Only ``run_sample`` is timed, with the monotonic
``time.perf_counter_ns``; ``verify`` and the writing of the sample are not.
"""

import numbers
import os
import shutil
import tempfile
import time

from benchmarks.runner import BENCHMARK_VERSION, environment, results, scenarios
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


def _prepare(cfg, wl, run_dir, run_id, workdir, topology):
    """RFC §10 steps 1-4: dataset, dependencies, topology, environment.json.  Returns the endpoint."""
    if cfg.dataset is not None:
        scenarios.validate_dataset(cfg.dataset)
    if wl.needs_extension and environment.find_extension(scenarios.REPO_ROOT) is None:
        raise scenarios.PreparationError(
            f"workload {wl.id!r} needs the CloudFS extension: set CLOUDFS_EXTENSION or run make release"
        )
    endpoint = topology.start()
    deps = environment.dependencies(scenarios.REPO_ROOT, getattr(topology, "agent_binary", None))
    data_dir = cfg.dataset or (endpoint.root if endpoint and endpoint.root else workdir)
    environment.write(run_dir, environment.capture(run_id, topology, os.path.abspath(data_dir), deps))
    return endpoint


def run(cfg, wl, results_dir, provenance=None):
    """Run workload instance ``wl`` under ``cfg``; return the run directory.

    Before the first iteration the scenario's dataset is checked against its
    manifest, the topology is started (an agent for ``vfs-local``) and
    ``environment.json`` is written; the agent is stopped when the run ends,
    whatever happens.  The run is marked ``invalid`` if preparation fails, if
    any iteration (warm-up included) fails its integrity check, or if the run
    is interrupted or a workload method raises; except for an integrity
    check, the exception propagates after run.json has been finalised and
    ``teardown`` has run.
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
    ctx = Context(run_id=writer.run_id, config=cfg, params=dict(cfg.params), workdir=workdir, dataset=cfg.dataset)
    topology = scenarios.open_topology(cfg, workdir)
    set_up = False

    def finish():
        doc["finished_at"] = results.now()
        doc["status"] = "invalid" if reasons else "valid"
        writer.write_run(doc)
        writer.close()

    try:
        try:
            ctx.endpoint = _prepare(cfg, wl, writer.dir, writer.run_id, workdir, topology)
            set_up = True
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
                if set_up:
                    wl.teardown(ctx)
            finally:
                try:
                    topology.stop()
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
