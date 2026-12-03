"""Tests of the L1 transport and the ``raw-http`` and ``download-then-local`` paths (BENCH-005B).

The client and both paths are tested against a real ``cloudfs-agent`` (skipped
without one); the comparison with L2 also needs a build of the extension that
this ``duckdb`` package can load.
"""

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from benchmarks import paths, transport
from benchmarks.datasets import files, manifest, profiles
from benchmarks.runner import cli, config, execute, results, scenarios
from benchmarks.tests.test_baseline import _loadable_extension_with_metrics
from benchmarks.tests.test_parquet import HAVE_DUCKDB
from benchmarks.tests.test_runner import FAKE_PROVENANCE, TempDirTest, run_config, write_toml
from benchmarks.tests.test_scenarios import HAVE_AGENT
from benchmarks.workloads import baseline

MiB = 1024 * 1024
TOKEN = "l1-test-token-5f1c9e0b7a"


def make_dataset(root, size=300_000):
    files.generate(root, 7, {"id": "tiny", "binary": [{"path": "binary/b.bin", "size": size}]})
    return manifest.load(root)


class PathRegistryTest(unittest.TestCase):
    def test_l1_paths_are_registered_and_known_to_the_configuration(self):
        self.assertEqual(paths.get("raw-http").level, "L1")
        self.assertEqual(paths.get("download-then-local").level, "L1+L0")
        self.assertEqual(sorted(config.ACCESS_PATHS), paths.ids())

    def test_raw_http_runs_only_workloads_without_sql(self):
        cfg = config.RunConfig(**{**run_config().__dict__, "paths": ("raw-http",)})
        execute.check_paths(cfg, baseline.FullTransfer())
        with self.assertRaises(ValueError) as ctx:
            execute.check_paths(cfg, baseline.ParquetFullScan())
        self.assertIn("raw-http", str(ctx.exception))

    def test_cli_refuses_raw_http_with_a_sql_workload(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["run", "--workload", "parquet-full-scan", "--path", "raw-http"])
        self.assertEqual(code, 2)
        self.assertIn("raw-http", err.getvalue())


@unittest.skipUnless(HAVE_AGENT, "needs $CLOUDFS_AGENT or Go to build agent/")
class AgentClientTest(TempDirTest):
    """``transport.AgentClient`` against a real agent serving a small dataset."""

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="bench-l1-")
        cls.manifest = make_dataset(cls.root)
        cls.entry = cls.manifest["files"][0]
        cls.agent = scenarios.AgentProcess(scenarios.find_agent(cls.root), cls.root, cls.root)
        cls.agent.wait_ready()

    @classmethod
    def tearDownClass(cls):
        cls.agent.stop()
        shutil.rmtree(cls.root)

    def client(self, token=None):
        c = transport.AgentClient(self.agent.url, token or self.agent.token)
        self.addCleanup(c.close)
        return c

    def content(self):
        with open(os.path.join(self.root, *self.entry["path"].split("/")), "rb") as f:
            return f.read()

    def test_stat_reports_the_size(self):
        st = self.client().stat(self.entry["path"])
        self.assertEqual(st["size"], self.entry["size"])
        self.assertFalse(st["is_dir"])

    def test_read_without_range_returns_the_whole_file(self):
        c = self.client()
        self.assertEqual(c.read(self.entry["path"]), self.content())
        m = c.snapshot()["metrics"]
        self.assertEqual(m["http_requests_total"], 1)
        self.assertEqual(m["http_attempts_total"], 1)
        self.assertEqual(m["response_bytes_received"], self.entry["size"])
        self.assertEqual(m["range_requests_total"], 0)

    def test_read_with_range_returns_the_slice_and_counts_it(self):
        c = self.client()
        self.assertEqual(c.read(self.entry["path"], offset=1000, length=500), self.content()[1000:1500])
        m = c.snapshot()["metrics"]
        self.assertEqual(m["range_requests_total"], 1)
        self.assertEqual(m["range_bytes_requested"], 500)
        self.assertEqual(m["range_bytes_received"], 500)
        self.assertEqual(m["response_bytes_received"], 500)

    def test_download_has_the_manifest_sha256(self):
        dest = os.path.join(self.tmp, "copy.bin")
        size, digest = self.client().download(self.entry["path"], dest)
        self.assertEqual((size, digest), (self.entry["size"], self.entry["sha256"]))
        self.assertEqual(manifest.sha256_file(dest), self.entry["sha256"])

    def test_transfer_streams_the_whole_file_into_its_sha256(self):
        c = self.client()
        size, digest = c.transfer(self.entry["path"])
        self.assertEqual((size, digest), (self.entry["size"], self.entry["sha256"]))
        self.assertEqual(c.snapshot()["metrics"]["http_requests_total"], 2)  # stat + read

    def test_reset_zeroes_the_counters(self):
        c = self.client()
        c.stat(self.entry["path"])
        c.reset()
        self.assertEqual(set(c.snapshot()["metrics"].values()), {0})

    def test_an_error_names_the_status_but_never_the_token(self):
        with self.assertRaises(transport.TransportError) as ctx:
            self.client().read("binary/missing.bin")
        self.assertEqual(ctx.exception.status, 404)
        bad = "wrong-token-123456"
        with self.assertRaises(transport.TransportError) as ctx:
            self.client(token=bad).stat(self.entry["path"])
        self.assertIn(ctx.exception.status, (401, 403))
        for text in (str(ctx.exception), repr(ctx.exception)):
            self.assertNotIn(bad, text)
            self.assertNotIn(self.agent.token, text)


@unittest.skipUnless(HAVE_AGENT and HAVE_DUCKDB, "needs an agent and the duckdb package")
class L1RunTest(TempDirTest):
    """Whole runs on the L1 paths through a real agent (vfs-local topology)."""

    def setUp(self):
        super().setUp()
        self.dataset = os.path.join(self.tmp, "data")
        self.manifest = make_dataset(self.dataset)
        # The agent's token only (not the run ID, which also uses secrets).
        patcher = mock.patch.object(scenarios, "secrets", mock.Mock(token_hex=mock.Mock(return_value=TOKEN)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_paths(self, path_ids, workload_id="full-transfer", samples=3):
        cfg = config.RunConfig(
            **{
                **run_config(warmup=1, samples=samples).__dict__,
                "dataset": self.dataset,
                "paths": tuple(path_ids),
                "topology": "vfs-local",
                "params": {},
            }
        )
        from benchmarks.runner import workload as wl_mod

        wl = wl_mod.REGISTRY.get(workload_id)()
        run_dir = execute.run(cfg, wl, os.path.join(self.tmp, "results"), provenance=lambda: FAKE_PROVENANCE)
        run, samples = results.load_run(run_dir)
        return run_dir, run, samples

    def test_raw_http_full_transfer_matches_l0_and_counts_its_requests(self):
        _, run, samples = self.run_paths(("local", "raw-http"))
        self.assertEqual(run["status"], "valid", run["invalid_reasons"])
        entry = self.manifest["files"][0]
        l1 = [s for s in samples if s["path"] == "raw-http"]
        self.assertEqual(len(l1), 3)
        for s in l1:
            self.assertEqual(s["result"], {"rows": 1, "checksum": entry["sha256"]})
            self.assertEqual(s["http_metrics"]["metrics"]["http_requests_total"], 2)
            # The file and the small JSON body of the stat.
            self.assertGreater(s["metrics"]["bytes_received"], entry["size"])
            self.assertLess(s["metrics"]["bytes_received"], entry["size"] + 1024)
            self.assertGreater(s["metrics"]["transfer_fraction"], 1.0)

    def test_download_then_local_matches_l0_and_records_its_three_times(self):
        _, run, samples = self.run_paths(("local", "download-then-local", "raw-http"))
        self.assertEqual(run["status"], "valid", run["invalid_reasons"])
        dtl = [s for s in samples if s["path"] == "download-then-local"]
        self.assertEqual(len(dtl), 3)
        for s in dtl:
            m = s["metrics"]
            for name in ("download_ms", "sql_ms", "total_ms"):
                self.assertIn(name, m)
                self.assertGreater(m[name], 0)
            self.assertGreaterEqual(m["total_ms"] + 1.0, m["download_ms"] + m["sql_ms"])
            self.assertLessEqual(m["total_ms"], m["duration_ms"] + 1.0)
            received = s["http_metrics"]["metrics"]["response_bytes_received"]
            self.assertGreater(received, self.manifest["files"][0]["size"])  # the file and the stat's body
        for s in samples:
            if s["path"] != "download-then-local":
                self.assertNotIn("download_ms", s["metrics"])

    def test_each_sample_downloads_again(self):
        _, run, samples = self.run_paths(("download-then-local",), samples=2)
        self.assertEqual(run["status"], "valid", run["invalid_reasons"])
        for s in samples:
            self.assertEqual(s["http_metrics"]["metrics"]["http_requests_total"], 2)  # stat + read

    def test_the_token_is_written_to_no_result_file(self):
        run_dir, run, _ = self.run_paths(("raw-http", "download-then-local"))
        self.assertEqual(run["status"], "valid", run["invalid_reasons"])
        checked = 0
        for dirpath, _, names in os.walk(run_dir):
            for name in names:
                with open(os.path.join(dirpath, name), "rb") as f:
                    self.assertNotIn(TOKEN.encode(), f.read(), name)
                checked += 1
        self.assertGreaterEqual(checked, 3)


@unittest.skipUnless(
    HAVE_AGENT and _loadable_extension_with_metrics(),
    "needs an agent and a build of the extension, with metrics, that this duckdb package can load",
)
class SmokeFourPathsTest(TempDirTest):
    """The Smoke profile: L0, L1, L2 and download-then-local side by side (the issue's observable result)."""

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="bench-smoke-l1-")
        cls.dataset = os.path.join(cls.root, "smoke")
        profiles.generate("smoke", cls.dataset)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root)

    def run_cli(self, workload_id, path_list):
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
        args += ["--path", path_list, "--results-dir", os.path.join(self.tmp, "results")]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(args)
        self.assertEqual(code, 0, err.getvalue())
        return results.load_for_aggregation(out.getvalue().strip())

    def test_full_transfer_on_all_four_paths(self):
        run, samples = self.run_cli("full-transfer", "local,raw-http,cloudfs-vfs,download-then-local")
        self.assertEqual(run["status"], "valid", run["invalid_reasons"])
        self.assertEqual({s["path"] for s in samples}, {"local", "raw-http", "cloudfs-vfs", "download-then-local"})
        self.assertEqual(len({json.dumps(s["result"]) for s in samples}), 1)

    def test_parquet_download_then_local_equals_l2(self):
        run, samples = self.run_cli("parquet-full-scan", "cloudfs-vfs,download-then-local")
        self.assertEqual(run["status"], "valid", run["invalid_reasons"])
        by_path = {}
        for s in samples:
            by_path.setdefault(s["path"], set()).add(json.dumps(s["result"], sort_keys=True))
        self.assertEqual(by_path["cloudfs-vfs"], by_path["download-then-local"])
        self.assertEqual(len(by_path["cloudfs-vfs"]), 1)


if __name__ == "__main__":
    unittest.main()
