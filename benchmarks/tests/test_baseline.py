"""Tests of the access paths L0 and L2 and the baseline workloads (BENCH-005A).

Most tests run the real runner and the real access paths with a fake DuckDB
connection that answers the SQL they send and counts bytes the way the
extension's HTTP metrics do, so they need neither the extension nor an agent.
The workload tests read a small generated dataset with the real ``duckdb``
package (skipped without it), and ``SmokeEndToEndTest`` runs both paths against
a real ``cloudfs-agent`` with the built extension (skipped without them).
"""

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from benchmarks import paths
from benchmarks.datasets import files, manifest, profiles
from benchmarks.report import aggregate
from benchmarks.runner import cli, config, environment, execute, results, scenarios, workload
from benchmarks.tests.test_parquet import HAVE_DUCKDB
from benchmarks.tests.test_runner import FAKE_PROVENANCE, TempDirTest, run_config, write_toml
from benchmarks.tests.test_scenarios import HAVE_AGENT
from benchmarks.workloads import baseline

MiB = 1024 * 1024


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeConnection:
    """Answers the SQL of the access paths; with ``extension=True`` it counts bytes like cloudfs_metrics.

    A workload "reads" n bytes with ``READ n``; the extension's counter grows by
    n while metrics are on, until ``cloudfs_metrics_reset()``.
    """

    def __init__(self, manifest_sha, extension=False):
        self.manifest_sha = manifest_sha
        self.extension = extension
        self.metrics_on = False
        self.counter = 0
        self.requests = 0
        self.log = []
        self.config = None
        self.closed = False
        self._rows = []

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        self.log.append(s)
        rows = []
        if s.startswith("READ "):
            n = int(s.split()[1])
            if self.extension and self.metrics_on:
                self.counter += n
                self.requests += 1
            rows = [(n,)]
        elif s.startswith("LOAD") or s.startswith("CREATE SECRET"):
            if not self.extension:
                raise AssertionError(f"L0 must not load the extension: {s}")
        elif s.replace(" ", "").lower() == "setcloudfs_metrics=true":
            self.metrics_on = True
        elif "cloudfs_metrics_reset()" in s:
            self.counter = self.requests = 0
            rows = [("OK: metrics reset",)]
        elif "cloudfs_metrics_snapshot()" in s:
            doc = {
                "schema_version": "1.0",
                "metrics": {"http_requests_total": self.requests, "response_bytes_received": self.counter},
            }
            rows = [(json.dumps(doc),)]
        elif "cloudfs_clear_cache()" in s:
            rows = [("OK: all caches cleared",)]
        elif "manifest.json" in s:
            rows = [(self.manifest_sha,)]
        self._rows = rows
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchmany(self, n=1):
        out, self._rows = self._rows[:n], self._rows[n:]
        return out

    def fetchall(self):
        out, self._rows = self._rows, []
        return out

    def close(self):
        self.closed = True


class FakeTopology:
    """A vfs-local topology whose agent is never started."""

    name = "vfs-local"
    agent = None
    agent_binary = None
    rtt = None
    exit_status = None

    def __init__(self, cfg=None, workdir=None):
        self.endpoint = None

    def start(self):
        self.endpoint = scenarios.Endpoint("vfs-local", "http://127.0.0.1:1", "secret-token", "test-agent")
        return self.endpoint

    def stop(self):
        pass


class CountingWorkload(workload.Workload):
    """Reads ``1000 * k`` bytes on its k-th call through the path, and reports a fixed logical result.

    ``checksums`` maps a path ID to the checksum it reports (default "same").
    """

    id = "counting"
    uses_access_paths = True

    def __init__(self, checksums=None, rows=10):
        self.checksums = checksums or {}
        self.rows = rows
        self.calls = 0
        self.reads = []  # (path id, bytes) per call

    def run_sample(self, ctx):
        self.calls += 1
        n = 1000 * self.calls
        ctx.path.con.execute(f"READ {n}").fetchall()
        self.reads.append((ctx.path.id, n))
        return workload.QueryResult(
            rows=self.rows,
            checksum=self.checksums.get(ctx.path.id, "same"),
            source_bytes=1,  # deliberately not what crossed the network
            time_to_first_row_ns=5,
        )

    def verify(self, ctx, output):
        return workload.Correctness(True)


def make_dataset(root):
    """A tiny dataset (one binary file) with its manifest; no duckdb needed."""
    files.generate(root, 1, {"id": "tiny", "binary": [{"path": "binary/b.bin", "size": 4096}]})
    return manifest.sha256_file(os.path.join(root, manifest.MANIFEST_NAME))


def path_cfg(dataset, path_ids=("local", "cloudfs-vfs"), warmup=1, samples=3, **kw):
    base = run_config(warmup=warmup, samples=samples).__dict__
    kw.setdefault("topology", "vfs-local" if "cloudfs-vfs" in path_ids else "none")
    return config.RunConfig(**{**base, "dataset": dataset, "paths": tuple(path_ids), **kw})


class PathRunTest(TempDirTest):
    """Runs workloads through the real access paths over fake connections."""

    def setUp(self):
        super().setUp()
        self.dataset = os.path.join(self.tmp, "data")
        self.manifest_sha = make_dataset(self.dataset)
        self.results_dir = os.path.join(self.tmp, "results")
        self.cons = {}
        self.l2_manifest_sha = self.manifest_sha
        patcher = mock.patch.object(scenarios, "open_topology", lambda cfg, workdir: FakeTopology())
        patcher.start()
        self.addCleanup(patcher.stop)

    def factory(self, ids):
        made = []
        for path_id in ids:
            if path_id == "local":
                con = FakeConnection(self.manifest_sha)
                made.append(paths.LocalPath(connect=lambda config, con=con: con))
            else:
                con = FakeConnection(self.l2_manifest_sha, extension=True)
                made.append(paths.CloudfsVfsPath(connect=lambda config, con=con: con, extension="/fake/cloudfs.ext"))
            self.cons[path_id] = con
        return made

    def run_paths(self, wl, cfg=None):
        cfg = cfg or path_cfg(self.dataset)
        try:
            run_dir = execute.run(
                cfg, wl, self.results_dir, provenance=lambda: FAKE_PROVENANCE, path_factory=self.factory
            )
        except Exception:
            (name,) = os.listdir(self.results_dir)
            return os.path.join(self.results_dir, name)
        return run_dir

    def samples_of(self, run_dir, path_id=None):
        _, samples = results.load_run(run_dir)
        return [s for s in samples if path_id is None or s["path"] == path_id]

    # -- criterion 1: the same dataset and manifest on both paths ------------

    def test_every_sample_records_the_manifest_sha_of_the_dataset(self):
        run_dir = self.run_paths(CountingWorkload())
        run, samples = results.load_for_aggregation(run_dir)
        self.assertEqual(run["status"], "valid")
        self.assertEqual({s["path"] for s in samples}, {"local", "cloudfs-vfs"})
        for s in samples:
            self.assertEqual(s["dataset_manifest_sha256"], self.manifest_sha)
        # L2 read the manifest through the agent (vfs://), not from the local disk.
        self.assertTrue(any("vfs://127.0.0.1:1/manifest.json" in q for q in self.cons["cloudfs-vfs"].log))

    def test_a_path_serving_another_manifest_invalidates_the_run(self):
        self.l2_manifest_sha = "0" * 64
        run_dir = self.run_paths(CountingWorkload())
        run, _ = results.load_run(run_dir)
        self.assertEqual(run["status"], "invalid")
        self.assertTrue(any("manifest" in r and "cloudfs-vfs" in r for r in run["invalid_reasons"]), run)
        self.assertEqual(aggregate.summarize(run_dir)["classification"], "invalid")

    # -- criterion 2: identical logical results, or the run is invalid --------

    def test_identical_results_on_both_paths_keep_the_run_valid(self):
        run_dir = self.run_paths(CountingWorkload())
        for s in self.samples_of(run_dir):
            self.assertEqual(s["result"], {"rows": 10, "checksum": "same"})

    def test_divergent_checksum_between_paths_invalidates_the_run(self):
        run_dir = self.run_paths(CountingWorkload(checksums={"cloudfs-vfs": "different"}))
        run, _ = results.load_run(run_dir)
        self.assertEqual(run["status"], "invalid")
        reason = " ".join(run["invalid_reasons"])
        self.assertIn("failed its integrity check", reason)
        self.assertIn("local", reason)
        self.assertIn("cloudfs-vfs", reason)
        summary = aggregate.summarize(run_dir)
        self.assertEqual(summary["classification"], "invalid")
        with self.assertRaises(results.InvalidRunError):
            results.load_for_aggregation(run_dir)

    def test_divergent_row_count_between_paths_invalidates_the_run(self):
        class RowsDiffer(CountingWorkload):
            def run_sample(self, ctx):
                r = super().run_sample(ctx)
                return workload.QueryResult(rows=11 if ctx.path.id == "cloudfs-vfs" else 10, checksum=r.checksum)

        run_dir = self.run_paths(RowsDiffer())
        run, _ = results.load_run(run_dir)
        self.assertEqual(run["status"], "invalid")

    # -- criterion 3: each L2 sample holds only its own metrics ---------------

    def test_each_l2_sample_holds_only_its_own_http_metrics(self):
        wl = CountingWorkload()
        run_dir = self.run_paths(wl, path_cfg(self.dataset, warmup=1, samples=3))
        l2 = self.samples_of(run_dir, "cloudfs-vfs")
        self.assertEqual(len(l2), 3)
        # 1 warm-up and 3 samples on each of 2 paths, interleaved: calls 1..8;
        # the L2 samples are calls 4, 6 and 8.
        expected = [n for path_id, n in wl.reads if path_id == "cloudfs-vfs"][1:]
        self.assertEqual(expected, [4000, 6000, 8000])
        for s, n in zip(l2, expected):
            self.assertEqual(s["http_metrics"]["schema_version"], "1.0")
            self.assertEqual(s["http_metrics"]["metrics"]["response_bytes_received"], n)
            self.assertEqual(s["http_metrics"]["metrics"]["http_requests_total"], 1)
            self.assertEqual(s["metrics"]["bytes_received"], n)

    def test_metrics_are_reset_before_and_read_after_each_sample(self):
        self.run_paths(CountingWorkload(), path_cfg(self.dataset, warmup=0, samples=2))
        log = [q for q in self.cons["cloudfs-vfs"].log if "cloudfs_metrics" in q or q.startswith("READ")]
        self.assertEqual(
            log,
            [
                "SET cloudfs_metrics = true",
                "SELECT cloudfs_metrics_reset()",
                "READ 2000",
                "SELECT cloudfs_metrics_snapshot()",
                "SELECT cloudfs_metrics_reset()",
                "READ 4000",
                "SELECT cloudfs_metrics_snapshot()",
            ],
        )

    def test_l0_samples_have_no_http_metrics(self):
        run_dir = self.run_paths(CountingWorkload())
        l0 = self.samples_of(run_dir, "local")
        self.assertEqual(len(l0), 3)
        for s in l0:
            self.assertNotIn("http_metrics", s)
            self.assertNotIn("bytes_received", s["metrics"])
        self.assertFalse(any("cloudfs" in q for q in self.cons["local"].log))

    def test_cold_cache_clears_the_cloudfs_cache_before_each_l2_sample(self):
        self.run_paths(CountingWorkload(), path_cfg(self.dataset, warmup=0, samples=2, cache_state="cold"))
        self.assertEqual(sum("cloudfs_clear_cache()" in q for q in self.cons["cloudfs-vfs"].log), 2)
        self.cons.clear()
        self.run_paths(CountingWorkload(), path_cfg(self.dataset, warmup=0, samples=2, cache_state="warm"))
        self.assertEqual(sum("cloudfs_clear_cache()" in q for q in self.cons["cloudfs-vfs"].log), 0)

    # -- criterion 4: throughput from transferred bytes -----------------------

    def test_l2_throughput_uses_response_bytes_received_not_the_result(self):
        run_dir = self.run_paths(CountingWorkload(), path_cfg(self.dataset, warmup=0, samples=2))
        for s in self.samples_of(run_dir, "cloudfs-vfs"):
            m = s["metrics"]
            received = s["http_metrics"]["metrics"]["response_bytes_received"]
            self.assertEqual(m["bytes_transferred"], received)
            seconds = s["duration_ns"] / 1e9
            self.assertAlmostEqual(m["mib_per_second"], received / MiB / seconds)
            self.assertAlmostEqual(m["rows_per_second"], 10 / seconds)
            self.assertAlmostEqual(m["duration_ms"], s["duration_ns"] / 1e6)
            self.assertEqual(m["time_to_first_row_ms"], 5 / 1e6)

    def test_l0_throughput_uses_the_size_of_the_files_read(self):
        run_dir = self.run_paths(CountingWorkload(), path_cfg(self.dataset, warmup=0, samples=1))
        (s,) = self.samples_of(run_dir, "local")
        self.assertEqual(s["metrics"]["bytes_transferred"], 1)

    # -- criterion 5: topology and environment of every run -------------------

    def test_run_records_paths_and_topology_and_writes_the_environment(self):
        run_dir = self.run_paths(CountingWorkload())
        run, _ = results.load_run(run_dir)
        self.assertEqual(run["paths"], ["local", "cloudfs-vfs"])
        self.assertEqual(run["topology"], "vfs-local")
        self.assertEqual(run["samples_planned"], 6)
        with open(os.path.join(run_dir, environment.ENVIRONMENT_FILE), encoding="utf-8") as f:
            env = json.load(f)
        self.assertEqual(env["topology"], "vfs-local")
        self.assertEqual(env["endpoint"]["url"], "http://127.0.0.1:1")
        for name in os.listdir(run_dir):
            with open(os.path.join(run_dir, name), encoding="utf-8") as f:
                self.assertNotIn("secret-token", f.read(), name)

    # -- the rest of the contract --------------------------------------------

    def test_samples_alternate_between_paths(self):
        run_dir = self.run_paths(CountingWorkload(), path_cfg(self.dataset, warmup=0, samples=2))
        self.assertEqual(
            [s["path"] for s in self.samples_of(run_dir)], ["local", "cloudfs-vfs", "local", "cloudfs-vfs"]
        )

    def test_results_validate_against_the_result_schema(self):
        run_dir = self.run_paths(CountingWorkload())
        run, samples = results.load_run(run_dir)
        self.assertEqual(run["schema_version"], results.SCHEMA_VERSION)
        self.assertEqual(results.schema.result_errors(run, "run"), [])
        for s in samples:
            self.assertEqual(results.schema.result_errors(s, "sample"), [])

    def test_summary_aggregates_each_path_separately(self):
        run_dir = self.run_paths(CountingWorkload())
        summary = aggregate.summarize(run_dir)
        self.assertEqual(summary["classification"], "valid")
        self.assertEqual(sorted(summary["by_path"]), ["cloudfs-vfs", "local"])
        for path_id in ("local", "cloudfs-vfs"):
            self.assertEqual(summary["by_path"][path_id]["duration_ns"]["n"], 3)
        self.assertIn("bytes_received", summary["by_path"]["cloudfs-vfs"]["metrics"])
        self.assertNotIn("bytes_received", summary["by_path"]["local"]["metrics"])
        # The paths are never mixed into one figure.
        self.assertIsNone(summary["duration_ns"])
        self.assertEqual(results.schema.errors(summary, aggregate.load_summary_schema()), [])

    def test_l2_without_an_agent_is_refused_before_any_sample(self):
        with mock.patch.object(scenarios, "open_topology", lambda cfg, workdir: scenarios.NoTopology()):
            run_dir = self.run_paths(CountingWorkload())
        run, samples = results.load_run(run_dir)
        self.assertEqual(run["status"], "invalid")
        self.assertEqual(samples, [])
        self.assertIn("cloudfs-vfs", " ".join(run["invalid_reasons"]))
        self.assertIn("vfs-local", " ".join(run["invalid_reasons"]))

    def test_paths_need_a_dataset(self):
        run_dir = self.run_paths(CountingWorkload(), path_cfg(None))
        run, _ = results.load_run(run_dir)
        self.assertEqual(run["status"], "invalid")
        self.assertIn("dataset", " ".join(run["invalid_reasons"]))

    def test_connections_are_closed_when_the_run_ends(self):
        self.run_paths(CountingWorkload())
        self.assertTrue(all(con.closed for con in self.cons.values()))


class SampleMetricsTest(unittest.TestCase):
    """Throughput with known values (criterion 4)."""

    def test_l2_known_values(self):
        result = workload.QueryResult(rows=1000, checksum="c", source_bytes=1, time_to_first_row_ns=250_000_000)
        snapshot = {
            "schema_version": "1.0",
            "metrics": {"response_bytes_received": 8 * MiB, "http_requests_total": 3, "http_attempts_total": 5},
        }
        m = paths.sample_metrics(2_000_000_000, result, snapshot)
        self.assertEqual(m["duration_ms"], 2000.0)
        self.assertEqual(m["time_to_first_row_ms"], 250.0)
        self.assertEqual(m["rows"], 1000)
        self.assertEqual(m["bytes_transferred"], 8 * MiB)
        self.assertEqual(m["bytes_received"], 8 * MiB)
        self.assertEqual(m["http_requests"], 3)
        self.assertEqual(m["http_attempts"], 5)
        self.assertEqual(m["mib_per_second"], 4.0)
        self.assertEqual(m["rows_per_second"], 500.0)

    def test_l0_known_values(self):
        result = workload.QueryResult(rows=1, checksum="c", source_bytes=16 * MiB)
        m = paths.sample_metrics(4_000_000_000, result, None)
        self.assertEqual(m["bytes_transferred"], 16 * MiB)
        self.assertEqual(m["mib_per_second"], 4.0)
        self.assertNotIn("bytes_received", m)
        self.assertNotIn("time_to_first_row_ms", m)

    def test_snapshot_of_an_unknown_major_version_is_refused(self):
        result = workload.QueryResult(rows=1, checksum="c", source_bytes=1)
        with self.assertRaises(ValueError):
            paths.sample_metrics(1, result, {"schema_version": "2.0", "metrics": {"response_bytes_received": 1}})


class PathSelectionTest(TempDirTest):
    def test_config_knows_the_same_paths(self):
        self.assertEqual(sorted(config.ACCESS_PATHS), paths.ids())

    def test_known_paths(self):
        self.assertEqual(paths.ids(), ["cloudfs-vfs", "download-then-local", "local", "raw-http"])
        self.assertEqual(paths.get("local").level, "L0")
        self.assertEqual(paths.get("cloudfs-vfs").level, "L2")

    def test_unknown_path_names_the_known_ones(self):
        with self.assertRaises(paths.UnknownPath) as ctx:
            paths.get("http")
        self.assertIn("cloudfs-vfs", str(ctx.exception))
        self.assertIn("local", str(ctx.exception))

    def test_scenario_may_list_its_paths(self):
        cfg = config.load(
            write_toml(
                self.tmp,
                """
                [profiles.p]
                warmup = 0
                samples = 1
                [scenarios.s]
                paths = ["local", "cloudfs-vfs"]
                """,
            ),
            scenario="s",
            profile="p",
        )
        self.assertEqual(cfg.paths, ("local", "cloudfs-vfs"))

    def test_scenario_paths_are_checked(self):
        for value, needle in (('["ftp"]', "ftp"), ('"local"', "list"), ('["local", "local"]', "twice")):
            with self.subTest(value=value):
                text = f"[profiles.p]\nwarmup = 0\nsamples = 1\n[scenarios.s]\npaths = {value}\n"
                with self.assertRaises(config.ConfigError) as ctx:
                    config.load(write_toml(self.tmp, text), scenario="s", profile="p")
                self.assertEqual(ctx.exception.key, "scenarios.s.paths")
                self.assertIn(needle, str(ctx.exception))

    def cli(self, *args):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = cli.main(["run", *args, "--results-dir", os.path.join(self.tmp, "r")])
        return code, err.getvalue()

    def test_cli_path_option_selects_the_paths(self):
        seen = {}

        def fake_run(cfg, wl, results_dir, **kw):
            seen["paths"] = cfg.paths
            raise KeyboardInterrupt

        with mock.patch.object(execute, "run", fake_run):
            self.cli("--workload", "full-transfer", "--path", "local,cloudfs-vfs")
        self.assertEqual(seen["paths"], ("local", "cloudfs-vfs"))

    def test_cli_unknown_path_is_a_usage_error(self):
        code, err = self.cli("--workload", "full-transfer", "--path", "local,ftp")
        self.assertEqual(code, 2)
        self.assertIn("ftp", err)

    def test_cli_path_with_a_workload_that_takes_none_is_a_usage_error(self):
        code, err = self.cli("--workload", "noop", "--path", "local")
        self.assertEqual(code, 2)
        self.assertIn("noop", err)

    def test_cli_baseline_workload_without_a_path_is_a_usage_error(self):
        code, err = self.cli("--workload", "parquet-full-scan")
        self.assertEqual(code, 2)
        self.assertIn("--path", err)

    def test_baseline_workloads_are_registered(self):
        for wid in ("full-transfer", "parquet-full-scan"):
            self.assertTrue(workload.REGISTRY.get(wid).uses_access_paths)


@unittest.skipUnless(HAVE_DUCKDB, "duckdb not installed")
class BaselineWorkloadL0Test(TempDirTest):
    """The two workloads on L0 with the real duckdb package, on a small dataset."""

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="bench-baseline-")
        cls.dataset = os.path.join(cls.root, "data")
        files.generate(
            cls.dataset,
            1,
            {
                "id": "baseline-test",
                "binary": [{"path": "binary/b.bin", "size": 300_000}],
                "parquet": [{"path": "parquet/p.parquet", "rows": 3000, "row_group_size": 1000}],
            },
        )
        cls.manifest = manifest.load(cls.dataset)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root)

    def entry(self, fmt):
        (e,) = [f for f in self.manifest["files"] if f["format"] == fmt]
        return e

    def run_local(self, wl):
        cfg = path_cfg(self.dataset, path_ids=("local",), warmup=0, samples=2)
        run_dir = execute.run(cfg, wl, self.tmp, provenance=lambda: FAKE_PROVENANCE)
        return results.load_for_aggregation(run_dir)

    def test_full_transfer_reads_the_whole_binary(self):
        _, samples = self.run_local(baseline.FullTransfer())
        e = self.entry("binary")
        for s in samples:
            self.assertEqual(s["result"], {"rows": 1, "checksum": e["sha256"]})
            self.assertEqual(s["metrics"]["bytes_transferred"], e["size"])
            self.assertIn("time_to_first_row_ms", s["metrics"])
            self.assertNotIn("http_metrics", s)

    def test_parquet_full_scan_matches_the_logical_checksum(self):
        _, samples = self.run_local(baseline.ParquetFullScan())
        e = self.entry("parquet")
        for s in samples:
            self.assertEqual(s["result"], {"rows": 3000, "checksum": e["parquet"]["logical_checksum"]})
            self.assertEqual(s["metrics"]["bytes_transferred"], e["size"])
            self.assertEqual(s["metrics"]["rows"], 3000)

    def test_a_wrong_result_fails_verification(self):
        e = self.entry("parquet")
        wl = baseline.ParquetFullScan()
        ctx = workload.Context(run_id="r", config=None, params={}, workdir=self.tmp, dataset=self.dataset)
        wl.setup(ctx)
        good = workload.QueryResult(rows=3000, checksum=e["parquet"]["logical_checksum"])
        self.assertTrue(wl.verify(ctx, good).passed)
        self.assertFalse(wl.verify(ctx, workload.QueryResult(rows=2999, checksum=good.checksum)).passed)
        bad = wl.verify(ctx, workload.QueryResult(rows=3000, checksum="0" * 32))
        self.assertFalse(bad.passed)
        self.assertIn("checksum", bad.detail)

    def test_param_selects_the_file(self):
        wl = baseline.FullTransfer()
        ctx = workload.Context(
            run_id="r", config=None, params={"file": "parquet/p.parquet"}, workdir=self.tmp, dataset=self.dataset
        )
        wl.setup(ctx)
        self.assertEqual(ctx.state["entry"]["path"], "parquet/p.parquet")
        ctx.params = {"file": "nope.bin"}
        with self.assertRaises(ValueError):
            wl.setup(ctx)


def _loadable_extension_with_metrics():
    """The built extension, if this duckdb package can load it and it has cloudfs_metrics_snapshot()."""
    ext = environment.find_extension(scenarios.REPO_ROOT)
    if not ext or not HAVE_DUCKDB:
        return None
    import duckdb

    try:
        con = duckdb.connect(config={"allow_unsigned_extensions": "true"})
        try:
            con.execute(f"LOAD {paths.quote(ext)}")
            con.execute("SELECT cloudfs_metrics_snapshot()").fetchone()
        finally:
            con.close()
    except duckdb.Error:
        return None  # built for another DuckDB version, or without the metrics (#68)
    return ext


@unittest.skipUnless(
    HAVE_AGENT and _loadable_extension_with_metrics(),
    "needs an agent and a build of the extension, with metrics, that this duckdb package can load",
)
class SmokeEndToEndTest(TempDirTest):
    """The Smoke profile through a real cloudfs-agent: L0 and L2 agree (the issue's integration test)."""

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="bench-smoke-e2e-")
        cls.dataset = os.path.join(cls.root, "smoke")
        profiles.generate("smoke", cls.dataset)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root)

    def run_cli(self, workload_id):
        toml = write_toml(
            self.tmp,
            f"""
            [profiles.smoke]
            warmup = 1
            samples = 2
            [scenarios.vfs-local]
            topology = "vfs-local"
            dataset = "{self.dataset}"
            """,
        )
        out, err = io.StringIO(), io.StringIO()
        args = ["run", "--config", toml, "--scenario", "vfs-local", "--profile", "smoke", "--workload", workload_id]
        args += ["--path", "local,cloudfs-vfs", "--results-dir", os.path.join(self.tmp, "results")]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(args)
        self.assertEqual(code, 0, err.getvalue())
        return results.load_for_aggregation(out.getvalue().strip())

    def check(self, workload_id):
        run, samples = self.run_cli(workload_id)
        self.assertEqual(run["status"], "valid")
        by_path = {p: [s for s in samples if s["path"] == p] for p in ("local", "cloudfs-vfs")}
        self.assertEqual({json.dumps(s["result"]) for s in samples}, {json.dumps(by_path["local"][0]["result"])})
        self.assertEqual(
            {s["dataset_manifest_sha256"] for s in samples},
            {manifest.sha256_file(os.path.join(self.dataset, manifest.MANIFEST_NAME))},
        )
        for s in by_path["local"]:
            self.assertNotIn("http_metrics", s)
        for s in by_path["cloudfs-vfs"]:
            self.assertGreater(s["http_metrics"]["metrics"]["http_requests_total"], 0)
            self.assertGreater(s["metrics"]["bytes_received"], 0)
        return samples

    def test_full_transfer_on_both_paths(self):
        samples = self.check("full-transfer")
        for s in samples:
            if s["path"] == "cloudfs-vfs":
                # The whole 16 MiB file crossed the network, once per sample.
                self.assertGreaterEqual(s["metrics"]["bytes_received"], 16 * MiB)

    def test_parquet_full_scan_on_both_paths(self):
        self.check("parquet-full-scan")


if __name__ == "__main__":
    unittest.main()
