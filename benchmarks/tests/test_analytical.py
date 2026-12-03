"""Tests of the W2 analytical workloads (BENCH-007A, RFC-BENCH-001 §5 W2).

``SampleMetricsRangeTest`` checks the range-read metrics and the transferred
fraction with known values and needs nothing.  ``AnalyticalL0Test`` runs the six
workloads on L0 over a small generated Parquet file with the real ``duckdb``
package (skipped without it).  ``AnalyticalSmokeEndToEndTest`` runs them on the
Smoke profile through a real ``cloudfs-agent`` with the built extension, on L0
and L2 (skipped without them); its assertions are relative (a projection reads
less than a scan), never absolute times.
"""

import contextlib
import io
import os
import shutil
import tempfile
import unittest

from benchmarks import paths
from benchmarks.datasets import files, manifest, parquet, profiles
from benchmarks.runner import cli, execute, results, workload
from benchmarks.tests.test_baseline import _loadable_extension_with_metrics, path_cfg
from benchmarks.tests.test_parquet import HAVE_DUCKDB
from benchmarks.tests.test_runner import FAKE_PROVENANCE, TempDirTest, write_toml
from benchmarks.tests.test_scenarios import HAVE_AGENT
from benchmarks.workloads import analytical

MiB = 1024 * 1024

W2 = (
    "w2-full-scan",
    "w2-project-1",
    "w2-project-4",
    "w2-project-all",
    "w2-filter-selective",
    "w2-filter-empty",
)


class SampleMetricsRangeTest(unittest.TestCase):
    """Range reads and the fraction of the file transferred, with known values."""

    SNAPSHOT = {
        "schema_version": "1.0",
        "metrics": {
            "response_bytes_received": 8 * MiB,
            "http_requests_total": 5,
            "range_requests_total": 4,
            "range_bytes_requested": 10 * MiB,
            "range_bytes_received": 8 * MiB - 100,
        },
    }

    def test_l2_records_range_reads_and_the_transferred_fraction(self):
        result = workload.QueryResult(rows=10, checksum="c", source_bytes=32 * MiB)
        m = paths.sample_metrics(1_000_000_000, result, self.SNAPSHOT)
        self.assertEqual(m["range_requests"], 4)
        self.assertEqual(m["range_bytes_requested"], 10 * MiB)
        self.assertEqual(m["range_bytes_received"], 8 * MiB - 100)
        # bytes received / physical size of the file: 8 MiB of 32 MiB.
        self.assertEqual(m["transfer_fraction"], 0.25)

    def test_l0_has_no_fraction(self):
        # Without HTTP metrics the bytes transferred are the file size itself.
        result = workload.QueryResult(rows=10, checksum="c", source_bytes=32 * MiB)
        m = paths.sample_metrics(1_000_000_000, result, None)
        for key in ("transfer_fraction", "range_requests", "range_bytes_requested", "range_bytes_received"):
            self.assertNotIn(key, m)

    def test_no_fraction_without_the_file_size(self):
        result = workload.QueryResult(rows=10, checksum="c")
        m = paths.sample_metrics(1_000_000_000, result, self.SNAPSHOT)
        self.assertNotIn("transfer_fraction", m)
        self.assertEqual(m["range_requests"], 4)


class RegistryTest(unittest.TestCase):
    def test_the_six_workloads_are_registered_on_access_paths(self):
        for wid in W2:
            self.assertTrue(workload.REGISTRY.get(wid).uses_access_paths, wid)

    def test_default_projections_are_columns_of_the_generator(self):
        names = {c["name"] for c in parquet.SCHEMA}
        self.assertEqual(len(analytical.DEFAULT_COLUMNS["w2-project-1"]), 1)
        self.assertEqual(len(analytical.DEFAULT_COLUMNS["w2-project-4"]), 4)
        for cols in analytical.DEFAULT_COLUMNS.values():
            self.assertLessEqual(set(cols), names)


@unittest.skipUnless(HAVE_DUCKDB, "duckdb not installed")
class AnalyticalL0Test(TempDirTest):
    """The six workloads on L0 over a 3000-row Parquet file of several row groups."""

    ROWS = 3000

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="bench-w2-")
        cls.dataset = os.path.join(cls.root, "data")
        files.generate(
            cls.dataset,
            7,
            {"id": "w2-test", "parquet": [{"path": "parquet/p.parquet", "rows": cls.ROWS, "row_group_size": 1000}]},
        )
        (cls.entry,) = [f for f in manifest.load(cls.dataset)["files"] if f["format"] == "parquet"]

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root)

    def run_local(self, wid, params=None):
        cfg = path_cfg(self.dataset, path_ids=("local",), warmup=0, samples=2, params=dict(params or {}))
        run_dir = execute.run(cfg, workload.REGISTRY.get(wid)(), self.tmp, provenance=lambda: FAKE_PROVENANCE)
        run, samples = results.load_for_aggregation(run_dir)
        self.assertEqual(run["status"], "valid", run.get("invalid_reasons"))
        self.assertEqual(len({s["result"]["checksum"] for s in samples}), 1)
        return samples

    def context(self, params=None):
        return workload.Context(
            run_id="r", config=None, params=dict(params or {}), workdir=self.tmp, dataset=self.dataset
        )

    def test_every_workload_is_valid_on_l0_with_its_row_count_and_columns(self):
        expected = {
            "w2-full-scan": (self.ROWS, 36),
            "w2-project-1": (self.ROWS, 1),
            "w2-project-4": (self.ROWS, 4),
            "w2-project-all": (self.ROWS, 36),
            "w2-filter-selective": (30, 36),  # 1% of the rows
            "w2-filter-empty": (0, 36),
        }
        for wid, (rows, cols) in expected.items():
            with self.subTest(wid):
                s = self.run_local(wid)[0]
                self.assertEqual(s["result"]["rows"], rows)
                self.assertEqual(s["metrics"]["rows"], rows)
                self.assertEqual(s["metrics"]["columns_projected"], cols)
                self.assertEqual(s["metrics"]["file_row_groups"], self.entry["parquet"]["row_groups"])
                self.assertIn("rows_per_second", s["metrics"])
                self.assertIn("time_to_first_row_ms", s["metrics"])

    def test_the_streamed_scan_and_the_full_projection_have_the_same_logical_result(self):
        scan = self.run_local("w2-full-scan")[0]["result"]
        full = self.run_local("w2-project-all")[0]["result"]
        self.assertEqual(scan, full)

    def test_projections_and_filters_have_distinct_checksums(self):
        sums = {wid: self.run_local(wid)[0]["result"]["checksum"] for wid in W2 if wid != "w2-full-scan"}
        self.assertEqual(len(set(sums.values())), len(sums))
        self.assertEqual(sums["w2-filter-empty"], analytical.EMPTY_CHECKSUM)

    def test_the_checksum_is_not_a_per_row_md5(self):
        # The workloads hash rows with DuckDB's hash() and fold them with XOR:
        # an MD5 per row would make the measurement CPU-bound, not I/O-bound.
        for wid in W2:
            with self.subTest(wid):
                wl = workload.REGISTRY.get(wid)()
                ctx = self.context()
                wl.setup(ctx)
                self.assertNotIn("md5", wl.query(ctx, "x.parquet").lower())

    def test_a_divergent_result_fails_verification(self):
        wl = analytical.Project4()
        ctx = self.context()
        wl.setup(ctx)
        rows, checksum = ctx.state["expected"]
        self.assertTrue(wl.verify(ctx, workload.QueryResult(rows=rows, checksum=checksum)).passed)
        self.assertFalse(wl.verify(ctx, workload.QueryResult(rows=rows - 1, checksum=checksum)).passed)
        bad = wl.verify(ctx, workload.QueryResult(rows=rows, checksum="0" * 16))
        self.assertFalse(bad.passed)
        self.assertIn("checksum", bad.detail)

    def test_the_expected_rows_come_from_the_manifest(self):
        ctx = self.context()
        analytical.FullScan().setup(ctx)
        self.assertEqual(ctx.state["expected"][0], self.entry["rows"])

    def test_params_choose_columns_selectivity_and_file(self):
        self.assertEqual(self.run_local("w2-project-1", {"columns": ["text_10"]})[0]["metrics"]["columns_projected"], 1)
        self.assertEqual(self.run_local("w2-filter-selective", {"selectivity": 0.1})[0]["result"]["rows"], 300)
        ctx = self.context({"columns": ["nope"]})
        with self.assertRaises(ValueError):
            analytical.Project1().setup(ctx)
        with self.assertRaises(ValueError):
            analytical.FilterSelective().setup(self.context({"selectivity": 0}))
        with self.assertRaises(ValueError):
            analytical.FullScan().setup(self.context({"file": "nope.parquet"}))


@unittest.skipUnless(
    HAVE_AGENT and _loadable_extension_with_metrics(),
    "needs an agent and a build of the extension, with metrics, that this duckdb package can load",
)
class AnalyticalSmokeEndToEndTest(TempDirTest):
    """Smoke through a real cloudfs-agent: L0 and L2 agree, and projections and filters read less."""

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="bench-w2-e2e-")
        cls.dataset = os.path.join(cls.root, "smoke")
        profiles.generate("smoke", cls.dataset)
        cls.runs = {}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root)

    def l2(self, wid):
        """The L2 samples of a valid two-path run of ``wid`` (cached per class)."""
        if wid not in self.runs:
            toml = write_toml(
                self.tmp,
                f"""
                [profiles.smoke]
                warmup = 0
                samples = 2
                [scenarios.vfs-local]
                topology = "vfs-local"
                dataset = "{self.dataset}"
                """,
            )
            out, err = io.StringIO(), io.StringIO()
            args = ["run", "--config", toml, "--scenario", "vfs-local", "--profile", "smoke", "--workload", wid]
            args += ["--path", "local,cloudfs-vfs", "--results-dir", os.path.join(self.tmp, "results")]
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(args)
            self.assertEqual(code, 0, err.getvalue())
            run, samples = results.load_for_aggregation(out.getvalue().strip())
            self.assertEqual(run["status"], "valid", run.get("invalid_reasons"))
            # Same logical result on L0 and L2 (the runner also checks it).
            self.assertEqual(len({(s["result"]["rows"], s["result"]["checksum"]) for s in samples}), 1)
            self.runs[wid] = [s for s in samples if s["path"] == "cloudfs-vfs"]
        return self.runs[wid]

    def received(self, wid):
        return min(s["metrics"]["bytes_received"] for s in self.l2(wid))

    def test_every_l2_sample_has_range_reads_and_the_fraction(self):
        for wid in W2:
            for s in self.l2(wid):
                m = s["metrics"]
                for key in ("range_requests", "range_bytes_requested", "range_bytes_received", "transfer_fraction"):
                    self.assertIn(key, m, wid)
                self.assertIn("columns_projected", m)

    def test_a_one_column_projection_transfers_less_than_the_full_scan(self):
        self.assertLess(self.received("w2-project-1"), self.received("w2-project-4"))
        self.assertLess(self.received("w2-project-4"), self.received("w2-full-scan"))
        self.assertLess(self.l2("w2-project-1")[0]["metrics"]["transfer_fraction"], 0.5)

    def test_filters_skip_row_groups(self):
        self.assertEqual(self.l2("w2-filter-empty")[0]["result"]["rows"], 0)
        self.assertLess(self.received("w2-filter-empty"), self.received("w2-filter-selective"))
        self.assertLess(self.received("w2-filter-selective"), self.received("w2-project-all"))


if __name__ == "__main__":
    unittest.main()
