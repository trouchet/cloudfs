"""Tests of the benchmark runner (BENCH-004A): configuration, workloads, execution and results.

Every workload here is a fake that lives in memory; nothing touches the network.
"""

import contextlib
import io
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

from benchmarks.runner import cli, config, execute, results, schema, workload

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

VALID_TOML = """
[defaults]
scenario = "single"
profile = "tiny"

[profiles.tiny]
warmup = 2
samples = 3

[scenarios.single]
concurrency = 1
threads = 4
cache_state = "warm"

[scenarios.single.params]
label = "x"
"""


def write_toml(directory, text):
    path = os.path.join(directory, "bench.toml")
    with open(path, "w", encoding="utf-8") as f:
        f.write(textwrap.dedent(text))
    return path


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bench-runner-")
        self.addCleanup(shutil.rmtree, self.tmp)


class ConfigTest(TempDirTest):
    def load(self, text, scenario=None, profile=None):
        return config.load(write_toml(self.tmp, text), scenario=scenario, profile=profile)

    def assertConfigError(self, text, key, scenario=None, profile=None):
        with self.assertRaises(config.ConfigError) as ctx:
            self.load(text, scenario=scenario, profile=profile)
        self.assertEqual(ctx.exception.key, key)
        self.assertIn(key, str(ctx.exception))
        return ctx.exception

    def test_valid_config_resolves_scenario_and_profile(self):
        cfg = self.load(VALID_TOML)
        self.assertEqual(cfg.scenario, "single")
        self.assertEqual(cfg.profile, "tiny")
        self.assertEqual(cfg.warmup, 2)
        self.assertEqual(cfg.samples, 3)
        self.assertEqual(cfg.concurrency, 1)
        self.assertEqual(cfg.threads, 4)
        self.assertEqual(cfg.cache_state, "warm")
        self.assertEqual(cfg.params, {"label": "x"})

    def test_explicit_selection_overrides_defaults(self):
        text = VALID_TOML + "\n[profiles.big]\nwarmup = 0\nsamples = 10\n"
        cfg = self.load(text, profile="big")
        self.assertEqual((cfg.profile, cfg.warmup, cfg.samples), ("big", 0, 10))

    def test_scenario_defaults_apply_when_keys_are_omitted(self):
        cfg = self.load("[profiles.p]\nwarmup = 0\nsamples = 1\n[scenarios.s]\n", scenario="s", profile="p")
        self.assertEqual((cfg.concurrency, cfg.threads, cfg.cache_state, cfg.params), (1, 1, "cold", {}))

    def test_toml_syntax_error_is_a_config_error(self):
        with self.assertRaises(config.ConfigError):
            self.load("[profiles.tiny\nwarmup = 1\n")

    def test_unknown_top_level_key(self):
        self.assertConfigError(VALID_TOML + "\n[extra]\nx = 1\n", "extra")

    def test_unknown_profile_key(self):
        self.assertConfigError(VALID_TOML.replace("samples = 3", "samples = 3\nsampels = 4"), "profiles.tiny.sampels")

    def test_unknown_scenario_key(self):
        self.assertConfigError(VALID_TOML.replace("threads = 4", "threads = 4\nthread = 4"), "scenarios.single.thread")

    def test_wrong_type(self):
        self.assertConfigError(VALID_TOML.replace("warmup = 2", 'warmup = "2"'), "profiles.tiny.warmup")

    def test_boolean_is_not_an_integer(self):
        self.assertConfigError(VALID_TOML.replace("samples = 3", "samples = true"), "profiles.tiny.samples")

    def test_negative_warmup(self):
        self.assertConfigError(VALID_TOML.replace("warmup = 2", "warmup = -1"), "profiles.tiny.warmup")

    def test_zero_samples(self):
        self.assertConfigError(VALID_TOML.replace("samples = 3", "samples = 0"), "profiles.tiny.samples")

    def test_missing_samples(self):
        self.assertConfigError(VALID_TOML.replace("samples = 3", ""), "profiles.tiny.samples")

    def test_bad_cache_state(self):
        self.assertConfigError(VALID_TOML.replace('"warm"', '"tepid"'), "scenarios.single.cache_state")

    def test_concurrency_above_one_is_refused_until_closed_loop_workers_exist(self):
        self.assertConfigError(VALID_TOML.replace("concurrency = 1", "concurrency = 4"), "scenarios.single.concurrency")

    def test_unknown_selected_profile(self):
        self.assertConfigError(VALID_TOML, "profiles.nope", profile="nope")

    def test_unknown_selected_scenario(self):
        self.assertConfigError(VALID_TOML, "scenarios.nope", scenario="nope")

    def test_no_selection_and_no_default(self):
        self.assertConfigError(VALID_TOML.replace('scenario = "single"', ""), "defaults.scenario")

    def test_bundled_default_config_is_valid(self):
        cfg = config.load(config.DEFAULT_CONFIG_PATH)
        self.assertGreaterEqual(cfg.samples, 1)


class SchemaValidatorTest(unittest.TestCase):
    """The stdlib validator of the JSON Schema subset the result schema uses."""

    SCHEMA = {
        "$defs": {"pos": {"type": "integer", "minimum": 0}},
        "type": "object",
        "required": ["kind", "n"],
        "additionalProperties": False,
        "properties": {
            "kind": {"const": "thing"},
            "n": {"$ref": "#/$defs/pos"},
            "tag": {"type": ["string", "null"], "pattern": "^[a-z]+$"},
            "mode": {"enum": ["a", "b"]},
            "xs": {"type": "array", "items": {"type": "number"}},
            "extra": {"type": "object", "additionalProperties": {"type": "number"}},
            "either": {"oneOf": [{"type": "string"}, {"type": "integer"}]},
        },
    }

    def errors(self, instance):
        return schema.errors(instance, self.SCHEMA)

    def test_valid_instance(self):
        ok = {"kind": "thing", "n": 3, "tag": "ab", "mode": "a", "xs": [1, 2.5], "extra": {"x": 1}, "either": 1}
        self.assertEqual(self.errors(ok), [])
        self.assertEqual(self.errors({"kind": "thing", "n": 0, "tag": None}), [])

    def test_each_keyword_reports_the_path(self):
        cases = [
            ({"n": 1}, "$: missing required property 'kind'"),
            ({"kind": "other", "n": 1}, "$.kind"),
            ({"kind": "thing", "n": -1}, "$.n"),
            ({"kind": "thing", "n": True}, "$.n"),
            ({"kind": "thing", "n": 1.5}, "$.n"),
            ({"kind": "thing", "n": 1, "tag": "AB"}, "$.tag"),
            ({"kind": "thing", "n": 1, "mode": "c"}, "$.mode"),
            ({"kind": "thing", "n": 1, "xs": [1, "2"]}, "$.xs[1]"),
            ({"kind": "thing", "n": 1, "extra": {"x": "y"}}, "$.extra.x"),
            ({"kind": "thing", "n": 1, "either": 1.5}, "$.either"),
            ({"kind": "thing", "n": 1, "surprise": 1}, "$.surprise"),
        ]
        for instance, fragment in cases:
            with self.subTest(instance=instance):
                errs = self.errors(instance)
                self.assertTrue(errs, "expected an error")
                self.assertTrue(any(fragment in e for e in errs), errs)

    def test_unsupported_keyword_is_refused_rather_than_ignored(self):
        with self.assertRaises(schema.SchemaError):
            schema.errors("x", {"type": "string", "maxLength": 3})

    def test_result_schema_only_uses_supported_keywords(self):
        schema.check_supported(schema.load_result_schema())

    @unittest.skipUnless(schema.HAVE_JSONSCHEMA, "jsonschema not installed")
    def test_result_schema_is_a_valid_draft_2020_12_schema(self):
        import jsonschema

        jsonschema.Draft202012Validator.check_schema(schema.load_result_schema())


class FakeWorkload(workload.Workload):
    id = "fake"


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.registry = workload.Registry()

    def test_register_and_get_by_id(self):
        self.registry.register(FakeWorkload)
        self.assertIs(self.registry.get("fake"), FakeWorkload)
        self.assertEqual(self.registry.ids(), ["fake"])

    def test_duplicate_id_is_refused(self):
        self.registry.register(FakeWorkload)
        with self.assertRaises(ValueError):
            self.registry.register(FakeWorkload)

    def test_unknown_id_names_the_known_ones(self):
        self.registry.register(FakeWorkload)
        with self.assertRaises(workload.UnknownWorkload) as ctx:
            self.registry.get("nope")
        self.assertIn("nope", str(ctx.exception))
        self.assertIn("fake", str(ctx.exception))

    def test_noop_is_registered_by_default(self):
        self.assertIn("noop", workload.REGISTRY.ids())

    def test_base_interface_requires_run_sample(self):
        with self.assertRaises(NotImplementedError):
            workload.Workload().run_sample(None)


def run_config(warmup=2, samples=3):
    return config.RunConfig(
        scenario="single",
        profile="tiny",
        warmup=warmup,
        samples=samples,
        concurrency=1,
        threads=1,
        cache_state="cold",
        params={"k": 1},
        source="test",
    )


FAKE_PROVENANCE = {
    "cloudfs_commit_sha": "a" * 40,
    "cloudfs_worktree_dirty": False,
    "versions": {"python": "3.12.0", "duckdb": None, "cloudfs": "0.2.0", "platform": "linux"},
}


class ScriptedWorkload(workload.Workload):
    """Counts its calls; can fail verification, be interrupted or raise at a given call (1-based)."""

    id = "scripted"

    def __init__(self, fail_at=(), interrupt_at=None, raise_at=None):
        self.fail_at = set(fail_at)
        self.interrupt_at = interrupt_at
        self.raise_at = raise_at
        self.calls = 0
        self.events = []

    def setup(self, ctx):
        self.events.append("setup")

    def run_sample(self, ctx):
        self.calls += 1
        self.events.append(f"sample{self.calls}")
        if self.calls == self.interrupt_at:
            raise KeyboardInterrupt
        if self.calls == self.raise_at:
            raise RuntimeError("boom")
        return workload.Output(self.calls, metrics={"call": self.calls})

    def verify(self, ctx, output):
        if output in self.fail_at:
            return workload.Correctness(False, f"checksum mismatch at call {output}")
        return workload.Correctness(True)

    def teardown(self, ctx):
        self.events.append("teardown")


class ExecuteTest(TempDirTest):
    def run_workload(self, wl, cfg=None):
        return execute.run(cfg or run_config(), wl, self.tmp, provenance=lambda: FAKE_PROVENANCE)

    def only_run_dir(self):
        (name,) = os.listdir(self.tmp)
        return os.path.join(self.tmp, name)

    def test_warmup_iterations_are_not_in_the_samples(self):
        wl = ScriptedWorkload()
        run, samples = results.load_run(self.run_workload(wl, run_config(warmup=2, samples=3)))
        self.assertEqual(wl.calls, 5)
        self.assertEqual([s["metrics"]["call"] for s in samples], [3, 4, 5])
        self.assertEqual(run["warmup_iterations"], 2)

    def test_each_sample_is_preserved_on_its_own_line(self):
        run_dir = self.run_workload(ScriptedWorkload(), run_config(warmup=0, samples=4))
        with open(os.path.join(run_dir, results.SAMPLES_FILE), encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertEqual(len(lines), 4)
        samples = [json.loads(line) for line in lines]
        self.assertEqual([s["index"] for s in samples], [0, 1, 2, 3])
        for s in samples:
            self.assertIsInstance(s["duration_ns"], int)
            self.assertTrue(s["correctness"]["passed"])
        run, _ = results.load_run(run_dir)
        self.assertEqual((run["samples_planned"], run["samples_recorded"]), (4, 4))

    def test_lifecycle_order(self):
        wl = ScriptedWorkload()
        self.run_workload(wl, run_config(warmup=1, samples=1))
        self.assertEqual(wl.events, ["setup", "sample1", "sample2", "teardown"])

    def test_workload_sees_the_scenario_params(self):
        seen = {}

        class ParamsWorkload(ScriptedWorkload):
            def setup(self, ctx):
                seen.update(ctx.params)

        self.run_workload(ParamsWorkload())
        self.assertEqual(seen, {"k": 1})

    def test_results_validate_against_the_schema(self):
        run, samples = results.load_run(self.run_workload(ScriptedWorkload()))
        self.assertEqual(schema.result_errors(run, "run"), [])
        for s in samples:
            self.assertEqual(schema.result_errors(s, "sample"), [])
        self.assertEqual(run["schema_version"], results.SCHEMA_VERSION)
        if schema.HAVE_JSONSCHEMA:
            import jsonschema

            root = schema.load_result_schema()
            for doc in [run] + samples:
                jsonschema.validate(doc, root)

    def test_schema_rejects_a_broken_result(self):
        run, samples = results.load_run(self.run_workload(ScriptedWorkload()))
        del run["cloudfs_commit_sha"]
        samples[0]["duration_ns"] = -1
        self.assertTrue(schema.result_errors(run, "run"))
        self.assertTrue(schema.result_errors(samples[0], "sample"))

    def test_run_records_metadata(self):
        run, samples = results.load_run(self.run_workload(ScriptedWorkload()))
        self.assertEqual(run["cloudfs_commit_sha"], FAKE_PROVENANCE["cloudfs_commit_sha"])
        self.assertEqual(run["versions"], FAKE_PROVENANCE["versions"])
        self.assertEqual(run["benchmark_version"], results.BENCHMARK_VERSION)
        self.assertEqual(
            (run["workload_id"], run["scenario"], run["profile"], run["concurrency"], run["threads"]),
            ("scripted", "single", "tiny", 1, 1),
        )
        self.assertEqual(run["cache_state"], "cold")
        self.assertEqual(run["params"], {"k": 1})
        self.assertEqual(run["status"], "valid")
        self.assertLessEqual(run["started_at"], run["finished_at"])
        self.assertTrue(all(s["run_id"] == run["run_id"] for s in samples))

    def test_two_runs_have_different_ids(self):
        a = self.run_workload(ScriptedWorkload())
        b = self.run_workload(ScriptedWorkload())
        self.assertNotEqual(a, b)
        run_a, _ = results.load_run(a)
        run_b, _ = results.load_run(b)
        self.assertNotEqual(run_a["run_id"], run_b["run_id"])
        self.assertEqual(os.path.basename(a), run_a["run_id"])

    def test_run_ids_are_unique_in_a_burst(self):
        ids = {results.new_run_id() for _ in range(1000)}
        self.assertEqual(len(ids), 1000)

    def test_failed_integrity_check_invalidates_the_run(self):
        wl = ScriptedWorkload(fail_at={4})
        run, samples = results.load_run(self.run_workload(wl, run_config(warmup=2, samples=3)))
        self.assertEqual(run["status"], "invalid")
        self.assertEqual(len(samples), 3, "the failing sample and the others are kept as evidence")
        self.assertEqual([s["correctness"]["passed"] for s in samples], [True, False, True])
        self.assertIn("checksum mismatch at call 4", samples[1]["correctness"]["detail"])
        self.assertTrue(any("sample 1" in r for r in run["invalid_reasons"]), run["invalid_reasons"])

    def test_failed_integrity_check_during_warmup_invalidates_the_run(self):
        run, samples = results.load_run(self.run_workload(ScriptedWorkload(fail_at={1})))
        self.assertEqual(run["status"], "invalid")
        self.assertTrue(any("warm-up" in r for r in run["invalid_reasons"]), run["invalid_reasons"])
        self.assertTrue(all(s["correctness"]["passed"] for s in samples))

    def test_interrupted_run_is_invalid_and_keeps_its_samples(self):
        wl = ScriptedWorkload(interrupt_at=4)
        with self.assertRaises(KeyboardInterrupt):
            self.run_workload(wl, run_config(warmup=1, samples=5))
        self.assertEqual(wl.events[-1], "teardown")
        run, samples = results.load_run(self.only_run_dir())
        self.assertEqual(run["status"], "invalid")
        self.assertTrue(any("interrupted" in r for r in run["invalid_reasons"]), run["invalid_reasons"])
        self.assertEqual(len(samples), 2)
        self.assertEqual(run["samples_recorded"], 2)
        self.assertEqual(schema.result_errors(run, "run"), [])

    def test_workload_error_invalidates_the_run_and_propagates(self):
        wl = ScriptedWorkload(raise_at=2)
        with self.assertRaises(RuntimeError):
            self.run_workload(wl)
        self.assertEqual(wl.events[-1], "teardown")
        run, _ = results.load_run(self.only_run_dir())
        self.assertEqual(run["status"], "invalid")
        self.assertTrue(any("RuntimeError: boom" in r for r in run["invalid_reasons"]), run["invalid_reasons"])


class ProvenanceTest(unittest.TestCase):
    def test_versions(self):
        p = results.provenance()
        self.assertEqual(p["versions"]["python"], platform.python_version())
        self.assertEqual(p["versions"]["platform"], sys.platform)
        self.assertEqual(
            schema.errors(
                p["versions"],
                schema.load_result_schema()["$defs"]["run"]["properties"]["versions"],
                schema.load_result_schema(),
            ),
            [],
        )

    def test_cloudfs_version_comes_from_description_yml(self):
        with open(os.path.join(REPO_ROOT, "description.yml"), encoding="utf-8") as f:
            text = f.read()
        version = results.cloudfs_version()
        self.assertIsNotNone(version)
        self.assertIn(f"version: {version}\n", text)

    @unittest.skipUnless(os.path.exists(os.path.join(REPO_ROOT, ".git")), "not a git checkout")
    def test_commit_sha_is_git_head(self):
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()
        p = results.provenance()
        self.assertEqual(p["cloudfs_commit_sha"], head)
        self.assertIsInstance(p["cloudfs_worktree_dirty"], bool)

    def test_no_git_checkout_gives_null_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(results.git_commit(tmp), (None, None))


class AggregationGateTest(TempDirTest):
    """``results.load_for_aggregation`` is what the aggregator (BENCH-012A) must call."""

    def make_run(self, wl=None, cfg=None):
        return execute.run(cfg or run_config(), wl or ScriptedWorkload(), self.tmp, provenance=lambda: FAKE_PROVENANCE)

    def only_run_dir(self):
        (name,) = os.listdir(self.tmp)
        return os.path.join(self.tmp, name)

    def rewrite(self, run_dir, edit_run=None, edit_samples=None):
        run, samples = results.load_run(run_dir)
        if edit_run:
            edit_run(run)
        if edit_samples:
            samples = edit_samples(samples)
        with open(os.path.join(run_dir, results.RUN_FILE), "w", encoding="utf-8") as f:
            json.dump(run, f)
        with open(os.path.join(run_dir, results.SAMPLES_FILE), "w", encoding="utf-8") as f:
            f.writelines(json.dumps(s) + "\n" for s in samples)

    def assertRefused(self, run_dir, fragment):
        with self.assertRaises(results.InvalidRunError) as ctx:
            results.load_for_aggregation(run_dir)
        self.assertIn(fragment, str(ctx.exception))

    def test_valid_run_is_accepted(self):
        run, samples = results.load_for_aggregation(self.make_run())
        self.assertEqual(run["status"], "valid")
        self.assertEqual(len(samples), 3)

    def test_integrity_failure_is_refused(self):
        self.assertRefused(self.make_run(ScriptedWorkload(fail_at={3})), "invalid")

    def test_interrupted_run_is_refused(self):
        with self.assertRaises(KeyboardInterrupt):
            self.make_run(ScriptedWorkload(interrupt_at=3))
        self.assertRefused(self.only_run_dir(), "invalid")

    def test_killed_run_left_running_is_refused(self):
        run_dir = self.make_run()
        self.rewrite(run_dir, edit_run=lambda r: r.update(status="running", finished_at=None))
        self.assertRefused(run_dir, "running")

    def test_failed_sample_in_a_run_marked_valid_is_refused(self):
        run_dir = self.make_run()
        self.rewrite(
            run_dir, edit_samples=lambda ss: [dict(s, correctness={"passed": False, "detail": "x"}) for s in ss]
        )
        self.assertRefused(run_dir, "sample 0")

    def test_missing_samples_are_refused(self):
        run_dir = self.make_run()
        self.rewrite(run_dir, edit_samples=lambda ss: ss[:-1])
        self.assertRefused(run_dir, "samples")

    def test_schema_violation_is_refused(self):
        run_dir = self.make_run()
        self.rewrite(run_dir, edit_run=lambda r: r.pop("versions"))
        self.assertRefused(run_dir, "versions")

    def test_unknown_schema_version_is_refused(self):
        run_dir = self.make_run()
        self.rewrite(run_dir, edit_run=lambda r: r.update(schema_version="2.0"))
        self.assertRefused(run_dir, "schema_version")

    def test_samples_of_another_run_are_refused(self):
        run_dir = self.make_run()
        other = results.new_run_id()
        self.rewrite(run_dir, edit_samples=lambda ss: [dict(s, run_id=other) for s in ss])
        self.assertRefused(run_dir, "run_id")

    def test_missing_run_directory_is_refused(self):
        self.assertRefused(os.path.join(self.tmp, "nope"), "nope")


class FailingWorkload(workload.Workload):
    id = "always-fails"

    def run_sample(self, ctx):
        return None

    def verify(self, ctx, output):
        return workload.Correctness(False, "wrong bytes")


class CliTest(TempDirTest):
    def main(self, *argv, registry=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv), registry=registry)
        return code, out.getvalue(), err.getvalue()

    def only_run_dir(self, results_dir):
        (name,) = os.listdir(results_dir)
        return os.path.join(results_dir, name)

    def test_noop_with_bundled_config_writes_a_valid_result(self):
        code, out, _ = self.main("run", "--workload", "noop", "--results-dir", self.tmp)
        self.assertEqual(code, 0)
        run_dir = self.only_run_dir(self.tmp)
        self.assertIn(run_dir, out)
        run, samples = results.load_for_aggregation(run_dir)
        self.assertEqual((run["workload_id"], run["scenario"], run["profile"]), ("noop", "default", "smoke"))
        self.assertEqual(len(samples), run["samples_planned"])

    def test_scenario_profile_and_config_are_honoured(self):
        path = write_toml(self.tmp, VALID_TOML + "\n[profiles.two]\nwarmup = 0\nsamples = 2\n")
        out_dir = os.path.join(self.tmp, "results")
        code, _, _ = self.main(
            "run",
            "--config",
            path,
            "--scenario",
            "single",
            "--profile",
            "two",
            "--workload",
            "noop",
            "--results-dir",
            out_dir,
        )
        self.assertEqual(code, 0)
        run, samples = results.load_run(self.only_run_dir(out_dir))
        self.assertEqual((run["scenario"], run["profile"], run["threads"], len(samples)), ("single", "two", 4, 2))
        self.assertEqual(run["config_source"], path)

    def test_invalid_config_exits_2_naming_the_key(self):
        path = write_toml(self.tmp, VALID_TOML.replace("warmup = 2", "warmup = -2"))
        out_dir = os.path.join(self.tmp, "results")
        code, _, err = self.main("run", "--config", path, "--workload", "noop", "--results-dir", out_dir)
        self.assertEqual(code, 2)
        self.assertIn("profiles.tiny.warmup", err)
        self.assertFalse(os.path.exists(out_dir))

    def test_unknown_workload_exits_2(self):
        code, _, err = self.main("run", "--workload", "nope", "--results-dir", self.tmp)
        self.assertEqual(code, 2)
        self.assertIn("noop", err)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_invalid_run_exits_1(self):
        registry = workload.Registry()
        registry.register(FailingWorkload)
        code, _, err = self.main("run", "--workload", "always-fails", "--results-dir", self.tmp, registry=registry)
        self.assertEqual(code, 1)
        self.assertIn("invalid", err)
        run, _ = results.load_run(self.only_run_dir(self.tmp))
        self.assertEqual(run["status"], "invalid")

    def test_dataset_option_replaces_the_scenario_dataset(self):
        # A directory without a manifest fails its integrity check: the run is invalid and names it.
        data = os.path.join(self.tmp, "not-a-dataset")
        os.mkdir(data)
        out_dir = os.path.join(self.tmp, "results")
        code, _, err = self.main("run", "--workload", "noop", "--dataset", data, "--results-dir", out_dir)
        self.assertEqual(code, 1)
        self.assertIn(data, err)
        run, _ = results.load_run(self.only_run_dir(out_dir))
        self.assertEqual(run["status"], "invalid")
        self.assertTrue(any("failed its integrity check" in r for r in run["invalid_reasons"]), run)

    def test_dataset_option_must_be_a_directory(self):
        code, _, err = self.main(
            "run", "--workload", "noop", "--dataset", os.path.join(self.tmp, "missing"), "--results-dir", self.tmp
        )
        self.assertEqual(code, 2)
        self.assertIn("--dataset", err)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_python_dash_m_benchmarks(self):
        proc = subprocess.run(
            [sys.executable, "-m", "benchmarks", "run", "--workload", "noop", "--results-dir", self.tmp],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        results.load_for_aggregation(self.only_run_dir(self.tmp))


if __name__ == "__main__":
    unittest.main()
