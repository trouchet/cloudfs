"""Tests of the sample aggregator (BENCH-012A): statistics, minimum N, run classification, summary.json."""

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest

from benchmarks.report import aggregate
from benchmarks.runner import cli, results, schema

RUN_ID = "20261202T120000Z-0123456789ab"
STAMP = "2026-12-02T12:00:00.000000Z"


def run_doc(n, status="valid", reasons=(), recorded=None):
    return {
        "schema_version": "1.0",
        "kind": "run",
        "run_id": RUN_ID,
        "benchmark_version": "0.1.0",
        "cloudfs_commit_sha": "a" * 40,
        "cloudfs_worktree_dirty": False,
        "versions": {"python": "3.12.0", "duckdb": "1.5.4", "cloudfs": "0.2.0", "platform": "linux"},
        "scenario": "default",
        "profile": "smoke",
        "workload_id": "noop",
        "concurrency": 1,
        "threads": 1,
        "cache_state": "cold",
        "warmup_iterations": 1,
        "samples_planned": n,
        "samples_recorded": n if recorded is None else recorded,
        "params": {},
        "config_source": "test",
        "started_at": STAMP,
        "finished_at": None if status == "running" else STAMP,
        "status": status,
        "invalid_reasons": list(reasons),
    }


def sample_doc(i, duration_ns, passed=True, metrics=None):
    return {
        "schema_version": "1.0",
        "kind": "sample",
        "run_id": RUN_ID,
        "index": i,
        "started_at": STAMP,
        "duration_ns": duration_ns,
        "correctness": {"passed": passed, "detail": None if passed else "checksum mismatch"},
        "metrics": metrics(i) if metrics else {},
    }


class RunFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bench-aggregate-")
        self.addCleanup(shutil.rmtree, self.tmp)

    def write_run(self, durations, status="valid", reasons=(), failed=(), metrics=None, planned=None):
        run_dir = os.path.join(self.tmp, f"run{len(os.listdir(self.tmp))}")
        os.mkdir(run_dir)
        n = len(durations)
        run = run_doc(planned or n, status, reasons, recorded=n)
        with open(os.path.join(run_dir, results.RUN_FILE), "w", encoding="utf-8") as f:
            json.dump(run, f)
        with open(os.path.join(run_dir, results.SAMPLES_FILE), "w", encoding="utf-8") as f:
            for i, d in enumerate(durations):
                f.write(json.dumps(sample_doc(i, d, i not in failed, metrics)) + "\n")
        return run_dir


class AggregateTest(RunFixture):
    # -- statistics ---------------------------------------------------------

    def test_median_and_mad_of_known_values(self):
        stats = aggregate.describe([1, 2, 3, 4, 100])
        self.assertEqual(stats["n"], 5)
        self.assertEqual(stats["median"], 3)
        # |x - 3| = 2, 1, 0, 1, 97 -> median 1
        self.assertEqual(stats["mad"], 1)
        self.assertEqual(stats["p50"], 3)
        self.assertEqual(stats["min"], 1)
        self.assertEqual(stats["max"], 100)

    def test_median_of_an_even_count_is_the_mean_of_the_middle_pair(self):
        stats = aggregate.describe([4, 1, 3, 2])
        self.assertEqual(stats["median"], 2.5)
        self.assertEqual(stats["mad"], 1.0)

    def test_percentile_interpolates_between_closest_ranks(self):
        values = list(range(1, 101))  # 1..100
        self.assertAlmostEqual(aggregate.percentile(values, 95), 95.05)
        self.assertAlmostEqual(aggregate.percentile(values, 99), 99.01)
        self.assertEqual(aggregate.percentile([7], 99), 7)

    def test_p95_is_omitted_below_30_samples_with_a_reason(self):
        stats = aggregate.describe(list(range(29)))
        self.assertIsNone(stats["p95"])
        self.assertIn("p95", stats["omitted"])
        self.assertIn("30", stats["omitted"]["p95"])
        self.assertIn("29", stats["omitted"]["p95"])

    def test_p95_present_at_30_and_p99_only_at_100(self):
        at30 = aggregate.describe(list(range(30)))
        self.assertIsNotNone(at30["p95"])
        self.assertIsNone(at30["p99"])
        self.assertIn("100", at30["omitted"]["p99"])
        at100 = aggregate.describe(list(range(100)))
        self.assertIsNotNone(at100["p99"])
        self.assertEqual(at100["omitted"], {})

    def test_no_values(self):
        with self.assertRaises(ValueError):
            aggregate.describe([])

    # -- summary of a valid run ---------------------------------------------

    def test_valid_run_summary(self):
        run_dir = self.write_run(
            [1_000_000_000, 3_000_000_000, 2_000_000_000], metrics=lambda i: {"bytes": 100 * (i + 1)}
        )
        summary = aggregate.summarize(run_dir)
        self.assertEqual(summary["classification"], "valid")
        self.assertTrue(summary["aggregated"])
        self.assertEqual(summary["duration_ns"]["n"], 3)
        self.assertEqual(summary["duration_ns"]["median"], 2_000_000_000)
        self.assertEqual(summary["metrics"]["bytes"]["median"], 200)
        self.assertEqual(summary["metrics"]["bytes"]["n"], 3)
        # 3 iterations in 6 s; 600 bytes in 6 s
        self.assertAlmostEqual(summary["throughput"]["iterations_per_s"], 0.5)
        self.assertAlmostEqual(summary["throughput"]["metrics_per_s"]["bytes"], 100.0)
        self.assertEqual(summary["samples"], {"planned": 3, "recorded": 3, "passed": 3, "failed": 0, "error_rate": 0.0})
        self.assertEqual(schema.errors(summary, aggregate.load_summary_schema()), [])

    def test_metric_missing_from_some_samples_publishes_its_own_n(self):
        run_dir = self.write_run([10, 20, 30, 40], metrics=lambda i: {"retries": 1} if i % 2 else {})
        summary = aggregate.summarize(run_dir)
        self.assertEqual(summary["duration_ns"]["n"], 4)
        self.assertEqual(summary["metrics"]["retries"]["n"], 2)

    def test_write_creates_summary_json_next_to_the_run(self):
        run_dir = self.write_run([5, 6, 7])
        path = aggregate.write_summary(run_dir)
        self.assertEqual(path, os.path.join(run_dir, aggregate.SUMMARY_FILE))
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["run_id"], RUN_ID)

    # -- runs that must not be aggregated -----------------------------------

    def assertNotAggregated(self, summary, classification):
        self.assertEqual(summary["classification"], classification)
        self.assertFalse(summary["aggregated"])
        self.assertIsNone(summary["duration_ns"])
        self.assertEqual(summary["metrics"], {})
        self.assertIsNone(summary["throughput"])
        self.assertTrue(summary["reasons"])
        self.assertEqual(schema.errors(summary, aggregate.load_summary_schema()), [])

    def test_integrity_failure_is_invalid_and_not_aggregated(self):
        run_dir = self.write_run(
            [10, 20, 30], status="invalid", reasons=["sample 1 failed its integrity check: x"], failed={1}
        )
        summary = aggregate.summarize(run_dir)
        self.assertNotAggregated(summary, "invalid")
        self.assertEqual(summary["samples"]["failed"], 1)
        self.assertAlmostEqual(summary["samples"]["error_rate"], 1 / 3)

    def test_run_marked_valid_but_with_a_failed_sample_is_caught_by_the_gate(self):
        run_dir = self.write_run([10, 20, 30], status="valid", failed={2})
        summary = aggregate.summarize(run_dir)
        self.assertNotAggregated(summary, "invalid")
        self.assertTrue(any("sample 2" in r for r in summary["reasons"]))

    def test_workload_error_is_failed(self):
        run_dir = self.write_run([10], status="invalid", reasons=["error: RuntimeError: boom"], planned=3)
        self.assertNotAggregated(aggregate.summarize(run_dir), "failed")

    def test_interrupted_run_is_failed(self):
        run_dir = self.write_run([10], status="invalid", reasons=["interrupted"], planned=3)
        self.assertNotAggregated(aggregate.summarize(run_dir), "failed")

    def test_killed_run_still_running_is_failed(self):
        run_dir = self.write_run([10], status="running", planned=3)
        summary = aggregate.summarize(run_dir)
        self.assertNotAggregated(summary, "failed")
        self.assertIn("never finished", " ".join(summary["reasons"]))

    def test_guardrail_is_blocked(self):
        run_dir = self.write_run([10], status="invalid", reasons=["blocked: agent RSS above 2 GiB"], planned=3)
        self.assertNotAggregated(aggregate.summarize(run_dir), "blocked")

    def test_integrity_failure_wins_over_a_later_error(self):
        run_dir = self.write_run(
            [10, 20],
            status="invalid",
            reasons=["sample 0 failed its integrity check: x", "error: RuntimeError: boom"],
            failed={0},
            planned=3,
        )
        self.assertEqual(aggregate.summarize(run_dir)["classification"], "invalid")

    def test_unreadable_run_is_invalid(self):
        run_dir = os.path.join(self.tmp, "empty")
        os.mkdir(run_dir)
        self.assertNotAggregated(aggregate.summarize(run_dir), "invalid")

    def test_summary_schema_only_uses_supported_keywords(self):
        schema.check_supported(aggregate.load_summary_schema())

    @unittest.skipUnless(schema.HAVE_JSONSCHEMA, "jsonschema not installed")
    def test_summary_schema_is_a_valid_draft_2020_12_schema_and_agrees(self):
        import jsonschema

        validator = jsonschema.Draft202012Validator(aggregate.load_summary_schema())
        validator.check_schema(aggregate.load_summary_schema())
        validator.validate(aggregate.summarize(self.write_run([1, 2, 3], metrics=lambda i: {"bytes": i})))
        validator.validate(aggregate.summarize(self.write_run([1], status="running", planned=2)))


class SummarizeCliTest(RunFixture):
    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["summarize", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_valid_run_exits_0_and_prints_the_summary_path(self):
        run_dir = self.write_run([1, 2, 3])
        code, out, _ = self.cli(run_dir)
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), os.path.join(run_dir, aggregate.SUMMARY_FILE))

    def test_invalid_run_exits_1_names_the_reason_and_still_writes_the_summary(self):
        run_dir = self.write_run([1], status="invalid", reasons=["error: RuntimeError: boom"], planned=2)
        code, _, err = self.cli(run_dir)
        self.assertEqual(code, 1)
        self.assertIn("failed", err)
        self.assertIn("boom", err)
        self.assertTrue(os.path.exists(os.path.join(run_dir, aggregate.SUMMARY_FILE)))

    def test_missing_directory_exits_2(self):
        code, _, err = self.cli(os.path.join(self.tmp, "nope"))
        self.assertEqual(code, 2)
        self.assertIn("nope", err)


if __name__ == "__main__":
    unittest.main()
