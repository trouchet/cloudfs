"""Tests of the resource sampler (BENCH-004C).  Processes are real children; Linux only where /proc is needed."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

from benchmarks.runner import execute, resources, results
from benchmarks.tests.test_runner import FAKE_PROVENANCE, TempDirTest
from benchmarks.tests.test_scenarios import HAVE_AGENT, Recorder, cfg_with

HAVE_PROC = os.path.isdir("/proc/self/fd")
MiB = 1024 * 1024


def child(code):
    """Start a Python child that runs code, prints 'ready' and waits for stdin to close."""
    script = textwrap.dedent(code) + "\nimport sys\nprint('ready', flush=True)\nsys.stdin.read()\n"
    proc = subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "ready"
    return proc


def finish(proc):
    proc.stdin.close()
    proc.wait(timeout=10)
    proc.stdout.close()


def window(sampler, seconds=0.2):
    sampler.begin()
    time.sleep(seconds)
    return sampler.end()


@unittest.skipUnless(HAVE_PROC, "needs /proc")
class ProcReadingTest(unittest.TestCase):
    def watch(self, proc, **kw):
        sampler = resources.Sampler({"child": proc.pid}, interval=0.02, **kw).start()
        self.addCleanup(sampler.stop)
        return sampler

    def test_rss_peak_of_a_process_that_allocates_64_mib(self):
        proc = child("b = bytearray(64 * 1024 * 1024)\nfor i in range(0, len(b), 4096): b[i] = 1")
        self.addCleanup(finish, proc)
        m = window(self.watch(proc))
        self.assertGreaterEqual(m["resources.child.rss_peak_bytes"], 64 * MiB)
        self.assertGreaterEqual(m["resources.child.rss_hwm_bytes"], 64 * MiB)

    def test_open_descriptors_of_a_process_that_opens_k_files(self):
        k = 40
        proc = child(f"import tempfile\nfs = [tempfile.TemporaryFile() for _ in range({k})]")
        self.addCleanup(finish, proc)
        m = window(self.watch(proc))
        self.assertGreaterEqual(m["resources.child.open_fds_peak"], k)

    def test_tcp_connections_of_the_process(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen()
        self.addCleanup(server.close)
        port = server.getsockname()[1]
        proc = child(f"import socket\nc = [socket.create_connection(('127.0.0.1', {port})) for _ in range(3)]")
        self.addCleanup(finish, proc)
        m = window(self.watch(proc))
        self.assertEqual(m["resources.child.tcp_connections_peak"], 3)

    def test_cpu_and_io_counters_cover_only_the_window(self):
        proc = child("x = sum(range(3_000_000))")  # CPU spent before the window
        self.addCleanup(finish, proc)
        m = window(self.watch(proc), 0.1)
        self.assertLess(m["resources.child.cpu_user_s"], 0.05)
        for key in ("cpu_user_s", "cpu_system_s", "io_read_bytes", "io_write_bytes"):
            self.assertGreaterEqual(m[f"resources.child.{key}"], 0)

    def test_temp_directory_peak(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp))
        sampler = resources.Sampler({}, temp_dir=tmp, interval=0.01).start()
        self.addCleanup(sampler.stop)
        sampler.begin()
        with open(os.path.join(tmp, "spill"), "wb") as f:
            f.write(b"\0" * (3 * MiB))
        time.sleep(0.1)
        os.remove(os.path.join(tmp, "spill"))  # gone before the window ends: only the peak remembers it
        m = sampler.end()
        self.assertGreaterEqual(m["resources.temp_dir_peak_bytes"], 3 * MiB)

    def test_a_process_that_exits_is_reported_not_raised(self):
        proc = child("")
        finish(proc)
        sampler = self.watch(proc)
        m = window(sampler, 0.05)
        self.assertNotIn("resources.child.rss_peak_bytes", m)
        self.assertIn("not running", sampler.stats()["unavailable"]["child.rss"])


class NoProcTest(unittest.TestCase):
    def test_platform_without_proc_gives_null_with_a_reason(self):
        values, unavailable = resources.read_process(os.getpid(), proc_root="/nonexistent-proc")
        self.assertTrue(all(v is None for v in values.values()))
        self.assertIn("no /nonexistent-proc", unavailable["rss"])

    def test_sampler_without_proc_does_not_fail(self):
        sampler = resources.Sampler({"client": os.getpid()}, proc_root="/nonexistent-proc", interval=0.01).start()
        self.addCleanup(sampler.stop)
        m = window(sampler, 0.03)
        self.assertEqual(m, {})
        self.assertIn("client.rss", sampler.stats()["unavailable"])

    def test_process_without_pid_has_a_reason(self):
        sampler = resources.Sampler({"agent": None}, reasons={"agent": "the agent runs on another host"})
        self.assertEqual(sampler.stats()["unavailable"]["agent"], "the agent runs on another host")


class RunnerIntegrationTest(TempDirTest):
    def run_one(self, wl, cfg):
        return execute.run(cfg, wl, self.tmp, provenance=lambda: FAKE_PROVENANCE)

    def read_resources(self, run_dir):
        with open(os.path.join(run_dir, execute.RESOURCES_FILE), encoding="utf-8") as f:
            return json.load(f)

    @unittest.skipUnless(HAVE_PROC, "needs /proc")
    def test_every_sample_has_client_metrics_and_no_agent_without_one(self):
        run_dir = self.run_one(Recorder(), cfg_with())
        run, samples = results.load_run(run_dir)
        self.assertEqual(run["status"], "valid")
        for s in samples:
            self.assertGreater(s["metrics"]["resources.client.rss_peak_bytes"], 0)
            self.assertIn("resources.temp_dir_peak_bytes", s["metrics"])
            self.assertFalse(any(k.startswith("resources.agent.") for k in s["metrics"]))
        doc = self.read_resources(run_dir)
        self.assertEqual(doc["sampler"]["unavailable"]["agent"], "topology 'none' has no agent")
        self.assertGreater(doc["sampler"]["readings"], 0)
        self.assertIsNotNone(doc["sampler"]["mean_reading_us"])

    def test_workload_metrics_cannot_use_the_reserved_prefix(self):
        class Squatter(Recorder):
            def run_sample(self, ctx):
                from benchmarks.runner.workload import Output

                return Output(None, {"resources.client.rss_peak_bytes": 1})

        with self.assertRaises(TypeError):
            self.run_one(Squatter(), cfg_with())

    def test_workload_gets_a_temp_dir(self):
        seen = {}
        self.run_one(
            Recorder(check=lambda ctx: seen.update(tmp=ctx.temp_dir, exists=os.path.isdir(ctx.temp_dir))), cfg_with()
        )
        self.assertTrue(seen["exists"])

    @unittest.skipUnless(HAVE_PROC and HAVE_AGENT, "needs /proc and an agent")
    def test_vfs_local_samples_the_agent_separately_and_records_its_exit_status(self):
        import shutil

        from benchmarks.runner import scenarios

        bin_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, bin_dir)
        agent = scenarios.find_agent(bin_dir)

        class Pinger(Recorder):
            def run_sample(self, ctx):
                scenarios.ping(ctx.endpoint.url, ctx.endpoint.token)

        with mock.patch.dict(os.environ, {"CLOUDFS_AGENT": agent}):
            run_dir = self.run_one(Pinger(), cfg_with(topology="vfs-local", rtt_pings=1))
        _, samples = results.load_run(run_dir)
        for s in samples:
            m = s["metrics"]
            self.assertGreater(m["resources.agent.rss_peak_bytes"], 0)
            self.assertGreater(m["resources.client.rss_peak_bytes"], 0)
            self.assertNotEqual(m["resources.agent.rss_peak_bytes"], m["resources.client.rss_peak_bytes"])
            self.assertIn("resources.agent.open_fds_peak", m)
        doc = self.read_resources(run_dir)
        self.assertIsNotNone(doc["agent_exit_status"])
        self.assertNotIn("agent", doc["sampler"]["unavailable"])


if __name__ == "__main__":
    unittest.main()
