"""Tests of the W3 sequential-read workloads (BENCH-007B, RFC-BENCH-001 §5 W3).

``OpenLatencyMetricTest`` checks the open latency taken from the metrics
snapshot with known values.  ``SequentialL0Test`` generates the CSV, JSON and
binary files of the Smoke profile (about 1 and 16 MiB each) and runs the three
workloads on L0 with the real ``duckdb`` package (skipped without it).
``SequentialSmokeEndToEndTest`` runs them on L0 and L2 through a real
``cloudfs-agent`` with the built extension (skipped without them).  No
assertion is about absolute time.
"""

import contextlib
import io
import os
import shutil
import tempfile
import unittest

from benchmarks import paths
from benchmarks.datasets import files, manifest, profiles
from benchmarks.runner import cli, execute, results, workload
from benchmarks.tests.test_baseline import _loadable_extension_with_metrics, path_cfg
from benchmarks.tests.test_parquet import HAVE_DUCKDB
from benchmarks.tests.test_runner import FAKE_PROVENANCE, TempDirTest, write_toml
from benchmarks.tests.test_scenarios import HAVE_AGENT
from benchmarks.workloads import sequential

MiB = 1024 * 1024

W3 = {"w3-csv": ("csv",), "w3-json": ("ndjson", "json"), "w3-blob": ("binary",)}


def sized_files(profile):
    """The profile's CSV, JSON and binary files only (no small files, no Parquet)."""
    cfg = profiles.config(profile)
    return {"id": cfg["id"], **{k: cfg.get(k, []) for k in ("csv", "json", "binary")}}


class OpenLatencyMetricTest(unittest.TestCase):
    def test_l2_open_latency_is_the_mean_open_duration(self):
        result = workload.QueryResult(rows=1, checksum="c", source_bytes=MiB)
        snapshot = {
            "schema_version": "1.0",
            "metrics": {"response_bytes_received": MiB, "fs_open_total": 2, "fs_open_duration_us_total": 3000},
        }
        m = paths.sample_metrics(1_000_000_000, result, snapshot)
        self.assertEqual(m["open_latency_ms"], 1.5)
        self.assertEqual(m["mib_per_second"], 1.0)  # bytes received over the duration

    def test_no_open_latency_without_an_open(self):
        result = workload.QueryResult(rows=1, checksum="c", source_bytes=MiB)
        snapshot = {"schema_version": "1.0", "metrics": {"response_bytes_received": MiB}}
        self.assertNotIn("open_latency_ms", paths.sample_metrics(1_000_000_000, result, snapshot))
        self.assertNotIn("open_latency_ms", paths.sample_metrics(1_000_000_000, result, None))


class CatalogTest(unittest.TestCase):
    def test_the_three_workloads_are_registered_on_access_paths(self):
        for wid in W3:
            self.assertTrue(workload.REGISTRY.get(wid).uses_access_paths, wid)

    def test_profiles_have_each_format_at_the_rfc_sizes(self):
        # Sizes are checked on generated files below; here, that the files exist.
        for profile, wanted in {"smoke": 2, "standard": 1}.items():
            cfg = sized_files(profile)
            with self.subTest(profile=profile):
                self.assertGreaterEqual(len(cfg["csv"]), wanted)
                self.assertGreaterEqual(len([j for j in cfg["json"] if j.get("layout", "ndjson") == "ndjson"]), wanted)
                self.assertGreaterEqual(len(cfg["binary"]), wanted)
        self.assertEqual(max(b["size"] for b in sized_files("stress")["binary"]), 1024 * MiB)


@unittest.skipUnless(HAVE_DUCKDB, "duckdb not installed")
class SequentialL0Test(TempDirTest):
    """The workloads on L0 over the Smoke profile's CSV, JSON and binary files."""

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="bench-w3-")
        cls.dataset = os.path.join(cls.root, "data")
        files.generate(cls.dataset, profiles.load()[1], sized_files("smoke"))
        cls.entries = manifest.load(cls.dataset)["files"]

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root)

    def entry(self, formats, mib):
        found = [e for e in self.entries if e["format"] in formats and abs(e["size"] - mib * MiB) <= 0.1 * mib * MiB]
        self.assertEqual(len(found), 1, f"one {formats} file of about {mib} MiB")
        return found[0]

    def run_local(self, wid, params):
        cfg = path_cfg(self.dataset, path_ids=("local",), warmup=0, samples=2, params=dict(params))
        run_dir = execute.run(cfg, workload.REGISTRY.get(wid)(), self.tmp, provenance=lambda: FAKE_PROVENANCE)
        run, samples = results.load_for_aggregation(run_dir)
        self.assertEqual(run["status"], "valid", run.get("invalid_reasons"))
        return samples

    def context(self, params):
        return workload.Context(run_id="r", config=None, params=dict(params), workdir=self.tmp, dataset=self.dataset)

    def test_smoke_has_each_format_at_1_and_16_mib(self):
        for formats in W3.values():
            for mib in (1, 16):
                self.entry(formats, mib)

    def test_standard_rows_make_files_of_about_256_mib(self):
        # Bytes per row measured on Smoke's 16 MiB files, applied to Standard's row counts.
        for key, fmt in (("csv", ("csv",)), ("json", ("ndjson",))):
            sample = self.entry(fmt, 16)
            per_row = sample["size"] / sample["rows"]
            specs = [s for s in sized_files("standard")[key] if s.get("layout", "ndjson") == "ndjson" or key == "csv"]
            biggest = max(s["rows"] for s in specs) * per_row
            self.assertAlmostEqual(biggest / (256 * MiB), 1.0, delta=0.1, msg=key)
        self.assertEqual(max(b["size"] for b in sized_files("standard")["binary"]), 256 * MiB)

    def test_every_workload_reads_the_whole_file_on_l0(self):
        for wid, formats in W3.items():
            for mib in (1, 16):
                with self.subTest(wid=wid, mib=mib):
                    e = self.entry(formats, mib)
                    samples = self.run_local(wid, {"size_mib": mib})
                    for s in samples:
                        self.assertEqual(s["result"]["rows"], e.get("rows", 1) if wid != "w3-blob" else 1)
                        self.assertEqual(s["metrics"]["bytes_transferred"], e["size"])
                        self.assertEqual(s["metrics"]["file_bytes"], e["size"])
                        self.assertIn("time_to_first_row_ms", s["metrics"])
                        self.assertIn("mib_per_second", s["metrics"])
                    self.assertEqual(len({s["result"]["checksum"] for s in samples}), 1)

    def test_the_checksum_is_cheap(self):
        # One hash per row (or per file), no MD5 or SHA-256: the run must measure I/O, not CPU.
        for wid in W3:
            wl = workload.REGISTRY.get(wid)()
            ctx = self.context({"size_mib": 1})
            wl.setup(ctx)
            sql = wl.query(ctx, "x").lower()
            self.assertNotIn("md5", sql)
            self.assertNotIn("sha", sql)

    def test_a_divergent_result_fails_verification(self):
        wl = sequential.Csv()
        ctx = self.context({"size_mib": 1})
        wl.setup(ctx)
        rows, checksum = ctx.state["expected"]
        self.assertTrue(wl.verify(ctx, workload.QueryResult(rows=rows, checksum=checksum)).passed)
        self.assertFalse(wl.verify(ctx, workload.QueryResult(rows=rows + 1, checksum=checksum)).passed)
        self.assertFalse(wl.verify(ctx, workload.QueryResult(rows=rows, checksum="0")).passed)

    def test_file_selection(self):
        # Default: the largest file of the format.
        ctx = self.context({})
        sequential.Blob().setup(ctx)
        self.assertEqual(ctx.state["entry"]["size"], 16 * MiB)
        # A size with no file within 25% is refused, as is an unknown path or a file of another format.
        for params in ({"size_mib": 4}, {"file": "nope.csv"}, {"file": self.entry(("binary",), 1)["path"]}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                sequential.Csv().setup(self.context(params))
        ctx = self.context({"file": self.entry(("csv",), 1)["path"]})
        sequential.Csv().setup(ctx)
        self.assertEqual(ctx.state["entry"]["path"], self.entry(("csv",), 1)["path"])


@unittest.skipUnless(
    HAVE_AGENT and _loadable_extension_with_metrics(),
    "needs an agent and a build of the extension, with metrics, that this duckdb package can load",
)
class SequentialSmokeEndToEndTest(TempDirTest):
    """Smoke through a real cloudfs-agent at 1 and 16 MiB: the whole file crosses and L0 and L2 agree."""

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="bench-w3-e2e-")
        cls.dataset = os.path.join(cls.root, "smoke")
        profiles.generate("smoke", cls.dataset)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root)

    def run_cli(self, wid, mib):
        toml = write_toml(
            self.tmp,
            f"""
            [profiles.smoke]
            warmup = 0
            samples = 2
            [scenarios.vfs-local]
            topology = "vfs-local"
            dataset = "{self.dataset}"
            params = {{ size_mib = {mib} }}
            """,
        )
        out, err = io.StringIO(), io.StringIO()
        args = ["run", "--config", toml, "--scenario", "vfs-local", "--profile", "smoke", "--workload", wid]
        args += ["--path", "local,cloudfs-vfs", "--results-dir", os.path.join(self.tmp, "results")]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(args)
        self.assertEqual(code, 0, err.getvalue())
        return results.load_for_aggregation(out.getvalue().strip())

    def test_each_format_at_1_and_16_mib(self):
        for wid in W3:
            for mib in (1, 16):
                with self.subTest(wid=wid, mib=mib):
                    run, samples = self.run_cli(wid, mib)
                    self.assertEqual(run["status"], "valid", run.get("invalid_reasons"))
                    self.assertEqual(len({(s["result"]["rows"], s["result"]["checksum"]) for s in samples}), 1)
                    for s in (s for s in samples if s["path"] == "cloudfs-vfs"):
                        m = s["metrics"]
                        self.assertGreaterEqual(m["bytes_received"], m["file_bytes"])
                        self.assertGreater(m["http_requests"], 0)
                        self.assertIn("open_latency_ms", m)
                        expected = m["bytes_received"] / MiB / (m["duration_ms"] / 1000)
                        self.assertAlmostEqual(m["mib_per_second"], expected, delta=expected * 1e-9)


if __name__ == "__main__":
    unittest.main()
