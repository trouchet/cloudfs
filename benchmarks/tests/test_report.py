"""Tests of the Markdown report and the comparison of runs (BENCH-012B, RFC-BENCH-001 §12 and §13)."""

import contextlib
import io
import json
import os
import re
import shutil
import tempfile
import unittest

from benchmarks.report import aggregate, compare, markdown
from benchmarks.runner import cli, results

STAMP = "2026-12-02T12:00:00.000000Z"
MANIFEST_SHA = "5" * 64

SECTIONS = [
    "Environment",
    "Baselines",
    "Latency",
    "Throughput",
    "Requests and bytes",
    "Retries and throttling",
    "Resources",
    "Integrity",
    "Limitations",
    "Comparison with previous runs",
]


def http_metrics(i, retries=0, throttled=0):
    return {
        "schema_version": "1.0",
        "metrics": {
            "http_requests_total": 7,
            "http_attempts_total": 7 + retries,
            "http_retries_total": retries,
            "http_429_total": throttled,
            "http_503_total": 0,
            "http_5xx_total": 0,
            "http_transport_errors_total": 0,
            "retry_after_received_total": throttled,
            "retry_after_wait_ms_total": 1000 * throttled,
            "backoff_wait_ms_total": 0,
            "new_connections_total": 1,
            "request_bytes_sent": 900,
            "response_bytes_received": 33_000_000 + i,
        },
    }


def environment_doc(run_id, topology="vfs-local", cpu="Test CPU @ 3.40GHz", memory=12_000_000_000):
    return {
        "schema_version": "1.0",
        "kind": "environment",
        "run_id": run_id,
        "topology": topology,
        "os": "Linux",
        "kernel": "6.18.0-test",
        "arch": "x86_64",
        "cpu": {"model": cpu, "logical_cores": 8},
        "memory_bytes": memory,
        "data_dir": "/data/smoke",
        "data_filesystem": "ext4",
        "network_rtt_ms": {"median": 2.25, "n": 3, "samples": [2.0, 2.25, 3.5]},
        "agent_version": "0.2.0",
        "endpoint": {"agent_version": "0.2.0", "topology": topology, "url": "http://127.0.0.1:5000"},
        "dependencies": {
            "python": "3.12.3",
            "duckdb": "1.5.4",
            "extension": {"path": "/ext/cloudfs.duckdb_extension", "sha256": "e" * 64},
            "agent_binary": {"path": "/bin/cloudfs-agent", "sha256": "b" * 64},
        },
        "unavailable": {},
    }


class ReportFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bench-report-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self._n = 0

    def write_run(
        self,
        paths=("local", "cloudfs-vfs"),
        n=5,
        scale=1.0,
        duckdb="1.5.4",
        manifest_sha=MANIFEST_SHA,
        topology="vfs-local",
        cpu="Test CPU @ 3.40GHz",
        status="valid",
        reasons=(),
        failed=(),
        retries=0,
        throttled=0,
        faults=None,
        workload="parquet-full-scan",
    ):
        self._n += 1
        run_id = f"20261202T12000{self._n}Z-0123456789ab"
        run_dir = os.path.join(self.tmp, run_id)
        os.mkdir(run_dir)
        planned = n * max(len(paths), 1)
        run = {
            "schema_version": "1.1",
            "kind": "run",
            "run_id": run_id,
            "benchmark_version": "0.1.0",
            "cloudfs_commit_sha": f"{self._n}" * 40,
            "cloudfs_worktree_dirty": False,
            "versions": {"python": "3.12.3", "duckdb": duckdb, "cloudfs": "0.2.0", "platform": "linux"},
            "scenario": "vfs-local",
            "profile": "smoke",
            "workload_id": workload,
            "concurrency": 1,
            "threads": 1,
            "cache_state": "cold",
            "warmup_iterations": 1,
            "samples_planned": planned,
            "samples_recorded": planned,
            "params": {},
            "config_source": "test.toml",
            "started_at": STAMP,
            "finished_at": STAMP,
            "status": status,
            "invalid_reasons": list(reasons),
            "topology": topology,
            "paths": list(paths),
        }
        with open(os.path.join(run_dir, results.RUN_FILE), "w", encoding="utf-8") as f:
            json.dump(run, f)
        env = environment_doc(run_id, topology, cpu)
        env["dependencies"]["duckdb"] = duckdb
        with open(os.path.join(run_dir, "environment.json"), "w", encoding="utf-8") as f:
            json.dump(env, f)
        with open(os.path.join(run_dir, "resources.json"), "w", encoding="utf-8") as f:
            json.dump({"kind": "resources", "schema_version": "1.0", "sampler": {"readings": 10, "unavailable": {}}}, f)
        if faults is not None:
            with open(os.path.join(run_dir, "faults.json"), "w", encoding="utf-8") as f:
                json.dump(faults, f)
        with open(os.path.join(run_dir, results.SAMPLES_FILE), "w", encoding="utf-8") as f:
            for i in range(planned):
                path = paths[i % len(paths)] if paths else None
                l2 = path == "cloudfs-vfs"
                duration = int(scale * (2_000_000_000 if l2 else 1_000_000_000) + i * 1_000_000)
                metrics = {
                    "duration_ms": duration / 1e6,
                    "rows": 348000,
                    "mib_per_second": 31.5 / scale,
                    "time_to_first_row_ms": duration / 2e6,
                    "resources.client.rss_peak_bytes": 160_000_000 + i,
                    "resources.client.cpu_user_s": 1.5,
                }
                if l2:
                    metrics.update({"http_requests": 7, "http_attempts": 7 + retries, "bytes_received": 33_000_000})
                sample = {
                    "schema_version": "1.1",
                    "kind": "sample",
                    "run_id": run_id,
                    "index": i,
                    "started_at": STAMP,
                    "duration_ns": duration,
                    "correctness": {"passed": i not in failed, "detail": None if i not in failed else "mismatch"},
                    "metrics": metrics,
                }
                if path:
                    sample.update(
                        {
                            "path": path,
                            "dataset_manifest_sha256": manifest_sha,
                            "result": {"rows": 348000, "checksum": "c" * 32},
                        }
                    )
                if l2:
                    sample["http_metrics"] = http_metrics(i, retries, throttled)
                f.write(json.dumps(sample) + "\n")
        return run_dir


def section(report, title):
    """The body of the '## <n>. <title>' section of report."""
    m = re.search(rf"^## \d+\. {re.escape(title)}\n(.*?)(?=^## |\Z)", report, re.MULTILINE | re.DOTALL)
    assert m, f"no section {title!r} in:\n{report}"
    return m.group(1)


NOT_EXECUTED = "Not executed in this run"


class MarkdownReportTest(ReportFixture):
    def test_report_has_the_ten_sections_of_the_rfc_in_order(self):
        report = markdown.render(self.write_run())
        headings = re.findall(r"^## (\d+)\. (.+)$", report, re.MULTILINE)
        self.assertEqual(headings, [(str(i + 1), title) for i, title in enumerate(SECTIONS)])

    def test_sections_without_data_say_not_executed_in_this_run(self):
        # A run without paths or HTTP (topology none) has no baseline, requests, retries or comparison.
        report = markdown.render(self.write_run(paths=(), topology="none"))
        for title in ("Baselines", "Requests and bytes", "Retries and throttling", "Comparison with previous runs"):
            self.assertIn(NOT_EXECUTED, section(report, title), title)
        for title in ("Environment", "Latency", "Integrity", "Limitations"):
            self.assertNotIn(NOT_EXECUTED, section(report, title), title)

    def test_environment_metadata_is_preserved(self):
        run_dir = self.write_run()
        env_section = section(markdown.render(run_dir), "Environment")
        for expected in (
            "Test CPU @ 3.40GHz",
            "6.18.0-test",
            "x86_64",
            "ext4",
            "12000000000",
            "e" * 64,
            "b" * 64,
            "1" * 40,  # commit
            "1.5.4",
            "3.12.3",
            "vfs-local",
            "2.25",  # RTT median
            MANIFEST_SHA,
        ):
            self.assertIn(expected, env_section)

    def test_every_leaf_of_environment_json_is_in_the_report(self):
        run_dir = self.write_run()
        with open(os.path.join(run_dir, "environment.json"), encoding="utf-8") as f:
            env = json.load(f)
        report = section(markdown.render(run_dir), "Environment")
        for key, value in markdown.flatten(env):
            self.assertIn(f"`{key}`", report)
            self.assertIn(markdown.cell(value), report, key)

    def test_baselines_and_latency_are_per_path_with_median_and_mad(self):
        report = markdown.render(self.write_run())
        baselines = section(report, "Baselines")
        self.assertIn("`local`", baselines)
        self.assertIn("`cloudfs-vfs`", baselines)
        # L2 median 2005 ms over L0 median 1004 ms.
        self.assertIn("1.997", baselines)
        latency = section(report, "Latency")
        # median ± MAD in ms: cloudfs-vfs samples are 2001, 2003, ..., 2009 ms, local 1000, 1002, ..., 1008.
        self.assertIn("2005 ± 2", latency)
        self.assertIn("1004 ± 2", latency)

    def test_requests_and_retries_come_from_the_http_metrics_of_each_sample(self):
        report = markdown.render(self.write_run(retries=2, throttled=1))
        requests = section(report, "Requests and bytes")
        self.assertIn("`http_requests_total`", requests)
        self.assertIn("`request_bytes_sent`", requests)
        retries = section(report, "Retries and throttling")
        # 5 L2 samples, 2 retries and one 429 each.
        self.assertRegex(retries, r"`http_retries_total` \| 10 \|")
        self.assertRegex(retries, r"`http_429_total` \| 5 \|")

    def test_fault_proxy_counts_are_reported(self):
        faults = {
            "seed": 1,
            "sha256": "f" * 64,
            "counts": {"requests": 40, "forwarded": 30, "injected": 10, "delayed": 0},
        }
        retries = section(markdown.render(self.write_run(faults=faults)), "Retries and throttling")
        self.assertIn("f" * 64, retries)
        self.assertRegex(retries, r"injected \| 10")

    def test_invalid_run_reports_its_reasons_and_no_statistics(self):
        run_dir = self.write_run(status="invalid", reasons=["sample 3 failed its integrity check"], failed=(3,))
        report = markdown.render(run_dir)
        self.assertIn("invalid", section(report, "Integrity"))
        self.assertIn("sample 3 failed its integrity check", section(report, "Integrity"))
        self.assertIn("not aggregated", section(report, "Latency"))

    def test_limitations_text_is_fixed(self):
        report = markdown.render(self.write_run())
        self.assertIn(markdown.LIMITATIONS, section(report, "Limitations"))
        self.assertIn("not official quotas", markdown.LIMITATIONS)
        self.assertIn("not a universal capacity", markdown.LIMITATIONS)

    # -- reproducibility ----------------------------------------------------

    def test_report_is_reproducible_byte_for_byte_from_the_raw_results(self):
        run_dir = self.write_run()
        baseline = self.write_run()
        first = markdown.render(run_dir, baseline)
        # The same results give the same bytes, whether summary.json exists or not, and
        # whenever it was written (its generated_at is not in the report).
        aggregate.write_summary(run_dir)
        aggregate.write_summary(baseline)
        self.assertEqual(markdown.render(run_dir, baseline), first)
        path = markdown.write_report(run_dir, baseline)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), first.encode("utf-8"))

    def test_report_does_not_depend_on_where_the_results_are(self):
        run_dir = self.write_run()
        moved = os.path.join(self.tmp, "moved", os.path.basename(run_dir))
        before = markdown.render(run_dir)
        shutil.copytree(run_dir, moved)
        self.assertEqual(markdown.render(moved), before)


class CompareTest(ReportFixture):
    def test_equivalent_runs_are_compared_with_median_and_mad(self):
        report = markdown.render(self.write_run(scale=1.0), self.write_run(scale=1.0))
        comparison = section(report, "Comparison with previous runs")
        self.assertNotIn("refused", comparison.lower())
        self.assertIn("`cloudfs-vfs`", comparison)
        self.assertIn("2005 ± 2", comparison)

    def test_runs_on_different_datasets_are_refused_with_the_reason(self):
        a, b = self.write_run(), self.write_run(manifest_sha="6" * 64)
        problems = compare.equivalence(compare.load(a), compare.load(b))
        self.assertTrue(any("dataset" in p for p in problems), problems)
        comparison = section(markdown.render(a, b), "Comparison with previous runs")
        self.assertIn("refused", comparison.lower())
        self.assertIn("6" * 64, comparison)
        self.assertNotIn("±", comparison)

    def test_different_duckdb_topology_or_environment_is_refused(self):
        a = compare.load(self.write_run())
        for kwargs, word in (
            ({"duckdb": "1.5.1"}, "DuckDB"),
            ({"topology": "vfs-remote"}, "topology"),
            ({"cpu": "Other CPU"}, "environment"),
            ({"workload": "w2-full-scan"}, "workload"),
        ):
            problems = compare.equivalence(a, compare.load(self.write_run(**kwargs)))
            self.assertTrue(any(word in p for p in problems), (kwargs, problems))

    def test_equivalent_runs_have_no_problems(self):
        self.assertEqual(compare.equivalence(compare.load(self.write_run()), compare.load(self.write_run())), [])

    def test_a_run_that_is_not_valid_is_not_compared(self):
        bad = self.write_run(status="invalid", reasons=["sample 0 failed its integrity check"], failed=(0,))
        problems = compare.equivalence(compare.load(self.write_run()), compare.load(bad))
        self.assertTrue(any("not valid" in p for p in problems), problems)

    def test_no_text_declares_a_regression_from_a_single_run(self):
        # The current run is 3x slower than the baseline; the report gives numbers, never a verdict.
        report = markdown.render(self.write_run(scale=3.0), self.write_run(scale=1.0))
        text = report.replace(markdown.LIMITATIONS, "").replace(markdown.SINGLE_RUN_NOTE, "")
        self.assertNotRegex(text.lower(), r"regress|improv|slower|faster|worse|better")
        self.assertIn(markdown.SINGLE_RUN_NOTE, section(report, "Comparison with previous runs"))

    def test_difference_outside_the_spread_is_flagged_without_a_verdict(self):
        report = markdown.render(self.write_run(scale=3.0), self.write_run(scale=1.0))
        comparison = section(report, "Comparison with previous runs")
        self.assertIn("outside the spread", comparison)
        same = section(markdown.render(self.write_run(), self.write_run()), "Comparison with previous runs")
        self.assertIn("within the spread", same)


class ReportCliTest(ReportFixture):
    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["report", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_writes_report_md_in_the_run_directory(self):
        run_dir = self.write_run()
        code, out, _ = self.cli(run_dir)
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), os.path.join(run_dir, markdown.REPORT_FILE))
        with open(out.strip(), encoding="utf-8") as f:
            self.assertEqual(f.read(), markdown.render(run_dir))

    def test_output_option(self):
        run_dir = self.write_run()
        target = os.path.join(self.tmp, "out.md")
        code, out, _ = self.cli(run_dir, "--output", target)
        self.assertEqual((code, out.strip()), (0, target))
        self.assertTrue(os.path.exists(target))

    def test_refused_comparison_exits_1_names_the_reason_and_still_writes_the_report(self):
        run_dir, other = self.write_run(), self.write_run(manifest_sha="6" * 64)
        code, _, err = self.cli(run_dir, "--baseline", other)
        self.assertEqual(code, 1)
        self.assertIn("dataset", err)
        self.assertTrue(os.path.exists(os.path.join(run_dir, markdown.REPORT_FILE)))

    def test_invalid_run_exits_1(self):
        run_dir = self.write_run(status="invalid", reasons=["sample 0 failed its integrity check"], failed=(0,))
        code, _, err = self.cli(run_dir)
        self.assertEqual(code, 1)
        self.assertIn("invalid", err)

    def test_missing_directory_exits_2(self):
        code, _, err = self.cli(os.path.join(self.tmp, "nope"))
        self.assertEqual(code, 2)
        self.assertIn("not a directory", err)


if __name__ == "__main__":
    unittest.main()
