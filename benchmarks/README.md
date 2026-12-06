# CloudFS benchmarks

The benchmark framework of RFC-BENCH-001 (Epic #66). It is built piece by piece;
this directory currently holds the dataset generators, the runner, the
comparison paths L0, L1 and L2 with their reference workloads, the aggregator
and the Markdown report.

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
`concurrency` (always 1; concurrent workers are the `load` table of W5),
`threads`, `cache_state` (`cold` or `warm`) and a `params` table passed to the
workload. `[defaults]` names the scenario and profile used when the command line
does not. Every configuration error names the invalid key, e.g.
`profiles.smoke.samples: must be >= 1`.

A workload subclasses `benchmarks.runner.workload.Workload`, sets a unique `id`,
implements `setup`, `run_sample` (the only timed call), `verify` (returns a
`Correctness`) and `teardown`, and is registered with
`@benchmarks.runner.workload.register`.

Each run writes `results/<run-id>/`:

- `run.json`: run ID, benchmark version, CloudFS commit SHA (and whether the
  checkout had uncommitted changes), Python, DuckDB and CloudFS versions,
  scenario, profile, workload, concurrency, threads, cache state, iteration
  counts, start and end times, `status`, and `load` (the levels and settings of
  a W5 run, null otherwise).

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

`run.json` and `samples.jsonl` (and `ops.jsonl` of a W5 run) follow
`benchmarks/schema/result-1.2.json` (runs written with 1.0 and 1.1 are still
read). `status` is `running` until the run ends, so a killed run is never taken
for a finished one. A run is `invalid` when any iteration fails its integrity
check, the run is interrupted or the workload raises. Exit status: 0 valid, 1
invalid, 2 configuration or usage error, 130 interrupted. Anything that
aggregates results must read runs through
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

### Access paths (L0, L1 and L2)

The cost of the CloudFS abstraction is measured by running the same workload on
the same dataset through several *access paths* (`benchmarks/paths.py`, RFC
§4.1) and comparing them:

- `local` (L0): DuckDB reads the dataset directory from the local disk, without
  the extension;
- `cloudfs-vfs` (L2): DuckDB with the CloudFS extension reads `vfs://` from the
  run's agent (topology `vfs-local` or `vfs-remote`), which must serve the
  dataset at its root;
- `raw-http` (L1): direct HTTP to the same agent (`benchmarks/transport.py`,
  `http.client`, `GET /v1/stat` and `GET /v1/read` with the bearer token), with
  no DuckDB and no CloudFS, so the cost of the transport and the agent alone. It
  has no SQL engine and runs only `full-transfer`, streaming the file into
  SHA-256; it never retries nor caches;
- `download-then-local` (L1+L0): downloads each file the sample reads through L1
  into the run's temporary directory, again in every sample, then runs the same
  SQL on the copy with a local DuckDB. Its samples record `download_ms`,
  `sql_ms` (from the end of the download to the end of the sample) and
  `total_ms` (the whole sample), so `total_ms >= download_ms + sql_ms`. It reads
  whole files only: the W1 listings and globs do not run on it.

Both L1 paths record their own HTTP counts in `http_metrics`, in the shape of
`cloudfs_metrics_snapshot()` (requests, attempts, bytes received, range
requests), so `bytes_received`, MiB/s and `transfer_fraction` are derived as on
L2. The token is sent in the `Authorization` header only and is written to no
result file.

L0 reads the scenario's `dataset`, so a `vfs-remote` run also needs a local copy
of the dataset the remote agent serves; the manifest check below proves they are
the same. Over HTTPS (`vfs+tls://`) the agent's certificate must be one the
extension trusts by default: a private `CA_CERT` cannot be set here yet.

```bash
python -m benchmarks.datasets generate --profile smoke --out /tmp/smoke
# a scenario with topology = "vfs-local" and dataset = "/tmp/smoke", then:
python -m benchmarks run --config my.toml --scenario vfs-local --profile smoke \
    --workload parquet-full-scan --path local,cloudfs-vfs
# L0, L1, L2 and download-then-local side by side:
python -m benchmarks run --config my.toml --scenario vfs-local --profile smoke \
    --workload full-transfer --path local,raw-http,cloudfs-vfs,download-then-local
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
used (a last-segment `*` and `**`); see #49. For concurrent listings, run them
under a W5 `load` table, with `worker_params` to give each worker its own
folder.

Each sample of a run on paths (result schema 1.1 and later) records:

- `path`, `dataset_manifest_sha256` (the dataset's `manifest.json` read through
  that path, `vfs://` included) and `result` (`rows`, `checksum`);
- `http_metrics` on L2 only: `cloudfs_metrics_snapshot()` of that sample alone,
  since `cloudfs_metrics_reset()` runs before every iteration (warm-up included)
  and the snapshot is read after it, both outside the timed call;
- the metrics `duration_ms`, `time_to_first_row_ms` (until `fetchmany(1)`
  returned), `rows`, `rows_per_second`, `bytes_transferred` and
  `mib_per_second`, plus `bytes_received`, `http_requests` (logical requests),
  `http_attempts` (requests sent, retries included), `stat_requests` and
  `list_requests` (the agent's `stat` and `list` endpoints), `range_requests`,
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
action = "respond"            # forward | delay | respond | timeout | reset | lose_response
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
  agent URLs, and the counts of requests, `forwarded`, `injected`, `delayed`,
  `pre_processing`, `post_processing`, `resets`, `lost_responses` and
  `timeouts`;
- `faults.jsonl`: one line per request received, with its endpoint category, the
  action (`forwarded` or `injected`), the status returned (the agent's, for a
  lost response), the rule that decided, the `fault` and its `phase`;
- per sample, the same counts prefixed with `faults.` (`faults.requests`,
  `faults.resets`, ...). On L2, `faults.requests` equals `http_attempts`: each
  attempt CloudFS made went through the proxy once. The `faults.` prefix is
  reserved.

#### Network faults

To check that retries are safe, the network faults tell a failure *before* the
agent processed the request from one *after* it took effect (`phase` in the log,
`pre_processing` or `post_processing`):

| `action`        | Phase                 | What the client sees                                                   |
| --------------- | --------------------- | ---------------------------------------------------------------------- |
| `reset`         | pre                   | a connection reset; nothing was forwarded                              |
| `lose_response` | post                  | a connection reset after the agent applied the request                 |
| `timeout`       | pre (default) or post | no answer for `hold_ms`, then a close; `phase = "post"` forwards first |
| `respond`       | pre                   | 429 or 503 (above)                                                     |

```toml
seed = 7

[[rules]]
endpoint = "upload/finish"
action = "lose_response"
count = 1

[[rules]]
endpoint = "read"
action = "reset"
probability = 0.3             # intermittent: the same seed, the same failures

[[rules]]
endpoint = "stat"
action = "timeout"
hold_ms = 5000                # longer than the client's timeout
phase = "post"
```

`benchmarks/faultproxy/effects.py` checks the agent's directory after the
writes: `check(root, {path: Expected})` reports each file `missing`,
`duplicated` (its content written twice, or a second copy), `corrupted` (any
other size or SHA-256) or `unexpected`. `test_faultproxy_network.py` uses it to
show that a lost `/v1/upload/finish` answer leaves the file whole or absent,
never duplicated or cut, and that a lost `/v1/upload/chunk` answer is replayed
into a byte-identical file. Changing the retry policy is BENCH-011B (#88).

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

### W4: uploads

Two workloads write one file with `COPY ... TO` on every path: `w4-upload`, a
sequential upload of exactly `params.size_mib` MiB (default 1; 0 writes an empty
file) of known content, and `w4-copy-parquet`, a `COPY` of a generated table of
`params.rows` rows (default 1 000 000) to Parquet. With
`params.overwrite = true` the destination already exists, larger and with other
bytes, before each sample. The RFC sizes are 1, 16, 128 and 512 MiB; run the
larger two by hand.

```bash
python -m benchmarks run --config my.toml --scenario vfs-local --profile smoke \
    --workload w4-upload --path local,cloudfs-vfs   # params = { size_mib = 128 }
```

The paths only read the dataset, so the file is written in a scratch folder of
the dataset, `.bench-w4/<run id>/<path id>/`, removed when the run ends. It
needs `vfs-local`: after each sample, untimed, the file is read back from the
local disk (on L2 the agent's `--root`), and the result is its size and SHA-256.
A sample fails if that is not the expected content, if anything else is left in
the folder, or, on L2, if CloudFS did not finish exactly one upload or aborted
one; so an incomplete upload never counts as a success.

Each sample records `file_bytes` and `bytes_written`; `mib_per_second` is the
bytes sent over the duration (on L2 `bytes_sent`, the snapshot's
`request_bytes_sent`). On L2 it also records `upload_chunks` and their mean size
`upload_chunk_bytes` (8 MiB chunks to the agent), `upload_finish_ms` (the
finish, final chunk included), `upload_finishes` and `upload_aborts`. The peak
memory of the client and the agent and the peak size of DuckDB's
`temp_directory`, where CloudFS spools uploads that need their size up front,
come from the resource sampler (`resources.*`).

### W4: mutations and clean-up

DuckDB has no SQL to move or delete a file, so three workloads reach CloudFS's
`MoveFile` and `RemoveFile` through the `COPY` that calls them, in the same
scratch folder (`vfs-local` on L2):

- `w4-move`: `COPY ... TO` with `USE_TMP_FILE` writes `params.size_mib` MiB
  (default 64 KiB) to a temporary file and moves it over the destination. The
  origin must be gone and the destination must have the origin's SHA-256; on L2
  CloudFS must have moved one file.
- `w4-delete`: `params.files` files (default 16), one per sub-folder, are
  written before each sample, untimed; a `COPY` of no rows with `PARTITION_BY`
  and `OVERWRITE` then removes each one. No file may be left; on L2 CloudFS must
  have removed each. DuckDB removes files, not folders, and no SQL moves or
  removes a folder.
- `w4-abort`: a `COPY` whose query fails with `error()` after `params.size_mib`
  MiB (default 16, more than one 8 MiB chunk), so the upload is aborted after
  some chunks. The destination must not exist and `residual_files` (files left
  in the scratch folder, where a session left open shows as a partial file, plus
  `cloudfs_upload_*` spool files in the client's `temp_directory`) must be 0; on
  L2 CloudFS must have aborted the upload after at least one chunk and finished
  none.

On L2 the samples record `moves`, `move_ms`, `removes` and `remove_ms` from the
metrics snapshot, next to the request counts and, for `w4-abort`,
`upload_aborts` and `upload_chunks`.

### W5: concurrency (closed loop)

A scenario with a `load` table runs its workload as levels of concurrent workers
(BENCH-009A, RFC §5 W5). Each worker is a separate process with its own access
path, so its own DuckDB database, CloudFS caches and HTTP metrics, and repeats
the workload in a closed loop: its next operation starts when the last one ends.
Any workload works: reads (`full-transfer`, `w2-*`, `w3-*`), listings (`w1-*`)
and `w5-write`, below.

```toml
[scenarios.w5]
topology = "vfs-local"
dataset = "/tmp/smoke"

[scenarios.w5.load]
workers = [1, 2, 4, 8, 16]    # one level each; at most max_workers (default 16, ceiling 64)
duration_s = 10               # per level; or ops_per_worker = N, or both
worker_params = [{ dir = "small/flat" }, { dir = "small/deep" }]  # optional, cycled over workers

[scenarios.w5.load.guardrails]
max_error_rate = 0.05         # once min_ops (default 30) operations are done
max_p95_ms = 5000             # once 30 operations are done
max_agent_rss_mib = 1024
max_worker_rss_mib = 2048
```

```bash
python -m benchmarks run --config my.toml --scenario w5 --profile smoke \
    --workload w2-project-1 --path local,cloudfs-vfs [--workers 1,2,4] [--duration 5]
python -m benchmarks summarize results/<run-id>
```

`benchmarks/runner/default.toml` has a `w5-closed` scenario to start from. Each
level runs once per access path, and each (level, path) is one measurement
window:

- the workers start, connect, set up and run the profile's `warmup` operations;
  with `cache_state = "cold"` their CloudFS caches are cleared once, then their
  metrics are reset, and the window starts for all of them at once;
- each operation is timed alone and checked (`verify` counts against the
  window's throughput, not against the operation's latency) and goes to
  `ops.jsonl` with its worker, its start offset in the window and its outcome:
  `ok`, `error` (it raised: counted in the failure rate, the run stays valid) or
  `integrity` (a wrong result: the run is invalid);
- the window ends with its last operation. `samples.jsonl` gets one sample per
  level and path: `duration_ns` is the window, `load` says how many workers,
  operations and failures it had and why it ended (`duration`, `ops`,
  `guardrail`, `timeout`), `http_metrics` is the sum of the workers' snapshots
  over the whole window (not one query), and the metrics are `ops_per_second`,
  `error_rate`, `latency_ms_p50` (`p95` only with 30 operations, `p99` with
  100), the bytes and requests of the window, and the resources of every
  process: `resources.runner.*`, `resources.agent.*`, `resources.worker-N.*` and
  their sum, `resources.workers.*`.

Guardrails are checked every `guard_interval_ms` (default 250) during a level
and once at its end. One that trips stops the workers at once, no level above it
runs, and the run is recorded with a reason such as
`blocked: level 3 (8 workers) on cloudfs-vfs: p95 latency 812.0 ms > max_p95_ms 500 after 412 operations`;
`summarize` classifies it `blocked`. A level that does not end within
`timeout_s` (default `duration_s` + 60) is stopped the same way, and workers
that do not leave within `stop_grace_s` are terminated, then killed, so a run
always ends. A worker that cannot start (within `start_timeout_s`) fails the
run. With only `duration_s`, a worker stops after 100000 operations anyway.

`summary.json` has a `load` section, for a valid run and for a blocked one (the
levels it ran, so the curve up to the guardrail stays visible): per level and
path, `ops_per_s`, `speedup` over the first level, the
`marginal_ops_per_s_per_worker` gained since the previous level, `error_rate`,
the latency statistics, `by_op` and the resources per process. `summarize`
prints the same as a table, followed by the fixed limitation text that comes
with every W5 result: what a level observes is a limit of the environment and
topology recorded with the run, never a quota of CloudFS, the agent or a cloud
provider.

`w5-write` writes one CSV of `params.rows` rows (default 1000) per operation
with `COPY ... TO` through the path, under `.bench-w5/<run-id>/` of the dataset
root, in a folder per worker (`params.layout = "per-worker"`, default) or all in
one (`"shared"`), reads it back and compares its SHA-256 with the same `COPY`
written locally. The files are removed when the run ends, except on a
`vfs-remote` agent; a killed run can leave `.bench-w5/` behind, which the
dataset check then reports as an extra folder.

### W5: arrival rate, mixed workloads and saturation (open loop)

A closed loop hides queues: a slow system just receives fewer requests, and the
wait a real client would have had never shows (*coordinated omission*). With
`mode = "open"` (BENCH-009B) the operations arrive on a fixed schedule instead,
whatever the system does:

```toml
[scenarios.w5-open.load]
mode = "open"
rates = [10, 20, 40, 80]   # operations per second, one level each
pool = 8                   # worker processes that serve them (default 8)
duration_s = 10            # each level schedules round(rate * duration_s) operations
rate_tolerance = 0.1       # default
slo_p95_ms = 250           # for the saturation analysis (default: guardrails.max_p95_ms)
```

Operation k of a level is scheduled `k / rate` seconds after the start of the
window (uniform arrivals, the same on every run). The workers of the pool take
them in order from one shared queue; a worker that takes one early waits for its
time, one that takes it late starts at once. Each operation's latency is
measured from its **scheduled** time:
`latency_ns = offset_ns - scheduled_offset_ns + duration_ns` in `ops.jsonl`, so
above capacity the queue shows in the latency. A level ends when its whole
schedule is served (or a guardrail or `timeout_s` stops it, as in the closed
loop; far above capacity, the p95 guardrail stops a level long before its queue
drains). Its sample records `target_rate`, `achieved_rate` (operations completed
over `max(duration_s, window)`), `rate_respected` (1 when the achieved rate is
within `rate_tolerance` of the target, the documented tolerance), and
`start_lag_ms_*`, how late operations started.

A `mix` table, in either mode, runs several workloads in one level with the
workload `w5-mix`; each operation's type is drawn from the weights with a seeded
generator (`seed`, default 1), so two runs draw the same sequence:

```toml
[scenarios.w5-open.load.mix]
w2-project-1 = 0.7
w1-ls = 0.2
w5-write = 0.1
```

```bash
python -m benchmarks run --config my.toml --scenario w5-open --workload w5-mix \
    --path local,cloudfs-vfs [--rates 10,20,40] [--duration 5]
```

Every operation records its type (`op` in `ops.jsonl`); a mixed level's sample
has `op.<type>.ops`, `op.<type>.error_rate` and `op.<type>.latency_ms_*`, and
the summary's `by_op` the same per level, so the effect of one operation type on
the others shows as the load grows. Each type must return the same logical
result on every path and level.

The summary's `load.saturation` analyses the levels of each path: `sustainable`
is the highest level that met the p95 SLO, the `max_error_rate` guardrail and,
in an open loop, its rate within the tolerance; `saturated_at` is the first that
did not, with why; `marginal` is the throughput gained between consecutive
levels, per operation per second offered (1.0 while the system keeps up) or, in
a closed loop, per worker added. A level with fewer than 30 operations has no
p95: it is listed in `not_judged`, neither sustainable nor saturated.
`summarize` prints it under the table. Like every W5 result, it describes the
environment and topology recorded with the run, not a quota.

## Summaries

```bash
python -m benchmarks summarize results/<run-id> [results/<run-id> ...]
```

writes `results/<run-id>/summary.json` (schema
`benchmarks/schema/summary-1.3.json`). Every run gets a summary with a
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
