"""Tests of the W1 namespace workloads (BENCH-006, RFC-BENCH-001 W1).

The local (L0) tests need the ``duckdb`` package; the tests through a real
``cloudfs-agent`` also need the CloudFS extension and ``$CLOUDFS_AGENT`` or Go.
Each is skipped without them.
"""

import contextlib
import io
import json
import math
import os
import shutil
import tempfile
import unittest

from benchmarks import paths
from benchmarks.datasets import files, manifest, profiles
from benchmarks.runner import cli, config, environment, execute, results, workload
from benchmarks.tests.test_parquet import HAVE_DUCKDB
from benchmarks.tests.test_runner import FAKE_PROVENANCE, TempDirTest, run_config, write_toml
from benchmarks.tests.test_scenarios import HAVE_AGENT
from benchmarks.workloads import namespace

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EXTENSION = environment.find_extension(REPO_ROOT)
W1 = ("w1-stat", "w1-ls", "w1-ls-recursive", "w1-du", "w1-glob", "w1-glob-recursive")

# 2500 entries in one folder: three pages of the agent's listing (1000 each).
WIDE = 2500
TREE = {
    "id": "ns",
    "small_tree": [
        {"dir": "ns/wide", "files": WIDE, "min_size": 0, "max_size": 16},
        {"dir": "ns/deep", "files": 1, "depth": 6, "fanout": 1, "min_size": 1, "max_size": 16},
        {"dir": "ns/nested", "files": 2, "depth": 2, "fanout": 3, "min_size": 1, "max_size": 16},
    ],
    "empty_dirs": ["ns/empty", "ns/nested/d0/hollow"],
}


def generate_tree(root):
    out = os.path.join(root, "ns-dataset")
    files.generate(out, 1, TREE)
    return out


class GeneratorTest(unittest.TestCase):
    def test_empty_dirs_are_created_and_recorded(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        out = os.path.join(root, "d")
        m = files.generate(
            out,
            1,
            {
                "id": "e",
                "small_tree": [{"dir": "a", "files": 1, "min_size": 1, "max_size": 8}],
                "empty_dirs": ["a/b/empty"],
            },
        )
        self.assertTrue(os.path.isdir(os.path.join(out, "a", "b", "empty")))
        self.assertEqual(os.listdir(os.path.join(out, "a", "b", "empty")), [])
        self.assertIn("a/b/empty", m["directories"])
        manifest.validate(out)

    def test_profiles_have_an_empty_folder_and_a_deep_tree(self):
        for name in ("smoke", "standard", "stress"):
            cfg = profiles.config(name)
            with self.subTest(profile=name):
                self.assertIn("small/empty", cfg["empty_dirs"])
                self.assertTrue(any(s.get("depth", 0) >= 6 for s in cfg["small_tree"]))

    def test_stress_has_a_folder_of_more_than_one_page(self):
        widest = max(s["files"] for s in profiles.config("stress")["small_tree"] if s.get("depth", 0) == 0)
        self.assertGreater(widest, namespace.AGENT_PAGE_SIZE)


class ExpectedTest(unittest.TestCase):
    """What each workload expects, computed from a manifest."""

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp()
        cls.dataset = generate_tree(cls.root)
        cls.manifest = manifest.load(cls.dataset)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root)

    def expected(self, wid, target):
        return namespace.expected_entries(wid, self.manifest, target)

    def test_ls_is_files_and_folders_directly_below(self):
        got = self.expected("w1-ls", "ns")
        self.assertEqual(
            sorted(e.rel for e in got), ["ns/deep", "ns/empty", "ns/nested", "ns/wide"], "only the four folders"
        )
        self.assertEqual(len(self.expected("w1-ls", "ns/wide")), WIDE)
        self.assertEqual(self.expected("w1-ls", "ns/empty"), [])

    def test_recursive_ls_has_every_descendant(self):
        got = self.expected("w1-ls-recursive", "ns/nested")
        dirs = [e for e in got if e.type == "directory"]
        found = [e for e in got if e.type == "file"]
        self.assertEqual(len(found), 2 * (1 + 3 + 9))
        self.assertEqual(len(dirs), 3 + 9 + 1)  # the tree and the empty folder inside it

    def test_du_counts_files_and_bytes_per_folder(self):
        got = {e.rel: e for e in self.expected("w1-du", "ns")}
        wide = [f for f in self.manifest["files"] if f["path"].startswith("ns/wide/")]
        self.assertEqual(got["ns/wide"].count, WIDE)
        self.assertEqual(got["ns/wide"].size, sum(f["size"] for f in wide))
        self.assertEqual(got["ns"].count, self.manifest["file_count"])
        self.assertEqual(got["ns/empty"].count, 0)

    def test_stat_and_glob_are_the_files_directly_below(self):
        self.assertEqual(len(self.expected("w1-stat", "ns/wide")), WIDE)
        self.assertEqual(len(self.expected("w1-glob", "ns/wide")), WIDE)
        self.assertEqual(self.expected("w1-glob", "ns"), [])
        self.assertEqual(len(self.expected("w1-glob-recursive", "ns/deep")), 7)

    def test_default_folders(self):
        m = self.manifest
        self.assertEqual(workload.REGISTRY.get("w1-ls")().default_dir(m), "ns/wide")
        self.assertEqual(workload.REGISTRY.get("w1-glob-recursive")().default_dir(m), "small")
        smoke = {"files": [{"path": f"small/flat/f{i}"} for i in range(3)] + [{"path": "small/nested/a"}]}
        self.assertEqual(workload.REGISTRY.get("w1-stat")().default_dir(smoke), "small/flat")

    def test_depth(self):
        # Six folders below ns/deep, and a file in the last one: seven segments.
        self.assertEqual(namespace.depth_of(self.expected("w1-ls-recursive", "ns/deep"), "ns/deep"), 7)
        self.assertEqual(namespace.depth_of(self.expected("w1-ls", "ns/wide"), "ns/wide"), 1)


class VerifyTest(unittest.TestCase):
    """A listing that is not the manifest's invalidates the sample."""

    def setUp(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        self.dataset = generate_tree(root)
        self.wl = workload.REGISTRY.get("w1-ls")()
        self.ctx = workload.Context(run_id="r", config=run_config(), params={"dir": "ns/nested"}, workdir=root)
        self.ctx.dataset = self.dataset
        self.wl.setup(self.ctx)
        self.good = list(self.ctx.state["expected"])

    def verify(self, entries):
        self.ctx.state["listed"] = entries
        return self.wl.verify(self.ctx, namespace.result_of(entries))

    def test_the_expected_listing_passes(self):
        self.assertTrue(self.verify(self.good).passed)

    def test_a_duplicate_fails(self):
        c = self.verify(self.good + [self.good[0]])
        self.assertFalse(c.passed)
        self.assertIn("duplicate", c.detail)

    def test_a_missing_entry_fails(self):
        c = self.verify(self.good[1:])
        self.assertFalse(c.passed)
        self.assertIn("missing", c.detail)

    def test_an_extra_entry_fails(self):
        extra = namespace.Entry("file", "ns/nested/intruder.bin", 1)
        c = self.verify(self.good + [extra])
        self.assertFalse(c.passed)
        self.assertIn("not in the manifest", c.detail)


class SampleMetricsTest(unittest.TestCase):
    def test_requests_per_row_on_l2(self):
        result = workload.QueryResult(rows=50, checksum="c")
        snapshot = {"schema_version": "1.0", "metrics": {"response_bytes_received": 10, "http_requests_total": 5}}
        self.assertEqual(paths.sample_metrics(1_000_000, result, snapshot)["http_requests_per_row"], 0.1)
        self.assertNotIn("http_requests_per_row", paths.sample_metrics(1_000_000, result, None))


@unittest.skipUnless(HAVE_DUCKDB, "duckdb not installed")
class LocalRunTest(TempDirTest):
    """Every W1 workload runs on L0 and checks its listing against the manifest."""

    def setUp(self):
        super().setUp()
        self.dataset = generate_tree(self.tmp)

    def run_wl(self, wid, target):
        cfg = config.RunConfig(
            **{
                **run_config(warmup=1, samples=2).__dict__,
                "dataset": self.dataset,
                "paths": ("local",),
                "params": {"dir": target},
            }
        )
        run_dir = execute.run(
            cfg, workload.REGISTRY.get(wid)(), os.path.join(self.tmp, "results"), provenance=lambda: FAKE_PROVENANCE
        )
        return results.load_for_aggregation(run_dir)

    def test_every_workload_is_valid_on_l0(self):
        for wid, target, rows in (
            ("w1-stat", "ns/wide", WIDE),
            ("w1-ls", "ns", 4),
            ("w1-ls-recursive", "ns/deep", 6 + 7),
            ("w1-du", "ns/nested", 1 + 3 + 9 + 1),
            ("w1-glob", "ns/wide", WIDE),
            ("w1-glob-recursive", "ns/nested", 26),
        ):
            with self.subTest(workload=wid):
                run, samples = self.run_wl(wid, target)
                self.assertEqual(run["status"], "valid", run["invalid_reasons"])
                for s in samples:
                    self.assertEqual(s["result"]["rows"], rows)
                    self.assertEqual(s["metrics"]["entries"], rows)
                    self.assertIn("files_per_second", s["metrics"])
                    self.assertIn("depth", s["metrics"])

    def test_an_unknown_folder_is_refused_before_the_run(self):
        with self.assertRaises(ValueError):
            self.run_wl("w1-ls", "ns/nowhere")


@unittest.skipUnless(HAVE_DUCKDB, "duckdb not installed")
@unittest.skipUnless(EXTENSION, "needs the CloudFS extension: set CLOUDFS_EXTENSION or run make release")
@unittest.skipUnless(HAVE_AGENT, "needs $CLOUDFS_AGENT or Go to build agent/")
class AgentRunTest(TempDirTest):
    """L0 and L2 agree on every W1 workload, and listing requests match the agent's pages."""

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="bench-ns-")
        cls.dataset = generate_tree(cls.root)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root)

    def run_cli(self, wid, target):
        toml = write_toml(
            self.tmp,
            f"""
            [profiles.smoke]
            warmup = 1
            samples = 2
            [scenarios.ns]
            topology = "vfs-local"
            dataset = "{self.dataset}"
            [scenarios.ns.params]
            dir = "{target}"
            """,
        )
        out, err = io.StringIO(), io.StringIO()
        args = ["run", "--config", toml, "--scenario", "ns", "--profile", "smoke", "--workload", wid]
        args += ["--path", "local,cloudfs-vfs", "--results-dir", os.path.join(self.tmp, "results")]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(args)
        self.assertEqual(code, 0, err.getvalue())
        return results.load_for_aggregation(out.getvalue().strip())

    def test_both_paths_agree_on_every_workload(self):
        for wid, target in (
            ("w1-stat", "ns/nested"),
            ("w1-ls", "ns"),
            ("w1-ls", "ns/empty"),
            ("w1-ls-recursive", "ns"),
            ("w1-du", "ns"),
            ("w1-glob", "ns/nested"),
            ("w1-glob-recursive", "ns"),
        ):
            with self.subTest(workload=wid, dir=target):
                run, samples = self.run_cli(wid, target)
                self.assertEqual(run["status"], "valid", run["invalid_reasons"])
                self.assertEqual(len({json.dumps(s["result"]) for s in samples}), 1)
                for s in samples:
                    if s["path"] == "cloudfs-vfs" and s["result"]["rows"]:
                        self.assertIn("http_requests_per_row", s["metrics"])

    def test_listing_requests_match_the_agent_pages(self):
        _, samples = self.run_cli("w1-ls", "ns/wide")
        pages = math.ceil(WIDE / namespace.AGENT_PAGE_SIZE)
        for s in samples:
            if s["path"] == "cloudfs-vfs":
                self.assertEqual(s["http_metrics"]["metrics"]["endpoint_list_requests_total"], pages)
                self.assertEqual(s["result"]["rows"], WIDE)


if __name__ == "__main__":
    unittest.main()
