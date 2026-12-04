"""Tests of the W4 mutation and clean-up workloads (BENCH-008B, RFC-BENCH-001 §5 W4).

``MutationsL0Test`` runs ``w4-move``, ``w4-delete`` and ``w4-abort`` on L0
with the real ``duckdb`` package (skipped without it), and checks that the
verifier fails a sample when the move, the delete or the abort left the wrong
files behind.  ``MutationsSmokeEndToEndTest`` runs them on L0 and L2 through a
real ``cloudfs-agent`` with the built extension (skipped without them) and
checks the agent's root directly.  No assertion is about absolute time.
"""

import contextlib
import io
import os
import shutil
import tempfile
import unittest

from benchmarks import paths
from benchmarks.datasets import manifest
from benchmarks.runner import cli, execute, results, workload
from benchmarks.tests.test_baseline import _loadable_extension_with_metrics, make_dataset, path_cfg
from benchmarks.tests.test_parquet import HAVE_DUCKDB
from benchmarks.tests.test_runner import FAKE_PROVENANCE, TempDirTest, write_toml
from benchmarks.tests.test_scenarios import HAVE_AGENT
from benchmarks.workloads import mutations, upload


def snapshot(**counters):
    return {"schema_version": "1.0", "metrics": {"response_bytes_received": 0, **counters}}


class CatalogTest(unittest.TestCase):
    def test_workloads_are_registered_on_access_paths(self):
        for wid in ("w4-move", "w4-delete", "w4-abort"):
            self.assertTrue(workload.REGISTRY.get(wid).uses_access_paths, wid)

    def test_mutation_metrics(self):
        m = mutations.mutation_metrics(
            {
                "fs_move_file_total": 1,
                "fs_move_file_duration_us_total": 1500,
                "fs_remove_file_total": 4,
                "fs_remove_file_duration_us_total": 2000,
            }
        )
        self.assertEqual(m, {"moves": 1, "move_ms": 1.5, "removes": 4, "remove_ms": 2.0})

    def test_stat_and_list_requests_are_recorded(self):
        # The agent's stat and list requests of the sample (#203).
        result = workload.QueryResult(rows=1, checksum="c")
        snap = snapshot(endpoint_stat_requests_total=2, endpoint_list_requests_total=3)
        m = paths.sample_metrics(1_000_000, result, snap)
        self.assertEqual((m["stat_requests"], m["list_requests"]), (2, 3))
        self.assertNotIn("stat_requests", paths.sample_metrics(1_000_000, result, None))

    def test_abort_needs_more_than_one_chunk_of_data(self):
        for bad in (0, 8, -1, "x"):
            with self.subTest(size_mib=bad), self.assertRaises(ValueError):
                mutations.Abort().rows_for({"size_mib": bad})
        self.assertEqual(mutations.Abort().rows_for({}), 16 * 1024)


@unittest.skipUnless(HAVE_DUCKDB, "duckdb not installed")
class MutationsL0Test(TempDirTest):
    def setUp(self):
        super().setUp()
        self.dataset = os.path.join(self.tmp, "data")
        make_dataset(self.dataset)

    def run_local(self, wid, params=None, samples=2):
        cfg = path_cfg(self.dataset, path_ids=("local",), warmup=1, samples=samples, params=dict(params or {}))
        run_dir = execute.run(
            cfg, workload.REGISTRY.get(wid)(), os.path.join(self.tmp, "results"), provenance=lambda: FAKE_PROVENANCE
        )
        run, samples = results.load_for_aggregation(run_dir)
        self.assertEqual(run["status"], "valid", run.get("invalid_reasons"))
        manifest.validate(self.dataset)
        self.assertFalse(os.path.exists(os.path.join(self.dataset, upload.SCRATCH)))
        return samples

    def started(self, wl, params=None):
        cfg = path_cfg(self.dataset, path_ids=("local",), params=dict(params or {}))
        ctx = workload.Context(
            run_id="r1", config=cfg, params=dict(params or {}), workdir=self.tmp, dataset=self.dataset
        )
        ctx.temp_dir = os.path.join(self.tmp, "tmp")
        ctx.path = paths.LocalPath()
        ctx.path.open(ctx)
        self.addCleanup(ctx.path.close)
        wl.setup(ctx)
        self.addCleanup(wl.teardown, ctx)
        return wl, ctx

    def sample(self, wl, ctx, tamper=None, snap=None):
        wl.prepare_sample(ctx)
        output = wl.run_sample(ctx)
        if tamper:
            tamper(upload.Scratch(ctx))
        output = wl.complete_sample(ctx, output, snap)
        value = output.value if isinstance(output, workload.Output) else output
        return wl.verify(ctx, value), output

    # -- move ------------------------------------------------------------------

    def test_move_leaves_the_origin_content_at_the_destination(self):
        samples = self.run_local("w4-move")
        size, sha = upload.raw_digest(64)
        self.assertEqual({s["result"]["checksum"] for s in samples}, {f"{size}:{sha}"})

    def test_move_fails_when_the_origin_is_left(self):
        def keep_origin(scratch):
            with open(scratch.file("tmp_" + mutations.Move.target_name), "wb") as f:
                f.write(b"x")

        wl, ctx = self.started(mutations.Move())
        self.assertTrue(self.sample(wl, ctx)[0].passed)
        correctness, _ = self.sample(wl, ctx, tamper=keep_origin)
        self.assertFalse(correctness.passed)

    def test_move_fails_when_the_destination_differs(self):
        def corrupt(scratch):
            with open(scratch.file(mutations.Move.target_name), "r+b") as f:
                f.write(b"#")

        wl, ctx = self.started(mutations.Move())
        self.assertFalse(self.sample(wl, ctx, tamper=corrupt)[0].passed)

    def test_move_on_l2_needs_one_move(self):
        wl, ctx = self.started(mutations.Move())
        none = snapshot(fs_upload_finish_total=1, fs_upload_abort_total=0, fs_move_file_total=0)
        self.assertFalse(self.sample(wl, ctx, snap=none)[0].passed)
        one = snapshot(fs_upload_finish_total=1, fs_upload_abort_total=0, fs_move_file_total=1)
        self.assertTrue(self.sample(wl, ctx, snap=one)[0].passed)

    # -- delete ----------------------------------------------------------------

    def test_delete_leaves_no_file(self):
        samples = self.run_local("w4-delete", {"files": 8})
        self.assertEqual({s["result"]["checksum"] for s in samples}, {"files_left:0"})
        self.assertEqual({s["metrics"]["files_deleted"] for s in samples}, {8})

    def test_delete_prepares_the_files(self):
        wl, ctx = self.started(mutations.Delete(), {"files": 3})
        wl.prepare_sample(ctx)
        files = [n for n in upload.Scratch(ctx).listing() if n.endswith(".csv")]
        self.assertEqual(len(files), 3)

    def test_delete_fails_when_a_file_is_left(self):
        def leave(scratch):
            os.makedirs(scratch.file("dir/p=0"), exist_ok=True)
            with open(scratch.file("dir/p=0/left.csv"), "wb") as f:
                f.write(b"x")

        wl, ctx = self.started(mutations.Delete(), {"files": 2})
        correctness, _ = self.sample(wl, ctx, tamper=leave)
        self.assertFalse(correctness.passed)
        self.assertIn("left.csv", correctness.detail)

    def test_delete_on_l2_needs_one_remove_per_file(self):
        wl, ctx = self.started(mutations.Delete(), {"files": 2})
        self.assertFalse(self.sample(wl, ctx, snap=snapshot(fs_remove_file_total=1))[0].passed)
        self.assertTrue(self.sample(wl, ctx, snap=snapshot(fs_remove_file_total=2))[0].passed)

    # -- abort -----------------------------------------------------------------

    def test_abort_leaves_no_destination_and_no_residual(self):
        samples = self.run_local("w4-abort")
        self.assertEqual({s["result"]["checksum"] for s in samples}, {mutations.ABORT_CLEAN})
        self.assertEqual({s["metrics"]["residual_files"] for s in samples}, {0})

    def test_abort_fails_with_a_residual_file(self):
        def leftover(scratch):
            with open(scratch.file("upload.bin.part"), "wb") as f:
                f.write(b"x")

        wl, ctx = self.started(mutations.Abort())
        correctness, output = self.sample(wl, ctx, tamper=leftover)
        self.assertFalse(correctness.passed)
        self.assertEqual(output.metrics["residual_files"], 1)

    def test_abort_fails_with_a_spooled_file_on_the_client(self):
        def spool(scratch):
            os.makedirs(ctx.temp_dir, exist_ok=True)
            with open(os.path.join(ctx.temp_dir, "cloudfs_upload_1234.tmp"), "wb") as f:
                f.write(b"x")

        wl, ctx = self.started(mutations.Abort())
        correctness, output = self.sample(wl, ctx, tamper=spool)
        self.assertFalse(correctness.passed)
        self.assertEqual(output.metrics["residual_files"], 1)

    def test_abort_fails_when_the_destination_exists(self):
        def create(scratch):
            with open(scratch.file(mutations.Abort.target_name), "wb") as f:
                f.write(b"partial")

        wl, ctx = self.started(mutations.Abort())
        self.assertFalse(self.sample(wl, ctx, tamper=create)[0].passed)

    def test_abort_fails_when_the_copy_succeeds(self):
        wl, ctx = self.started(mutations.Abort())
        wl.query = lambda ctx: upload.raw_query(10)  # no error: nothing is aborted
        self.assertFalse(self.sample(wl, ctx)[0].passed)

    def test_abort_on_l2_needs_an_abort_after_a_chunk(self):
        wl, ctx = self.started(mutations.Abort())
        good = dict(fs_upload_abort_total=1, fs_upload_finish_total=0, fs_upload_chunks_total=2)
        self.assertTrue(self.sample(wl, ctx, snap=snapshot(**good))[0].passed)
        for bad in (
            {**good, "fs_upload_abort_total": 0},
            {**good, "fs_upload_finish_total": 1},
            {**good, "fs_upload_chunks_total": 0},
        ):
            with self.subTest(snapshot=bad):
                self.assertFalse(self.sample(wl, ctx, snap=snapshot(**bad))[0].passed)


@unittest.skipUnless(
    HAVE_AGENT and _loadable_extension_with_metrics(),
    "needs an agent and a build of the extension, with metrics, that this duckdb package can load",
)
class MutationsSmokeEndToEndTest(TempDirTest):
    """Move, delete and abort through a real cloudfs-agent, on L0 and L2."""

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="bench-w4m-e2e-")
        cls.dataset = os.path.join(cls.root, "data")
        make_dataset(cls.dataset)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root)

    def run_cli(self, wid, params=""):
        toml = write_toml(
            self.tmp,
            f"""
            [profiles.smoke]
            warmup = 0
            samples = 2
            [scenarios.vfs-local]
            topology = "vfs-local"
            dataset = "{self.dataset}"
            params = {{ {params} }}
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
        self.assertFalse(os.path.exists(os.path.join(self.dataset, upload.SCRATCH)))
        return [s["metrics"] for s in samples if s["path"] == "cloudfs-vfs"]

    def test_move(self):
        for m in self.run_cli("w4-move"):
            self.assertEqual(m["moves"], 1)
            self.assertGreater(m["move_ms"], 0)
            self.assertGreater(m["http_requests"], 0)
            # The destination's existence and the folder written to; the move
            # itself asks none (#203).  Was 4.
            self.assertLessEqual(m["stat_requests"], 2)

    def test_delete(self):
        for m in self.run_cli("w4-delete", "files = 16"):
            self.assertEqual(m["removes"], 16)
            self.assertEqual(m["files_deleted"], 16)
            self.assertGreater(m["remove_ms"], 0)
            # The listings answer every existence check and removal (#203).  Was 33.
            self.assertLessEqual(m["stat_requests"], 2)

    def test_abort(self):
        for m in self.run_cli("w4-abort"):
            self.assertEqual(m["upload_aborts"], 1)
            self.assertEqual(m["upload_finishes"], 0)
            self.assertGreaterEqual(m["upload_chunks"], 1)
            self.assertEqual(m["residual_files"], 0)


if __name__ == "__main__":
    unittest.main()
