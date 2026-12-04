"""Command line of the benchmark runner.

Usage::

    python -m benchmarks run --workload noop
    python -m benchmarks run --scenario vfs-local --profile smoke --workload parquet-full-scan \\
        --path local,cloudfs-vfs
    python -m benchmarks run --scenario default --profile standard --workload noop \\
        [--config my.toml] [--results-dir results]
    python -m benchmarks run --scenario vfs-local --profile smoke --dataset /tmp/smoke \\
        --workload parquet-full-scan --path local,cloudfs-vfs
    python -m benchmarks run --scenario vfs-local-proxy --workload full-transfer --path cloudfs-vfs \\
        [--faults rules.toml]
    python -m benchmarks run --config my.toml --scenario w5 --workload full-transfer --path cloudfs-vfs \\
        [--workers 1,2,4,8,16] [--duration 10]
    python -m benchmarks run --config my.toml --scenario w5-open --workload w5-mix --path cloudfs-vfs \\
        [--rates 10,20,40] [--duration 10]
    python -m benchmarks summarize results/<run-id> [results/<run-id> ...]
    python -m benchmarks report results/<run-id> [--baseline results/<other-run-id>] [--output report.md]

Exit status of ``run``: 0 for a valid run, 1 for an invalid run (integrity
failure or workload error), 2 for a usage or configuration error, 130 when
interrupted.  ``summarize`` writes ``summary.json`` in each run directory and
exits 0 when every run is valid, 1 when any is not (its summary is still
written, without statistics), 2 when a directory does not exist.  ``report``
writes ``report.md`` in the run directory (or ``--output``) and exits 0, or 1
when the run is not valid or the comparison with ``--baseline`` is refused
(the report is still written), 2 when a directory does not exist.
"""

import argparse
import dataclasses
import json
import os
import sys
import traceback

from benchmarks import paths
from benchmarks.faultproxy import rules as fault_rules
from benchmarks.load import open_loop  # noqa: F401 - registers w5-mix
from benchmarks.load import settings as load_settings
from benchmarks.load import summary as load_summary
from benchmarks.load import workloads as load_workloads  # noqa: F401 - registers the W5 workloads
from benchmarks.report import aggregate, compare, markdown
from benchmarks.runner import config, execute, results, workload
from benchmarks.workloads import analytical  # noqa: F401 - registers the W2 workloads
from benchmarks.workloads import baseline  # noqa: F401 - registers the baseline workloads
from benchmarks.workloads import namespace  # noqa: F401 - registers the W1 workloads
from benchmarks.workloads import sequential  # noqa: F401 - registers the W3 workloads
from benchmarks.workloads import mutations  # noqa: F401 - registers the W4 mutation workloads
from benchmarks.workloads import upload  # noqa: F401 - registers the W4 upload workloads


def _parser(registry):
    parser = argparse.ArgumentParser(prog="python -m benchmarks", description="CloudFS benchmark runner.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run one workload and record its samples")
    run.add_argument("--workload", required=True, help=f"workload ID ({', '.join(registry.ids())})")
    run.add_argument("--scenario", help="scenario of the config (default: its [defaults].scenario)")
    run.add_argument("--profile", help="profile of the config (default: its [defaults].profile)")
    run.add_argument("--config", help=f"TOML configuration (default: {config.DEFAULT_CONFIG_PATH})")
    run.add_argument(
        "--path",
        help=f"comma-separated access paths ({', '.join(paths.ids())}); overrides the scenario's paths",
    )
    run.add_argument(
        "--faults",
        metavar="RULES",
        help="fault rules file (TOML) for the proxy in front of the agent; vfs-local scenarios only",
    )
    run.add_argument(
        "--workers",
        help="comma-separated W5 load levels, e.g. 1,2,4,8,16: run concurrent workers (see the scenario's load table)",
    )
    run.add_argument(
        "--rates", help="comma-separated W5 open-loop arrival rates in operations per second, e.g. 10,20,40"
    )
    run.add_argument("--duration", type=float, metavar="SECONDS", help="W5: length of each load level")
    run.add_argument(
        "--dataset",
        metavar="DIR",
        help="dataset directory (with its manifest.json); overrides the scenario's dataset",
    )
    run.add_argument("--results-dir", default="results", help="where <run-id>/ is created (default: results)")
    summarize = commands.add_parser("summarize", help="aggregate runs into summary.json")
    summarize.add_argument("run_dirs", nargs="+", metavar="RUN_DIR", help="results/<run-id> directory")
    report = commands.add_parser("report", help="write the Markdown report of a run")
    report.add_argument("run_dir", metavar="RUN_DIR", help="results/<run-id> directory")
    report.add_argument("--baseline", metavar="RUN_DIR", help="an earlier run to compare with (equivalent runs only)")
    report.add_argument("--output", help=f"where to write the report (default: RUN_DIR/{markdown.REPORT_FILE})")
    return parser


def _summarize(run_dirs):
    missing = [d for d in run_dirs if not os.path.isdir(d)]
    if missing:
        for d in missing:
            print(f"error: {d}: not a directory", file=sys.stderr)
        return 2
    status = 0
    for run_dir in run_dirs:
        path = aggregate.write_summary(run_dir)
        print(path)
        with open(path, encoding="utf-8") as f:
            summary = json.load(f)
        if summary.get("load"):
            print(load_summary.format_table(summary))
        if summary["classification"] != "valid":
            status = 1
            print(f"{run_dir} is {summary['classification']}, not aggregated:", file=sys.stderr)
            for reason in summary["reasons"]:
                print(f"  - {reason}", file=sys.stderr)
    return status


def _report(run_dir, baseline_dir, output):
    missing = [d for d in (run_dir, baseline_dir) if d is not None and not os.path.isdir(d)]
    if missing:
        for d in missing:
            print(f"error: {d}: not a directory", file=sys.stderr)
        return 2
    print(markdown.write_report(run_dir, baseline_dir, output))
    status = 0
    current = compare.load(run_dir)
    if current.classification != "valid":
        status = 1
        print(f"{run_dir} is {current.classification}; the report has no statistics", file=sys.stderr)
    if baseline_dir is not None:
        problems = compare.equivalence(current, compare.load(baseline_dir))
        if problems:
            status = 1
            print(f"comparison with {baseline_dir} refused:", file=sys.stderr)
            for problem in problems:
                print(f"  - {problem}", file=sys.stderr)
    return status


def main(argv=None, registry=None):
    registry = registry or workload.REGISTRY
    args = _parser(registry).parse_args(argv)
    if args.command == "summarize":
        return _summarize(args.run_dirs)
    if args.command == "report":
        return _report(args.run_dir, args.baseline, args.output)

    try:
        cfg = config.load(args.config, scenario=args.scenario, profile=args.profile)
        if args.path is not None:
            cfg = dataclasses.replace(cfg, paths=config.check_paths(list(paths.parse(args.path)), "--path"))
        if args.dataset is not None:
            if not os.path.isdir(args.dataset):
                raise ValueError(f"--dataset {args.dataset}: not a directory")
            cfg = dataclasses.replace(cfg, dataset=os.path.abspath(args.dataset))
        if args.faults is not None:
            if cfg.topology != "vfs-local":
                raise ValueError(f"--faults needs a vfs-local scenario; {cfg.scenario!r} has topology {cfg.topology!r}")
            cfg = dataclasses.replace(cfg, faults=os.path.abspath(args.faults))
        if cfg.faults is not None:
            fault_rules.load(cfg.faults)
        if args.workers is not None or args.duration is not None or args.rates is not None:
            workers = None
            if args.workers is not None:
                try:
                    workers = [int(n) for n in args.workers.split(",") if n.strip()]
                except ValueError:
                    raise ValueError(f"--workers: expected comma-separated integers, got {args.workers!r}") from None
            rates = None
            if args.rates is not None:
                try:
                    rates = [float(r) for r in args.rates.split(",") if r.strip()]
                except ValueError:
                    raise ValueError(f"--rates: expected comma-separated numbers, got {args.rates!r}") from None
            cfg = dataclasses.replace(cfg, load=load_settings.with_overrides(cfg.load, workers, args.duration, rates))
        workload_cls = registry.get(args.workload)
        execute.check_paths(cfg, workload_cls)
    except (config.ConfigError, workload.UnknownWorkload, paths.UnknownPath, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    try:
        run_dir = execute.run(cfg, workload_cls(), args.results_dir)
    except KeyboardInterrupt as e:
        print(f"interrupted; {' '.join(getattr(e, '__notes__', []))}", file=sys.stderr)
        return 130
    except Exception:
        traceback.print_exc()
        return 1

    run, _ = results.load_run(run_dir)
    print(run_dir)
    if run["status"] != "valid":
        print(f"run {run['run_id']} is invalid:", file=sys.stderr)
        for reason in run["invalid_reasons"]:
            print(f"  - {reason}", file=sys.stderr)
        return 1
    return 0
