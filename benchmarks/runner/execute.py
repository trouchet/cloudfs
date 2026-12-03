"""Execution of one run: warm-up, measured samples, integrity, result files.

The loop is sequential (``concurrency = 1``); a scenario with a ``load``
table runs concurrent workers instead (``benchmarks/load/closed_loop.py``,
BENCH-009A).  Only ``run_sample`` is timed, with the monotonic
``time.perf_counter_ns``; ``verify`` and the writing of the sample are not.
"""

import numbers
import os
import json
import shutil
import tempfile
import time

from benchmarks import paths
from benchmarks.datasets import manifest
from benchmarks.runner import BENCHMARK_VERSION, environment, resources, results, scenarios
from benchmarks.runner.workload import Context, Correctness, Output, QueryResult


def _iterate(wl, ctx, path=None):
    """One iteration: ``(duration_ns, metrics, correctness, fields)``.

    The workload's ``prepare_sample`` and ``complete_sample`` hooks run
    outside them, untimed.  With an access path, its ``begin_sample`` and
    ``end_sample`` bracket the timed call (untimed), the workload must return a ``QueryResult``, and
    ``fields`` holds what the sample records about the path.
    """
    ctx.path = path
    wl.prepare_sample(ctx)
    if path is not None:
        path.begin_sample()
    start = time.perf_counter_ns()
    output = wl.run_sample(ctx)
    duration = time.perf_counter_ns() - start
    snapshot = path.end_sample() if path is not None else None
    output = wl.complete_sample(ctx, output, snapshot)

    if isinstance(output, Output):
        value, metrics = output.value, dict(output.metrics)
    else:
        value, metrics = output, {}
    for name, metric in metrics.items():
        if isinstance(metric, bool) or not isinstance(metric, numbers.Real):
            raise TypeError(f"metric {name!r} must be a number, got {metric!r}")
        if name.startswith("resources."):
            raise TypeError(f"metric {name!r}: the resources. prefix is reserved for the resource sampler")
        if name.startswith("faults."):
            raise TypeError(f"metric {name!r}: the faults. prefix is reserved for the fault proxy")

    fields = {}
    if path is not None:
        if not isinstance(value, QueryResult):
            raise TypeError(
                f"{type(wl).__name__}.run_sample must return a QueryResult on an access path, got {value!r}"
            )
        derived = paths.sample_metrics(duration, value, snapshot)
        derived.update(path.path_metrics())
        clash = sorted(set(derived) & set(metrics))
        if clash:
            raise TypeError(
                f"metrics {clash} are computed by the runner on access paths; the workload may not set them"
            )
        metrics.update(derived)
        fields = {
            "path": path.id,
            "dataset_manifest_sha256": path.manifest_sha256,
            "result": {"rows": int(value.rows), "checksum": str(value.checksum)},
        }
        if snapshot is not None:
            fields["http_metrics"] = snapshot

    correctness = wl.verify(ctx, value)
    if isinstance(correctness, bool):
        correctness = Correctness(correctness)
    if not isinstance(correctness, Correctness):
        raise TypeError(f"{type(wl).__name__}.verify must return a Correctness, got {correctness!r}")
    return duration, metrics, correctness, fields


def _compare_paths(samples, expected_manifest):
    """Reasons the samples of different access paths are not comparable (RFC §7.7); [] when they are."""
    reasons = []
    manifests = {}
    outcomes = {}
    for s in samples:
        manifests.setdefault(s["path"], set()).add(s["dataset_manifest_sha256"])
        outcomes.setdefault(s["path"], set()).add((s["result"]["rows"], s["result"]["checksum"]))
    for path_id, shas in manifests.items():
        if shas != {expected_manifest}:
            reasons.append(
                f"access path {path_id!r} read dataset manifest {', '.join(sorted(map(str, shas)))}, "
                f"not the validated one ({expected_manifest}): the run failed its integrity check"
            )
    if len(set().union(*outcomes.values())) > 1:
        described = "; ".join(
            f"{path_id}: " + ", ".join(f"rows={r} checksum={c}" for r, c in sorted(found))
            for path_id, found in outcomes.items()
        )
        reasons.append(f"access paths disagree on the logical result ({described}): the run failed its integrity check")
    return reasons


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


RESOURCES_FILE = "resources.json"


def _sampler(cfg, topology, temp_dir):
    agent = getattr(topology, "agent", None)
    reasons = {
        "agent": (
            "topology 'none' has no agent"
            if topology.name == "none"
            else "the agent runs on another host" if agent is None else None
        )
    }
    return resources.Sampler(
        {"client": os.getpid(), "agent": agent.proc.pid if agent else None},
        temp_dir=temp_dir,
        interval=cfg.resource_interval_ms / 1000,
        reasons=reasons,
    ).start()


def _write_resources(run_dir, sampler, topology):
    doc = {
        "schema_version": "1.0",
        "kind": "resources",
        "sampler": sampler.stats(),
        "agent_exit_status": getattr(topology, "exit_status", None),
    }
    path = os.path.join(run_dir, RESOURCES_FILE)
    with open(path + ".tmp", "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(path + ".tmp", path)


def check_paths(cfg, wl):
    """Raise ValueError if the workload and the run's access paths do not go together."""
    if getattr(wl, "mixes", False):
        return  # w5-mix: the load generator checks each mixed workload (BENCH-009B)
    if wl.uses_access_paths and not cfg.paths:
        raise ValueError(f"workload {wl.id!r} runs on access paths: choose them with --path (e.g. local,cloudfs-vfs)")
    if cfg.paths and not wl.uses_access_paths:
        raise ValueError(f"workload {wl.id!r} does not use access paths; drop --path")
    for path_id in cfg.paths:
        if not paths.get(path_id).runs_sql and not wl.supports_raw_http:
            raise ValueError(
                f"access path {path_id!r} has no SQL engine and workload {wl.id!r} runs SQL; "
                "it takes only full-transfer"
            )


def run(cfg, wl, results_dir, provenance=None, path_factory=None):
    """Run workload instance ``wl`` under ``cfg``; return the run directory.

    Before the first iteration the scenario's dataset is checked against its
    manifest, the topology is started (an agent for ``vfs-local``) and
    ``environment.json`` is written; the agent is stopped when the run ends,
    whatever happens.  The run is marked ``invalid`` if preparation fails, if
    any iteration (warm-up included) fails its integrity check, or if the run
    is interrupted or a workload method raises; except for an integrity
    check, the exception propagates after run.json has been finalised and
    ``teardown`` has run.

    With access paths (``cfg.paths``), each iteration runs once per path, the
    paths alternating, and the run is invalid unless every path read the
    validated manifest and returned the same logical result.
    ``path_factory(ids)`` makes the path objects (default ``paths.create``).
    """
    if cfg.load is not None:
        from benchmarks.load import closed_loop  # W5: concurrent workers (BENCH-009A)

        return closed_loop.run(cfg, wl, results_dir, provenance=provenance, path_factory=path_factory)
    check_paths(cfg, wl)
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
        "samples_planned": cfg.samples * max(1, len(cfg.paths)),
        "samples_recorded": 0,
        "params": dict(cfg.params),
        "config_source": cfg.source,
        "started_at": results.now(),
        "finished_at": None,
        "status": "running",
        "invalid_reasons": [],
        "topology": cfg.topology,
        "paths": list(cfg.paths),
        "load": None,
    }
    writer.write_run(doc)
    reasons = doc["invalid_reasons"]
    workdir = tempfile.mkdtemp(prefix=f"bench-{writer.run_id}-")
    ctx = Context(run_id=writer.run_id, config=cfg, params=dict(cfg.params), workdir=workdir, dataset=cfg.dataset)
    ctx.temp_dir = cfg.temp_dir or os.path.join(workdir, "tmp")
    os.makedirs(ctx.temp_dir, exist_ok=True)
    topology = scenarios.open_topology(cfg, workdir)
    set_up = False
    sampler = None
    path_list = (path_factory or paths.create)(cfg.paths) if cfg.paths else []
    schedule = path_list or [None]
    recorded = []

    def finish():
        doc["finished_at"] = results.now()
        doc["status"] = "invalid" if reasons else "valid"
        writer.write_run(doc)
        writer.close()

    try:
        try:
            ctx.endpoint = _prepare(cfg, wl, writer.dir, writer.run_id, workdir, topology)
            for path in path_list:
                path.open(ctx)
            set_up = True
            sampler = _sampler(cfg, topology, ctx.temp_dir)
            proxy = getattr(topology, "fault_proxy", None)
            wl.setup(ctx)
            for i in range(cfg.warmup):
                for path in schedule:
                    _, _, correctness, _ = _iterate(wl, ctx, path)
                    if not correctness.passed:
                        where = f" on {path.id}" if path else ""
                        reasons.append(
                            f"warm-up iteration {i}{where} failed its integrity check: {_describe(correctness)}"
                        )
            index = 0
            for _ in range(cfg.samples):
                for path in schedule:
                    started_at = results.now()
                    mark = proxy.mark() if proxy is not None else None
                    sampler.begin()
                    try:
                        duration, metrics, correctness, fields = _iterate(wl, ctx, path)
                    finally:
                        usage = sampler.end()
                    metrics.update(usage)
                    if proxy is not None:
                        # What the proxy saw during this sample: compare
                        # faults.requests with the HTTP attempts of the sample.
                        metrics.update({f"faults.{k}": v for k, v in proxy.counts(mark).items()})
                    sample = {
                        "schema_version": results.SCHEMA_VERSION,
                        "kind": "sample",
                        "run_id": writer.run_id,
                        "index": index,
                        "started_at": started_at,
                        "duration_ns": duration,
                        "correctness": {
                            "passed": bool(correctness.passed),
                            "detail": None if correctness.detail is None else str(correctness.detail),
                        },
                        "metrics": metrics,
                        **fields,
                    }
                    writer.append_sample(sample)
                    recorded.append(sample)
                    doc["samples_recorded"] += 1
                    if not correctness.passed:
                        reasons.append(f"sample {index} failed its integrity check: {_describe(correctness)}")
                    index += 1
            if path_list:
                expected = manifest.sha256_file(os.path.join(cfg.dataset, manifest.MANIFEST_NAME))
                reasons.extend(_compare_paths(recorded, expected))
        finally:
            try:
                if set_up:
                    wl.teardown(ctx)
            finally:
                ctx.path = None
                for path in path_list:
                    try:
                        path.close()
                    except Exception:  # noqa: BLE001 - closing must not hide the run's own error
                        pass
                try:
                    if sampler is not None:
                        sampler.stop()
                    topology.stop()
                    scenarios.write_fault_files(writer.dir, topology)
                    if sampler is not None:
                        _write_resources(writer.dir, sampler, topology)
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
