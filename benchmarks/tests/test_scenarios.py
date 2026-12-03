"""Tests of the runner's topologies and environment capture (BENCH-004B).

The tests that start a real cloudfs-agent need ``$CLOUDFS_AGENT`` or Go on the
PATH (to build ``agent/``); they are skipped otherwise.
"""

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from benchmarks.datasets import files
from benchmarks.runner import cli, config, environment, execute, results, scenarios, workload
from benchmarks.tests.test_runner import FAKE_PROVENANCE, TempDirTest, run_config


def _agent_available():
    if os.environ.get("CLOUDFS_AGENT"):
        return os.path.isfile(os.environ["CLOUDFS_AGENT"])
    return shutil.which("go") is not None


HAVE_AGENT = _agent_available()


def cfg_with(**kw):
    return config.RunConfig(**{**run_config(warmup=1, samples=2).__dict__, **kw})


class Recorder(workload.Workload):
    """Records what it saw; optionally raises in run_sample."""

    id = "recorder"

    def __init__(self, raise_in_sample=False, check=None):
        self.raise_in_sample = raise_in_sample
        self.check = check
        self.events = []
        self.endpoint = None
        self.workdir = None

    def setup(self, ctx):
        self.events.append("setup")
        self.endpoint = ctx.endpoint
        self.workdir = ctx.workdir
        if self.check:
            self.check(ctx)

    def run_sample(self, ctx):
        if self.raise_in_sample:
            raise RuntimeError("workload failed")
        return None

    def verify(self, ctx, output):
        return workload.Correctness(True)

    def teardown(self, ctx):
        self.events.append("teardown")


class TopologyCapture:
    """Wraps scenarios.open_topology to keep the topology a run used."""

    def __init__(self):
        self.topologies = []
        self._real = scenarios.open_topology

    def __call__(self, cfg, workdir):
        t = self._real(cfg, workdir)
        self.topologies.append(t)
        return t


def pid_alive(proc):
    return proc.poll() is None


class ScenarioConfigTest(TempDirTest):
    def load(self, scenario_body):
        path = os.path.join(self.tmp, "c.toml")
        with open(path, "w", encoding="utf-8") as f:
            f.write("[defaults]\nscenario = \"s\"\nprofile = \"p\"\n[profiles.p]\nwarmup = 0\nsamples = 1\n")
            f.write("[scenarios.s]\n" + scenario_body)
        return config.load(path)

    def test_default_topology_is_none(self):
        self.assertEqual(self.load("threads = 1\n").topology, "none")

    def test_vfs_local_with_dataset(self):
        cfg = self.load('topology = "vfs-local"\ndataset = "/data/smoke"\nrtt_pings = 3\n')
        self.assertEqual((cfg.topology, cfg.dataset, cfg.rtt_pings), ("vfs-local", "/data/smoke", 3))

    def test_unknown_topology(self):
        with self.assertRaises(config.ConfigError) as ctx:
            self.load('topology = "s3"\n')
        self.assertEqual(ctx.exception.key, "scenarios.s.topology")

    def test_endpoint_must_be_http(self):
        with self.assertRaises(config.ConfigError) as ctx:
            self.load('topology = "vfs-remote"\nendpoint = "vfs://host:1"\n')
        self.assertEqual(ctx.exception.key, "scenarios.s.endpoint")

    def test_endpoint_only_for_remote(self):
        with self.assertRaises(config.ConfigError) as ctx:
            self.load('topology = "vfs-local"\nendpoint = "http://h:1"\n')
        self.assertEqual(ctx.exception.key, "scenarios.s.endpoint")

    def test_bundled_config_has_both_vfs_scenarios(self):
        self.assertEqual(config.load(scenario="vfs-local").topology, "vfs-local")
        self.assertEqual(config.load(scenario="vfs-remote").topology, "vfs-remote")


class EnvironmentTest(TempDirTest):
    def run_workload(self, wl, cfg):
        return execute.run(cfg, wl, self.tmp, provenance=lambda: FAKE_PROVENANCE)

    def test_environment_json_has_every_required_key(self):
        run_dir = self.run_workload(Recorder(), cfg_with())
        with open(os.path.join(run_dir, environment.ENVIRONMENT_FILE), encoding="utf-8") as f:
            env = json.load(f)
        for key in environment.REQUIRED_KEYS:
            self.assertIn(key, env)
        self.assertEqual(env["topology"], "none")
        self.assertIsNone(env["network_rtt_ms"])
        self.assertIn("network_rtt_ms", env["unavailable"])
        self.assertEqual(env["run_id"], os.path.basename(run_dir))
        self.assertIsNotNone(env["os"])
        self.assertIsNotNone(env["cpu"]["logical_cores"])
        for key, value in env.items():
            if value is None:
                self.assertTrue(
                    any(k == key or k.startswith(key + ".") for k in env["unavailable"]),
                    f"{key} is null without a reason",
                )

    def test_invalid_manifest_stops_the_run_before_warm_up(self):
        data = os.path.join(self.tmp, "data")
        files.generate(data, 1, {"id": "t", "binary": [{"path": "a.bin", "size": 10}]})
        with open(os.path.join(data, "a.bin"), "ab") as f:
            f.write(b"x")
        results_dir = os.path.join(self.tmp, "results")
        wl = Recorder()
        with self.assertRaises(scenarios.PreparationError):
            execute.run(cfg_with(dataset=data), wl, results_dir, provenance=lambda: FAKE_PROVENANCE)
        self.assertEqual(wl.events, [], "no setup, no warm-up")
        (run_id,) = os.listdir(results_dir)
        run, samples = results.load_run(os.path.join(results_dir, run_id))
        self.assertEqual(run["status"], "invalid")
        self.assertEqual(samples, [])
        self.assertIn("a.bin: size 11", run["invalid_reasons"][0])
        self.assertIn("failed its integrity check", run["invalid_reasons"][0])

    def test_valid_dataset_is_given_to_the_workload(self):
        data = os.path.join(self.tmp, "data")
        files.generate(data, 1, {"id": "t", "binary": [{"path": "a.bin", "size": 10}]})
        seen = {}
        self.run_workload(Recorder(check=lambda ctx: seen.update(dataset=ctx.dataset)), cfg_with(dataset=data))
        self.assertEqual(seen["dataset"], data)

    def test_workload_needing_the_extension_refuses_to_start_without_one(self):
        class NeedsExtension(Recorder):
            needs_extension = True

        with mock.patch.object(environment, "find_extension", return_value=None):
            with self.assertRaises(scenarios.PreparationError) as ctx:
                self.run_workload(NeedsExtension(), cfg_with())
        self.assertIn("CLOUDFS_EXTENSION", str(ctx.exception))

    def test_missing_agent_is_a_clear_error(self):
        missing = os.path.join(self.tmp, "no-such-agent")
        with mock.patch.dict(os.environ, {"CLOUDFS_AGENT": missing}):
            with self.assertRaises(scenarios.PreparationError) as ctx:
                self.run_workload(Recorder(), cfg_with(topology="vfs-local"))
        self.assertIn("CLOUDFS_AGENT does not exist", str(ctx.exception))
        (run_id,) = [d for d in os.listdir(self.tmp)]
        run, _ = results.load_run(os.path.join(self.tmp, run_id))
        self.assertTrue(run["invalid_reasons"][0].startswith("preparation failed: CLOUDFS_AGENT"))

    def test_remote_without_endpoint_or_token(self):
        env = {k: v for k, v in os.environ.items() if k not in ("CLOUDFS_VFS_ENDPOINT", "CLOUDFS_VFS_TOKEN")}
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(scenarios.PreparationError) as ctx:
                self.run_workload(Recorder(), cfg_with(topology="vfs-remote"))
            self.assertIn("CLOUDFS_VFS_ENDPOINT", str(ctx.exception))
            with mock.patch.dict(os.environ, {"CLOUDFS_VFS_ENDPOINT": "http://127.0.0.1:9"}):
                with self.assertRaises(scenarios.PreparationError) as ctx:
                    self.run_workload(Recorder(), cfg_with(topology="vfs-remote"))
            self.assertIn("CLOUDFS_VFS_TOKEN", str(ctx.exception))


@unittest.skipUnless(HAVE_AGENT, "needs $CLOUDFS_AGENT or Go to build agent/")
class AgentLifecycleTest(TempDirTest):
    @classmethod
    def setUpClass(cls):
        # Build the agent once for the class instead of once per run.
        cls.bin_dir = tempfile.mkdtemp(prefix="bench-agent-")
        cls.agent = scenarios.find_agent(cls.bin_dir)
        cls.env = mock.patch.dict(os.environ, {"CLOUDFS_AGENT": cls.agent})
        cls.env.start()

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        shutil.rmtree(cls.bin_dir)

    def run_captured(self, wl, cfg):
        capture = TopologyCapture()
        with mock.patch.object(scenarios, "open_topology", capture):
            try:
                run_dir = execute.run(cfg, wl, os.path.join(self.tmp, "results"), provenance=lambda: FAKE_PROVENANCE)
            except Exception:
                run_dir = None
        return run_dir, capture.topologies[0]

    def read_env(self, run_dir):
        with open(os.path.join(run_dir, environment.ENVIRONMENT_FILE), encoding="utf-8") as f:
            return json.load(f)

    def test_vfs_local_starts_pings_records_and_stops_the_agent(self):
        data = os.path.join(self.tmp, "data")
        files.generate(data, 1, {"id": "t", "binary": [{"path": "dir/a.bin", "size": 1234}]})

        def stat_through_agent(ctx):
            import urllib.request

            req = urllib.request.Request(
                ctx.endpoint.url + "/v1/stat?path=/dir/a.bin",
                headers={"Authorization": f"Bearer {ctx.endpoint.token}"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                ctx.state["size"] = json.loads(resp.read())["size"]

        wl = Recorder(check=stat_through_agent)
        run_dir, topo = self.run_captured(wl, cfg_with(topology="vfs-local", dataset=data, rtt_pings=5))
        self.assertIsNotNone(run_dir)
        self.assertTrue(wl.endpoint.vfs_base.startswith("vfs://127.0.0.1:"))
        self.assertFalse(pid_alive(topo.agent.proc), "agent still running after the run")
        self.assertFalse(os.path.exists(wl.workdir), "working directory left behind")

        env = self.read_env(run_dir)
        self.assertEqual(env["topology"], "vfs-local")
        self.assertTrue(env["agent_version"])
        self.assertEqual(env["network_rtt_ms"]["n"], 5)
        self.assertGreater(env["network_rtt_ms"]["median"], 0)
        self.assertEqual(env["data_dir"], os.path.abspath(data))
        self.assertEqual(env["dependencies"]["agent_binary"]["path"], self.agent)
        run, _ = results.load_run(run_dir)
        self.assertEqual(run["status"], "valid")

    def test_agent_is_stopped_and_workdir_removed_after_an_exception(self):
        wl = Recorder(raise_in_sample=True)
        run_dir, topo = self.run_captured(wl, cfg_with(topology="vfs-local"))
        self.assertIsNone(run_dir)
        self.assertEqual(wl.events, ["setup", "teardown"])
        self.assertFalse(pid_alive(topo.agent.proc))
        self.assertFalse(os.path.exists(wl.workdir))
        (run_id,) = os.listdir(os.path.join(self.tmp, "results"))
        run, _ = results.load_run(os.path.join(self.tmp, "results", run_id))
        self.assertEqual(run["status"], "invalid")

    def test_agent_that_exits_at_startup_is_reported(self):
        # An agent root that does not exist makes cloudfs-agent exit at once.
        cfg = cfg_with(topology="vfs-local", dataset=os.path.join(self.tmp, "missing"))
        with mock.patch.object(scenarios, "validate_dataset"):
            run_dir, topo = self.run_captured(Recorder(), cfg)
        self.assertIsNone(run_dir)
        self.assertFalse(pid_alive(topo.agent.proc))
        (run_id,) = os.listdir(os.path.join(self.tmp, "results"))
        run, _ = results.load_run(os.path.join(self.tmp, "results", run_id))
        self.assertIn("cloudfs-agent exited", run["invalid_reasons"][0])

    def test_remote_and_local_results_are_labelled_and_never_share_the_token(self):
        root = os.path.join(self.tmp, "remote-root")
        os.mkdir(root)
        work = os.path.join(self.tmp, "agent-work")
        os.mkdir(work)
        agent = scenarios.AgentProcess(self.agent, root, work)
        try:
            agent.wait_ready()
            env = {"CLOUDFS_VFS_ENDPOINT": agent.url, "CLOUDFS_VFS_TOKEN": agent.token}
            with mock.patch.dict(os.environ, env):
                remote_dir, _ = self.run_captured(Recorder(), cfg_with(scenario="remote", topology="vfs-remote"))
        finally:
            agent.stop()
        local_dir, topo = self.run_captured(Recorder(), cfg_with(scenario="local", topology="vfs-local"))
        self.assertIsNotNone(remote_dir)
        self.assertNotEqual(remote_dir, local_dir)
        self.assertEqual(self.read_env(remote_dir)["topology"], "vfs-remote")
        self.assertEqual(self.read_env(local_dir)["topology"], "vfs-local")
        self.assertEqual(self.read_env(remote_dir)["endpoint"]["url"], agent.url)
        self.assertEqual(results.load_run(remote_dir)[0]["scenario"], "remote")
        for run_dir, token in ((remote_dir, agent.token), (local_dir, topo.endpoint.token)):
            for name in os.listdir(run_dir):
                with open(os.path.join(run_dir, name), encoding="utf-8") as f:
                    self.assertNotIn(token, f.read(), f"token written to {name}")

    def test_cli_runs_noop_through_vfs_local(self):
        out, err = io.StringIO(), io.StringIO()
        results_dir = os.path.join(self.tmp, "results")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["run", "--scenario", "vfs-local", "--workload", "noop", "--results-dir", results_dir])
        self.assertEqual(code, 0, err.getvalue())
        run_dir = out.getvalue().strip()
        self.assertEqual(self.read_env(run_dir)["topology"], "vfs-local")


if __name__ == "__main__":
    unittest.main()
