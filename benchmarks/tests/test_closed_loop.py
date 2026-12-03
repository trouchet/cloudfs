"""Tests of the W5 closed-loop load generator (BENCH-009A).

The workloads here are fakes defined at module level, because the workers are
separate processes (``spawn``) that import them by name.  Every run is bounded
by the generator's own timeouts, so no test can hang; timing is only ever
compared with other timing of the same run, never with an absolute limit.
"""

import contextlib
import io
import json
import os
import time
import unittest
from unittest import mock

from benchmarks.datasets import files, manifest
from benchmarks.load import closed_loop, settings
from benchmarks.report import aggregate
from benchmarks.runner import cli, config, results, scenarios, schema, workload
from benchmarks.tests.test_parquet import HAVE_DUCKDB
from benchmarks.tests.test_runner import FAKE_PROVENANCE, TempDirTest, run_config, write_toml
from benchmarks.tests.test_scenarios import HAVE_AGENT

# ---------------------------------------------------------------------------
# Fake workloads (module level: the worker processes import them)
# ---------------------------------------------------------------------------


class SleepOp(workload.Workload):
    """Sleeps ``params.sleep_ms`` and returns its worker, which ``verify`` checks."""

    id = "test-sleep"

    def run_sample(self, ctx):
        time.sleep(ctx.params.get("sleep_ms", 2) / 1000)
        return workload.Output(ctx.worker, {"slept_ms": ctx.params.get("sleep_ms", 2)})

    def verify(self, ctx, output):
        return workload.Correctness(output == ctx.worker, f"worker {output} is not {ctx.worker}")


class FailingOp(SleepOp):
    """Raises on every ``params.fail_every``-th operation of each worker (1-based)."""

    id = "test-failing"

    def setup(self, ctx):
        ctx.state["n"] = 0

    def run_sample(self, ctx):
        ctx.state["n"] += 1
        if ctx.state["n"] % ctx.params["fail_every"] == 0:
            raise ConnectionError(f"injected failure {ctx.state['n']}")
        return super().run_sample(ctx)


class WrongResultOp(SleepOp):
    """Returns a wrong result: every operation fails its integrity check."""

    id = "test-wrong"

    def run_sample(self, ctx):
        return -1


class HangingOp(SleepOp):
    """Never returns in time: the level timeout must stop it."""

    id = "test-hanging"

    def run_sample(self, ctx):
        time.sleep(3600)


class BrokenSetup(SleepOp):
    id = "test-broken-setup"

    def setup(self, ctx):
        raise RuntimeError("setup exploded")


class PerWorkerParam(SleepOp):
    """Returns its ``params.dir``, to check the per-worker parameters."""

    id = "test-per-worker"

    def run_sample(self, ctx):
        return workload.Output(ctx.params.get("dir"))

    def verify(self, ctx, output):
        return workload.Correctness(True)


class _Agent:
    def __init__(self, pid):
        self.proc = type("Proc", (), {"pid": pid})()


class FakeAgentTopology:
    """Topology 'vfs-local' whose 'agent' is the test process itself (to trip the memory guardrail)."""

    name = "vfs-local"
    agent_binary = None
    rtt = None
    exit_status = None
    fault_proxy = None

    def __init__(self, *args):
        self.agent = _Agent(os.getpid())
        self.endpoint = None

    def start(self):
        self.endpoint = scenarios.Endpoint("vfs-local", "http://127.0.0.1:1", "secret-token", "test-agent")
        return self.endpoint

    def stop(self):
        pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def load_cfg(workers=(1, 2), ops=None, duration=None, guardrails=None, params=None, warmup=0, **load_kw):
    table = dict(load_kw)
    if workers is not None:
        table["workers"] = list(workers)
    if ops is not None:
        table["ops_per_worker"] = ops
    if duration is not None:
        table["duration_s"] = duration
    if guardrails:
        table["guardrails"] = guardrails
    table.setdefault("timeout_s", 60)
    table.setdefault("stop_grace_s", 2)
    table.setdefault("guard_interval_ms", 20)
    base = dict(run_config(warmup=warmup, samples=1).__dict__)
    base["params"] = dict(params or {})
    base["load"] = settings.parse(table, "scenarios.single.load")
    return config.RunConfig(**base)


class LoadRunTest(TempDirTest):
    def run_load(self, wl, cfg, topology=None):
        patch = mock.patch.object(scenarios, "open_topology", topology or (lambda cfg, workdir: scenarios.NoTopology()))
        with patch:
            try:
                return closed_loop.run(cfg, wl, self.tmp, provenance=lambda: FAKE_PROVENANCE)
            except Exception:
                (name,) = [n for n in os.listdir(self.tmp) if not n.startswith("bench-")]
                return os.path.join(self.tmp, name)

    def ops_of(self, run_dir):
        return results.load_ops(run_dir)

    def levels(self, run_dir):
        _, samples = results.load_run(run_dir)
        return samples


# ---------------------------------------------------------------------------
# Configuration: 1, 2, 4, 8 and 16 workers, guardrails, limits
# ---------------------------------------------------------------------------


class SettingsTest(TempDirTest):
    TOML = """
    [defaults]
    scenario = "w5"
    profile = "tiny"

    [profiles.tiny]
    warmup = 0
    samples = 1

    [scenarios.w5]
    topology = "none"

    [scenarios.w5.load]
    workers = [1, 2, 4, 8, 16]
    duration_s = 5

    [scenarios.w5.load.guardrails]
    max_error_rate = 0.05
    max_p95_ms = 2000
    max_agent_rss_mib = 512
    max_worker_rss_mib = 1024
    """

    def load(self, text):
        return config.load(write_toml(self.tmp, text))

    def assertConfigError(self, text, key):
        with self.assertRaises(config.ConfigError) as ctx:
            self.load(text)
        self.assertEqual(ctx.exception.key, key)
        return ctx.exception

    def test_one_to_sixteen_workers_are_configurable(self):
        cfg = self.load(self.TOML)
        self.assertEqual(cfg.load.workers, (1, 2, 4, 8, 16))
        self.assertEqual(cfg.load.mode, "closed")
        self.assertEqual(cfg.load.duration_s, 5)
        g = cfg.load.guardrails
        self.assertEqual(
            (g.max_error_rate, g.max_p95_ms, g.max_agent_rss_mib, g.max_worker_rss_mib), (0.05, 2000, 512, 1024)
        )

    def test_a_scenario_without_load_has_none(self):
        cfg = config.load(write_toml(self.tmp, "[profiles.p]\nwarmup = 0\nsamples = 1\n[scenarios.s]\n"), "s", "p")
        self.assertIsNone(cfg.load)

    def test_workers_above_max_workers_are_refused(self):
        self.assertConfigError(self.TOML.replace("[1, 2, 4, 8, 16]", "[1, 32]"), "scenarios.w5.load.workers")

    def test_max_workers_has_a_hard_ceiling(self):
        text = self.TOML.replace("duration_s = 5", f"duration_s = 5\nmax_workers = {settings.HARD_MAX_WORKERS + 1}")
        self.assertConfigError(text, "scenarios.w5.load.max_workers")

    def test_workers_must_be_ascending_positive_integers(self):
        for bad in ("[]", "[0]", "[2, 1]", "[1, 1]", '["1"]', "[true]"):
            with self.subTest(bad=bad):
                self.assertConfigError(self.TOML.replace("[1, 2, 4, 8, 16]", bad), "scenarios.w5.load.workers")

    def test_unknown_load_and_guardrail_keys(self):
        self.assertConfigError(
            self.TOML.replace("duration_s = 5", "duration_s = 5\nwokers = 1"), "scenarios.w5.load.wokers"
        )
        self.assertConfigError(
            self.TOML.replace("max_p95_ms = 2000", "max_p95_ms = 2000\nmax_p99 = 1"),
            "scenarios.w5.load.guardrails.max_p99",
        )

    def test_guardrail_values_are_checked(self):
        self.assertConfigError(
            self.TOML.replace("max_error_rate = 0.05", "max_error_rate = 1.5"),
            "scenarios.w5.load.guardrails.max_error_rate",
        )
        self.assertConfigError(
            self.TOML.replace("max_p95_ms = 2000", "max_p95_ms = -1"), "scenarios.w5.load.guardrails.max_p95_ms"
        )

    def test_timeouts_have_defaults_and_bounds(self):
        cfg = self.load(self.TOML)
        self.assertGreater(cfg.load.timeout_s, cfg.load.duration_s)
        self.assertGreater(cfg.load.start_timeout_s, 0)
        self.assertConfigError(
            self.TOML.replace("duration_s = 5", "duration_s = 5\ntimeout_s = 1"), "scenarios.w5.load.timeout_s"
        )

    def test_without_duration_or_count_the_default_duration_applies(self):
        cfg = self.load(self.TOML.replace("duration_s = 5", ""))
        self.assertEqual(cfg.load.duration_s, settings.DEFAULT_DURATION_S)
        self.assertIsNone(cfg.load.ops_per_worker)

    def test_concurrency_key_still_refuses_above_one_and_points_to_load(self):
        e = self.assertConfigError(
            self.TOML.replace('topology = "none"', "concurrency = 4"), "scenarios.w5.concurrency"
        )
        self.assertIn("load", str(e))

    def test_cli_workers_option_overrides_the_levels(self):
        path = write_toml(self.tmp, self.TOML)
        seen = {}

        def fake_run(cfg, wl, results_dir, **kw):
            seen["cfg"] = cfg
            raise KeyboardInterrupt

        with mock.patch.object(closed_loop, "run", fake_run), contextlib.redirect_stderr(io.StringIO()):
            cli.main(["run", "--config", path, "--workload", "noop", "--workers", "1,4", "--duration", "0.5"])
        self.assertEqual(seen["cfg"].load.workers, (1, 4))
        self.assertEqual(seen["cfg"].load.duration_s, 0.5)

    def test_cli_workers_above_the_maximum_is_a_usage_error(self):
        path = write_toml(self.tmp, self.TOML)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            status = cli.main(["run", "--config", path, "--workload", "noop", "--workers", "1,99"])
        self.assertEqual(status, 2)
        self.assertIn("workers", err.getvalue())


# ---------------------------------------------------------------------------
# The closed loop with fake workloads
# ---------------------------------------------------------------------------


class ClosedLoopTest(LoadRunTest):
    def test_n_workers_produce_n_times_the_operations(self):
        run_dir = self.run_load(SleepOp(), load_cfg(workers=(1, 2, 4), ops=6))
        run, samples = results.load_for_aggregation(run_dir)
        self.assertEqual(run["status"], "valid", run["invalid_reasons"])
        self.assertEqual([s["load"]["workers"] for s in samples], [1, 2, 4])
        self.assertEqual([s["load"]["ops"] for s in samples], [6, 12, 24])
        self.assertEqual([s["load"]["worker_ops"] for s in samples], [[6], [6, 6], [6, 6, 6, 6]])
        ops = self.ops_of(run_dir)
        self.assertEqual(len(ops), 42)
        for level, sample in enumerate(samples):
            mine = [o for o in ops if o["sample"] == sample["index"]]
            self.assertEqual(sorted({o["worker"] for o in mine}), list(range(sample["load"]["workers"])))
            for w in range(sample["load"]["workers"]):
                self.assertEqual(sorted(o["seq"] for o in mine if o["worker"] == w), list(range(6)))
        self.assertEqual(run["concurrency"], 4)
        self.assertEqual(run["samples_planned"], 3)

    def test_duration_mode_throughput_grows_with_workers(self):
        # Relative only: 4 sleeping workers complete more operations than one in the same time.
        run_dir = self.run_load(SleepOp(), load_cfg(workers=(1, 4), duration=0.6, params={"sleep_ms": 20}))
        _, samples = results.load_for_aggregation(run_dir)
        one, four = samples
        self.assertEqual([s["load"]["ended_by"] for s in samples], ["duration", "duration"])
        self.assertGreater(four["load"]["ops"], 2 * one["load"]["ops"])
        self.assertGreater(four["metrics"]["ops_per_second"], 2 * one["metrics"]["ops_per_second"])

    def test_warmup_operations_are_not_recorded(self):
        run_dir = self.run_load(SleepOp(), load_cfg(workers=(2,), ops=3, warmup=2))
        self.assertEqual(len(self.ops_of(run_dir)), 6)

    def test_failure_rate_is_recorded_per_level(self):
        run_dir = self.run_load(FailingOp(), load_cfg(workers=(1, 2), ops=8, params={"fail_every": 4}))
        run, samples = results.load_for_aggregation(run_dir)
        self.assertEqual(run["status"], "valid", run["invalid_reasons"])
        for s in samples:
            self.assertEqual(s["load"]["ops_failed"], 2 * s["load"]["workers"])
            self.assertEqual(s["metrics"]["error_rate"], 0.25)
        errors = [o for o in self.ops_of(run_dir) if o["outcome"] == "error"]
        self.assertEqual(len(errors), 6)
        self.assertIn("ConnectionError: injected failure", errors[0]["detail"])
        summary = aggregate.summarize(run_dir)
        self.assertEqual([lv["error_rate"] for lv in summary["load"]["levels"]], [0.25, 0.25])

    def test_a_wrong_result_invalidates_the_run(self):
        run_dir = self.run_load(WrongResultOp(), load_cfg(workers=(1,), ops=2))
        run, samples = results.load_run(run_dir)
        self.assertEqual(run["status"], "invalid")
        self.assertTrue(any("failed its integrity check" in r for r in run["invalid_reasons"]))
        self.assertFalse(samples[0]["correctness"]["passed"])
        self.assertEqual(aggregate.summarize(run_dir)["classification"], "invalid")

    def test_resources_are_separated_per_process(self):
        run_dir = self.run_load(SleepOp(), load_cfg(workers=(2,), ops=5, params={"sleep_ms": 30}))
        _, (sample,) = results.load_for_aggregation(run_dir)
        m = sample["metrics"]
        for proc in ("runner", "worker-0", "worker-1"):
            self.assertIn(f"resources.{proc}.rss_peak_bytes", m)
            self.assertIn(f"resources.{proc}.cpu_user_s", m)
        self.assertIn("resources.workers.rss_peak_bytes", m)
        pids = sample["load"]["worker_pids"]
        self.assertEqual(len(set(pids)), 2)
        self.assertNotIn(os.getpid(), pids)
        with open(os.path.join(run_dir, "resources.json"), encoding="utf-8") as f:
            res = json.load(f)
        self.assertEqual(res["levels"][0]["sampler"]["processes"]["worker-1"], pids[1])

    def test_percentiles_are_omitted_below_the_minimum_samples(self):
        run_dir = self.run_load(SleepOp(), load_cfg(workers=(1, 4), ops=10))
        _, samples = results.load_for_aggregation(run_dir)
        small, big = samples  # 10 and 40 operations
        self.assertIn("latency_ms_p50", small["metrics"])
        self.assertNotIn("latency_ms_p95", small["metrics"])
        self.assertIn("latency_ms_p95", big["metrics"])
        self.assertNotIn("latency_ms_p99", big["metrics"])
        levels = aggregate.summarize(run_dir)["load"]["levels"]
        self.assertIsNone(levels[0]["latency_ms"]["p95"])
        self.assertIn("p95", levels[0]["latency_ms"]["omitted"])
        self.assertIsNotNone(levels[1]["latency_ms"]["p95"])

    def test_per_worker_params_are_cycled(self):
        cfg = load_cfg(workers=(3,), ops=1, worker_params=[{"dir": "a"}, {"dir": "b"}])
        run_dir = self.run_load(PerWorkerParam(), cfg)
        run, _ = results.load_for_aggregation(run_dir)
        self.assertEqual(run["status"], "valid")

    def test_offsets_are_relative_to_the_window_and_inside_it(self):
        run_dir = self.run_load(SleepOp(), load_cfg(workers=(2,), ops=4))
        _, (sample,) = results.load_for_aggregation(run_dir)
        ops = self.ops_of(run_dir)
        self.assertTrue(all(o["offset_ns"] >= 0 for o in ops))
        self.assertLessEqual(max(o["offset_ns"] + o["duration_ns"] for o in ops), sample["load"]["window_ns"])
        self.assertTrue(all(o["latency_ns"] == o["duration_ns"] and o["scheduled_offset_ns"] is None for o in ops))

    def test_results_validate_against_the_schemas(self):
        run_dir = self.run_load(FailingOp(), load_cfg(workers=(1, 2), ops=4, params={"fail_every": 3}))
        run, samples = results.load_run(run_dir)
        self.assertEqual(run["schema_version"], "1.2")
        self.assertEqual(schema.result_errors(run, "run"), [])
        for s in samples:
            self.assertEqual(schema.result_errors(s, "sample"), [])
        for op in self.ops_of(run_dir):
            self.assertEqual(schema.result_errors(op, "op"), [])
        summary = aggregate.summarize(run_dir)
        self.assertEqual(schema.errors(summary, aggregate.load_summary_schema()), [])
        if schema.HAVE_JSONSCHEMA:
            import jsonschema

            jsonschema.validate(summary, aggregate.load_summary_schema())
            root = schema.load_result_schema("1.2")
            jsonschema.validate(run, {**root, "$ref": "#/$defs/run"})

    def test_a_run_without_load_records_load_null(self):
        from benchmarks.runner import execute

        run_dir = execute.run(
            run_config(warmup=0, samples=1), workload.NoopWorkload(), self.tmp, provenance=lambda: FAKE_PROVENANCE
        )
        run, _ = results.load_for_aggregation(run_dir)
        self.assertIsNone(run["load"])
        self.assertIsNone(aggregate.summarize(run_dir)["load"])

    def test_the_runner_dispatches_load_scenarios_to_the_closed_loop(self):
        from benchmarks.runner import execute

        with mock.patch.object(closed_loop, "run", return_value="dir") as run:
            self.assertEqual(execute.run(load_cfg(), SleepOp(), self.tmp), "dir")
        run.assert_called_once()


# ---------------------------------------------------------------------------
# Guardrails and timeouts
# ---------------------------------------------------------------------------


class GuardrailCheckTest(unittest.TestCase):
    def g(self, **kw):
        return settings.Guardrails(**kw)

    def test_error_rate(self):
        reason = closed_loop.check_guardrails(self.g(max_error_rate=0.1, min_ops=10), [1e6] * 10, errors=2)
        self.assertIn("error rate 0.2", reason)
        self.assertIn("max_error_rate 0.1", reason)
        self.assertIsNone(closed_loop.check_guardrails(self.g(max_error_rate=0.1, min_ops=10), [1e6] * 9, errors=9))

    def test_p95_needs_the_minimum_samples(self):
        g = self.g(max_p95_ms=1)
        self.assertIsNone(closed_loop.check_guardrails(g, [5e6] * 29, errors=0))
        self.assertIn("p95 latency 5.0 ms > max_p95_ms 1", closed_loop.check_guardrails(g, [5e6] * 30, errors=0))

    def test_memory(self):
        g = self.g(max_agent_rss_mib=1, max_worker_rss_mib=2)
        self.assertIn("agent RSS", closed_loop.check_guardrails(g, [], 0, agent_rss=2 * 2**20))
        self.assertIn("worker RSS", closed_loop.check_guardrails(g, [], 0, worker_rss=3 * 2**20))
        self.assertIsNone(closed_loop.check_guardrails(g, [], 0, agent_rss=2**20, worker_rss=2 * 2**20))

    def test_no_guardrail_never_trips(self):
        self.assertIsNone(closed_loop.check_guardrails(self.g(), [1e12] * 1000, 1000, 2**40, 2**40))


class GuardrailRunTest(LoadRunTest):
    def assertBlocked(self, run_dir, *words, levels_run):
        run, samples = results.load_run(run_dir)
        self.assertEqual(run["status"], "invalid")
        blocked = [r for r in run["invalid_reasons"] if r.startswith("blocked:")]
        self.assertEqual(len(blocked), 1, run["invalid_reasons"])
        for word in words:
            self.assertIn(word, blocked[0])
        self.assertEqual(run["load"]["stopped"], blocked[0])
        self.assertEqual(len(samples), levels_run)
        self.assertEqual(samples[-1]["load"]["stop_reason"], blocked[0])
        summary = aggregate.summarize(run_dir)
        self.assertEqual(summary["classification"], "blocked")
        self.assertEqual(len(summary["load"]["levels"]), levels_run)
        self.assertEqual(summary["load"]["stopped"], blocked[0])
        return blocked[0]

    def test_error_rate_guardrail_stops_the_load_and_records_why(self):
        cfg = load_cfg(
            workers=(1, 2, 4),
            ops=20,
            params={"fail_every": 2},
            guardrails={"max_error_rate": 0.2, "min_ops": 4},
        )
        run_dir = self.run_load(FailingOp(), cfg)
        self.assertBlocked(run_dir, "level 0 (1 workers)", "error rate", "max_error_rate 0.2", levels_run=1)

    def test_p95_guardrail(self):
        cfg = load_cfg(workers=(2, 4), ops=20, params={"sleep_ms": 5}, guardrails={"max_p95_ms": 1})
        self.assertBlocked(self.run_load(SleepOp(), cfg), "p95 latency", "max_p95_ms 1", levels_run=1)

    def test_agent_memory_guardrail(self):
        cfg = load_cfg(workers=(1, 2), ops=50, params={"sleep_ms": 5}, guardrails={"max_agent_rss_mib": 1})
        run_dir = self.run_load(SleepOp(), cfg, topology=lambda cfg, workdir: FakeAgentTopology())
        self.assertBlocked(run_dir, "agent RSS", "max_agent_rss_mib 1", levels_run=1)

    def test_worker_memory_guardrail(self):
        cfg = load_cfg(workers=(1, 2), ops=50, params={"sleep_ms": 5}, guardrails={"max_worker_rss_mib": 1})
        self.assertBlocked(self.run_load(SleepOp(), cfg), "worker RSS", levels_run=1)

    def test_a_hanging_operation_is_stopped_by_the_level_timeout(self):
        cfg = load_cfg(workers=(2, 4), duration=0.2, timeout_s=1, stop_grace_s=0.5)
        started = time.monotonic()
        run_dir = self.run_load(HangingOp(), cfg)
        self.assertLess(time.monotonic() - started, 60)  # it ended; the bound only catches a hang
        reason = self.assertBlocked(run_dir, "timeout_s 1", levels_run=1)
        self.assertIn("level 0 (2 workers)", reason)
        _, (sample,) = results.load_run(run_dir)
        self.assertEqual(sample["load"]["ended_by"], "timeout")
        for pid in sample["load"]["worker_pids"]:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_a_worker_that_cannot_start_fails_the_run_without_hanging(self):
        run_dir = self.run_load(BrokenSetup(), load_cfg(workers=(2,), ops=1))
        run, samples = results.load_run(run_dir)
        self.assertEqual(run["status"], "invalid")
        self.assertTrue(any("setup exploded" in r for r in run["invalid_reasons"]), run["invalid_reasons"])
        self.assertEqual(samples, [])
        self.assertEqual(aggregate.summarize(run_dir)["classification"], "failed")


# ---------------------------------------------------------------------------
# What the summary says (and never says)
# ---------------------------------------------------------------------------


class SummaryTest(LoadRunTest):
    def test_summary_has_throughput_latency_and_marginal_gain_per_level(self):
        run_dir = self.run_load(SleepOp(), load_cfg(workers=(1, 2, 4), ops=8, params={"sleep_ms": 10}))
        summary = aggregate.summarize(run_dir)
        self.assertEqual(summary["classification"], "valid")
        self.assertIsNone(summary["duration_ns"])  # levels are never mixed into one statistic
        load = summary["load"]
        self.assertEqual(load["mode"], "closed")
        self.assertEqual([lv["workers"] for lv in load["levels"]], [1, 2, 4])
        first, second, _ = load["levels"]
        self.assertIsNone(first["marginal_ops_per_s_per_worker"])
        self.assertEqual(first["speedup"], 1.0)
        self.assertAlmostEqual(second["speedup"], second["ops_per_s"] / first["ops_per_s"])
        self.assertAlmostEqual(second["marginal_ops_per_s_per_worker"], (second["ops_per_s"] - first["ops_per_s"]) / 1)
        self.assertEqual(first["latency_ms"]["n"], 8)
        self.assertIn("worker-0", second["resources"])
        self.assertEqual(set(second["by_op"]), {"test-sleep"})

    def test_the_observed_limit_is_never_called_a_quota(self):
        run_dir = self.run_load(SleepOp(), load_cfg(workers=(1,), ops=2))
        run, _ = results.load_run(run_dir)
        summary = aggregate.summarize(run_dir)
        self.assertEqual(run["load"]["limitation"], settings.LIMITATION)
        self.assertEqual(summary["load"]["limitation"], settings.LIMITATION)
        self.assertIn("not a quota", settings.LIMITATION)

        def keys(node):
            if isinstance(node, dict):
                for k, v in node.items():
                    yield k
                    yield from keys(v)
            elif isinstance(node, list):
                for v in node:
                    yield from keys(v)

        self.assertFalse([k for k in keys(summary) if "quota" in k.lower()])
        text = json.dumps(summary).lower().replace(settings.LIMITATION.lower(), "")
        self.assertNotIn("quota", text)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["summarize", run_dir])
        printed = out.getvalue()
        self.assertIn(settings.LIMITATION, printed)
        self.assertNotIn("quota", printed.lower().replace(settings.LIMITATION.lower(), ""))


# ---------------------------------------------------------------------------
# Real DuckDB, and a real agent with the extension
# ---------------------------------------------------------------------------


def tiny_dataset(root):
    files.generate(root, 1, {"id": "tiny", "binary": [{"path": "binary/b.bin", "size": 64 * 1024}]})
    return root


@unittest.skipUnless(HAVE_DUCKDB, "duckdb not installed")
class LocalPathLoadTest(LoadRunTest):
    def test_two_workers_read_through_l0(self):
        from benchmarks.workloads import baseline  # noqa: F401 - registers full-transfer

        dataset = tiny_dataset(os.path.join(self.tmp, "data"))
        cfg = load_cfg(workers=(1, 2), ops=3)
        cfg = config.RunConfig(**{**cfg.__dict__, "dataset": dataset, "paths": ("local",)})
        run_dir = self.run_load(workload.REGISTRY.get("full-transfer")(), cfg)
        run, samples = results.load_for_aggregation(run_dir)
        self.assertEqual(run["status"], "valid", run["invalid_reasons"])
        sha = manifest.load(dataset)["files"][0]["sha256"]
        for s in samples:
            self.assertEqual(s["path"], "local")
            self.assertEqual(s["result"], {"rows": 1, "checksum": sha})
            self.assertEqual(s["metrics"]["bytes_transferred"], 64 * 1024 * s["load"]["ops"])

    def test_concurrent_writes_on_l0_are_verified_and_cleaned_up(self):
        from benchmarks.load import workloads  # noqa: F401 - registers w5-write

        dataset = tiny_dataset(os.path.join(self.tmp, "data"))
        for layout in ("shared", "per-worker"):
            with self.subTest(layout=layout):
                cfg = load_cfg(workers=(2,), ops=3, params={"layout": layout, "rows": 100})
                cfg = config.RunConfig(**{**cfg.__dict__, "dataset": dataset, "paths": ("local",)})
                run_dir = self.run_load(workload.REGISTRY.get("w5-write")(), cfg)
                run, (sample,) = results.load_for_aggregation(run_dir)
                self.assertEqual(run["status"], "valid", run["invalid_reasons"])
                self.assertEqual(sample["load"]["ops"], 6)
                manifest.validate(dataset)  # nothing left behind


@unittest.skipUnless(HAVE_DUCKDB and HAVE_AGENT, "needs duckdb and a cloudfs-agent")
class AgentLoadTest(LoadRunTest):
    """Short integration: two workers on L0 and L2 against a real agent and the built extension."""

    def setUp(self):
        super().setUp()
        from benchmarks.runner import environment

        if environment.find_extension(scenarios.REPO_ROOT) is None:
            self.skipTest("no CloudFS extension build")

    def test_two_workers_on_both_paths(self):
        from benchmarks.load import workloads  # noqa: F401
        from benchmarks.workloads import namespace  # noqa: F401

        dataset = tiny_dataset(os.path.join(self.tmp, "data"))
        for wl_id, params in (("full-transfer", {}), ("w1-ls", {"dir": "binary"}), ("w5-write", {"rows": 50})):
            with self.subTest(workload=wl_id):
                cfg = load_cfg(workers=(1, 2), ops=3, params=params)
                cfg = config.RunConfig(
                    **{**cfg.__dict__, "dataset": dataset, "paths": ("local", "cloudfs-vfs"), "topology": "vfs-local"}
                )
                with mock.patch.dict(os.environ, {}):
                    run_dir = closed_loop.run(
                        cfg, workload.REGISTRY.get(wl_id)(), self.tmp, provenance=lambda: FAKE_PROVENANCE
                    )
                run, samples = results.load_for_aggregation(run_dir)
                self.assertEqual(run["status"], "valid", run["invalid_reasons"])
                self.assertEqual(
                    [(s["load"]["workers"], s["path"]) for s in samples],
                    [(1, "local"), (1, "cloudfs-vfs"), (2, "local"), (2, "cloudfs-vfs")],
                )
                l2 = [s for s in samples if s["path"] == "cloudfs-vfs"]
                for s in l2:
                    # The snapshot covers the whole window: the sum over the workers.
                    self.assertGreaterEqual(s["http_metrics"]["metrics"]["http_requests_total"], s["load"]["ops"])
                    self.assertIn("resources.agent.rss_peak_bytes", s["metrics"])
                manifest.validate(dataset)


if __name__ == "__main__":
    unittest.main()
