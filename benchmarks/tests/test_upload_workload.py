"""Tests of the W4 upload workloads (BENCH-008A, RFC-BENCH-001 §5 W4).

``UploadMetricsTest`` checks the upload metrics derived from a metrics
snapshot with known values, and ``SampleHooksTest`` the untimed hooks around
an iteration.  ``UploadL0Test`` uploads on L0 with the real ``duckdb``
package (skipped without it): 1 and 16 MiB with the right SHA-256, an empty
file of size 0, an overwrite that leaves only the new content, and the cases
that must fail a sample.  ``UploadSmokeEndToEndTest`` runs them on L0 and L2
through a real ``cloudfs-agent`` with the built extension (skipped without
them).  Sizes of 128 and 512 MiB are run by hand.  No assertion is about
absolute time.
"""

import contextlib
import hashlib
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
from benchmarks.workloads import upload

MiB = 1024 * 1024


def snapshot(**counters):
    return {"schema_version": "1.0", "metrics": {"response_bytes_received": 100, **counters}}


class UploadMetricsTest(unittest.TestCase):
    def test_l2_throughput_is_bytes_sent_over_the_duration(self):
        result = workload.QueryResult(rows=1, checksum="c", written_bytes=16 * MiB)
        snap = snapshot(
            request_bytes_sent=2 * MiB,
            fs_upload_chunks_total=2,
            fs_upload_finish_total=1,
            fs_upload_finish_duration_us_total=5000,
            fs_upload_abort_total=0,
        )
        m = paths.sample_metrics(1_000_000_000, result, snap)
        self.assertEqual(m["bytes_written"], 16 * MiB)
        self.assertEqual(m["bytes_sent"], 2 * MiB)
        self.assertEqual(m["bytes_transferred"], 2 * MiB)
        self.assertEqual(m["mib_per_second"], 2.0)  # bytes sent, not the bytes received
        self.assertEqual(m["upload_chunks"], 2)
        self.assertEqual(m["upload_chunk_bytes"], 8 * MiB)  # mean size of a chunk
        self.assertEqual(m["upload_finishes"], 1)
        self.assertEqual(m["upload_finish_ms"], 5.0)
        self.assertEqual(m["upload_aborts"], 0)
        self.assertNotIn("transfer_fraction", m)

    def test_l0_throughput_is_the_bytes_written(self):
        result = workload.QueryResult(rows=1, checksum="c", written_bytes=4 * MiB)
        m = paths.sample_metrics(2_000_000_000, result, None)
        self.assertEqual(m["bytes_written"], 4 * MiB)
        self.assertEqual(m["bytes_transferred"], 4 * MiB)
        self.assertEqual(m["mib_per_second"], 2.0)
        self.assertNotIn("upload_chunks", m)

    def test_no_chunk_size_without_chunks(self):
        result = workload.QueryResult(rows=1, checksum="c", written_bytes=0)
        m = paths.sample_metrics(1_000_000, result, snapshot(request_bytes_sent=30))
        self.assertEqual(m["upload_chunks"], 0)
        self.assertNotIn("upload_chunk_bytes", m)

    def test_reads_are_unchanged(self):
        result = workload.QueryResult(rows=1, checksum="c", source_bytes=MiB)
        m = paths.sample_metrics(1_000_000_000, result, snapshot(response_bytes_received=MiB))
        self.assertEqual(m["bytes_transferred"], MiB)
        self.assertNotIn("bytes_written", m)
        self.assertNotIn("upload_chunks", m)


class FakePath:
    id = "fake"
    manifest_sha256 = "m"

    def __init__(self, events):
        self.events = events

    def begin_sample(self):
        self.events.append("begin")

    def end_sample(self):
        self.events.append("end")
        return snapshot(request_bytes_sent=10)

    def path_metrics(self):
        return {}


class HookedWorkload(workload.Workload):
    id = "hooked-test"
    uses_access_paths = True

    def __init__(self, events):
        self.events = events

    def prepare_sample(self, ctx):
        self.events.append("prepare")

    def run_sample(self, ctx):
        self.events.append("run")
        return workload.Output(workload.QueryResult(rows=1, checksum="pending", written_bytes=0), {"a": 1})

    def complete_sample(self, ctx, output, snap):
        self.events.append("complete")
        self.seen_snapshot = snap
        return workload.Output(
            workload.QueryResult(rows=1, checksum="read-back", written_bytes=10), {**output.metrics, "b": 2}
        )

    def verify(self, ctx, value):
        self.events.append("verify")
        return workload.Correctness(value.checksum == "read-back")


class SampleHooksTest(unittest.TestCase):
    def test_hooks_run_untimed_around_the_sample(self):
        events = []
        wl = HookedWorkload(events)
        ctx = workload.Context(run_id="r", config=None, params={}, workdir=".")
        duration, metrics, correctness, fields = execute._iterate(wl, ctx, FakePath(events))
        # prepare before the metrics reset, complete after the snapshot: neither is measured.
        self.assertEqual(events, ["prepare", "begin", "run", "end", "complete", "verify"])
        self.assertTrue(correctness.passed)
        self.assertEqual(fields["result"], {"rows": 1, "checksum": "read-back"})
        self.assertEqual(wl.seen_snapshot["metrics"]["request_bytes_sent"], 10)
        self.assertEqual((metrics["a"], metrics["b"], metrics["bytes_written"]), (1, 2, 10))

    def test_default_hooks_change_nothing(self):
        wl = workload.NoopWorkload()
        ctx = workload.Context(run_id="r", config=None, params={}, workdir=".")
        wl.prepare_sample(ctx)
        self.assertEqual(wl.complete_sample(ctx, "x", None), "x")


def raw_bytes(rows):
    return b"".join((hashlib.md5(str(i).encode()).hexdigest() * 32)[:1023].encode() + b"\n" for i in range(rows))


class ContentTest(unittest.TestCase):
    def test_raw_content_digest(self):
        for rows in (0, 1, 5, 1024):
            data = raw_bytes(rows)
            self.assertEqual(upload.raw_digest(rows), (len(data), hashlib.sha256(data).hexdigest()))

    def test_size_must_be_a_whole_number_of_lines(self):
        self.assertEqual(upload.Upload().rows_for({"size_mib": 16}), 16 * 1024)
        self.assertEqual(upload.Upload().rows_for({"size_mib": 0}), 0)
        self.assertEqual(upload.Upload().rows_for({}), 1024)  # 1 MiB by default
        for bad in (-1, 0.0001, "x"):
            with self.subTest(size_mib=bad), self.assertRaises(ValueError):
                upload.Upload().rows_for({"size_mib": bad})

    def test_workloads_are_registered_on_access_paths(self):
        for wid in ("w4-upload", "w4-copy-parquet"):
            self.assertTrue(workload.REGISTRY.get(wid).uses_access_paths, wid)


@unittest.skipUnless(HAVE_DUCKDB, "duckdb not installed")
class UploadL0Test(TempDirTest):
    """The workloads on L0: the file written in the dataset's scratch folder, checked and removed."""

    def setUp(self):
        super().setUp()
        self.dataset = os.path.join(self.tmp, "data")
        make_dataset(self.dataset)

    def run_local(self, wid, params, samples=2):
        cfg = path_cfg(self.dataset, path_ids=("local",), warmup=0, samples=samples, params=dict(params))
        run_dir = execute.run(
            cfg, workload.REGISTRY.get(wid)(), os.path.join(self.tmp, "results"), provenance=lambda: FAKE_PROVENANCE
        )
        return results.load_for_aggregation(run_dir)

    def assert_dataset_untouched(self):
        manifest.validate(self.dataset)
        self.assertFalse(os.path.exists(os.path.join(self.dataset, upload.SCRATCH)))

    def test_1_and_16_mib_have_the_right_sha256(self):
        for mib in (1, 16):
            with self.subTest(mib=mib):
                run, samples = self.run_local("w4-upload", {"size_mib": mib})
                self.assertEqual(run["status"], "valid", run.get("invalid_reasons"))
                size, sha = upload.raw_digest(mib * 1024)
                self.assertEqual(size, mib * MiB)
                for s in samples:
                    self.assertEqual(s["result"]["checksum"], f"{size}:{sha}")
                    self.assertEqual(s["metrics"]["bytes_written"], size)
                    self.assertEqual(s["metrics"]["bytes_transferred"], size)
                    self.assertEqual(s["metrics"]["file_bytes"], size)
                    self.assertIn("mib_per_second", s["metrics"])
                    self.assertIn("resources.client.rss_peak_bytes", s["metrics"])
                    self.assertIn("resources.temp_dir_peak_bytes", s["metrics"])
                self.assert_dataset_untouched()

    def test_empty_file_has_size_0(self):
        run, samples = self.run_local("w4-upload", {"size_mib": 0})
        self.assertEqual(run["status"], "valid", run.get("invalid_reasons"))
        empty = hashlib.sha256(b"").hexdigest()
        self.assertEqual({s["result"]["checksum"] for s in samples}, {f"0:{empty}"})
        self.assertEqual({s["metrics"]["bytes_written"] for s in samples}, {0})

    def test_overwrite_leaves_only_the_new_content(self):
        run, samples = self.run_local("w4-upload", {"size_mib": 1, "overwrite": True})
        self.assertEqual(run["status"], "valid", run.get("invalid_reasons"))
        size, sha = upload.raw_digest(1024)
        self.assertEqual({s["result"]["checksum"] for s in samples}, {f"{size}:{sha}"})

    def test_overwrite_prepares_a_larger_different_file(self):
        wl, ctx = self.started(upload.Upload(), {"size_mib": 1, "overwrite": True})
        wl.prepare_sample(ctx)
        target = wl.target(ctx)
        self.assertGreater(os.path.getsize(target), MiB)
        self.assertNotEqual(upload.sha256_file(target), upload.raw_digest(1024))
        ctx.path.close()

    def test_copy_parquet_matches_the_local_copy(self):
        run, samples = self.run_local("w4-copy-parquet", {"rows": 100000})
        self.assertEqual(run["status"], "valid", run.get("invalid_reasons"))
        self.assertEqual(len({s["result"]["checksum"] for s in samples}), 1)
        self.assertGreater(samples[0]["metrics"]["bytes_written"], 0)
        self.assert_dataset_untouched()

    # -- samples that must fail ------------------------------------------------

    def started(self, wl, params):
        cfg = path_cfg(self.dataset, path_ids=("local",), params=dict(params))
        ctx = workload.Context(
            run_id="r1", config=cfg, params=dict(params), workdir=self.tmp, dataset=self.dataset, temp_dir=self.tmp
        )
        ctx.path = paths.LocalPath()
        ctx.path.open(ctx)
        wl.setup(ctx)
        self.addCleanup(wl.teardown, ctx)
        return wl, ctx

    def sample(self, wl, ctx, tamper=None, snap=None):
        wl.prepare_sample(ctx)
        output = wl.run_sample(ctx)
        if tamper:
            tamper(wl.target(ctx))
        output = wl.complete_sample(ctx, output, snap)
        value = output.value if isinstance(output, workload.Output) else output
        return wl.verify(ctx, value)

    def test_a_good_upload_passes(self):
        wl, ctx = self.started(upload.Upload(), {"size_mib": 1})
        self.assertTrue(self.sample(wl, ctx).passed)
        ctx.path.close()

    def test_a_divergent_sha256_fails_the_sample(self):
        def flip(path):
            with open(path, "r+b") as f:
                f.seek(10)
                f.write(b"#")

        wl, ctx = self.started(upload.Upload(), {"size_mib": 1})
        correctness = self.sample(wl, ctx, tamper=flip)
        self.assertFalse(correctness.passed)
        self.assertIn("SHA-256", correctness.detail)
        ctx.path.close()

    def test_an_incomplete_upload_is_not_a_success(self):
        def truncate(path):
            with open(path, "r+b") as f:
                f.truncate(MiB // 2)

        wl, ctx = self.started(upload.Upload(), {"size_mib": 1})
        self.assertFalse(self.sample(wl, ctx, tamper=truncate).passed)
        # A missing file too.
        self.assertFalse(self.sample(wl, ctx, tamper=os.remove).passed)
        # And an upload CloudFS did not finish (or aborted), whatever is on disk.
        unfinished = snapshot(request_bytes_sent=MiB, fs_upload_finish_total=0, fs_upload_abort_total=0)
        self.assertFalse(self.sample(wl, ctx, snap=unfinished).passed)
        aborted = snapshot(request_bytes_sent=MiB, fs_upload_finish_total=1, fs_upload_abort_total=1)
        self.assertFalse(self.sample(wl, ctx, snap=aborted).passed)
        finished = snapshot(request_bytes_sent=MiB, fs_upload_finish_total=1, fs_upload_abort_total=0)
        self.assertTrue(self.sample(wl, ctx, snap=finished).passed)
        ctx.path.close()

    def test_a_leftover_file_fails_the_sample(self):
        def leftover(path):
            with open(os.path.join(os.path.dirname(path), "tmp_upload.bin"), "wb") as f:
                f.write(b"x")

        wl, ctx = self.started(upload.Upload(), {"size_mib": 1})
        correctness = self.sample(wl, ctx, tamper=leftover)
        self.assertFalse(correctness.passed)
        self.assertIn("tmp_upload.bin", correctness.detail)
        ctx.path.close()

    def test_a_remote_agent_is_refused(self):
        from benchmarks.runner import scenarios

        ctx = workload.Context(run_id="r", config=None, params={}, workdir=self.tmp, dataset=self.dataset)
        ctx.endpoint = scenarios.Endpoint("vfs-remote", "http://h:1", "t", "v")
        with self.assertRaises(ValueError):
            upload.Upload().setup(ctx)


@unittest.skipUnless(
    HAVE_AGENT and _loadable_extension_with_metrics(),
    "needs an agent and a build of the extension, with metrics, that this duckdb package can load",
)
class UploadSmokeEndToEndTest(TempDirTest):
    """Smoke through a real cloudfs-agent: 1 and 16 MiB, empty and overwrite, on L0 and L2."""

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="bench-w4-e2e-")
        cls.dataset = os.path.join(cls.root, "data")
        make_dataset(cls.dataset)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root)

    def run_cli(self, wid, params):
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
        return results.load_for_aggregation(out.getvalue().strip())

    def l2(self, samples):
        return [s["metrics"] for s in samples if s["path"] == "cloudfs-vfs"]

    def test_1_and_16_mib(self):
        for mib, chunks in ((1, 1), (16, 2)):  # 8 MiB chunks; the agent takes the last with the finish
            with self.subTest(mib=mib):
                run, samples = self.run_cli("w4-upload", f"size_mib = {mib}")
                self.assertEqual(run["status"], "valid", run.get("invalid_reasons"))
                size, sha = upload.raw_digest(mib * 1024)
                self.assertEqual({s["result"]["checksum"] for s in samples}, {f"{size}:{sha}"})
                for m in self.l2(samples):
                    self.assertEqual(m["bytes_written"], size)
                    self.assertGreaterEqual(m["bytes_sent"], size)
                    self.assertEqual(m["upload_chunks"], chunks)
                    self.assertEqual(m["upload_chunk_bytes"], size / chunks)
                    self.assertEqual(m["upload_finishes"], 1)
                    self.assertGreater(m["upload_finish_ms"], 0)
                    self.assertEqual(m["upload_aborts"], 0)
                    expected = m["bytes_sent"] / MiB / (m["duration_ms"] / 1000)
                    self.assertAlmostEqual(m["mib_per_second"], expected, delta=expected * 1e-9)
                    for key in ("resources.client.rss_peak_bytes", "resources.agent.rss_peak_bytes"):
                        self.assertIn(key, m)
                    self.assertIn("resources.temp_dir_peak_bytes", m)
        manifest.validate(self.dataset)
        self.assertFalse(os.path.exists(os.path.join(self.dataset, upload.SCRATCH)))

    def test_empty_and_overwrite(self):
        run, samples = self.run_cli("w4-upload", "size_mib = 0")
        self.assertEqual(run["status"], "valid", run.get("invalid_reasons"))
        self.assertEqual({s["metrics"]["bytes_written"] for s in samples}, {0})
        run, samples = self.run_cli("w4-upload", "size_mib = 1, overwrite = true")
        self.assertEqual(run["status"], "valid", run.get("invalid_reasons"))
        self.assertEqual(len({s["result"]["checksum"] for s in samples}), 1)

    def test_copy_parquet(self):
        run, samples = self.run_cli("w4-copy-parquet", "rows = 200000")
        self.assertEqual(run["status"], "valid", run.get("invalid_reasons"))
        self.assertEqual(len({s["result"]["checksum"] for s in samples}), 1)


if __name__ == "__main__":
    unittest.main()
