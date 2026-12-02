# CloudFS benchmarks

The benchmark framework of RFC-BENCH-001 (Epic #66). It is built piece by piece;
this directory currently holds the dataset generators and the runner.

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
it.

### Profiles and Parquet

```bash
# Generate a whole profile (smoke, standard or stress) with its manifest
python -m benchmarks.datasets generate --profile smoke --out /tmp/smoke [--seed 1]
```

`benchmarks/datasets/profiles.toml` holds the three profiles of the RFC as
complete generator configurations:

| Profile  | Small files | Binary  | Parquet  | Use    |
| -------- | ----------- | ------- | -------- | ------ |
| smoke    | 100         | 16 MiB  | ~32 MiB  | CI     |
| standard | 1000        | 256 MiB | ~256 MiB | manual |
| stress   | 10000       | 1 GiB   | ~1 GiB   | manual |

The Parquet files are written by DuckDB itself
(`COPY ... (FORMAT PARQUET, ROW_GROUP_SIZE n, COMPRESSION c)`, on one thread)
from 36 columns of varied types computed from the row number and the seed, so
they need the `duckdb` package but no other dependency. The manifest records,
for each Parquet file, its schema, rows, columns, measured size, row groups and
codecs read back from `parquet_metadata()`, and a `logical_checksum` (MD5 of the
rows in `id` order). The file's SHA-256 is stable for one DuckDB version but may
change when DuckDB changes its Parquet writer; the manifest records the DuckDB
version that wrote it, and `logical_checksum` is the value to compare across
versions.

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

## Tests

```bash
python -m unittest discover -s benchmarks/tests -t .
```

They need only the Python standard library, except the Parquet and Smoke profile
tests, which need the `duckdb` package and are skipped without it. CI
(`bench-unit`) installs `duckdb==1.5.4` and runs them all.
