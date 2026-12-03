"""Decide which CI jobs a change needs, from the paths it touches (#165).

Run by the `changes` job of MainDistributionPipeline.yml.  On a pull request
it lists the files the pull request changes (the merge commit against its first
parent) and turns on only the jobs that test them; every other event (a push to
main, a tag, workflow_dispatch) turns on everything.  Each output is written to
$GITHUB_OUTPUT as `name=true` or `name=false`:

  build       the linux_amd64 build of the reusable DuckDB workflow, which also
              runs test/sql
  ext_unit    Unit tests (upload and OAuth persistence): a static release build
  cpp_unit    make -C test/cpp
  agent_unit  go vet / go test in agent/
  vfs         VFS integration tests (needs build)
  sftp        SFTP integration tests (needs build)
  bench       Benchmark framework unit tests
  bench_smoke Benchmark smoke (VFS): the Smoke benchmark on L0 and L2 (needs
              build)
  full        the other nine platforms of the build matrix

A path that matches no rule turns on every Linux test, so a new directory is
tested until a rule says otherwise.  The format check always runs and is not an
output.  The `ci:full` label turns on everything; it is read when the pull
request's workflow starts (opened, pushed to, reopened), not when it is added.

    python .github/scripts/ci_changes.py --event pull_request --labels 'a,b'
"""

import argparse
import os
import subprocess
import sys

OUTPUTS = ("build", "ext_unit", "cpp_unit", "agent_unit", "vfs", "sftp", "bench", "bench_smoke", "full")
LINUX_TESTS = frozenset(OUTPUTS) - {"full"}
EVERYTHING = frozenset(OUTPUTS)
FULL_LABEL = "ci:full"

# Files that decide how anything is built or tested: the full matrix.
_FULL_EXACT = {
    "CMakeLists.txt",
    "Makefile",
    "extension_config.cmake",
    "vcpkg.json",
    "duckdb",
    "extension-ci-tools",
    ".gitmodules",
}
_FULL_PREFIXES = (".github/",)

# Files no CI job reads, besides the format check and pre-commit.ci.
_NONE_EXACT = {
    "LICENSE",
    ".gitignore",
    ".editorconfig",
    ".clang-format",
    ".pre-commit-config.yaml",
    ".commitlintrc.json",
    "commitlint.config.js",
    "package.json",
    "package-lock.json",
    ".secrets.baseline",
    "description.yml",
}
_NONE_PREFIXES = ("docs/", "scripts/")

# First match wins.
_PREFIX_RULES = (
    ("src/", {"build", "ext_unit", "cpp_unit", "vfs", "sftp", "bench_smoke"}),
    ("test/sql/", {"build"}),
    ("test/cpp/", {"cpp_unit", "ext_unit"}),
    ("test/test_suite.py", {"build", "vfs"}),
    ("test/test_sftp_suite.py", {"build", "sftp"}),
    # bench-unit builds the agent for its vfs-local topology tests; bench-smoke
    # runs the benchmark through the extension and the agent.
    ("agent/", {"agent_unit", "build", "vfs", "bench", "bench_smoke"}),
    ("benchmarks/", {"bench", "build", "bench_smoke"}),
)


def jobs_for(path):
    """The outputs one changed path turns on."""
    if path in _FULL_EXACT or path.startswith(_FULL_PREFIXES):
        return EVERYTHING
    for prefix, jobs in _PREFIX_RULES:
        if path == prefix or path.startswith(prefix):
            return frozenset(jobs)
    # Documentation at the top level or under docs/; markdown elsewhere (src/,
    # test/) may be read by tests and falls through to the default.
    if path in _NONE_EXACT or path.startswith(_NONE_PREFIXES) or ("/" not in path and path.endswith(".md")):
        return frozenset()
    return LINUX_TESTS


def select(paths, event="pull_request", labels=()):
    """{output: bool} for a change to `paths`."""
    if event != "pull_request" or FULL_LABEL in labels:
        on = EVERYTHING
    else:
        on = frozenset().union(*(jobs_for(p) for p in paths)) if paths else frozenset()
    return {name: name in on for name in OUTPUTS}


def write_outputs(selected, path):
    with open(path, "a") as f:
        for name in OUTPUTS:
            f.write(f"{name}={'true' if selected[name] else 'false'}\n")


def changed_paths():
    """Paths a pull request changes: its merge commit against the base branch."""
    out = subprocess.run(
        ["git", "diff", "--name-only", "HEAD^1", "HEAD"], check=True, capture_output=True, text=True
    ).stdout
    return [line for line in out.splitlines() if line]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--event", required=True)
    parser.add_argument("--labels", default="", help="comma-separated pull request labels")
    args = parser.parse_args(argv)

    labels = [label.strip() for label in args.labels.split(",") if label.strip()]
    paths = changed_paths() if args.event == "pull_request" else []
    selected = select(paths, event=args.event, labels=labels)

    print(f"event: {args.event}; labels: {labels or '-'}; {len(paths)} changed path(s)")
    for p in paths:
        print(f"  {p}: {', '.join(sorted(jobs_for(p))) or '-'}")
    print("jobs: " + (", ".join(n for n in OUTPUTS if selected[n]) or "format check only"))

    if os.environ.get("GITHUB_OUTPUT"):
        write_outputs(selected, os.environ["GITHUB_OUTPUT"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
