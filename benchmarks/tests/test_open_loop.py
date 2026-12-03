"""Tests of the W5 open loop, mixed workloads and saturation analysis (BENCH-009B).

The scheduling itself is tested with a controlled clock, so latencies are
exact; the runs with real worker processes only compare rates and latencies
of the same run with each other, or with the documented rate tolerance.
"""

import os
import unittest
from unittest import mock

from benchmarks.load import closed_loop, open_loop, saturation, settings
from benchmarks.report import aggregate
from benchmarks.runner import cli, config, results, scenarios, schema, workload
from benchmarks.tests.test_closed_loop import LoadRunTest, SleepOp, load_cfg, tiny_dataset
from benchmarks.tests.test_parquet import HAVE_DUCKDB
from benchmarks.tests.test_runner import FAKE_PROVENANCE, TempDirTest, write_toml
from benchmarks.tests.test_scenarios import HAVE_AGENT

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FastOp(SleepOp):
    id = "test-fast"


class SlowOp(SleepOp):
    id = "test-slow"


class FakeClock:
    """Time that moves only when the code sleeps or an operation runs."""

    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now

    def sleep_until(self, t):
        self.now = max(self.now, t)


def open_cfg(rates=(20,), pool=2, duration=1.0, mix=None, params=None, **load_kw):
    if mix is not None:
        load_kw["mix"] = mix
    return load_cfg(
        workers=None, duration=duration, params=params, mode="open", rates=list(rates), pool=pool, **load_kw
    )


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class OpenSettingsTest(TempDirTest):
    TOML = """
    [profiles.p]
    warmup = 0
    samples = 1

    [scenarios.s]

    [scenarios.s.load]
    mode = "open"
    rates = [10, 20, 40, 80]
    pool = 8
    duration_s = 5
    slo_p95_ms = 250
    rate_tolerance = 0.05

    [scenarios.s.load.mix]
    w2-project-1 = 0.7
    w1-ls = 0.2
    w5-write = 0.1
    """

    def load(self, text):
        return config.load(write_toml(self.tmp, text), "s", "p")

    def assertConfigError(self, text, key):
        with self.assertRaises(config.ConfigError) as ctx:
            self.load(text)
        self.assertEqual(ctx.exception.key, key)

    def test_arrival_rates_pool_slo_and_mix_are_configurable(self):
        load = self.load(self.TOML).load
        self.assertEqual(load.mode, "open")
        self.assertEqual(load.rates, (10, 20, 40, 80))
        self.assertEqual(load.pool, 8)
        self.assertEqual(load.slo_p95_ms, 250)
        self.assertEqual(load.rate_tolerance, 0.05)
        self.assertEqual(dict(load.mix), {"w2-project-1": 0.7, "w1-ls": 0.2, "w5-write": 0.1})

    def test_open_mode_needs_ascending_positive_rates(self):
        for bad in ("[]", "[0]", "[20, 10]", '["10"]'):
            with self.subTest(bad=bad):
                self.assertConfigError(self.TOML.replace("[10, 20, 40, 80]", bad), "scenarios.s.load.rates")

    def test_rates_only_apply_to_the_open_mode(self):
        self.assertConfigError(self.TOML.replace('mode = "open"', 'mode = "closed"'), "scenarios.s.load.rates")

    def test_pool_is_bounded_by_max_workers(self):
        self.assertConfigError(self.TOML.replace("pool = 8", "pool = 99"), "scenarios.s.load.pool")

    def test_mix_weights_must_be_positive(self):
        self.assertConfigError(self.TOML.replace("w1-ls = 0.2", "w1-ls = 0"), "scenarios.s.load.mix.w1-ls")

    def test_the_default_tolerance_is_documented(self):
        load = self.load(self.TOML.replace("rate_tolerance = 0.05", "")).load
        self.assertEqual(load.rate_tolerance, settings.DEFAULT_RATE_TOLERANCE)


# ---------------------------------------------------------------------------
# Scheduling with a controlled clock
# ---------------------------------------------------------------------------


class ScheduleTest(unittest.TestCase):
    def serve(self, n, interval, latency, servers=1):
        """n operations scheduled every ``interval``, each taking ``latency``, on ``servers`` servers."""
        clocks = [FakeClock() for _ in range(servers)]
        tasks = [(k, k * interval, "op") for k in range(n)]
        done = []
        # Servers take tasks in order, as the workers do from the shared queue: the next task goes to the
        # server that becomes free first.
        for seq, scheduled, op in tasks:
            clock = min(clocks, key=lambda c: c.now)

            def run(clock=clock):
                clock.now += latency
                return "ok"

            done.append(open_loop.serve_one((seq, scheduled, op), run, clock, clock.sleep_until))
        return done

    def test_under_capacity_operations_start_on_schedule(self):
        for rec in self.serve(10, interval=100, latency=10):
            self.assertEqual(rec.start, rec.scheduled)
            self.assertEqual(rec.latency, 10)

    def test_latency_is_measured_from_the_scheduled_time(self):
        # One server, an operation every 10 units taking 50: operation k starts at 50k and ends at 50(k+1),
        # so its latency from the schedule is 50(k+1) - 10k, not the 50 it ran.
        for k, rec in enumerate(self.serve(6, interval=10, latency=50)):
            self.assertEqual(rec.start, 50 * k)
            self.assertEqual(rec.duration, 50)
            self.assertEqual(rec.latency, 50 * (k + 1) - 10 * k)

    def test_more_servers_absorb_the_same_arrivals(self):
        lat = [r.latency for r in self.serve(6, interval=10, latency=50, servers=5)]
        self.assertEqual(lat, [50] * 6)

    def test_schedule_is_uniform_and_deterministic(self):
        tasks = open_loop.schedule(rate=4, duration_s=2, mix={"a": 1}, seed=1, level=0)
        self.assertEqual([t[1] for t in tasks], [k * 250_000_000 for k in range(8)])
        self.assertEqual(tasks, open_loop.schedule(rate=4, duration_s=2, mix={"a": 1}, seed=1, level=0))

    def test_mix_proportions_are_followed(self):
        tasks = open_loop.schedule(rate=1000, duration_s=1, mix={"r": 0.7, "l": 0.2, "w": 0.1}, seed=3, level=0)
        counts = {op: sum(1 for t in tasks if t[2] == op) for op in "rlw"}
        self.assertEqual(sum(counts.values()), 1000)
        self.assertAlmostEqual(counts["r"] / 1000, 0.7, delta=0.05)
        self.assertAlmostEqual(counts["l"] / 1000, 0.2, delta=0.05)
        self.assertAlmostEqual(counts["w"] / 1000, 0.1, delta=0.05)


# ---------------------------------------------------------------------------
# Saturation analysis on a synthetic case
# ---------------------------------------------------------------------------


class SaturationTest(unittest.TestCase):
    LEVELS = [
        {"workers": 4, "target_rate": 10, "achieved_rate": 10.0, "p95_ms": 5.0, "error_rate": 0.0},
        {"workers": 4, "target_rate": 20, "achieved_rate": 20.0, "p95_ms": 6.0, "error_rate": 0.0},
        {"workers": 4, "target_rate": 40, "achieved_rate": 39.0, "p95_ms": 9.0, "error_rate": 0.0},
        {"workers": 4, "target_rate": 80, "achieved_rate": 52.0, "p95_ms": 900.0, "error_rate": 0.0},
    ]

    def test_the_known_saturation_point_is_found(self):
        a = saturation.analyze(self.LEVELS, slo_p95_ms=100, tolerance=0.1)
        self.assertEqual(a["sustainable"]["target_rate"], 40)
        self.assertEqual(a["sustainable"]["ops_per_s"], 39.0)
        self.assertEqual(a["saturated_at"]["target_rate"], 80)
        self.assertEqual(len(a["saturated_at"]["why"]), 2)  # latency and rate
        self.assertEqual([m["gain"] for m in a["marginal"]], [1.0, 0.95, 13 / 40])

    def test_a_rate_not_kept_up_with_is_saturated_even_within_the_slo(self):
        levels = [dict(lv, p95_ms=1.0) for lv in self.LEVELS]
        a = saturation.analyze(levels, slo_p95_ms=100, tolerance=0.1)
        self.assertEqual(a["sustainable"]["target_rate"], 40)
        self.assertIn("achieved", a["saturated_at"]["why"][0])

    def test_errors_count_against_sustainability(self):
        levels = [dict(lv) for lv in self.LEVELS]
        levels[1]["error_rate"] = 0.5
        a = saturation.analyze(levels, slo_p95_ms=100, max_error_rate=0.01)
        self.assertEqual(a["sustainable"]["target_rate"], 10)
        self.assertEqual(a["saturated_at"]["target_rate"], 20)

    def test_nothing_sustainable(self):
        a = saturation.analyze(self.LEVELS, slo_p95_ms=1)
        self.assertIsNone(a["sustainable"])
        self.assertEqual(a["saturated_at"]["target_rate"], 10)

    def test_a_level_too_small_for_a_p95_is_not_judged_rather_than_saturated(self):
        levels = [dict(lv) for lv in self.LEVELS]
        levels[0]["p95_ms"] = None  # e.g. 5 operations: no p95
        a = saturation.analyze(levels, slo_p95_ms=100)
        self.assertEqual(a["sustainable"]["target_rate"], 40)
        self.assertEqual(a["saturated_at"]["target_rate"], 80)
        self.assertEqual(
            [(p["target_rate"], p["why"]) for p in a["not_judged"]], [(10, ["too few operations for a p95"])]
        )

    def test_closed_loop_marginal_gain_is_per_worker(self):
        levels = [
            {"workers": 1, "target_rate": None, "ops_per_s": 10.0, "p95_ms": 5.0, "error_rate": 0.0},
            {"workers": 2, "target_rate": None, "ops_per_s": 18.0, "p95_ms": 6.0, "error_rate": 0.0},
            {"workers": 4, "target_rate": None, "ops_per_s": 20.0, "p95_ms": 50.0, "error_rate": 0.0},
        ]
        a = saturation.analyze(levels, slo_p95_ms=10, open_loop=False)
        self.assertEqual([m["gain"] for m in a["marginal"]], [8.0, 1.0])
        self.assertEqual(a["sustainable"]["workers"], 2)
        self.assertEqual(a["saturated_at"]["workers"], 4)


# ---------------------------------------------------------------------------
# Open-loop runs with worker processes
# ---------------------------------------------------------------------------


class OpenLoopRunTest(LoadRunTest):
    def test_the_arrival_rate_is_respected_within_the_tolerance(self):
        cfg = open_cfg(rates=(20, 40), pool=2, duration=1.0, params={"sleep_ms": 2})
        run_dir = self.run_load(SleepOp(), cfg)
        run, samples = results.load_for_aggregation(run_dir)
        self.assertEqual(run["status"], "valid", run["invalid_reasons"])
        self.assertEqual(run["load"]["mode"], "open")
        self.assertEqual([lv["target_rate"] for lv in run["load"]["levels"]], [20, 40])
        tol = cfg.load.rate_tolerance
        for s, rate in zip(samples, (20, 40)):
            self.assertEqual(s["load"]["target_rate"], rate)
            self.assertEqual(s["load"]["ops"], rate)  # rate x duration operations were scheduled and done
            self.assertGreaterEqual(s["metrics"]["achieved_rate"], rate * (1 - tol))
            self.assertLessEqual(s["metrics"]["achieved_rate"], rate * (1 + tol))
            self.assertEqual(s["metrics"]["rate_respected"], 1)

    def test_every_operation_records_its_schedule_and_latency_from_it(self):
        cfg = open_cfg(rates=(50,), pool=1, duration=0.4, params={"sleep_ms": 40})  # capacity 25/s < 50/s
        run_dir = self.run_load(SleepOp(), cfg)
        _, (sample,) = results.load_for_aggregation(run_dir)
        ops = sorted(results.load_ops(run_dir), key=lambda o: o["seq"])
        self.assertEqual([o["scheduled_offset_ns"] for o in ops], [k * 20_000_000 for k in range(20)])
        for o in ops:
            self.assertEqual(o["latency_ns"], o["offset_ns"] - o["scheduled_offset_ns"] + o["duration_ns"])
            self.assertGreaterEqual(o["offset_ns"], o["scheduled_offset_ns"])
        # Over capacity, the queue grows: the last operation waited far longer than it ran.
        self.assertGreater(ops[-1]["latency_ns"], 3 * ops[-1]["duration_ns"])
        self.assertEqual(sample["metrics"]["rate_respected"], 0)
        self.assertLess(sample["metrics"]["achieved_rate"], 50 * (1 - cfg.load.rate_tolerance))

    def test_mixed_workloads_report_metrics_per_operation_type(self):
        cfg = open_cfg(
            rates=(100,), pool=4, duration=1.0, mix={"test-fast": 0.7, "test-slow": 0.3}, params={"sleep_ms": 2}
        )
        mix = {"test-fast": FastOp(), "test-slow": SlowOp()}
        with mock.patch.object(workload.REGISTRY, "get", lambda wid: type(mix[wid])):
            run_dir = self.run_load(open_loop.MixWorkload(), cfg)
        run, (sample,) = results.load_for_aggregation(run_dir)
        self.assertEqual(run["status"], "valid", run["invalid_reasons"])
        summary = aggregate.summarize(run_dir)
        (level,) = summary["load"]["levels"]
        self.assertEqual(set(level["by_op"]), {"test-fast", "test-slow"})
        self.assertEqual(sum(v["ops"] for v in level["by_op"].values()), 100)
        self.assertGreater(level["by_op"]["test-fast"]["ops"], level["by_op"]["test-slow"]["ops"])
        for v in level["by_op"].values():
            self.assertIsNotNone(v["latency_ms"])
        self.assertIn("op.test-fast.ops", sample["metrics"])

    def test_closed_loop_can_mix_workloads_too(self):
        cfg = load_cfg(workers=(2,), ops=20, mix={"test-fast": 1, "test-slow": 1})
        mix = {"test-fast": FastOp(), "test-slow": SlowOp()}
        with mock.patch.object(workload.REGISTRY, "get", lambda wid: type(mix[wid])):
            run_dir = self.run_load(open_loop.MixWorkload(), cfg)
        summary = aggregate.summarize(run_dir)
        self.assertEqual(set(summary["load"]["levels"][0]["by_op"]), {"test-fast", "test-slow"})

    def test_a_mix_needs_the_mix_workload(self):
        cfg = open_cfg(rates=(10,), mix={"test-fast": 1})
        with self.assertRaises(ValueError):
            closed_loop.run(cfg, SleepOp(), self.tmp)

    def test_summary_reports_the_saturation_and_never_a_quota(self):
        # One worker of 5 ms operations serves at most 200/s: 40/s is sustainable, 1000/s is not.
        cfg = open_cfg(rates=(40, 1000), pool=1, duration=1.0, params={"sleep_ms": 5}, slo_p95_ms=100)
        run_dir = self.run_load(SleepOp(), cfg)
        summary = aggregate.summarize(run_dir)
        self.assertEqual(summary["schema_version"], "1.3")
        sat = summary["load"]["saturation"]["by_path"]["-"]
        self.assertEqual(sat["sustainable"]["target_rate"], 40)
        self.assertEqual(sat["saturated_at"]["target_rate"], 1000)
        self.assertLess(sat["marginal"][0]["gain"], 0.5)
        self.assertEqual(schema.errors(summary, aggregate.load_summary_schema()), [])
        self.assertEqual(summary["load"]["limitation"], settings.LIMITATION)
        text = __import__("json").dumps(summary).lower().replace(settings.LIMITATION.lower(), "")
        self.assertNotIn("quota", text)

    def test_results_identify_environment_and_topology(self):
        run_dir = self.run_load(SleepOp(), open_cfg(rates=(10,), duration=0.3))
        run, _ = results.load_run(run_dir)
        self.assertEqual(run["topology"], "none")
        self.assertTrue(os.path.exists(os.path.join(run_dir, "environment.json")))


class OpenCliTest(TempDirTest):
    def test_rates_option_makes_an_open_loop(self):
        import contextlib
        import io

        path = write_toml(
            self.tmp,
            "[defaults]\nscenario = 's'\nprofile = 'p'\n[profiles.p]\nwarmup = 0\nsamples = 1\n[scenarios.s]\n",
        )
        seen = {}

        def fake_run(cfg, wl, results_dir, **kw):
            seen["cfg"] = cfg
            raise KeyboardInterrupt

        with mock.patch.object(closed_loop, "run", fake_run), contextlib.redirect_stderr(io.StringIO()):
            cli.main(["run", "--config", path, "--workload", "noop", "--rates", "5,10", "--workers", "3"])
        load = seen["cfg"].load
        self.assertEqual((load.mode, load.rates, load.pool), ("open", (5.0, 10.0), 3))
        self.assertEqual(load.levels, [(3, 5.0), (3, 10.0)])


@unittest.skipUnless(HAVE_DUCKDB and HAVE_AGENT, "needs duckdb and a cloudfs-agent")
class AgentOpenLoopTest(LoadRunTest):
    """Short integration: a mixed open loop on L0 and L2 against a real agent and the built extension."""

    def setUp(self):
        super().setUp()
        from benchmarks.runner import environment

        if environment.find_extension(scenarios.REPO_ROOT) is None:
            self.skipTest("no CloudFS extension build")

    def test_mixed_open_loop_on_both_paths(self):
        from benchmarks.workloads import baseline, namespace  # noqa: F401

        dataset = tiny_dataset(os.path.join(self.tmp, "data"))
        cfg = open_cfg(
            rates=(10,), pool=2, duration=1.0, mix={"full-transfer": 2, "w1-ls": 1}, params={"dir": "binary"}
        )
        cfg = config.RunConfig(
            **{**cfg.__dict__, "dataset": dataset, "paths": ("local", "cloudfs-vfs"), "topology": "vfs-local"}
        )
        run_dir = closed_loop.run(cfg, open_loop.MixWorkload(), self.tmp, provenance=lambda: FAKE_PROVENANCE)
        run, samples = results.load_for_aggregation(run_dir)
        self.assertEqual(run["status"], "valid", run["invalid_reasons"])
        self.assertEqual([s["path"] for s in samples], ["local", "cloudfs-vfs"])
        for s in samples:
            self.assertNotIn("result", s)  # mixed: checked per operation type instead
            self.assertEqual(s["metrics"]["op.full-transfer.ops"] + s["metrics"]["op.w1-ls.ops"], 10)
        self.assertIn("http_metrics", samples[1])
        summary = aggregate.summarize(run_dir)
        self.assertEqual(set(summary["load"]["saturation"]["by_path"]), {"local", "cloudfs-vfs"})
