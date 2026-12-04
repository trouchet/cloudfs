# Changelog

All notable changes to CloudFS are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## Unreleased

### Added

- Benchmarks: a *Benchmark* workflow, run by hand with a profile, workloads,
  scenario, access paths and an optional earlier run to compare with, and every
  Monday on the Standard profile in the main repository only. It runs,
  summarizes and reports each workload (`.github/scripts/bench_run.sh`, usable
  locally) and keeps `results/` as the `bench-results` artifact; it gates
  nothing. `benchmarks/README.md` gains step-by-step local and remote (VPS)
  runbooks, how to read the results, their limitations and where release results
  are kept (#92).
- Benchmarks in CI: *Benchmark smoke (VFS)* runs `parquet-full-scan` on the
  Smoke dataset through L0 and L2 with the extension built for linux_amd64, on
  pull requests that change `src/`, `agent/` or `benchmarks/`, and keeps
  `results/` as the `bench-smoke-results` artifact. Only an invalid or failed
  run fails it, never a performance number; it is part of *CI result*. `run`
  gains `--dataset <dir>` to replace the scenario's dataset (#91).
- Benchmarks: `python -m benchmarks report results/<run-id>` writes `report.md`
  with the ten sections of RFC-BENCH-001 §12 (environment, baselines, latency,
  throughput, requests and bytes, retries and throttling, resources, integrity,
  limitations, comparison); a section without data says it was not executed.
  `--baseline results/<other>` compares two runs as median ± MAD only when their
  configuration, DuckDB version, dataset, topology and environment match, and
  otherwise refuses with the reasons. The report is reproducible byte for byte
  from the result files and never declares a regression from a single run (#90).
- Benchmarks in CI: *Benchmark smoke (VFS)* runs `parquet-full-scan` on the
  Smoke dataset through L0 and L2 with the extension built for linux_amd64, on
  pull requests that change `src/`, `agent/` or `benchmarks/`, and keeps
  `results/` as the `bench-smoke-results` artifact. Only an invalid or failed
  run fails it, never a performance number; it is part of *CI result*. `run`
  gains `--dataset <dir>` to replace the scenario's dataset (#91).
- Benchmarks: W5 open loop, mixed workloads and saturation analysis. With
  `mode = "open"` (or `--rates 10,20,40`) each level schedules operations at a
  fixed arrival rate, served by a pool of workers, and measures latency from the
  scheduled time, so queueing shows; each level records its achieved rate and
  whether it kept the target within the documented tolerance (10% by default). A
  `mix` table with `--workload w5-mix` runs several workloads in seeded
  proportions, reported per operation type. The summary's `load.saturation`
  gives the highest level within a p95 SLO, the first that was not, and the
  marginal gain between levels. Summary schema 1.3 (#84).
- Benchmarks: W5 closed-loop concurrency. A scenario's `load` table (or
  `--workers 1,2,4,8,16 --duration 10`) runs any workload in levels of
  concurrent worker processes, each with its own DuckDB, on every access path.
  Each level records its throughput, failure rate, latency percentiles (only
  with enough operations) and the resources of every process; every operation
  goes to `ops.jsonl`. Guardrails on error rate, p95 latency and agent and
  worker memory, plus level timeouts, stop the load and record why (a `blocked`
  run). New `w5-write` workload for concurrent writes. Result schema 1.2 and
  summary schema 1.2 add the load fields (#83).
- Benchmarks: network faults in the fault proxy. Rules can `reset` a request
  before it reaches the agent, forward it and `lose_response`, or hold it past
  the client's timeout (`timeout`, before or after forwarding), always or
  intermittently from the seed. The log and the per-sample counts tell failures
  before processing from those after it, and `benchmarks/faultproxy/effects.py`
  checks the agent's directory for duplicated, corrupted, missing or unexpected
  files after a retry (#86).
- Benchmarks: the L1 access paths. `raw-http` reads a file straight from the
  agent over HTTP (`benchmarks/transport.py`, no DuckDB, no CloudFS) and runs
  `full-transfer`; `download-then-local` downloads each file through L1 and runs
  the same SQL on the local copy, recording `download_ms`, `sql_ms` and
  `total_ms` per sample. Both record their own HTTP counts, are checked against
  the manifest and the other paths like L0 and L2, and never write the token
  (#77).
- Benchmarks: W4 mutation workloads `w4-move`, `w4-delete` and `w4-abort`, on L0
  and L2, through the `COPY` statements that make DuckDB move, remove or abort a
  file. After a move the destination must have the origin's SHA-256; after a
  delete no file may be left; after an abort the destination must be gone and
  `residual_files` (files left on the agent's root and spool files on the
  client) must be 0, or the sample fails. L2 samples record moves, removes and
  their time (#82).
- Benchmarks: W4 upload workloads `w4-upload` (exactly `params.size_mib` MiB of
  known content, 0 for an empty file) and `w4-copy-parquet`, with
  `params.overwrite`, on L0 and L2. Each file is read back from disk and its
  SHA-256 checked; a wrong or partial file, a leftover file or an upload CloudFS
  did not finish fails the sample. L2 samples record the bytes sent, the chunk
  count and mean size, and the finish time. Workloads gain untimed
  `prepare_sample` and `complete_sample` hooks around each sample (#81).
- Benchmarks: W3 sequential-read workloads `w3-csv`, `w3-json` and `w3-blob`,
  which read a whole file of about 1, 16 or 256 MiB (`params.size_mib`) on L0
  and L2 with a cheap checksum. L2 samples record `open_latency_ms` from the
  metrics snapshot. Smoke now has CSV, NDJSON and binary files of 1 and 16 MiB,
  and Standard has CSV and NDJSON files of 256 MiB (#80).
- Benchmarks: W2 analytical workloads on Parquet, `w2-full-scan`,
  `w2-project-1`, `w2-project-4`, `w2-project-all`, `w2-filter-selective` and
  `w2-filter-empty`, on L0 and L2. Their checksum is an XOR of DuckDB's row
  hashes, not an MD5 per row, so they measure I/O. L2 samples now record range
  requests, bytes requested and received, and `transfer_fraction`, the bytes
  received over the file's physical size (#79).
- Benchmarks: a fault-injection proxy between CloudFS and a local
  `cloudfs-agent` (`benchmarks/faultproxy`, `--scenario vfs-local-proxy` or
  `--faults <rules.toml>`). Seeded rules delay requests or answer 429/503, with
  `Retry-After` in seconds or as an HTTP-date, without reaching the agent. Each
  run records the rules and a log of every request (`faults.json`,
  `faults.jsonl`), and each sample records the proxy's counts next to the new
  `http_attempts` metric. The upstream must be loopback or the configured VFS
  endpoint. For tests and benchmarks only (#85).
- Benchmarks: W1 namespace workloads `w1-stat`, `w1-ls`, `w1-ls-recursive`,
  `w1-du`, `w1-glob` and `w1-glob-recursive`, on L0 and L2. Each listing is
  checked against the manifest (no duplicate, missing or extra entry) and
  records files per second, depth and, on L2, requests per entry. The dataset
  profiles gain a deep folder chain and an empty folder (`empty_dirs`), and the
  Stress profile has a folder of five listing pages (#78).
- [Credentials guide](docs/CREDENTIALS.md#token-lifecycle-and-revocation): how
  long each provider's tokens last, what happens when a refresh fails, how to
  switch account, remove a stored refresh token or revoke CloudFS's access, and
  how to use the interactive logins from Jupyter, GUI tools and other clients
  without a terminal (#61).
- `cloudfs_sftp_timeout` (seconds, default 30, database-wide): how long an
  `sftp://` connection waits for the server at each step before the operation
  fails (#104). See [Timeouts](README.md#timeouts).
- [Capability matrix](docs/CAPABILITIES.md): what each backend does, with the
  evidence level per cell.
- Experimental HTTP metrics for the benchmarks: `SET cloudfs_metrics = true`
  counts the requests, attempts, statuses, retries, bytes and durations of every
  HTTP scheme; `cloudfs_metrics_snapshot()` returns them as versioned JSON
  (`schema_version` "1.0") and `cloudfs_metrics_reset()` zeroes them. Off by
  default; the names and output may change without notice (#68).
- The metrics snapshot also counts the file system operations DuckDB asks for,
  for every scheme: calls and total duration of each (`fs_open_total`,
  `fs_read_total`, `fs_glob_total`, ...), the bytes handed to DuckDB
  (`fs_read_bytes`) and the upload chunks sent (`fs_upload_chunks_total`) (#69).
  See [Metrics](README.md#metrics-experimental).
- The metrics snapshot also counts the metadata cache: hits, misses, expirations
  and evictions of the item, download URL and root caches
  (`cache_metadata_hits_total`, ...) and its invalidations, with a documented
  cold/warm procedure (`cloudfs_clear_cache()` then `cloudfs_metrics_reset()`).
  The cache holds metadata only, never file contents (#70).
- `cloudfs-agent` flags `--bind` (listen address), `--allow-root-export` and
  `--allow-plaintext` (#98; see Changed).
- Benchmark comparison paths L0 (`local`) and L2 (`cloudfs-vfs`) and the
  reference workloads `full-transfer` and `parquet-full-scan`:
  `python -m benchmarks run --workload parquet-full-scan --path local,cloudfs-vfs`
  runs the same workload on the same dataset through the local disk and through
  `vfs://`, records per-sample time to first row, bytes transferred, MiB/s,
  rows/s and, on L2, that sample's HTTP metrics, and marks the run invalid when
  the paths read different manifests or return different results. Result and
  summary schemas move to 1.1 (per-path statistics); 1.0 runs are still read
  (#76). See [Access paths](benchmarks/README.md#access-paths-l0-and-l2).

### Changed

- Listings feed the metadata cache on the VFS agent: what `ls()`, `du()`, a glob
  or a listing made by DuckDB returned answers later existence checks and
  `stat()` calls, and `stat()` and `ls()` look in the cache first. `ls()` then
  `stat()` of the 993 files of one folder asks the agent one `stat` instead of
  994; a partitioned `COPY ... OVERWRITE` of 16 files 1 instead of 33. A move on
  the agent asks no `stat` (items are named by path), and opening a file for
  writing takes its folder from the cache, so `COPY ... (USE_TMP_FILE true)`
  asks 2 instead of 4. The cache holds 4096 items instead of 512, evicted in one
  pass. A change made by another client shows after the cache's 15 minutes, or
  at once after `cloudfs_clear_cache()` (#203).

- A request whose connection drops (a reset, or a keep-alive the server closed)
  is retried at once, on a new connection, instead of after 0.5 s; a second
  failure in a row backs off as before. With 10% of reads reset, a 100 ms
  Parquet projection took 1.5 s, almost all of it waiting. A refused connection,
  a 429, 503 or 5xx keep their backoff, and a request that is not idempotent is
  still not retried after a dropped connection (#204).

- **Breaking:** `sftp://` verifies the server's host key before sending any
  credential (#95). It used to accept any server, so a machine in the middle
  could receive the password or serve and receive data. The key is checked
  against `~/.ssh/known_hosts`, or the file named by the new secret option
  `KNOWN_HOSTS`, or the fingerprint in the new option `HOST_KEY_FINGERPRINT`
  (`SHA256:...`, as `ssh-keygen -lf` prints it). An unknown or changed key fails
  with an error that shows the server's key type and SHA256 fingerprint and how
  to trust it. To migrate:

  - if you already `ssh` to the server from the same account, nothing changes:
    its key is in `~/.ssh/known_hosts`;
  - otherwise add the server to `~/.ssh/known_hosts` (`ssh-keyscan`, then
    compare the fingerprint with the server's), or set
    `HOST_KEY_FINGERPRINT 'SHA256:...'` on the secret;
  - for a throwaway test server only, `HOST_KEY_CHECK 'off'` restores the old
    behaviour. See
    [Host key verification](docs/CREDENTIALS.md#host-key-verification).

- `ls(url, pattern := ...)` filters folders too: a folder row appears only when
  its name matches. With `recursive := true` the walk still descends into every
  folder, so `ls(url, recursive := true, pattern := '*.csv')` returns every CSV
  at any depth and no folder rows (#62).

- `ls()`, `stat()` and `du()` report a missing path, a refused credential or an
  unreachable server as an `IO Error` ("cloudfs: cannot access '<url>': ...")
  instead of an `Invalid Input Error`, the same as reading that URL. A `NULL`
  URL or a URL no backend handles stays an `Invalid Input Error` (#62).

- `cloudfs_clear_cache('all')` and `cloudfs_clear_cache('*')` answer "OK: all
  caches cleared" (#62).

- **Breaking: `cloudfs-agent` starts with safe defaults** (#98). A plain
  `./cloudfs-agent --token X` used to serve the whole filesystem on every
  interface over unencrypted HTTP. Now:

  - it listens on `127.0.0.1` only unless given `--bind`;
  - `--root` is required, and `--root /` also needs `--allow-root-export`;
  - plain HTTP on any address but loopback is refused unless given `--tls` (with
    `--cert` and `--key`) or `--allow-plaintext`;
  - `/v1/ping` no longer returns the root's absolute path.

  Migration: always pass `--root <dir>`. An agent that serves other machines
  needs `--bind 0.0.0.0` (or the interface's address) and `--tls --cert --key`,
  which the systemd unit of `agent/setup.sh` already passes; on a trusted
  network `--allow-plaintext` keeps plain HTTP. In a container, pass
  `--bind 0.0.0.0`. Agents reached through an SSH tunnel or on the client's host
  need no change beyond `--root`.

- **Breaking:** secret options are checked alike for every provider (#60), so
  `CREATE SECRET` fails on what used to fail at the first query, or never.
  `TYPE gdrive, PROVIDER oauth` without `CLIENT_ID`, and
  `TYPE dropbox, PROVIDER oauth` without `APP_KEY` or `APP_SECRET`, fail with
  `... required`; such a secret could not sign in anyway, so add the missing
  option. `TYPE sharepoint, PROVIDER token` takes `TOKEN` only: remove
  `TENANT_ID`, `CLIENT_ID` and `SCOPE`, which were accepted and ignored. The
  OAuth scope requested from Microsoft is the new option `OAUTH_SCOPE`, accepted
  by the `oauth` and `client_credentials` providers of `sharepoint` and
  `onedrive` (`onedrive` `oauth` had no way to set it). `SCOPE` never was that
  option: DuckDB takes `SCOPE` as the path prefix a secret applies to, so a
  secret created with `SCOPE 'https://graph.microsoft.com/...'`, as
  `docs/CREDENTIALS.md` advised, matched no `spfs://` or `odfs://` path;
  recreate such a secret with `OAUTH_SCOPE` instead. Persistent secrets created
  before this change still load; a `gdrive` or `dropbox` `oauth` secret without
  its keys fails at its first query with the same message.

### Fixed

- A 429 or 503 answer with `Retry-After` no longer uses up the 4 retries of a
  request, so a throttled read no longer fails a whole query: with 30% of reads
  answered 429, about half of the benchmark runs of 12 scans of a 256 MiB
  Parquet file failed. Such retries are bounded by the 2-minute limit of the
  request and by a cap of their own of 10; without `Retry-After` nothing
  changes. The error a request ends with now says how many attempts were made
  and how long was spent waiting (#205).
- The benchmark report (`python -m benchmarks report`) of a W5 load run no
  longer fails: Latency and Throughput show each load level, and Throughput the
  saturation analysis and the run's stop reason (#90, #83, #84).
- `vfs://` no longer repeats a write that may already have taken effect. A
  request now declares whether it can be sent twice; one that cannot (starting
  or finishing an upload, a move) is retried only when the agent cannot have
  acted on it: no connection, or a 429 or 503 answer. After a lost response, a
  cut-off exchange or a 500, 502 or 504 it fails at once, and the error says
  `not retried: PUT is not idempotent ...` with the attempt number. Before, a
  lost answer to `/v1/upload/finish` made the client send it again and fail with
  `unknown session` although the file was written. Reads, listings, deletes,
  folder creation and upload chunks (the same bytes at the same offset) are
  retried as before. The new `retry_stopped_not_idempotent_total` metric counts
  the retries withheld. The cloud backends keep the old policy until they are
  classified (#88).
- Error messages of SharePoint, OneDrive, Google Drive, Dropbox and VFS requests
  now have one form,
  `<provider> <operation> failed (HTTP <status>): <provider code>: <message>`,
  with the provider's own code taken from the response: Graph `error.code` (and
  `innerError.code`), Google `error.errors[].reason` (such as
  `insufficientFilePermissions` or `userRateLimitExceeded`), Dropbox
  `error_summary`. Many used to say only `stat failed 403`, `list failed` or
  `uploadChunk 400`. A failed range read keeps the provider's code as well. A
  401 or 403 adds what to do (renew the credentials; grant the permission or
  consent; share the file) and a link to the provider's section of
  [Getting Credentials](docs/CREDENTIALS.md); a Google 403 that is a rate limit
  says so instead (#64).
- Dropbox: a `get_metadata` 409 other than `path/not_found` (such as
  `path/restricted_content` or `path/malformed_path`) was reported as a missing
  file, so a write said its parent folder did not exist. Only `path/not_found`
  means missing now; other errors are reported as they are (#64).
- SharePoint: a failed `get drive` request showed the status and body of the
  site request before it, which had succeeded (#64).
- An `oauth` access token in its last 5 minutes started a new interactive
  sign-in (a device code, a browser redirect or a pasted code) instead of using
  the refresh token, so a long session stalled every hour waiting for the user.
  The refresh token is now used as soon as the access token is within 5 minutes
  of expiry. When the refresh fails, the reason (`invalid_grant`, ...) is
  printed before the new sign-in and is part of the error if that sign-in fails;
  before, it was lost. See
  [How CloudFS renews a token](docs/CREDENTIALS.md#how-cloudfs-renews-a-token)
  (#44).
- The interactive `sharepoint` login asked for
  `https://graph.microsoft.com/.default` alone, so Microsoft issued no refresh
  token: the user had to sign in again every hour and `PERSIST_TOKEN` had
  nothing to keep. The `sharepoint` and `onedrive` interactive logins now always
  add `offline_access` to the scope, the default one or `OAUTH_SCOPE` (#60).
- The token requests of the Microsoft device code and refresh flows and of the
  Dropbox code and refresh flows are form-encoded. A client ID, client secret,
  authorization code or refresh token containing `+`, `&`, `=` or `%` was sent
  altered (#60).
- `sftp://` failed, or crashed the process, as soon as DuckDB read from more
  than one thread: every thread used the one libssh2 session of the server at
  the same time, which libssh2 does not allow. `read_parquet` failed with
  `sftp open failed` from `SET threads = 2` on, and with the default thread
  count; lists of files failed too. Each server now has a pool of up to 4
  sessions and every operation borrows one for its duration; sessions opened
  with one secret never serve another (#94). See
  [SFTP connections](README.md#sftp-connections).
- `sftp://`: after the server restarted or dropped the connection, every later
  query of the DuckDB session failed (`sftp open failed`, `sftp status 0`), even
  after `cloudfs_clear_cache()`, until the process was restarted. A lost
  connection is now detected, the session closed, and the operation run once
  more on a new session when that is safe (not a rename that was already sent,
  not a timeout); a server that stays down fails with one clear error, such as
  `reconnecting failed: TCP connect failed to host:22`, without a retry loop
  (#101).
- `sftp://` had no timeout: a server that accepted the TCP connection and never
  spoke SSH, a host that dropped packets, or a server that stopped answering
  mid-session froze the query indefinitely. Connecting, the SSH handshake and
  every SFTP request now fail after `cloudfs_sftp_timeout` seconds (default 30)
  with `timed out: no answer from the server for 30 s (cloudfs_sftp_timeout)`,
  and the stalled session is replaced on the next query (#104). Connecting also
  tries every address of the host instead of only the first.
- `sftp://`: `COPY ... TO` over an existing file failed with
  `sftp rename failed` against OpenSSH, whose SFTP rename refuses an existing
  destination. The rename now uses `posix-rename@openssh.com` when libssh2 and
  the server offer it, and otherwise moves the old file aside, renames the new
  one into place and removes the old one, moving it back if the second step
  fails. In that fallback the file is briefly absent between the two renames;
  see [Capabilities](docs/CAPABILITIES.md) (#100).
- `sftp://`: a `COPY ... TO` that failed with `USE_TMP_FILE false` left a file
  of the full size, its first ~100 MB all NUL bytes, in place of the target.
  DuckDB removes the target of a failed `COPY` and only then closes the file,
  which completed the upload and recreated it. Removing a file that is being
  written now abandons the write first, as on a local disk, so nothing is left;
  an SFTP chunk whose file is gone fails instead of recreating it, and a partial
  file that cannot be removed is reported (#102).
- `sftp://`: the secret's `USER` is used when the URL names no user
  (`sftp://host/path`), and its `HOST`, when set, restricts the secret to that
  host: a URL naming another host fails instead of being sent the key or
  password. Both options used to be accepted and ignored (#103).
- `sftp://`: a `KEY_PATH` containing `:` (a Windows path such as
  `C:\Users\me\id_ed25519`) was split into a wrong path and passphrase, and a
  key without `<KEY_PATH>.pub` beside it failed with "Unable to open public key
  file". The public key is now derived from the private one when the file is
  missing (#103).
- `sftp://`: an SSH authentication failure names the user it tried, and an IPv6
  literal in brackets (`sftp://me@[::1]:2222/x`) connects instead of failing
  name resolution (#103).
- `ls()` and `du()` fetch the access token for every page instead of reusing the
  one captured when the query was bound, so a long recursive listing survives a
  token refresh and a prepared statement uses the current secret (#62).
- `du()` on a file fails with "du: '<url>' is a file, not a directory" instead
  of a provider-specific listing error (#62).
- `ls(NULL)`, `stat(NULL)` and `du(NULL)` fail with "<fn>: URL must not be NULL"
  instead of "No backend registered for URL: NULL" (#62).
- `cloudfs_clear_cache()` rejects `NULL` and schemes that are not registered
  instead of answering "OK" (#62).
- An HTTP request to a server that accepted the connection and then sent nothing
  hung for 2 minutes, and a query that made several such requests for much
  longer (#104). A request now fails after 30 s without data, with an error that
  says `timed out: no data from the server for 30 s`, and is not retried. The
  new `cloudfs_http_timeout` setting changes the 30 s
  (`SET cloudfs_http_timeout = 10`). The 2-minute limit per request now covers
  its last attempt too, instead of only the waits between attempts.
- Cached metadata is kept per secret. Two secrets scoped to different paths of
  the same root (`odfs://me/a` and `odfs://me/b` for two OneDrive accounts) no
  longer share one drive ID for 24 hours, and an existence check (`glob()`
  without wildcards) no longer answers from the cache after `DROP SECRET` or for
  a secret replaced with other credentials.
- A read that gets fewer bytes than it asked for is an error, never data
  ([#58](https://github.com/trouchet/cloudfs/issues/58)). A file that changed on
  the server while DuckDB was reading it used to come back with the wrong
  content, or hang `read_csv` in a loop of empty requests. A partial response is
  now completed with further requests, and if the bytes still fall short the
  query fails with "the file changed while being read". This covers SFTP end of
  file as well.
- A failed read is retried according to its status (#58). A 401 renews the
  access token (an OAuth token is refreshed even if it has not expired by the
  local clock) and reads again with the new one. A 403 or 410 from an expired
  pre-authenticated download URL gets a new URL. A 404 (the file was removed), a
  403 through the API (a missing permission) and a 401 with a fixed `TOKEN` are
  no longer sent a second time.
- A `206 Partial Content` response whose `Content-Range` does not start at the
  requested offset is rejected instead of copied into the buffer.
- HTTP 416 and 404 while reading an open file now say that the file changed or
  was removed while being read, with the file's URL.

### Removed

- `CopyItem` from `ICloudBackend` and all five backends that implemented it.
  Nothing ever called it, so no server-side copy was reachable from SQL; the
  implementations are in the git history if a caller is written.
- The `ProviderCapabilities` flags `supports_range_reads`,
  `supports_resumable_uploads` and `supports_server_side_copy`. No code read
  them.
- The `ListFolderRecursive` overrides for SharePoint, OneDrive, Google Drive and
  SFTP. All four declare `supports_recursive_list = false`, which is the only
  thing that routes to the method, so none of them ran.

### Note on v0.2.0

The v0.2.0 notes below announce server-side `CopyItem` across providers and
native recursive listing for Google Drive. Both shipped as code, but neither was
reachable from any SQL or filesystem path. The entries are left as published;
see the capability matrix for what is actually exposed.

## v0.2.0 - 2026-11-27

The issues behind this release are in the
[v0.2.0 milestone](https://github.com/trouchet/cloudfs/milestone/1?closed=1).

### Added

- `client_credentials` secret provider for SharePoint and OneDrive (app-only
  authentication for headless use).
- Google Drive `service_account` authentication (RS256-signed JWT).
- `MoveFile` and server-side `CopyItem` across providers.
- `AbortUpload` for all providers: failed uploads release their server-side
  session.
- Native recursive listing for Google Drive; breadth-first recursive listing and
  `CopyItem` for SFTP.
- OAuth refresh tokens are saved in persistent `oauth` secrets, so later
  sessions do not prompt again. `PERSIST_TOKEN false` opts out.
- `cloudfs-agent`: recursive listing, `/v1/move` and `/v1/upload/abort`.
- Integration tests against a real `cloudfs-agent` and unit tests, both run in
  CI.
- [Getting Credentials](docs/CREDENTIALS.md) guide.

### Changed

- **Secrets are resolved through DuckDB's secret manager on every access.**
  Persistent secrets work after a restart, `DROP SECRET` revokes access
  immediately and `SCOPE` selects between several secrets of one type. Sensitive
  options are redacted in `duckdb_secrets()`.
- **Uploads are streamed** in chunks instead of being buffered in memory.
  OneDrive and SharePoint uploads are spooled to a temporary file first, because
  Microsoft Graph needs the total size up front. Writes must be sequential.
- The missing-credentials error is now
  `cloudfs: no secret matches '<url>'. Run: CREATE SECRET (TYPE <type>, ...)`.
- `du()` reports cumulative totals for each directory.
- API responses are parsed with yyjson instead of substring search.
- **Google Drive `PROVIDER oauth` uses the desktop-app flow** (loopback redirect
  with PKCE) instead of the device flow, which Google does not allow for the
  Drive scope. It needs an OAuth client of type "Desktop app"; `REDIRECT_PORT`
  optionally fixes the port of the local listener.
- Several databases in one process can load the extension independently.
- README rewritten to match the current build, secret providers and URL formats.

### Fixed

- HTTP requests that fail at the transport level (DNS, TCP, TLS, timeout) now
  report the curl error instead of a bare status `0`, and are retried when the
  failure is transient.
- Authentication and network errors during glob expansion and listing are
  reported as such instead of "No files found".
- File and folder names containing quotes, spaces, `#`, `%`, `&` or non-ASCII
  characters are escaped in requests and decoded in responses.
- Recursive globs, `ls(recursive := true)` and `du()` returned incomplete
  results through the VFS backend.
- Google Drive: folders with more than 1000 entries could not be listed; service
  account keys could not be loaded.
- Writes to OneDrive, SharePoint, Google Drive and Dropbox sent malformed upload
  requests (not yet verified against the live services).
- Overwriting an existing file through the VFS backend failed.
- The default client ID for Microsoft interactive login was not a registered
  application.

## v0.1.0

Initial version: SharePoint, OneDrive, Google Drive, Dropbox, SFTP and VFS
backends; `ls()`, `stat()` and `du()` table functions; metadata cache.
