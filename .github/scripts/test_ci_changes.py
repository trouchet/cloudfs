"""Tests for ci_changes.py: which CI jobs a pull request's changed paths turn on.

    python -m unittest discover -s .github/scripts -p 'test_*.py'
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ci_changes  # noqa: E402

ALL_TESTS = {"build", "ext_unit", "cpp_unit", "agent_unit", "vfs", "sftp", "bench", "bench_smoke"}


def on(paths, **kwargs):
    """The set of outputs that are true for these paths."""
    return {k for k, v in ci_changes.select(paths, **kwargs).items() if v}


class PullRequestTest(unittest.TestCase):
    def test_docs_only_runs_nothing(self):
        self.assertEqual(on(["README.md", "CHANGELOG.md", "docs/DEVELOPMENT.md", "LICENSE"]), set())

    def test_repo_metadata_runs_nothing(self):
        paths = [".gitignore", ".pre-commit-config.yaml", "package.json", ".secrets.baseline", "scripts/check_deps.sh"]
        self.assertEqual(on(paths), set())

    def test_benchmarks_run_their_tests_and_the_smoke_benchmark_on_the_linux_build(self):
        self.assertEqual(
            on(["benchmarks/runner.py", "benchmarks/tests/test_runner.py"]), {"bench", "build", "bench_smoke"}
        )

    def test_agent_runs_go_tests_the_vfs_suite_and_the_smoke_benchmark_on_the_linux_build(self):
        # bench-unit builds the agent for its vfs-local topology tests.
        self.assertEqual(on(["agent/main.go"]), {"agent_unit", "build", "vfs", "bench", "bench_smoke"})

    def test_vfs_suite_needs_the_linux_build(self):
        self.assertEqual(on(["test/test_suite.py"]), {"build", "vfs"})

    def test_sftp_suite_needs_the_linux_build(self):
        self.assertEqual(on(["test/test_sftp_suite.py"]), {"build", "sftp"})

    def test_cpp_tests_run_both_unit_jobs(self):
        self.assertEqual(on(["test/cpp/test_retry.cpp"]), {"cpp_unit", "ext_unit"})

    def test_sql_tests_run_in_the_linux_build(self):
        self.assertEqual(on(["test/sql/table_functions.test"]), {"build"})

    def test_extension_source_runs_every_linux_test(self):
        self.assertEqual(
            on(["src/core/cloud_http.cpp"]), {"build", "ext_unit", "cpp_unit", "vfs", "sftp", "bench_smoke"}
        )

    def test_markdown_under_src_is_still_source(self):
        # Only the paths listed as documentation are skipped.
        self.assertIn("build", on(["src/README.md"]))

    def test_build_and_ci_files_run_the_full_matrix(self):
        for path in [
            ".github/workflows/MainDistributionPipeline.yml",
            ".github/scripts/ci_changes.py",
            "CMakeLists.txt",
            "Makefile",
            "extension_config.cmake",
            "vcpkg.json",
            "duckdb",
            "extension-ci-tools",
            ".gitmodules",
        ]:
            with self.subTest(path=path):
                self.assertEqual(on([path]), ALL_TESTS | {"full"})

    def test_unknown_path_runs_every_linux_test_but_not_the_full_matrix(self):
        self.assertEqual(on(["tools/new_thing.py"]), ALL_TESTS)

    def test_outputs_are_the_union_over_paths(self):
        self.assertEqual(on(["benchmarks/x.py", "test/test_sftp_suite.py"]), {"bench", "build", "bench_smoke", "sftp"})

    def test_full_ci_label_runs_everything(self):
        self.assertEqual(on(["README.md"], labels=["docs", "ci:full"]), ALL_TESTS | {"full"})

    def test_other_labels_change_nothing(self):
        self.assertEqual(on(["README.md"], labels=["docs"]), set())

    def test_no_changes_runs_nothing(self):
        self.assertEqual(on([]), set())


class OtherEventsTest(unittest.TestCase):
    def test_push_and_dispatch_run_everything(self):
        for event in ["push", "workflow_dispatch"]:
            with self.subTest(event=event):
                self.assertEqual(on(["README.md"], event=event), ALL_TESTS | {"full"})


class OutputTest(unittest.TestCase):
    def test_writes_every_output_as_true_or_false(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "github_output")
            ci_changes.write_outputs(ci_changes.select(["benchmarks/x.py"]), out)
            with open(out) as f:
                lines = sorted(f.read().splitlines())
        on_ = {"bench", "build", "bench_smoke"}
        self.assertEqual(lines, sorted(f"{k}={'true' if k in on_ else 'false'}" for k in ALL_TESTS | {"full"}))


if __name__ == "__main__":
    unittest.main()
