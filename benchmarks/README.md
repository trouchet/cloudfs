# CloudFS benchmarks

The benchmark framework of RFC-BENCH-001 (Epic #66). It is built piece by piece;
this directory currently holds the dataset generators.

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

## Tests

```bash
python -m unittest discover -s benchmarks/tests -t .
```

They need only the Python standard library and run in CI (`bench-unit`).
