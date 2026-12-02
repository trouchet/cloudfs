# CloudFS documentation

Start with the [project README](../README.md). It covers what CloudFS does, how
to build it, the URL shape for every provider, and the known limitations. This
page is the index for everything else.

## Using CloudFS

1. **[../README.md](../README.md)** — install, build, load, and the table of
   supported URL schemes.
1. **[CREDENTIALS.md](CREDENTIALS.md)** — where each provider's credentials come
   from, which `CREATE SECRET` to write with them, and what a persistent secret
   exposes on disk.
1. **[QUICKSTART_SHAREPOINT.md](QUICKSTART_SHAREPOINT.md)** — a worked example
   end to end, using SharePoint.

CloudFS reads credentials **only** through DuckDB's secret manager. There is no
environment-variable fallback and no automatic login: every provider needs a
`CREATE SECRET` before its URLs resolve.

## Developing CloudFS

- **[DEVELOPMENT.md](DEVELOPMENT.md)** — build, test and debug workflow.
- **[adding_a_provider.md](adding_a_provider.md)** — implement a new backend
  against the `ICloudBackend` interface.
- **[secret-storage-proposal.md](secret-storage-proposal.md)** — requirements
  and options for keeping credentials out of plain-text files (proposal).
- **[CONTRIBUTING_PT.md](CONTRIBUTING_PT.md)** — contribution guide
  (Portuguese).
- **[COMO_SUBMETER_PATCHES.md](COMO_SUBMETER_PATCHES.md)** and
  **[SUBMIT_PATCH_QUICK_REFERENCE.md](SUBMIT_PATCH_QUICK_REFERENCE.md)** —
  submitting a patch (Portuguese).
- **[COMMITLINT_SETUP.md](COMMITLINT_SETUP.md)** and
  **[COMMIT_PLAN.md](COMMIT_PLAN.md)** — commit conventions and hook setup.

### Make targets

The `Makefile` delegates to
`extension-ci-tools/makefiles/duckdb_extension.Makefile`. The targets it
provides:

| Target              | Purpose                                  |
| ------------------- | ---------------------------------------- |
| `make release`      | Build DuckDB and the extension (default) |
| `make debug`        | Debug build                              |
| `make test`         | Run `test/sql/*.test` against the build  |
| `make format`       | Apply clang-format and cmake-format      |
| `make format-check` | Check formatting without writing         |
| `make clean`        | Remove `build/`                          |

A first build compiles DuckDB itself and takes a while. Both submodules must be
checked out first:

```bash
git submodule update --init --recursive
make release
```

## Helper scripts

In `scripts/` at the project root:

| Script                                  | Purpose                                       |
| --------------------------------------- | --------------------------------------------- |
| `scripts/compile_for_current_duckdb.sh` | Compile against the DuckDB you have installed |
| `scripts/setup_secrets.sh`              | Interactive secret setup                      |
| `scripts/extract_from_aca.sh`           | Pull SharePoint credentials out of Azure ACA  |
| `scripts/duckdb-cloudfs.sh`             | Run DuckDB with `-unsigned` and the extension |
| `scripts/submit_patch.sh`               | Walk through submitting a patch               |

`scripts/README.md` documents each one in detail.

## Elsewhere

- **[../CHANGELOG.md](../CHANGELOG.md)** — what changed in each release.
- **[GitHub issues](https://github.com/trouchet/cloudfs/issues)** — bugs,
  questions and feature requests.
