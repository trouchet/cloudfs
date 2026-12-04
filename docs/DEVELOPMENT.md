# 🛠️ CloudFS Development Guide

## 📋 Table of Contents

- [Setup](#setup)
- [Commit Guidelines](#commit-guidelines)
- [Code Style](#code-style)
- [Pre-commit Hooks](#pre-commit-hooks)
- [Testing](#testing)
- [Continuous Integration](#continuous-integration)
- [Releasing](#releasing)
- [Common Tasks](#common-tasks)

______________________________________________________________________

## 🚀 Setup

### 1. Install Development Tools

```bash
chmod +x setup_dev_tools.sh
./setup_dev_tools.sh
```

This script installs:

- ✅ Python 3 + pip
- ✅ Node.js + npm
- ✅ pre-commit
- ✅ commitlint
- ✅ clang-format
- ✅ shellcheck
- ✅ cmake-format
- ✅ detect-secrets

### 2. Verify Installation

```bash
# Check pre-commit hooks
pre-commit --version

# Run all checks on existing files
pre-commit run --all-files

# Test commit message validation
echo "test: invalid commit" | npx commitlint
```

______________________________________________________________________

## 📝 Commit Guidelines

### Format

```
<type>(<scope>): <subject>

[optional body]

[optional footer]
```

### Valid Types

| Type       | Description              | Example                                      |
| ---------- | ------------------------ | -------------------------------------------- |
| `feat`     | New feature              | `feat(gdrive): add resumable uploads`        |
| `fix`      | Bug fix                  | `fix(table-functions): handle null pointers` |
| `docs`     | Documentation only       | `docs(readme): update build instructions`    |
| `style`    | Code style changes       | `style(core): fix indentation`               |
| `refactor` | Code refactoring         | `refactor(cache): simplify LRU logic`        |
| `perf`     | Performance improvements | `perf(http): reduce connection overhead`     |
| `test`     | Add or update tests      | `test(providers): add OneDrive auth tests`   |
| `build`    | Build system changes     | `build(cmake): update DuckDB version`        |
| `ci`       | CI configuration         | `ci(github): add clang-tidy workflow`        |
| `chore`    | Maintenance tasks        | `chore(deps): update vcpkg packages`         |
| `revert`   | Revert previous commit   | `revert: "feat(gdrive): add batch API"`      |

### Valid Scopes

- `core` - Core filesystem/backend
- `table-functions` - ls, stat, du functions
- `auth` - Authentication providers
- `cache` - Caching layer
- `http` - HTTP client
- `providers` - Cloud providers (generic)
- `onedrive` - OneDrive provider
- `sharepoint` - SharePoint provider
- `gdrive` - Google Drive provider
- `dropbox` - Dropbox provider
- `sftp` - SFTP provider
- `vfs` - VFS/agent provider
- `agent` - Go agent service
- `extension` - DuckDB extension wrapper
- `build` - Build system
- `deps` - Dependencies
- `docs` - Documentation
- `tests` - Test infrastructure
- `scripts` - Shell scripts

### Rules

✅ **DO**:

- Use lowercase for type and scope
- Use imperative mood ("add" not "added")
- Keep subject line under 100 characters
- Separate subject from body with blank line
- Wrap body at 100 characters

❌ **DON'T**:

- End subject line with period
- Use past tense
- Include issue numbers in subject (put in footer)
- Capitalize subject line
- Commit directly to master/main branch

### Examples

#### Simple Commit

```bash
git commit -m "fix(table-functions): handle empty directory paths"
```

#### Commit with Body

```bash
git commit -m "feat(onedrive): add delta sync support

Implement delta query API to efficiently sync only changed files.
This reduces bandwidth and improves performance for large datasets.

Closes #123"
```

#### Breaking Change

```bash
git commit -m "feat(auth)!: change OAuth flow to PKCE

BREAKING CHANGE: OAuth tokens now use PKCE flow. Existing tokens
will need to be regenerated."
```

______________________________________________________________________

## 🎨 Code Style

### C++ Style

We use **clang-format** with LLVM-based style:

- Indent: 4 spaces
- Line length: 100 characters
- Pointer alignment: left (`int* ptr`)
- Braces: attached style

**Format all C++ files**:

```bash
npm run format:cpp
```

**Format single file**:

```bash
clang-format -i src/core/cloud_filesystem.cpp
```

### CMake Style

- Indent: 2 spaces
- Commands: lowercase

**Format CMakeLists.txt**:

```bash
npm run format:cmake
```

### Shell Scripts

- Indent: 2 spaces
- Use shellcheck for linting

**Check shell scripts**:

```bash
npm run check:shell
```

______________________________________________________________________

## 🪝 Pre-commit Hooks

### What Gets Checked

#### On Every Commit:

- ✅ File size (max 1MB)
- ✅ End of file newlines
- ✅ Trailing whitespace
- ✅ Merge conflict markers
- ✅ YAML/JSON syntax
- ✅ C++ formatting (clang-format)
- ✅ CMake formatting
- ✅ Shell script linting (shellcheck)
- ✅ Markdown formatting
- ✅ Secret detection
- ✅ Go formatting (for agent/)

#### On Commit Message:

- ✅ Conventional commit format
- ✅ Valid type and scope
- ✅ Length limits

### Manual Run

```bash
# Run all hooks on all files
pre-commit run --all-files

# Run specific hook
pre-commit run clang-format --all-files
pre-commit run shellcheck --all-files

# Skip hooks (use sparingly!)
git commit --no-verify -m "wip: temporary commit"
```

### Update Hooks

```bash
# Update to latest versions
pre-commit autoupdate

# Reinstall hooks
pre-commit clean
pre-commit install --hook-type pre-commit
pre-commit install --hook-type commit-msg
```

______________________________________________________________________

## 🧪 Testing

### Run Tests

```bash
# Full build and test
./build_and_test.sh

# Quick dependency check
./check_deps.sh

# Manual test
duckdb -unsigned << EOF
LOAD './cloudfs.duckdb_extension';
SELECT cloudfs_version();
EOF
```

### Test Before Commit

```bash
# 1. Check code style
npm run lint

# 2. Run unit tests
./build_and_test.sh

# 3. Verify commit message format
echo "fix(core): your message" | npx commitlint
```

______________________________________________________________________

## 🤖 Continuous Integration

`.github/workflows/MainDistributionPipeline.yml` runs on pull requests, on
pushes to `main`, on `v*` tags and by hand (`workflow_dispatch`). Branches are
not built on push: open a pull request.

A pull request runs only the jobs its changed paths need. The first job, *Select
jobs*, lists the changed files and applies the rules in
`.github/scripts/ci_changes.py`; its log shows which jobs each path turned on.

| Changed path                                                                                                                    | Jobs                                                                                          |
| ------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------- |
| `src/`                                                                                                                          | Linux build (with `test/sql`), both unit test jobs, VFS and SFTP integration, benchmark smoke |
| `test/sql/`                                                                                                                     | Linux build                                                                                   |
| `test/cpp/`                                                                                                                     | Unit tests (helpers), Unit tests (upload and OAuth persistence)                               |
| `test/test_suite.py`                                                                                                            | Linux build, VFS integration                                                                  |
| `test/test_sftp_suite.py`                                                                                                       | Linux build, SFTP integration                                                                 |
| `agent/`                                                                                                                        | Agent tests, Linux build, VFS integration, benchmark tests and smoke                          |
| `benchmarks/`                                                                                                                   | Benchmark tests, Linux build, benchmark smoke                                                 |
| `.github/`, `CMakeLists.txt`, `Makefile`, `extension_config.cmake`, `vcpkg.json`, `duckdb`, `extension-ci-tools`, `.gitmodules` | Everything, including the other nine platforms (Linux arm64, macOS, Windows, Wasm)            |
| `docs/`, `scripts/`, top-level `*.md`, `LICENSE`, editor, hook and commitlint configuration                                     | None                                                                                          |
| Anything else                                                                                                                   | Every Linux job                                                                               |

The format check always runs, and so do pre-commit.ci and GitGuardian.

*Benchmark smoke (VFS)* runs the Smoke benchmark (`parquet-full-scan` on the
Smoke dataset, through the local disk and through `vfs://` to a local
`cloudfs-agent`) with the extension built by *Build extension binaries
(linux_amd64)*, and keeps `results/<run-id>/` as the `bench-smoke-results`
artifact. It fails only when the run is invalid or failed (a wrong checksum, the
paths disagreeing, a dataset that does not match its manifest, a workload
error), never because of a performance number: hosted runners are too noisy for
that. It takes about 5 minutes and times out at 10.

Longer benchmarks (Standard and Stress profiles, fault injection, any workload)
run in a separate workflow, *Benchmark* (`.github/workflows/benchmark.yml`), by
hand or every Monday. It is not part of pull requests or of *CI result* and
gates nothing; see "Running benchmarks" in
[benchmarks/README.md](../benchmarks/README.md#running-benchmarks).

Every push to `main` and every tag builds all ten platforms. To build all of
them on a pull request:

- add the `ci:full` label; it applies from the next push to the pull request
  (the workflow does not run when a label is added), or
- run the workflow on the branch now:
  `gh workflow run "Main Extension Distribution Pipeline" --ref <branch>`.

The last job, *CI result*, passes only when every other job passed or was not
needed; a failed, cancelled or abandoned job (a build no runner picked up) fails
it. It is the one check to require if `main` gets branch protection.

When you add a directory, add a rule for it to `ci_changes.py` and a test to
`.github/scripts/test_ci_changes.py`
(`python -m unittest discover -s .github/scripts -p 'test_*.py'`).

______________________________________________________________________

## 📦 Releasing

`INSTALL cloudfs FROM community` installs whatever the
[duckdb/community-extensions](https://github.com/duckdb/community-extensions)
registry builds from its copy of `description.yml`, at the commit named by
`repo.ref`. That copy changes only through a pull request to the registry, so a
tag here does not publish anything by itself.

1. **Prepare the version on `main`.** Set the new version in all four places:

   - `description.yml` (`extension.version`, without the `v`)
   - `extension_config.cmake` (`EXTENSION_VERSION`, with the `v`)
   - the fallback in `src/extension/cloudfs_extension.cpp`, returned by
     `cloudfs_version()`
   - `flagVersion` in `agent/main.go`

   In `CHANGELOG.md`, rename `## Unreleased` to the version and date, and start
   a new empty `## Unreleased`. Merge this through a pull request.

1. **Tag the merge commit** and push the tag: `git tag -a vX.Y.Z -m vX.Y.Z` and
   `git push origin vX.Y.Z`. The tag builds all ten platforms; wait for the
   pipeline to pass.

1. **Point `description.yml` at the tag.** Set `repo.ref` to the commit the tag
   points to (`git rev-parse vX.Y.Z^{commit}`), keeping the
   `# pragma: allowlist secret` comment, and merge that through a pull request.
   `repo.ref` cannot point at the tag's own commit before it exists, which is
   why this is a separate step. Check that `extension.version` and `repo.ref`
   describe the same release: `git describe --tags <ref>` must print `vX.Y.Z`.

1. **Open a pull request to the registry** that replaces
   `extensions/cloudfs/description.yml` with this repository's file. The
   registry builds every platform from `repo.ref`.

1. **Verify the published build** once the registry pull request is merged, in a
   clean DuckDB of the version the registry builds for:

   ```sql
   FORCE INSTALL cloudfs FROM community;
   LOAD cloudfs;
   SELECT cloudfs_version();  -- must print vX.Y.Z
   ```

   Record the result in the release notes.

______________________________________________________________________

## 🔧 Common Tasks

### Add a New Provider

1. Create provider files:

   ```bash
   touch src/providers/newprovider/newprovider_backend.cpp
   touch src/include/providers/newprovider_backend.hpp
   ```

1. Format code:

   ```bash
   clang-format -i src/providers/newprovider/*
   ```

1. Commit:

   ```bash
   git add src/providers/newprovider/
   git commit -m "feat(providers): add NewProvider backend"
   ```

### Fix Formatting Issues

```bash
# Let pre-commit fix what it can
pre-commit run --all-files

# Check what changed
git diff

# Commit fixes
git add -u
git commit -m "style: apply clang-format to all files"
```

### Update Dependencies

```bash
# Update vcpkg packages
vcpkg update

# Update npm packages
npm update

# Commit changes
git add vcpkg.json package.json package-lock.json
git commit -m "chore(deps): update dependencies"
```

### Debug Pre-commit Issues

```bash
# Verbose output
pre-commit run --all-files --verbose

# Show which files are checked
pre-commit run --all-files --show-diff-on-failure

# Skip problematic hook temporarily
SKIP=clang-format git commit -m "fix: emergency fix"
```

______________________________________________________________________

## 🚨 Troubleshooting

### "commitlint not found"

```bash
npm install
npx commitlint --version
```

### "clang-format not found"

```bash
# Linux
sudo apt-get install clang-format

# macOS
brew install clang-format
```

### "pre-commit hook failed"

1. Check what failed:

   ```bash
   pre-commit run --all-files
   ```

1. Auto-fix formatting:

   ```bash
   npm run format:cpp
   git add -u
   ```

1. If still failing, check specific file:

   ```bash
   clang-format --dry-run --Werror src/path/to/file.cpp
   ```

### "Secrets detected"

If detect-secrets flags a false positive:

```bash
# Update baseline to ignore it
detect-secrets scan --baseline .secrets.baseline

# Or add inline pragma to the file:
# pragma: allowlist secret
```

______________________________________________________________________

## 📚 Additional Resources

- [Conventional Commits](https://www.conventionalcommits.org/)
- [pre-commit Documentation](https://pre-commit.com/)
- [commitlint Rules](https://commitlint.js.org/#/reference-rules)
- [clang-format Style Options](https://clang.llvm.org/docs/ClangFormatStyleOptions.html)
- [DuckDB Extension Development](https://duckdb.org/docs/extensions/overview)

______________________________________________________________________

## ✅ Checklist for Contributors

Before submitting a PR:

- [ ] Code follows project style (run `npm run format:cpp`)
- [ ] All pre-commit hooks pass (`pre-commit run --all-files`)
- [ ] Commit messages follow conventional format
- [ ] Tests pass (`./build_and_test.sh`)
- [ ] Documentation updated (if needed)
- [ ] No secrets committed (`detect-secrets scan`)
- [ ] Branch is up to date with main/master

______________________________________________________________________

**Happy coding! 🚀**
