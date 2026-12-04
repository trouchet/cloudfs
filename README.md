# CloudFS - DuckDB Cloud Storage Extension

[![DuckDB](https://img.shields.io/badge/DuckDB-v1.5.4-blue.svg)](https://duckdb.org/)
[![C++17](https://img.shields.io/badge/C++-17-00599C.svg)](https://isocpp.org/)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

> A DuckDB extension that registers cloud storage protocols as first-class
> filesystems, so Parquet, CSV and JSON files can be queried in place.

## 🚀 Features

- **Multi-Provider Support**: OneDrive, SharePoint, Google Drive, Dropbox, SFTP,
  and a local VFS agent
- **Protocol Integration**: Use cloud URLs directly in DuckDB queries
  (`spfs://`, `odfs://`, `gdfs://`, `dbxfs://`, `sftp://`, `vfs://`)
- **Table Functions**: Built-in `ls()`, `stat()`, `du()` for filesystem
  exploration
- **Metadata Caching**: TTL-based cache for resolved paths, download URLs and
  drive IDs
- **Auth via DuckDB Secrets**: OAuth2 device code and loopback, client
  credentials, service account, SSH keys and static tokens
- **Range Reads**: Only the bytes DuckDB asks for are downloaded (Parquet
  footers, projected columns)

## 📦 Quick Start

### Prerequisites

```bash
# Linux/WSL
sudo apt-get update
sudo apt-get install -y build-essential cmake ninja-build \
    libssl-dev libcurl4-openssl-dev libssh2-1-dev

# macOS
brew install cmake ninja openssl curl libssh2
```

### Build

```bash
git submodule update --init --recursive
make release
```

This builds DuckDB itself plus the extension. The outputs are:

- `build/release/duckdb` — a DuckDB shell with CloudFS linked in
- `build/release/extension/cloudfs/cloudfs.duckdb_extension` — the loadable
  extension

### Load

The extension is unsigned, so DuckDB must be started with `-unsigned`:

```bash
duckdb -unsigned
```

```sql
LOAD 'build/release/extension/cloudfs/cloudfs.duckdb_extension';
SELECT cloudfs_version();
```

A loadable extension only works with the exact DuckDB version it was built
against (currently v1.5.4).

## 🔧 Usage

### Basic Example

```sql
-- Create a secret for OneDrive (app-only / headless)
-- WARNING: CREATE SECRET statements are stored in CLI history as plain text.
CREATE SECRET onedrive_secret (
    TYPE onedrive,
    PROVIDER client_credentials,
    TENANT_ID 'your-tenant-id',
    CLIENT_ID 'your-client-id',
    CLIENT_SECRET 'your-client-secret'
);

-- List files.  An app-only secret has no signed-in user ("me"):
-- name the owner of the drive.
SELECT * FROM ls('odfs://alice@contoso.com/Documents/');

-- Read Parquet directly
SELECT * FROM 'odfs://alice@contoso.com/Data/sales.parquet';

-- File metadata
SELECT name, size, modified FROM stat('odfs://alice@contoso.com/report.csv');

-- Directory usage
SELECT * FROM du('odfs://alice@contoso.com/Projects/');
```

### Glob Patterns

Every scheme expands globs the same way, one path segment at a time:

| Pattern                  | Matches                                                      |
| ------------------------ | ------------------------------------------------------------ |
| `*`, `?`                 | any run of characters / one character, within a single name  |
| `[abc]`, `[a-z]`, `[!a]` | one character from (or, with `!` or `^`, not from) the class |
| `**`                     | zero or more folders, as a whole segment                     |

```sql
-- Hive partitions: wildcards may appear in any segment, not only the last
SELECT * FROM read_parquet('vfs://host:8765/sales/*/*/*.parquet', hive_partitioning := true);
SELECT * FROM glob('vfs://host:8765/logs/**/2024-*/[a-m]*.csv');
```

A file whose name itself contains `[` or `?` is still found by its exact name.

### Table Functions

| Function                                      | Returns                                                     |
| --------------------------------------------- | ----------------------------------------------------------- |
| `ls(url, recursive := false, pattern := '*')` | the entries of a folder, or one row for a file              |
| `stat(url)`                                   | one row describing a file or folder                         |
| `du(url)`                                     | one row per folder under `url`, totals including subfolders |

`ls()` and `stat()` return `url`, `name`, `type` (`file` or `directory`), `size`
and `size_pretty` (`NULL` for folders), `modified` and `etag`. `du()` returns
`directory`, `file_count`, `total_size` and `size_pretty`; its argument must be
a folder.

`pattern` is matched against each entry's name, folders included, with the
single-segment rules of [Glob Patterns](#glob-patterns) (`*`, `?` and character
classes). With `recursive := true` the walk still descends into folders whose
name does not match, like `find -name`:

```sql
-- every CSV below Projects, at any depth; no folder rows
SELECT url, size FROM ls('odfs://me/Projects/', recursive := true, pattern := '*.csv');
```

`etag` is whatever the provider uses to tell versions apart, so compare values
only within one provider:

| Scheme         | `etag` holds                                              |
| -------------- | --------------------------------------------------------- |
| `spfs`, `odfs` | Microsoft Graph `eTag`                                    |
| `gdfs`         | `md5Checksum`; empty for folders and Google-native files  |
| `dbxfs`        | Dropbox `content_hash`; empty for folders                 |
| `vfs`          | `<size>-<modification time in ns>`, computed by the agent |
| `sftp`         | always empty                                              |

A `NULL` URL or one no backend handles is an invalid argument
(`Invalid Input Error`); a path that does not exist, a refused credential or an
unreachable server is an `IO Error`, as when reading the same URL. Credentials
are looked up while the function runs, page by page, so a long recursive listing
survives a token refresh and a prepared statement uses the current secret.

### Supported Protocols

| Protocol     | Provider        | Example URL                                                 |
| ------------ | --------------- | ----------------------------------------------------------- |
| `odfs://`    | OneDrive        | `odfs://me/Documents/file.parquet`                          |
| `spfs://`    | SharePoint      | `spfs://contoso.sharepoint.com/sites/Team/Library/data.csv` |
| `gdfs://`    | Google Drive    | `gdfs://MyDrive/dataset.parquet`                            |
| `dbxfs://`   | Dropbox         | `dbxfs:///work/analysis.csv`                                |
| `sftp://`    | SFTP            | `sftp://user@server:22/path/to/file.parquet`                |
| `vfs://`     | VFS Agent       | `vfs://localhost:8765/data/file.csv`                        |
| `vfs+tls://` | VFS Agent (TLS) | `vfs+tls://localhost:8766/data/file.csv`                    |

`vfs+tls://` talks to an agent started with `--tls`. By default its certificate
must be trusted by the system CA store. For a self-signed certificate, or one
from a private CA, give the secret the PEM file to trust with `CA_CERT`:

```sql
CREATE SECRET v (TYPE vfs, TOKEN '...', CA_CERT '/etc/cloudfs/agent.pem');
```

The file applies only to that secret's agents; the cloud providers always use
the system store. Note also that DuckDB matches secrets by URL prefix: a secret
scoped `vfs://` does not cover `vfs+tls://`, so scope it to the form you use (or
leave the scope unset).

The first path segment is not a folder for every scheme:

- `odfs://` — the drive owner: `me`, or a user's UPN
  (`odfs://alice@contoso.com/Documents/`)
- `gdfs://` — `MyDrive` (one word, no space), `me`, or a shared drive ID
- `spfs://` — the host, followed by `sites/`, `teams/` or `personal/`
- `dbxfs://` — empty for the personal folder (`dbxfs:///work/file.csv`), or
  `ns:<namespace-id>` to address a specific namespace
  (`dbxfs://ns:1234567890/team/file.csv`)

### Secret Types

| `TYPE`       | `PROVIDER`           | Parameters                                                             |
| ------------ | -------------------- | ---------------------------------------------------------------------- |
| `sharepoint` | `oauth` (default)    | `TENANT_ID`, `CLIENT_ID`, `OAUTH_SCOPE` (all optional)                 |
| `sharepoint` | `client_credentials` | `TENANT_ID`, `CLIENT_ID`, `CLIENT_SECRET`, `OAUTH_SCOPE` (optional)    |
| `sharepoint` | `token`              | `TOKEN`                                                                |
| `onedrive`   | `oauth` (default)    | `TENANT_ID`, `CLIENT_ID`, `OAUTH_SCOPE` (all optional)                 |
| `onedrive`   | `client_credentials` | `TENANT_ID`, `CLIENT_ID`, `CLIENT_SECRET`, `OAUTH_SCOPE` (optional)    |
| `onedrive`   | `token`              | `TOKEN`                                                                |
| `gdrive`     | `oauth` (default)    | `CLIENT_ID`, `CLIENT_SECRET` (optional), `REDIRECT_PORT` (optional)    |
| `gdrive`     | `service_account`    | `KEY_JSON` (contents of the service account key)                       |
| `gdrive`     | `token`              | `TOKEN`                                                                |
| `dropbox`    | `oauth` (default)    | `APP_KEY`, `APP_SECRET`                                                |
| `dropbox`    | `token`              | `TOKEN`                                                                |
| `sftp`       | `keyfile` (default)  | `KEY_PATH`, `PASSPHRASE` (optional), `HOST`, `USER`, host key options¹ |
| `sftp`       | `agent`              | `HOST`, `USER`, host key options¹                                      |
| `sftp`       | `password`           | `PASSWORD`, `HOST`, `USER`, host key options¹                          |
| `vfs`        | `token`              | `TOKEN`                                                                |

¹ `KNOWN_HOSTS`, `HOST_KEY_FINGERPRINT`, `HOST_KEY_CHECK`: the SFTP server's
host key is verified against `~/.ssh/known_hosts` by default, and an unknown or
changed key fails the query. See
[Host key verification](docs/CREDENTIALS.md#host-key-verification).

The `oauth` providers are interactive: the first access prints a URL (and, for
the device-code providers, a code) on stderr and waits for you to authorize in a
browser. Google Drive redirects the browser back to a temporary listener on
`127.0.0.1`, so the browser has to run on, or be forwarded to, the same machine.
They also accept `PERSIST_TOKEN` (default `true`); see
[Getting Credentials](docs/CREDENTIALS.md).

**Where do these values come from?** [docs/CREDENTIALS.md](docs/CREDENTIALS.md)
walks through each provider with links to the vendor's instructions.

Secrets are looked up by path on every access: `CREATE PERSISTENT SECRET`
survives restarts, `DROP SECRET` takes effect immediately, and `SCOPE` lets
several secrets of the same type coexist.

### Utility Functions

```sql
SELECT cloudfs_version();           -- extension version
SELECT cloudfs_providers();         -- registered URL schemes
SELECT cloudfs_clear_cache();       -- drop all cached metadata
SELECT cloudfs_clear_cache('spfs'); -- drop cached metadata for one scheme
```

`cloudfs_clear_cache(scheme)` accepts a scheme listed by `cloudfs_providers()`,
or `'all'` / `'*'` for everything; any other value is an error.

### Timeouts

An HTTP request (`vfs://`, `spfs://`, `odfs://`, `gdfs://`, `dbxfs://`) fails
when the server sends nothing for `cloudfs_http_timeout` seconds, connecting
included, with an error that says `timed out: no data from the server for 30 s`.
A server that accepted the connection and stopped answering, or a firewall that
drops packets, therefore fails the query instead of freezing it. A timed-out
request is not retried. Data that keeps arriving, however slowly, does not trip
it; when a transfer stops mid-way, the error can come a few seconds after the
timeout, because curl averages the speed over a few seconds.

```sql
SET cloudfs_http_timeout = 10;  -- seconds; default 30, for the whole database
RESET cloudfs_http_timeout;
```

Each request, its retries and the waits between them included, also ends after 2
minutes.

A `vfs://` request that would change something if sent twice (starting or
finishing an upload, a move) is retried only when the agent cannot have acted on
it: the connection failed, or the agent answered 429 or 503. When the answer is
lost after the request was sent, or the agent answers 500, 502 or 504, the query
fails at once with `not retried: ... is not idempotent`, because the write may
already have happened. Reads, listings, deletes, folder creation and upload
chunks are retried as described above. The other HTTP schemes do not make this
distinction yet.

`sftp://` has its own setting, `cloudfs_sftp_timeout`: each step of an SFTP
connection (the TCP connect, the SSH handshake and authentication, and every
SFTP request: a stat, a read, a write, a listing) fails when the server has not
completed it within that many seconds, with an error that says
`timed out: no answer from the server for 30 s (cloudfs_sftp_timeout)`. The
session that timed out is closed, and the next query opens a new one; a timeout
is not retried within the query. A single request that keeps receiving data but
takes longer than the timeout also fails, so raise the setting for very slow
links.

```sql
SET cloudfs_sftp_timeout = 10;  -- seconds; default 30, for the whole database
RESET cloudfs_sftp_timeout;
```

### SFTP connections

`sftp://` opens up to 4 SSH sessions per server, user and port, and keeps them
open for later queries. Each SFTP operation (a stat, a listing, a range read, an
upload chunk) borrows one session for its duration, so DuckDB's threads read the
row groups of a Parquet file, or the files of a list, in parallel; with more
threads than sessions, the others wait for a free one. Sessions belong to the
secret that opened them: a replaced or different secret for the same server gets
new ones.

A session the server dropped (it restarted, or a firewall or NAT forgot the
connection) is closed and the operation runs once more on a new session. That
retry happens only when running the operation twice is harmless: reads,
listings, stats, removes, folder creation and upload chunks (the same bytes at
the same offset). A rename is retried only if the connection was found lost
before the rename was sent; if it is lost afterwards, the error says that
whether the file was replaced is unknown. When the server cannot be reached
again, the error names both failures, for example
`sftp stat failed: /data/t.csv (connection lost: ...); reconnecting failed: TCP connect failed to files.example.com:22`;
the next query tries again from scratch, without any retry loop in between.

### Metrics (experimental)

> **Experimental.** `cloudfs_metrics`, `cloudfs_metrics_reset()` and
> `cloudfs_metrics_snapshot()` exist for the [benchmarks](benchmarks/README.md).
> Their names and output may change in any release, without notice.

CloudFS can count the HTTP requests it makes (`vfs://`, `spfs://`, `odfs://`,
`gdfs://`, `dbxfs://`; not `sftp://`): requests, attempts, statuses, transport
errors, retries and their waits, bytes, range reads, new connections and
durations. It also counts the file system operations DuckDB asks for, for every
scheme (`sftp://` included), and the lookups of its
[metadata cache](#what-is-cached). Counting is off by default and applies to the
whole database.

```sql
SET cloudfs_metrics = true;          -- start counting (default false)
SELECT cloudfs_metrics_reset();      -- zero every counter: "OK: metrics reset"
SELECT count(*) FROM 'vfs://host:8765/data/*.parquet';
SELECT cloudfs_metrics_snapshot();   -- the counters, as JSON
SET cloudfs_metrics = false;         -- stop counting; the values stay readable
```

`cloudfs_metrics_snapshot()` returns one line of JSON:

```json
{"schema_version":"1.0","metrics":{"http_requests_total":3,"http_attempts_total":3,...}}
```

- `schema_version` changes when a key is renamed or removed or changes meaning,
  not when one is added.
- `metrics` maps each counter to an integer. These keys are always present:
  `http_requests_total` (logical requests), `http_attempts_total`,
  `http_status_total`, `http_429_total`, `http_503_total`, `http_5xx_total`,
  `http_transport_errors_total`, `http_retries_total`,
  `http_retries_after_status_total`, `http_retries_after_transport_total`,
  `retry_after_received_total`, `retry_after_wait_ms_total`,
  `backoff_wait_ms_total`, `retry_stopped_wait_too_long_total`,
  `retry_stopped_elapsed_total`, `retry_stopped_not_idempotent_total` (a retry
  withheld because the request may have taken effect), `request_bytes_sent`,
  `response_bytes_received`, `range_requests_total`, `range_bytes_requested`,
  `range_bytes_received`, `new_connections_total`, `connection_time_us_total`,
  `time_to_first_byte_us_total` and `request_duration_us_total`.
- File system operations, always present: `fs_<op>_total` (calls, failed ones
  included) and `fs_<op>_duration_us_total` for each `<op>` of `open`, `read`,
  `write`, `file_exists`, `directory_exists`, `list_files`, `glob`, `move_file`,
  `remove_file`, `remove_directory`, `create_directory`, `upload_finish` and
  `upload_abort`; `fs_read_bytes`, the bytes handed to DuckDB (unlike
  `response_bytes_received`, which counts what came over the network, headers
  and JSON included); and `fs_upload_chunks_total`, the upload chunks the server
  accepted. `upload_finish` counts each upload that was completed or tried to be
  (on close), `upload_abort` each one given up (a failed write, a failed finish,
  or the file removed while being written), so a finish that fails is counted
  under both.
- The metadata cache, always present: `cache_<cache>_hits_total`,
  `_misses_total`, `_expirations_total` and `_evictions_total` for each
  `<cache>` of `metadata` (path → item), `download_url` and `root` (see
  [What Is Cached](#what-is-cached)); and `cache_invalidate_item_total`,
  `cache_invalidate_prefix_total` (writes, deletes and moves),
  `cache_clear_scheme_total` and `cache_clear_all_total`
  (`cloudfs_clear_cache()`). A lookup that finds an expired entry counts as an
  expiration and a miss, never a hit; an entry dropped to make room is an
  eviction. The cache holds metadata only, never file contents, so a cache hit
  never means that data was read without a request.
- These appear only when non-zero (absent means 0): `http_status_<code>_total`,
  `http_transport_errors_curl_<CURLcode>_total`, and per endpoint of the VFS
  agent (`stat`, `read`, `list`, `upload_start`, `upload_chunk`,
  `upload_finish`, `upload_abort`, `delete`, `mkdir`, `move`, `ping`, or `other`
  for every other URL) `endpoint_<name>_requests_total`, `_attempts_total`,
  `_duration_us_sum`, `_duration_count` and the duration histogram
  `_duration_us_lt_<upper bound in µs>` (`_lt_inf` for the last bucket).

For a cold run, clear the cache, then zero the counters, then run the query; for
a warm run, run it again without clearing:

```sql
SELECT cloudfs_clear_cache();    -- cold: no cached metadata...
SELECT cloudfs_metrics_reset();  -- ...and every counter at 0 (in this order)
SELECT count(*) FROM 'vfs://host:8765/data/*.parquet';
SELECT cloudfs_metrics_snapshot();
SELECT cloudfs_metrics_reset();  -- warm: keep the cache
SELECT count(*) FROM 'vfs://host:8765/data/*.parquet';
SELECT cloudfs_metrics_snapshot();
```

This clears only CloudFS's own metadata cache. It does not clear the operating
system's page cache, DuckDB's buffers or any cache on the server or agent side,
so a "cold" run can still be served from those.

No URL, path, query string, header or token is ever recorded. Counters are exact
under concurrency; a snapshot taken while requests are running is not a single
point in time, and `cloudfs_metrics_reset()` is meant for when no query is
running.

Recording one request and its attempt costs 3–5 ns with counting off and 120–190
ns with it on, against the milliseconds of an HTTP request (`make -C test/cpp`
prints it; Intel Core i7-11390H, WSL2, GCC 13 `-O2`, one thread). Each request
also reads the `cloudfs_metrics` setting once, on or off.

### What Is Cached

CloudFS caches metadata only, never file contents:

| Entry                                    | Lifetime | Used by                                  |
| ---------------------------------------- | -------- | ---------------------------------------- |
| path → item (size, id, modified time)    | 15 min   | existence checks, `stat`, folder lookups |
| pre-authenticated download URL           | 50 min   | reads on providers that issue them       |
| site, drive or server → internal root ID | 24 h     | every request                            |

On the VFS agent, a listing (`ls()`, `du()`, a glob, or one DuckDB makes itself,
such as a partitioned `COPY ... OVERWRITE`) also fills the path → item entries
of what it returned, so `stat()` or an existence check of a listed file asks the
server nothing. The cache holds 4096 of these entries, a few pages of the
agent's listing.

Writes, deletes and moves through CloudFS drop the entries they change, so the
same DuckDB process always sees its own changes. Opening a file for reading
always asks the server for its current size, so a file rewritten by another
process is read in full by the next query. A change made by another client or
directly on the server shows in existence checks, `stat()` and listings after up
to 15 minutes; `cloudfs_clear_cache()` drops everything immediately.

Every entry belongs to the secret that produced it (its storage, name and
options), and is used only while that secret is the one whose `SCOPE` matches
the URL:

- After `DROP SECRET`, the next access fails with `no secret matches`, cache or
  not. A file handle that is already open (a query still running) keeps its size
  and location, but each read asks for a token again, so it fails as well.
- `CREATE OR REPLACE SECRET` with different options starts with an empty cache;
  replacing a secret with identical options keeps its entries.
- Secrets with different scopes never share entries, even on the same site or
  drive.
- An interactive `oauth` secret re-authorized as another user keeps its options,
  and therefore its cache. Run `cloudfs_clear_cache()` after switching accounts
  this way.

Entries of a dropped secret are not used again unless a secret with the same
name and options is created; otherwise they expire with their lifetime.

### Write Semantics

Writes are sequential: CloudFS streams a file to the server as DuckDB writes it,
and rejects random-access writes. On `vfs://`, `vfs+tls://` and `sftp://` the
upload writes the destination file itself, so the file is **not** atomic and
other readers can see it while it is being written:

| Moment                        | `vfs://` / `vfs+tls://` (cloudfs-agent)                                                                                          | `sftp://`                                                                                      |
| ----------------------------- | -------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------- |
| Up to 8 MiB written           | nothing on the server yet                                                                                                        | nothing on the server yet                                                                      |
| More than 8 MiB written       | the file is created (truncated to 0 bytes if it existed) and grows in 8 MiB chunks                                               | the file is opened with `CREAT \| TRUNC` and grows in 4 MiB chunks                             |
| Close                         | the last chunk is sent; the file has its final size                                                                              | the last chunk is sent; the file has its final size                                            |
| Failure or interrupted query  | the agent removes the partial file (`/v1/upload/abort`)                                                                          | CloudFS removes the partial file                                                               |
| File removed during the write | through CloudFS: the upload is aborted; by another process: the agent keeps writing to the removed file, which does not reappear | the next chunk fails; the file is not recreated full of NUL bytes                              |
| Move over an existing file    | atomic (`rename` on the agent's host)                                                                                            | atomic with `posix-rename@openssh.com` (libssh2 ≥ 1.11.1); otherwise a swap through a backup\* |
| Size limit                    | the agent's `--max-upload-mb` (default 10240); a larger upload is refused and removed                                            | none from CloudFS                                                                              |

\* The swap renames the existing file to a hidden `.<name>.cloudfs-old-<random>`
backup, moves the new file into place, then removes the backup. For a moment the
destination does not exist; if the move fails, the backup is restored.

`FileSync()` does nothing: there is no way to make part of an upload durable
before it is closed.

**Overwriting with `COPY`.** When the target already exists, DuckDB writes to
`tmp_<name>` in the same folder and moves it over the target at the end
(`USE_TMP_FILE`, on by default for a single existing file). The move is the
atomic step above, so readers see either the old file or the new one, and a
failed `COPY` leaves the old file untouched:

```sql
COPY t TO 'sftp://user@host/data/out.parquet';                        -- old file kept on failure
COPY t TO 'sftp://user@host/data/out.parquet' (USE_TMP_FILE false);   -- truncated in place
```

With `USE_TMP_FILE false`, and for new files, partitioned writes and
`PER_THREAD_OUTPUT`, the target itself is written; a failed `COPY` removes it,
including the old contents of a file it was overwriting. This matches what
DuckDB does on the local file system.

SharePoint, OneDrive, Google Drive and Dropbox use resumable upload sessions:
the file appears only when the last chunk is committed, and an aborted session
leaves nothing behind.

The integration suites check this behaviour: `UploadVisibilityTest` and
`FailingWriteTest` in `test/test_suite.py` (VFS), and
`test_overwrite_existing_file`, `test_overwrite_without_tmp_file`,
`test_failed_copy_keeps_existing_file` and
`test_failed_copy_without_tmp_file_leaves_nothing` in `test/test_sftp_suite.py`.

## ⚠️ Known Limitations

- **Google service accounts can only write into shared drives.** They can read
  anything shared with them, but Google gives them no storage of their own.
- **Only the VFS and SFTP backends are tested end to end** (against
  cloudfs-agent and an OpenSSH server). The SharePoint, OneDrive, Google Drive
  and Dropbox backends are covered by unit tests of their shared code paths, not
  by tests against the real services.
- **Writes are sequential and, on `vfs://` and `sftp://`, not atomic.** Random
  access writes are rejected, and a file larger than 8 MiB is visible while it
  is being written. See [Write Semantics](#write-semantics).
- **Persistent secrets are stored unencrypted** by DuckDB, including the OAuth
  refresh token CloudFS keeps for persistent `oauth` secrets (opt out with
  `PERSIST_TOKEN false`). See
  [Persistent secrets on disk](docs/CREDENTIALS.md#persistent-secrets-on-disk)
  for what each secret type exposes and how to limit it.

## 📁 Project Structure

```
cloudfs/
├── src/
│   ├── core/              # Filesystem, cache, HTTP client, auth, secrets,
│   │                      # table functions
│   ├── providers/         # One directory per backend
│   │   ├── onedrive/
│   │   ├── sharepoint/
│   │   ├── gdrive/
│   │   ├── dropbox/
│   │   ├── sftp/
│   │   └── vfs/
│   ├── extension/         # DuckDB extension entry point
│   └── include/           # Headers (core/ and providers/)
├── agent/                 # cloudfs-agent: Go HTTP server behind vfs://
├── test/                  # SQL tests and the Python VFS suite
├── docs/                  # Documentation
├── scripts/               # Build, setup and development scripts
├── duckdb/                # DuckDB (git submodule)
└── extension-ci-tools/    # DuckDB extension build tooling (git submodule)
```

### Key Components

- **CloudFileSystem**: the single DuckDB `FileSystem` implementation; dispatches
  by URL scheme
- **ICloudBackend**: provider interface (stateless, capabilities-driven)
- **ICloudAuthProvider**: authentication abstraction (OAuth2, token, key-based)
- **CloudCache**: TTL cache for path → item (15 min), download URLs (50 min) and
  root IDs (24 h)
- **CloudHttpClient**: libcurl wrapper that retries 429 and 5xx responses with
  exponential backoff (4 retries; the first retry after a dropped connection
  goes out at once), honours `Retry-After` (a 429 or 503 that carries it is
  retried up to 10 times on top of those, as long as the request stays within 2
  minutes), fails a request that receives no data for `cloudfs_http_timeout`
  seconds, and gives up after 2 minutes; the final error says how many attempts
  were made and how long was spent waiting

See [docs/adding_a_provider.md](docs/adding_a_provider.md) to add a backend.

## 📖 Documentation

**First time?** Build it (above), then read
[docs/CREDENTIALS.md](docs/CREDENTIALS.md) to set up a secret for your provider.

- **[Getting Credentials](docs/CREDENTIALS.md)** - Where each provider's
  credentials come from
- **[SharePoint Quickstart](docs/QUICKSTART_SHAREPOINT.md)** - SharePoint
  integration examples
- **[Development Guide](docs/DEVELOPMENT.md)** - Contributing and development
  workflow
- **[Adding a Provider](docs/adding_a_provider.md)** - How to add new cloud
  providers
- **[Commit Guidelines](docs/COMMIT_PLAN.md)** - Git commit conventions
- **[How to Contribute](docs/CONTRIBUTING_PT.md)** - Contributing guidelines
  (Portuguese)
- **[Submit Patches](docs/COMO_SUBMETER_PATCHES.md)** - Quick guide to
  submitting patches (Portuguese)
- **[Changelog](CHANGELOG.md)** - Release notes

## 🛠️ Development

### Setup

```bash
scripts/setup_dev_tools.sh     # commitlint, pre-commit, clang-format
scripts/validate_dev_setup.sh  # check the setup
```

### Common Tasks

```bash
make release        # Build (optimized)
make debug          # Build (debug)
make test           # Run the SQL test suite against the release build
make format         # Format code
make format-check   # Check formatting without changing files
make clean          # Remove build output
```

### Commit Guidelines

We use [Conventional Commits](https://www.conventionalcommits.org/):

```bash
# Format: <type>(<scope>): <subject>
git commit -m "feat(gdrive): add resumable uploads"
git commit -m "fix(table-functions): handle null pointers"
git commit -m "docs(readme): update installation steps"
```

Valid types: `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`,
`build`, `ci`, `chore`, `revert`

See [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) for complete guidelines.

## 🧪 Testing

```bash
# SQL tests (no credentials needed)
make test

# Integration suite through vfs:// (needs the built extension, Go, and the
# DuckDB Python package matching the build)
python3 test/test_suite.py

# Integration suite through sftp:// (needs the built extension, OpenSSH's sshd
# and ssh-keygen, and the DuckDB Python package; starts its own unprivileged
# sshd on a loopback port with throwaway keys)
python3 test/test_sftp_suite.py

# Unit tests: request/response helpers, then upload, OAuth persistence,
# per-secret caching and read retries
make -C test/cpp
make -C test/cpp upload oauth cache read

# Agent tests
(cd agent && go test ./...)
```

To try the VFS backend by hand, build and start the agent, then point DuckDB at
it:

```bash
(cd agent && go build -o ../cloudfs-agent .)
./cloudfs-agent --token your-agent-token --port 8765 --root /data
```

```sql
CREATE SECRET v (TYPE vfs, PROVIDER token, TOKEN 'your-agent-token');
SELECT * FROM ls('vfs://localhost:8765/');
```

The agent serves whatever `--root` points at to anyone holding the token, so
scope both the root and the listen address:

| Flag                  | Default     | Notes                                                               |
| --------------------- | ----------- | ------------------------------------------------------------------- |
| `--token`             | —           | Required. `openssl rand -hex 32`                                    |
| `--root`              | —           | Required. Exporting `/` also needs `--allow-root-export`            |
| `--bind`              | `127.0.0.1` | This host only. `0.0.0.0` for every interface                       |
| `--port`              | `8765`      |                                                                     |
| `--tls`               | off         | With `--cert` and `--key`; required on any `--bind` but loopback    |
| `--allow-plaintext`   | off         | Plain HTTP on a non-loopback `--bind`: token and files in the clear |
| `--allow-root-export` | off         | Permits `--root /`                                                  |
| `--read-only`         | off         | Rejects every write operation                                       |

`/v1/ping` answers the status and version only, never the root's path.

To reach an agent on another machine, either serve TLS on every interface
(`vfs+tls://` on the client; see [the agent's certificate](docs/CREDENTIALS.md)
for a self-signed one):

```bash
./cloudfs-agent --token "$TOKEN" --root /data --bind 0.0.0.0 --port 8766 \
    --tls --cert /etc/cloudfs/cert.pem --key /etc/cloudfs/key.pem
```

or keep the default loopback address and tunnel to it over SSH, so the agent is
never exposed (`vfs://localhost:8765` on the client):

```bash
ssh -N -L 8765:127.0.0.1:8765 user@server
```

In a container, where the published port arrives on the container's own
interface, pass `--bind 0.0.0.0` with `--tls`, or with `--allow-plaintext` when
the port is published to the host's loopback only (`-p 127.0.0.1:8765:8765`).

Symbolic links inside the root are followed only when their target, with every
link resolved, is still inside the root. Such a link is served as its target:
`stat`, `ls` and reads report the target's size and type, and writing to the
link writes its target. A link that leads outside the root, or to nothing,
answers `403` (or `404` when dangling), is left out of listings and is never
written through. Deleting or moving a link acts on the link itself. Links to
folders are listed as folders but not descended into by recursive listings, so
link cycles cannot loop. This is a path check, not a sandbox: anything that can
change the tree while the agent runs can still race it, so run the agent as a
user that cannot read what it must not serve.

## 🤝 Contributing

1. Fork the repository
1. Create a feature branch: `git checkout -b feat/amazing-feature`
1. Make your changes following our [commit guidelines](docs/COMMIT_PLAN.md)
1. Run `make format-check` and `make test`
1. Commit: `git commit -m "feat(provider): add amazing feature"`
1. Push: `git push origin feat/amazing-feature`
1. Open a Pull Request

See [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) for detailed contributing
guidelines.

## 📋 Requirements

- **C++ Compiler**: GCC or Clang with C++17 support
- **CMake**: 3.10 or later
- **OpenSSL**, **libcurl**, **libssh2** (for SFTP), **zlib**
- **DuckDB**: v1.5.4 (built from the `duckdb` submodule)
- **Go**: only to build `cloudfs-agent`

## 📄 License

MIT License - see [LICENSE](LICENSE) file for details.

## 🙏 Acknowledgments

- [DuckDB](https://duckdb.org/) - Amazing embedded database
- Built on top of DuckDB's extension template

## 📞 Support

- **Issues**: [GitHub Issues](https://github.com/trouchet/cloudfs/issues)

______________________________________________________________________

**Made with ❤️ for the DuckDB community**
