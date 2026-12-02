"""Command line of the benchmark runner.

Usage::

    python -m benchmarks run --workload noop
    python -m benchmarks run --scenario default --profile standard --workload noop \\
        [--config my.toml] [--results-dir results]

Exit status: 0 for a valid run, 1 for an invalid run (integrity failure or
workload error), 2 for a usage or configuration error, 130 when interrupted.
"""

import argparse
import sys
import traceback

from benchmarks.runner import config, execute, results, workload


def _parser(registry):
    parser = argparse.ArgumentParser(prog="python -m benchmarks", description="CloudFS benchmark runner.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run one workload and record its samples")
    run.add_argument("--workload", required=True, help=f"workload ID ({', '.join(registry.ids())})")
    run.add_argument("--scenario", help="scenario of the config (default: its [defaults].scenario)")
    run.add_argument("--profile", help="profile of the config (default: its [defaults].profile)")
    run.add_argument("--config", help=f"TOML configuration (default: {config.DEFAULT_CONFIG_PATH})")
    run.add_argument("--results-dir", default="results", help="where <run-id>/ is created (default: results)")
    return parser


def main(argv=None, registry=None):
    registry = registry or workload.REGISTRY
    args = _parser(registry).parse_args(argv)

    try:
        cfg = config.load(args.config, scenario=args.scenario, profile=args.profile)
        workload_cls = registry.get(args.workload)
    except (config.ConfigError, workload.UnknownWorkload) as e:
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
