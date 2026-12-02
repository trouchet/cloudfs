# CloudFS benchmarks

The benchmark framework of RFC-BENCH-001 (Epic #66). It is built piece by piece;
this directory currently holds the dataset generators, the runner and the
aggregator.

## Datasets

Every benchmark runs on data that is deterministic (same seed and configuration,
same bytes, on any platform), verifiable (a manifest records the size and
SHA-256 of every file) and regenerable.

```bash
# Generate the default non-Parquet dataset and its manifest
python -m benchmarks.datasets.files --seed 1 --out /tmp/bench-data

# Check a dataset against its manifest before using it
python -m benchmarks.datasets.manifest /tmp/bench-data
```

The default configuration (`DEFAULT_CONFIG` in `datasets/files.py`) produces
small-file trees (including a folder with 1200 entries, to exercise listing
pagination), CSV, NDJSON and JSON-array files with a fixed schema, and binary
files of exact sizes. Pass `--config file.json` with the same shape to change
it. Parquet and the Smoke/Standard/Stress profiles come with BENCH-003B (#72).

`manifest.json` holds the dataset ID, seed, generator version, the
configuration, the Python and DuckDB versions, the folder structure, and for
each file its path, format, compression, schema, rows, columns, size and
SHA-256. The validator fails, naming each file, when a file is missing, extra,
resized or changed.

## Runner

```bash
# Run the trivial noop workload with the bundled configuration
python -m benchmarks run --workload noop

# Choose the scenario, the profile and the configuration file
python -m benchmarks run --scenario default --profile standard --workload noop \
    --config my.toml --results-dir results
```

The configuration is TOML (`benchmarks/runner/default.toml`, read with the
standard `tomllib`, so Python 3.11 or later). A profile sets `warmup` (run and
discarded) and `samples` (measured, each one recorded); a scenario sets
`concurrency` (only 1 until BENCH-009A), `threads`, `cache_state` (`cold` or
`warm`) and a `params` table passed to the workload. `[defaults]` names the
scenario and profile used when the command line does not. Every configuration
error names the invalid key, e.g. `profiles.smoke.samples: must be >= 1`.

A workload subclasses `benchmarks.runner.workload.Workload`, sets a unique `id`,
implements `setup`, `run_sample` (the only timed call), `verify` (returns a
`Correctness`) and `teardown`, and is registered with
`@benchmarks.runner.workload.register`.

Each run writes `results/<run-id>/`:

- `run.json`: run ID, benchmark version, CloudFS commit SHA (and whether the
  checkout had uncommitted changes), Python, DuckDB and CloudFS versions,
  scenario, profile, workload, concurrency, threads, cache state, iteration
  counts, start and end times, and `status`.
- `samples.jsonl`: one line per measured iteration, with its duration in
  nanoseconds, its integrity check and the workload's metrics. Warm-up
  iterations are not written.

Both follow `benchmarks/schema/result-1.0.json`. `status` is `running` until the
run ends, so a killed run is never taken for a finished one. A run is `invalid`
when any iteration fails its integrity check, the run is interrupted or the
workload raises. Exit status: 0 valid, 1 invalid, 2 configuration or usage
error, 130 interrupted. Anything that aggregates results must read runs through
`benchmarks.runner.results.load_for_aggregation`, which refuses every run that
is not `valid` and complete.

## Summaries

```bash
python -m benchmarks summarize results/<run-id> [results/<run-id> ...]
```

writes `results/<run-id>/summary.json` (schema
`benchmarks/schema/summary-1.0.json`). Every run gets a summary with a
`classification`:

- `valid`: the run passes `load_for_aggregation`, and only then is it
  aggregated;
- `invalid`: an integrity check failed, or the result files are unreadable or do
  not validate (this wins over the other two);
- `failed`: the workload raised, the run was interrupted, or it never finished;
- `blocked`: a guardrail stopped it (a reason starting with `blocked:`).

For a valid run, `duration_ns` and each workload metric get `n`, `median`, `mad`
(median absolute deviation, unscaled), `mean`, `min`, `max` and `p50`; `p95`
needs at least 30 values and `p99` at least 100, otherwise they are `null` and
`omitted` says why. Percentiles interpolate linearly between the closest ranks.
`throughput` divides the iteration count and each metric's total by the summed
sample durations; `samples` counts planned, recorded, passed and failed samples
and the error rate. Exit status: 0 when every run is valid, 1 when any is not
(its summary is still written, without statistics), 2 when a directory does not
exist.

## Tests

```bash
python -m unittest discover -s benchmarks/tests -t .
```

They need only the Python standard library and run in CI (`bench-unit`).
