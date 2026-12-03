# CloudFS benchmarks

The benchmark framework of RFC-BENCH-001 (Epic #66). It is built piece by piece;
this directory currently holds the dataset generators, the runner, the
comparison paths L0 and L2 with their reference workloads, the aggregator and
the Markdown report.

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

The small files of each profile include `small/deep`, a chain of six folders
with one file in each, and `small/empty`, a folder with nothing in it
(`empty_dirs`). The largest flat folder holds 73 files in Smoke, 993 in Standard
and 4993 in Stress, which is five pages of the agent's listing.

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
  nanoseconds, its integrity check and the workload's metrics, plus the resource
  metrics below. Warm-up iterations are not written.

- `resources.json`: how resources were sampled (interval, number of readings,
  mean cost of a reading, watched PIDs and temporary directory), what could not
  be read and why, and the agent's exit status.

- `environment.json`: where the run ran (RFC §7.1): topology, OS, kernel,
  architecture, CPU, memory, the data directory and its filesystem, the network
  round-trip time to the agent (`network_rtt_ms`: median and samples of
  `rtt_pings` pings), the agent version, and the Python, DuckDB, extension and
  agent binary versions or SHA-256. A value this platform cannot provide is
  `null` and `unavailable` says why. The agent token is never written.

`run.json` and `samples.jsonl` follow `benchmarks/schema/result-1.1.json` (runs
written with 1.0 are still read). `status` is `running` until the run ends, so a
killed run is never taken for a finished one. A run is `invalid` when any
iteration fails its integrity check, the run is interrupted or the workload
raises. Exit status: 0 valid, 1 invalid, 2 configuration or usage error, 130
interrupted. Anything that aggregates results must read runs through
`benchmarks.runner.results.load_for_aggregation`, which refuses every run that
is not `valid` and complete.

### Resources

During every measured iteration a background thread reads `/proc/<pid>/` of the
client (the runner's Python and DuckDB process) and, for `vfs-local`, of the
agent, every `resource_interval_ms` (scenario key, default 50). Each sample
gets, per process, `resources.<client|agent>.rss_peak_bytes`, `rss_hwm_bytes`,
`cpu_user_s`, `cpu_system_s`, `io_read_bytes`, `io_write_bytes`, `open_fds_peak`
and `tcp_connections_peak`, plus `resources.temp_dir_peak_bytes`, the peak size
of `ctx.temp_dir` (the scenario's `temp_dir`, or a folder of the run's working
directory). CPU and I/O cover the iteration only; peaks are the highest values
read during it. Being numeric metrics, they are aggregated like any other.

Where a value cannot be read (no `/proc` outside Linux, an agent on another
host), it is left out and `resources.json` says why; the run does not fail. One
reading of a process costs about 1.2 ms on WSL2, almost all of it the TCP
tables, which are read only for processes that hold sockets; that is about 5% of
one core at 50 ms. `resources.json` records the cost measured in each run. The
`resources.` metric prefix is reserved.

### Topologies

A scenario's `topology` says how the workload reaches CloudFS:

- `none` (default): no agent.
- `vfs-local`: the runner starts a `cloudfs-agent` on a free loopback port
  (`$CLOUDFS_AGENT`, or built from `agent/` with `go build`), serving the
  scenario's `dataset` directory or an empty folder, checks it with `/v1/ping`,
  and stops it when the run ends, including after an error or Ctrl-C.
- `vfs-remote`: an agent you run elsewhere; the endpoint comes from the
  scenario's `endpoint` or `$CLOUDFS_VFS_ENDPOINT`, the token from
  `$CLOUDFS_VFS_TOKEN` (or the variable named by `token_env`).

```bash
python -m benchmarks run --scenario vfs-local --workload noop
CLOUDFS_VFS_ENDPOINT=https://vps:8765 CLOUDFS_VFS_TOKEN=... \
    python -m benchmarks run --scenario vfs-remote --workload noop
```

A scenario with `dataset = "<dir>"` has that directory checked against its
`manifest.json` before anything starts; a mismatch makes the run invalid without
a single iteration. The workload gets the agent as `ctx.endpoint` (`url`,
`token`, `vfs_base`, `agent_version`) and the dataset as `ctx.dataset`. A
workload that sets `needs_extension = True` refuses to start unless
`$CLOUDFS_EXTENSION` or a build of the checkout exists.

### Access paths (L0 and L2)

The cost of the CloudFS abstraction is measured by running the same workload on
the same dataset through several *access paths* (`benchmarks/paths.py`, RFC
§4.1) and comparing them:

- `local` (L0): DuckDB reads the dataset directory from the local disk, without
  the extension;
- `cloudfs-vfs` (L2): DuckDB with the CloudFS extension reads `vfs://` from the
  run's agent (topology `vfs-local` or `vfs-remote`), which must serve the
  dataset at its root.

L0 reads the scenario's `dataset`, so a `vfs-remote` run also needs a local copy
of the dataset the remote agent serves; the manifest check below proves they are
the same. Over HTTPS (`vfs+tls://`) the agent's certificate must be one the
extension trusts by default: a private `CA_CERT` cannot be set here yet.

```bash
python -m benchmarks.datasets generate --profile smoke --out /tmp/smoke
# a scenario with topology = "vfs-local" and dataset = "/tmp/smoke", then:
python -m benchmarks run --config my.toml --scenario vfs-local --profile smoke \
    --workload parquet-full-scan --path local,cloudfs-vfs
```

`--dataset <dir>` replaces the scenario's `dataset`, so the bundled scenarios
work without a configuration file of your own:

```bash
python -m benchmarks run --scenario vfs-local --profile smoke --dataset /tmp/smoke \
    --workload parquet-full-scan --path local,cloudfs-vfs
```

`--path` (or a scenario's `paths = ["local", "cloudfs-vfs"]`) runs each
iteration once per path, the paths alternating, so `samples_planned` is the
profile's `samples` times the number of paths. Each path has its own DuckDB
database with the scenario's `threads`. With `cache_state = "cold"` DuckDB's
external file cache is off and L2 runs `cloudfs_clear_cache()` before each
iteration; the operating system's page cache is not dropped.

Two reference workloads use paths and take their file and its expected result
from the manifest (`params.file` chooses another file):

- `full-transfer`: the whole largest `binary` file through `read_blob`; its
  result is one row whose checksum is the file's SHA-256;
- `parquet-full-scan`: every row and column of the largest Parquet file; its
  result is the row count and the manifest's `logical_checksum`.

### W1: namespace

Six workloads measure metadata operations on one folder, `params.dir` (default:
`small` for the recursive ones, otherwise the folder with the most files
directly in it):

| Workload            | L2 (`cloudfs-vfs`)           | L0 (`local`)      |
| ------------------- | ---------------------------- | ----------------- |
| `w1-stat`           | `stat()` of each file in it  | `os.stat`         |
| `w1-ls`             | `ls(dir)`                    | `os.scandir`      |
| `w1-ls-recursive`   | `ls(dir, recursive := true)` | `os.walk`         |
| `w1-du`             | `du(dir)`                    | `os.walk`, summed |
| `w1-glob`           | `glob('<dir>/*')`            | the same SQL      |
| `w1-glob-recursive` | `glob('<dir>/**')`           | the same SQL      |

```bash
python -m benchmarks run --config my.toml --scenario vfs-local --profile smoke \
    --workload w1-ls-recursive --path local,cloudfs-vfs
```

Every listing is compared with the manifest's files and folders, empty folders
included. A duplicate, a missing entry or an extra one fails the sample, and the
two paths must agree on the entry count and checksum. Each sample records
`entries`, `files`, `files_per_second` and `depth` (the most path segments below
the folder); on L2 also `http_requests_per_row`, the requests per entry
discovered. With `cache_state = "cold"`, each `ls()` of a folder of N entries
makes ceil(N / 1000) listing requests. Run one folder per run to separate the
results by depth and size. Only the glob patterns the code supports today are
used (a last-segment `*` and `**`); see #49. Concurrent listings come with
BENCH-009A.

Each sample of a run on paths (result schema 1.1) records:

- `path`, `dataset_manifest_sha256` (the dataset's `manifest.json` read through
  that path, `vfs://` included) and `result` (`rows`, `checksum`);
- `http_metrics` on L2 only: `cloudfs_metrics_snapshot()` of that sample alone,
  since `cloudfs_metrics_reset()` runs before every iteration (warm-up included)
  and the snapshot is read after it, both outside the timed call;
- the metrics `duration_ms`, `time_to_first_row_ms` (until `fetchmany(1)`
  returned), `rows`, `rows_per_second`, `bytes_transferred` and
  `mib_per_second`, plus `bytes_received`, `http_requests` (logical requests),
  `http_attempts` (requests sent, retries included), `range_requests`,
  `range_bytes_requested` and `range_bytes_received` on L2, and
  `transfer_fraction`, the bytes received over the physical size of the file
  read, when the workload gives that size, and `open_latency_ms` when the sample
  opened a file. `mib_per_second` is `bytes_transferred` over the duration,
  never the size of the SQL result: on L2 the bytes are the snapshot's
  `response_bytes_received`; on L0, which transfers nothing, they are the size
  of the files the sample read, from the manifest.

The run is `invalid` when a path read a manifest other than the validated one or
when the paths disagree on the row count or checksum of any sample. `run.json`
records `topology` and `paths`, and `environment.json` where the run ran.
`summarize` aggregates each path on its own, in `by_path`.

### W2: analytical reads

Six workloads on one Parquet file (`params.file`; default: the largest) measure
whether projections and filters reduce the bytes transferred:

| Workload              | Query                                                       |
| --------------------- | ----------------------------------------------------------- |
| `w2-full-scan`        | every row and column, streamed to the client                |
| `w2-project-1`        | one column (`params.columns`, default `int64_01`)           |
| `w2-project-4`        | four columns (default: an integer, a float, two strings)    |
| `w2-project-all`      | every column, aggregated in DuckDB                          |
| `w2-filter-selective` | rows whose `id` is in 1% of the file (`params.selectivity`) |
| `w2-filter-empty`     | `id < 0`: no row                                            |

```bash
python -m benchmarks run --config my.toml --scenario vfs-local --profile smoke \n    --workload w2-project-1 --path local,cloudfs-vfs
```

The logical result is the row count and the XOR of DuckDB's `hash()` of every
projected row, so `w2-full-scan` and `w2-project-all` agree. It costs one hash
per row; an MD5 per row would make the run CPU-bound rather than I/O-bound.
`hash()` may change between DuckDB versions, so the expected value is computed
when the run starts, over the local dataset; the row count comes from the
manifest. Each sample records `columns_projected` and `file_row_groups`, and on
L2 the range reads and `transfer_fraction` above. The filters use `id`, which is
the row number, so the row groups' statistics can skip what does not match. Use
`params.file` for files of other sizes and row groups.

### Fault injection

> For tests and benchmarks only. Results under injected faults measure CloudFS's
> retry policy, not the capacity or quotas of any server.

A `vfs-local` scenario with a `faults` rules file puts a reverse proxy
(`benchmarks/faultproxy`, standard library `asyncio`) between CloudFS and the
agent. Per request, the rules forward it, delay it and then forward it, or
answer 429 or 503 without forwarding, so the agent never sees it, with or
without `Retry-After` in seconds or as an HTTP-date:

```toml
seed = 1                      # the same seed gives the same choices

[[rules]]
endpoint = "read"             # /v1/<op> category, a list of them, or "*"
action = "respond"            # forward | delay | respond
status = 429                  # 429 or 503
retry_after = 1
retry_after_format = "seconds"  # or "http-date"
probability = 0.3             # optional; also count = N
```

```bash
python -m benchmarks run --scenario vfs-local-proxy --workload full-transfer \
    --path cloudfs-vfs [--faults my-rules.toml]
```

The bundled `vfs-local-proxy` scenario uses
`benchmarks/faultproxy/examples/throttle.toml`; `--faults` replaces the file
with another one, for any `vfs-local` scenario. The first rule that matches and
still applies decides; anything else is forwarded. The proxy only forwards to a
loopback address or to the VFS endpoint it was configured with, never to another
host, and the RTT is still measured to the agent itself.

The run directory gets:

- `faults.json`: the rules file, its SHA-256, the seed, the rules, the proxy and
  agent URLs, and the counts of requests, `forwarded`, `injected` and `delayed`;
- `faults.jsonl`: one line per request received, with its endpoint category, the
  action (`forwarded` or `injected`), the status returned and the rule that
  decided;
- per sample, `faults.requests`, `faults.forwarded`, `faults.injected` and
  `faults.delayed`. On L2, `faults.requests` equals `http_attempts`: each
  attempt CloudFS made went through the proxy once. The `faults.` prefix is
  reserved.

Timeouts, connection resets and lost responses come with BENCH-010B.

### W3: sequential reads

Three workloads read one whole file through DuckDB's readers: `w3-csv`
(`read_csv` with the manifest's columns and a fixed dialect), `w3-json`
(`read_json` of an NDJSON or JSON array file) and `w3-blob` (`read_blob`). The
file is `params.file`, or the one of the format nearest `params.size_mib`
(within 25%), or the largest. Smoke has each format at about 1 and 16 MiB,
Standard at about 256 MiB, and Stress has a 1 GiB binary.

```bash
python -m benchmarks run --config my.toml --scenario vfs-local --profile smoke \n    --workload w3-csv --path local,cloudfs-vfs   # params = { size_mib = 16 }
```

The result is the row count and the XOR of DuckDB's `hash()` of every row, or
for a blob its length and the `hash()` of its content: cheap, so the run
measures I/O, not CPU. The expected value is computed over the local dataset
when the run starts and checked against the manifest's rows or size. Each sample
records `file_bytes`; `mib_per_second` is the bytes transferred over the
duration (on L2 the bytes received). On L2, `open_latency_ms` is the mean time
CloudFS took to open the file (`fs_open` counters); on L0 use
`time_to_first_row_ms`. CPU and memory are in `resources.json`.

## Summaries

```bash
python -m benchmarks summarize results/<run-id> [results/<run-id> ...]
```

writes `results/<run-id>/summary.json` (schema
`benchmarks/schema/summary-1.1.json`). Every run gets a summary with a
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

## Reports and comparisons

```bash
python -m benchmarks report results/<run-id> [--baseline results/<other-run-id>] [--output report.md]
```

writes `results/<run-id>/report.md` with the ten sections of RFC §12:
environment (every key of `run.json` and `environment.json`, and the dataset's
manifest SHA-256), baselines (each path's median duration over L0's), latency,
throughput, requests and bytes, retries and throttling (the counters of each
sample's `http_metrics`, summed per path, and the fault proxy's counts),
resources, integrity, limitations and the comparison. A section without data
says "Not executed in this run" and why; a run that is not `valid` has its
reasons and no statistics. Statistics come from `summary.json` (computed the
same way when `summarize` has not run). The report holds no time of its own and
no path of the results directory, so the same result files always give the same
bytes.

`--baseline` compares the run with an earlier one, metric by metric and path by
path, as median ± MAD with the difference of the medians, and says whether the
difference is within the spread (at most the sum of the two MADs). It never says
a run regressed: one run per side cannot show that (RFC §13); repeat both before
concluding anything. Two runs are compared only when both are valid and they
match in workload, paths, cache state, threads, concurrency and parameters,
DuckDB version, dataset (manifest SHA-256), topology, and environment (OS,
architecture, CPU model and cores, memory, filesystem of the data). Otherwise
the comparison section and the standard error list every difference. Exit
status: 0, or 1 when the run is not valid or the comparison is refused (the
report is still written), 2 when a directory does not exist.

## Running benchmarks

### Where benchmarks run

| Where                   | When                                                                          | Profile | Gate                            |
| ----------------------- | ----------------------------------------------------------------------------- | ------- | ------------------------------- |
| *Benchmark smoke (VFS)* | pull requests that change `src/`, `agent/` or `benchmarks/`, pushes to `main` | smoke   | integrity and functional errors |
| *Benchmark* workflow    | by hand, and Mondays at 03:17 UTC (Standard)                                  | any     | none                            |
| Your machine or a VPS   | by hand, with the runbooks below                                              | any     | none                            |

No routine compares a number with a threshold or blocks a pull request on
performance: hosted runners are shared and noisy, and the numbers describe one
environment only (see Limitations below).

### The Benchmark workflow

`.github/workflows/benchmark.yml` builds the extension for linux_amd64 from the
chosen ref, generates the profile's dataset and runs each workload through
`.github/scripts/bench_run.sh`, which runs, summarizes and reports every
workload and uploads `results/` as the `bench-results` artifact (kept 90 days).
Its inputs are the profile, the comma-separated workloads, the scenario
(`vfs-local`, or `vfs-local-proxy` for fault injection), the access paths and,
optionally, the ID of an earlier Benchmark run to compare with:

```bash
gh workflow run benchmark.yml --ref main -f profile=standard \
    -f workloads=parquet-full-scan,w2-project-1,w3-csv -f scenario=vfs-local
gh run download <run-id> --name bench-results --dir results
```

The run's summary page lists each workload, its classification and the
comparison. The workflow fails only when a run is invalid or failed. The weekly
schedule runs Standard with `parquet-full-scan`, `w1-ls-recursive`,
`w2-project-1` and `w3-csv`, and only in `trouchet/cloudfs`, never in a fork.

`bench_run.sh` takes its settings from `BENCH_*` variables (see its header) and
runs the same way on your machine:

```bash
BENCH_PROFILE=smoke BENCH_WORKLOADS=parquet-full-scan,w1-ls .github/scripts/bench_run.sh
```

### Runbook: local (`vfs-local`)

From a fresh clone, on Linux:

1. Build the extension (`make release`, which takes long the first time), or
   download the `cloudfs-v1.5.4-extension-linux_amd64` artifact of a CI run
   (`gh run download <run-id> -n cloudfs-v1.5.4-extension-linux_amd64`) and
   point `CLOUDFS_EXTENSION` at its `cloudfs.duckdb_extension`.

1. Make a Python 3.11+ virtual environment with the `duckdb` package of the
   DuckDB version the extension was built for (`duckdb==1.5.4` for the CI
   artifact; the version of the `duckdb` submodule for a local build):

   ```bash
   python3 -m venv .venv && . .venv/bin/activate && pip install duckdb==1.5.4
   ```

1. Make the agent available: Go on the `PATH` (the runner builds `agent/`), or
   `export CLOUDFS_AGENT=/path/to/cloudfs-agent`.

1. Generate and check the dataset:

   ```bash
   python -m benchmarks.datasets generate --profile smoke --out /tmp/smoke
   python -m benchmarks.datasets.manifest /tmp/smoke
   ```

1. Run, summarize and report:

   ```bash
   python -m benchmarks run --scenario vfs-local --profile smoke --dataset /tmp/smoke \
       --workload parquet-full-scan --path local,cloudfs-vfs
   python -m benchmarks summarize results/<run-id>
   python -m benchmarks report results/<run-id>
   ```

   The first command prints `results/<run-id>`. Exit status 0 means a valid run;
   read `results/<run-id>/report.md`.

1. To compare with an earlier run of the same workload on the same machine, add
   `--baseline results/<earlier-run-id>` to `report`.

Close other heavy programs while it runs, and keep the machine on mains power:
the resource readings in `report.md` show what else competed for the CPU only
indirectly.

### Runbook: remote (`vfs-remote`)

The agent runs on a VPS; the runner, DuckDB and the L0 path run on your machine,
so L2 crosses the network.

1. On the VPS (Debian, Ubuntu or a RHEL family distribution), build or copy the
   agent: `cd agent && GOOS=linux GOARCH=amd64 go build -o cloudfs-agent .` on
   your machine, then `scp cloudfs-agent vps:/usr/local/bin/`. Then follow
   `agent/setup.sh` from the "Create user and directories" step (as root): it
   creates the `cloudfs` user, `/etc/cloudfs/env` with a random `CLOUDFS_TOKEN`
   and `CLOUDFS_ROOT=/data`, a self-signed certificate, and installs
   `agent/cloudfs-agent.service`. The script's download step points at a release
   URL that does not publish the agent yet; skip it when you copied the binary.

1. Put the dataset on the VPS, byte for byte the one you will read locally, so
   both paths read the same manifest:

   ```bash
   python -m benchmarks.datasets generate --profile standard --out /tmp/standard
   rsync -a /tmp/standard/ vps:/data/
   ```

   The agent serves `/data` at its root, which is what L2 expects. The run is
   invalid if the two `manifest.json` differ.

1. Reach the agent. The runner cannot trust a private CA yet (see Access paths),
   so either:

   - keep the agent on loopback and use an SSH tunnel: set
     `CLOUDFS_BIND=127.0.0.1` in `/etc/cloudfs/env`, override the unit's
     `ExecStart` without `--tls --cert --key` (`systemctl edit cloudfs-agent`),
     restart it, then `ssh -N -L 8765:127.0.0.1:8765 vps` and use
     `CLOUDFS_VFS_ENDPOINT=http://127.0.0.1:8765` (the tunnel's encryption is
     then part of what you measure), or
   - give the agent a certificate from a public CA for the VPS's host name
     (`/etc/cloudfs/cert.pem` and `key.pem`) and use
     `CLOUDFS_VFS_ENDPOINT=https://<host>:8765`.

1. Run with the token from `/etc/cloudfs/env`; it is never written to the
   results:

   ```bash
   export CLOUDFS_VFS_ENDPOINT=http://127.0.0.1:8765 CLOUDFS_VFS_TOKEN=<token>
   python -m benchmarks run --scenario vfs-remote --profile standard --dataset /tmp/standard \
       --workload w2-project-1 --path local,cloudfs-vfs
   python -m benchmarks summarize results/<run-id> && python -m benchmarks report results/<run-id>
   ```

1. Check the round-trip time: `environment.json` records `network_rtt_ms`, the
   median of `rtt_pings` requests to `/v1/ping` (scenario key, default 10)
   before the run, and the report shows it under Environment. Note it with the
   results; a comparison between runs whose RTT differs a lot says more about
   the network than about CloudFS. `ping <vps>` gives the ICMP round trip for
   reference.

Resource readings cover only the local client: the agent's process is on another
host and `resources.json` says so.

### Reading the results

- Start with Integrity: only a `valid` run has statistics. `invalid` means an
  integrity check failed (fix the cause, do not use the numbers); `failed` means
  a workload error or an interruption.
- Every statistic is median ± MAD over the samples of one path. p95 and p99
  appear only from 30 and 100 samples (Standard and Stress).
- Baselines put L2 next to L0: the ratio is the cost of going through CloudFS
  and the agent, not the cost of a cloud provider.
- Requests and bytes, and Retries and throttling, come from the extension's own
  counters for each sample: requests per row, bytes received over the file's
  size (`transfer_fraction`), retries and the waits they caused.
- A comparison says whether a difference is within the spread of the two runs.
  It never says one version is slower or faster: repeat both runs (several
  times, alternating them) before drawing a conclusion.

### Limitations

- The VFS agent is not a cloud provider. It has no quotas, no throttling and no
  provider latency, so these results are not the quotas or the capacity of
  Graph, Drive, Dropbox or any other provider; nor are they a universal capacity
  of CloudFS. Fault injection shows how the retry policy behaves under 429/503
  responses that the proxy makes up.
- Results belong to one environment: machine, operating system, filesystem,
  network, DuckDB and extension versions. `report --baseline` refuses to compare
  runs from different ones.
- Hosted runners differ from run to run (CPU model, neighbours), so the
  workflow's comparisons are often refused or noisy; keep the history that
  matters on one controlled machine.
- The page cache is not dropped between iterations; `cold` clears DuckDB's and
  CloudFS's caches only.
- SFTP and cloud providers are not benchmarked yet (RFC §19).

### Results history

- Every run of *Benchmark smoke (VFS)* and of the Benchmark workflow keeps its
  results as an artifact (`bench-smoke-results`, 90 days by default for the
  repository; `bench-results`, 90 days).

- For each release, a maintainer runs the Benchmark workflow on the tag with the
  Standard profile, and attaches its artifact to the GitHub release, named after
  the tag and profile:

  ```bash
  gh workflow run benchmark.yml --ref v0.3.0 -f profile=standard \
      -f workloads=parquet-full-scan,w1-ls-recursive,w2-project-1,w3-csv
  gh run download <run-id> --name bench-results --dir bench-results-v0.3.0-standard
  zip -r bench-results-v0.3.0-standard.zip bench-results-v0.3.0-standard
  gh release upload v0.3.0 bench-results-v0.3.0-standard.zip
  ```

  Each run directory in it holds `run.json`, `samples.jsonl`,
  `environment.json`, `resources.json`, `summary.json` and `report.md`, so the
  report can be rebuilt and compared later.

- Runs on a controlled machine (your own, or a VPS) are kept the same way, one
  folder per machine and release, e.g. `bench-history/<machine>/v0.3.0/`.

- To compare two releases, download both and report one against the other, run
  by run of the same workload:

  ```bash
  gh release download v0.2.0 -p 'bench-results-*' && unzip bench-results-v0.2.0-standard.zip
  python -m benchmarks report bench-results-v0.3.0-standard/<run-id> \
      --baseline bench-results-v0.2.0-standard/<run-id>
  ```

  or pass `baseline_run` to the workflow. The comparison is refused, with the
  reasons, when the runs differ in configuration, DuckDB version, dataset,
  topology or environment.

## Tests

```bash
python -m unittest discover -s benchmarks/tests -t .
```

The tests that start a real agent need `$CLOUDFS_AGENT` or Go on the `PATH` and
are skipped otherwise.

In CI, *Benchmark smoke (VFS)* also runs `parquet-full-scan` on the Smoke
dataset through L0 and L2 (the `--dataset` command of "Access paths") on every
pull request that changes `src/`, `agent/` or `benchmarks/` and on every push to
`main`, with the extension built for linux_amd64, then `summarize`, and uploads
`results/` as the `bench-smoke-results` artifact. It fails only on an invalid or
failed run, never on a performance number.

They need only the Python standard library, except the Parquet and Smoke profile
tests, which need the `duckdb` package and are skipped without it. CI
(`bench-unit`) installs `duckdb==1.5.4` and runs them all.
