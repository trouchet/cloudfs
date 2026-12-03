"""Tests of the fault-injection proxy and the ``faults`` scenario key (BENCH-010A).

Most tests put the proxy in front of a fake HTTP upstream on loopback.  The
runner test starts a real cloudfs-agent (``$CLOUDFS_AGENT`` or Go); the test
that compares the proxy's log with ``http_attempts_total`` also needs the
CloudFS extension and the ``duckdb`` package.  Each is skipped without them.
"""

import contextlib
import email.utils
import hashlib
import http.client
import http.server
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from benchmarks.datasets import files
from benchmarks.faultproxy import proxy as faultproxy
from benchmarks.faultproxy import rules
from benchmarks.runner import cli, config, environment, execute, scenarios, workload
from benchmarks.tests.test_runner import FAKE_PROVENANCE, TempDirTest, run_config

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import duckdb
except ImportError:  # pragma: no cover - depends on the environment
    duckdb = None


def _agent_available():
    if os.environ.get("CLOUDFS_AGENT"):
        return os.path.isfile(os.environ["CLOUDFS_AGENT"])
    return shutil.which("go") is not None


HAVE_AGENT = _agent_available()
EXTENSION = environment.find_extension(REPO_ROOT)

BIG = bytes(range(256)) * (5 * 1024 * 4)  # 5 MiB


class FakeUpstream:
    """An HTTP server on loopback that counts what reaches it."""

    def __init__(self):
        self.requests = []
        upstream = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _answer(self, status, body):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                upstream.requests.append(("GET", self.path, b""))
                self._answer(200, BIG if self.path.startswith("/v1/read") else b'{"status":"ok"}')

            def do_PUT(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                upstream.requests.append(("PUT", self.path, body))
                self._answer(202, hashlib.sha256(body).hexdigest().encode())

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def request(url, method="GET", path="/v1/stat?path=/a", body=None):
    """(status, headers, body) of one request through ``url``."""
    host, port = url.split("//")[1].split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=30)
    try:
        conn.request(method, path, body=body)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


class ProxyTest(unittest.TestCase):
    def setUp(self):
        self.upstream = FakeUpstream()
        self.addCleanup(self.upstream.close)

    def start(self, data):
        p = faultproxy.FaultProxy(self.upstream.url, rules.parse(data)).start()
        self.addCleanup(p.stop)
        return p

    # -- rules -------------------------------------------------------------

    def test_endpoint_category(self):
        self.assertEqual(rules.endpoint_category("/v1/read?path=/a"), "read")
        self.assertEqual(rules.endpoint_category("/v1/upload/chunk?session=x&offset=0"), "upload/chunk")
        self.assertEqual(rules.endpoint_category("/elsewhere"), "other")

    def test_invalid_rules_are_refused(self):
        for bad in (
            {"rules": [{"endpoint": "read", "action": "explode"}]},
            {"rules": [{"endpoint": "read", "action": "respond", "status": 500}]},
            {"rules": [{"endpoint": "read", "action": "respond", "status": 429, "probability": 1.5}]},
            {"rules": [{"endpoint": "read", "action": "delay"}]},
            {"rules": [{"endpoint": "read", "action": "respond", "status": 429, "retry_after_format": "minutes"}]},
            {"rules": [{"endpoint": "read", "action": "forward", "colour": "red"}]},
            {"seed": "x"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                rules.parse(bad)

    def test_decisions_are_reproducible_from_the_seed(self):
        def actions(seed):
            rs = rules.parse(
                {"seed": seed, "rules": [{"endpoint": "read", "action": "respond", "status": 503, "probability": 0.3}]}
            )
            return [rs.decide("GET", "/v1/read?path=/a").action for _ in range(200)]

        first = actions(7)
        self.assertEqual(first, actions(7))
        self.assertNotEqual(first, actions(8))
        self.assertTrue(20 < first.count("respond") < 100, first.count("respond"))

    def test_count_limits_a_rule_and_other_endpoints_pass(self):
        rs = rules.parse({"rules": [{"endpoint": "read", "action": "respond", "status": 429, "count": 2}]})
        got = [rs.decide("GET", p).action for p in ("/v1/stat", "/v1/read", "/v1/read", "/v1/read", "/v1/list")]
        self.assertEqual(got, ["forward", "respond", "respond", "forward", "forward"])

    def test_load_reads_a_toml_file(self):
        path = os.path.join(tempfile.mkdtemp(), "faults.toml")
        self.addCleanup(shutil.rmtree, os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as f:
            f.write('seed = 3\n[[rules]]\nendpoint = ["read", "stat"]\naction = "delay"\ndelay_ms = 5\n')
        rs = rules.load(path)
        self.assertEqual(rs.seed, 3)
        self.assertEqual(rs.decide("GET", "/v1/stat").delay_ms, 5)
        described = rs.describe()
        self.assertEqual(described["seed"], 3)
        self.assertEqual(described["rules"][0]["endpoint"], ["read", "stat"])

    # -- proxy -------------------------------------------------------------

    def test_retry_after_in_seconds(self):
        p = self.start(
            {"rules": [{"endpoint": "stat", "action": "respond", "status": 429, "retry_after": 2, "count": 1}]}
        )
        status, headers, _ = request(p.url)
        self.assertEqual(status, 429)
        self.assertEqual(headers["Retry-After"], "2")

    def test_retry_after_as_http_date(self):
        p = self.start(
            {
                "rules": [
                    {
                        "endpoint": "stat",
                        "action": "respond",
                        "status": 503,
                        "retry_after": 2,
                        "retry_after_format": "http-date",
                    }
                ]
            }
        )
        status, headers, _ = request(p.url)
        self.assertEqual(status, 503)
        when = email.utils.parsedate_to_datetime(headers["Retry-After"])
        self.assertTrue(headers["Retry-After"].endswith("GMT"), headers["Retry-After"])
        self.assertGreaterEqual(when.timestamp(), time.time() - 1)
        self.assertNotIn("Retry-After", request(p.url, path="/v1/list")[1])

    def test_injected_responses_never_reach_the_agent(self):
        p = self.start({"rules": [{"endpoint": "stat", "action": "respond", "status": 429, "count": 2}]})
        statuses = [request(p.url)[0] for _ in range(4)]
        self.assertEqual(statuses, [429, 429, 200, 200])
        self.assertEqual(len(self.upstream.requests), 2)
        self.assertEqual([e["action"] for e in p.log], ["injected", "injected", "forwarded", "forwarded"])
        self.assertEqual([e["status"] for e in p.log], statuses)
        self.assertEqual(p.log[0]["rule"], 0)
        self.assertIsNone(p.log[2]["rule"])

    def test_log_matches_the_client_requests(self):
        p = self.start({})
        sent = [("GET", "/v1/stat?path=/a"), ("GET", "/v1/list?path=/"), ("PUT", "/v1/upload/chunk?offset=0")]
        for method, path in sent:
            request(p.url, method, path, body=b"x" if method == "PUT" else None)
        self.assertEqual(
            [(e["method"], e["endpoint"]) for e in p.log], [(m, rules.endpoint_category(q)) for m, q in sent]
        )
        self.assertEqual([e["seq"] for e in p.log], [0, 1, 2])
        self.assertEqual(
            p.counts(),
            {
                "requests": 3,
                "forwarded": 3,
                "injected": 0,
                "delayed": 0,
                "pre_processing": 0,
                "post_processing": 0,
                "resets": 0,
                "lost_responses": 0,
                "timeouts": 0,
            },
        )

    def test_delay_is_applied_before_forwarding(self):
        p = self.start({"rules": [{"endpoint": "stat", "action": "delay", "delay_ms": 200}]})
        start = time.monotonic()
        status, _, _ = request(p.url)
        self.assertGreaterEqual(time.monotonic() - start, 0.2)
        self.assertEqual(status, 200)
        self.assertEqual(p.log[0]["action"], "forwarded")
        self.assertEqual(p.log[0]["delay_ms"], 200)
        self.assertEqual(p.counts()["delayed"], 1)

    def test_bodies_are_relayed_intact(self):
        p = self.start({})
        status, _, body = request(p.url, path="/v1/read?path=/big")
        self.assertEqual(status, 200)
        self.assertEqual(hashlib.sha256(body).hexdigest(), hashlib.sha256(BIG).hexdigest())
        payload = os.urandom(3 * 1024 * 1024)
        status, _, body = request(p.url, "PUT", "/v1/upload/chunk?session=s&offset=0", body=payload)
        self.assertEqual(status, 202)
        self.assertEqual(body.decode(), hashlib.sha256(payload).hexdigest())

    def test_counts_since_a_mark(self):
        p = self.start({"rules": [{"endpoint": "stat", "action": "respond", "status": 503, "count": 1}]})
        request(p.url)
        mark = p.mark()
        request(p.url)
        request(p.url)
        self.assertEqual(
            p.counts(mark),
            {
                "requests": 2,
                "forwarded": 2,
                "injected": 0,
                "delayed": 0,
                "pre_processing": 0,
                "post_processing": 0,
                "resets": 0,
                "lost_responses": 0,
                "timeouts": 0,
            },
        )

    def test_only_a_loopback_or_the_configured_endpoint_is_accepted_upstream(self):
        rs = rules.parse({})
        for url in (
            "http://example.com:80",
            "http://10.0.0.5:8080",
            "https://graph.microsoft.com",
            "ftp://127.0.0.1:1",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                faultproxy.FaultProxy(url, rs)
        for url in ("http://127.0.0.1:9", "http://localhost:9", "http://[::1]:9"):
            faultproxy.FaultProxy(url, rs)  # accepted; not started
        faultproxy.FaultProxy("http://10.0.0.5:8080", rs, allowed_upstream="http://10.0.0.5:8080")


class FaultsConfigTest(TempDirTest):
    def write(self, name, text):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def test_faults_is_resolved_against_the_config_file(self):
        self.write("f.toml", "")
        path = self.write(
            "c.toml",
            '[profiles.p]\nwarmup = 0\nsamples = 1\n[scenarios.s]\ntopology = "vfs-local"\nfaults = "f.toml"\n',
        )
        cfg = config.load(path, scenario="s", profile="p")
        self.assertEqual(cfg.faults, os.path.join(self.tmp, "f.toml"))

    def test_faults_only_with_vfs_local(self):
        with self.assertRaises(config.ConfigError) as caught:
            config.parse(
                {"profiles": {"p": {"warmup": 0, "samples": 1}}, "scenarios": {"s": {"faults": "f.toml"}}},
                scenario="s",
                profile="p",
            )
        self.assertEqual(caught.exception.key, "scenarios.s.faults")

    def test_bundled_config_has_the_proxy_scenario(self):
        cfg = config.load(scenario="vfs-local-proxy", profile="smoke")
        self.assertEqual(cfg.topology, "vfs-local")
        self.assertTrue(os.path.isfile(cfg.faults), cfg.faults)
        rules.load(cfg.faults)

    def test_cli_rejects_a_bad_faults_file_and_a_topology_without_agent(self):
        bad = self.write("bad.toml", '[[rules]]\naction = "explode"\n')
        for argv in (
            ["--scenario", "vfs-local-proxy", "--faults", bad],
            ["--scenario", "default", "--faults", bad],
            ["--scenario", "vfs-local-proxy", "--faults", os.path.join(self.tmp, "missing.toml")],
        ):
            err = io.StringIO()
            with self.subTest(argv=argv), contextlib.redirect_stderr(err):
                code = cli.main(["run", "--workload", "noop", "--results-dir", self.tmp] + argv)
                self.assertEqual(code, 2, err.getvalue())

    def test_faults_prefix_is_reserved(self):
        class Cheat(workload.Workload):
            id = "cheat"

            def run_sample(self, ctx):
                return workload.Output(None, {"faults.injected": 1})

            def verify(self, ctx, output):
                return workload.Correctness(True)

        with self.assertRaises(TypeError):
            execute._iterate(Cheat(), execute.Context(run_id="r", config=run_config(), params={}, workdir=self.tmp))


@unittest.skipUnless(HAVE_AGENT, "needs $CLOUDFS_AGENT or Go to build agent/")
class ProxyScenarioTest(TempDirTest):
    @classmethod
    def setUpClass(cls):
        cls.bin_dir = tempfile.mkdtemp(prefix="bench-agent-")
        cls.agent = scenarios.find_agent(cls.bin_dir)
        cls.env = mock.patch.dict(os.environ, {"CLOUDFS_AGENT": cls.agent})
        cls.env.start()

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        shutil.rmtree(cls.bin_dir)

    def test_run_through_the_proxy_records_rules_and_attempts(self):
        data = os.path.join(self.tmp, "data")
        files.generate(data, 1, {"id": "t", "binary": [{"path": "a.bin", "size": 100}]})
        faults = os.path.join(self.tmp, "faults.toml")
        with open(faults, "w", encoding="utf-8") as f:
            f.write('seed = 1\n[[rules]]\nendpoint = "stat"\naction = "respond"\nstatus = 429\ncount = 1\n')

        class Stat(workload.Workload):
            id = "stat"

            def run_sample(self, ctx):
                return [request(ctx.endpoint.url, path="/v1/stat?path=/a.bin")[0] for _ in range(2)]

            def verify(self, ctx, output):
                return workload.Correctness(True)

        cfg = config.RunConfig(
            **{**run_config(warmup=0, samples=2).__dict__, "topology": "vfs-local", "dataset": data, "faults": faults}
        )
        run_dir = execute.run(cfg, Stat(), os.path.join(self.tmp, "results"), provenance=lambda: FAKE_PROVENANCE)

        with open(os.path.join(run_dir, environment.ENVIRONMENT_FILE), encoding="utf-8") as f:
            env = json.load(f)
        with open(os.path.join(run_dir, "faults.json"), encoding="utf-8") as f:
            recorded = json.load(f)
        with open(os.path.join(run_dir, "faults.jsonl"), encoding="utf-8") as f:
            log = [json.loads(line) for line in f]
        with open(os.path.join(run_dir, "samples.jsonl"), encoding="utf-8") as f:
            samples = [json.loads(line) for line in f]

        # The workload reached the agent through the proxy.
        self.assertEqual(env["endpoint"]["url"], recorded["proxy_url"])
        self.assertNotEqual(recorded["upstream"], recorded["proxy_url"])
        self.assertEqual(recorded["source"], faults)
        self.assertEqual(recorded["seed"], 1)
        self.assertEqual(recorded["rules"][0]["status"], 429)
        self.assertEqual(
            recorded["counts"],
            {
                "requests": 4,
                "forwarded": 3,
                "injected": 1,
                "delayed": 0,
                "pre_processing": 1,
                "post_processing": 0,
                "resets": 0,
                "lost_responses": 0,
                "timeouts": 0,
            },
        )
        self.assertEqual([e["action"] for e in log], ["injected", "forwarded", "forwarded", "forwarded"])
        self.assertEqual([s["metrics"]["faults.injected"] for s in samples], [1, 0])
        self.assertEqual([s["metrics"]["faults.requests"] for s in samples], [2, 2])


@unittest.skipUnless(duckdb is not None, "needs the duckdb package")
@unittest.skipUnless(EXTENSION, "needs the CloudFS extension: set CLOUDFS_EXTENSION or run make release")
@unittest.skipUnless(HAVE_AGENT, "needs $CLOUDFS_AGENT or Go to build agent/")
class ProxyAttemptsMatchMetricsTest(TempDirTest):
    def test_proxy_log_equals_http_attempts_total(self):
        root = os.path.join(self.tmp, "root")
        os.makedirs(root)
        with open(os.path.join(root, "a.bin"), "wb") as f:
            f.write(os.urandom(100_000))
        agent = scenarios.AgentProcess(scenarios.find_agent(self.tmp), root, self.tmp)
        self.addCleanup(agent.stop)
        agent.wait_ready()
        rs = rules.parse(
            {"rules": [{"endpoint": "read", "action": "respond", "status": 429, "retry_after": 0, "count": 2}]}
        )
        p = faultproxy.FaultProxy(agent.url, rs).start()
        self.addCleanup(p.stop)

        con = duckdb.connect(config={"allow_unsigned_extensions": "true"})
        self.addCleanup(con.close)
        con.execute(f"LOAD '{EXTENSION}'")
        con.execute(f"CREATE SECRET fp (TYPE vfs, TOKEN '{agent.token}')")
        con.execute("SET cloudfs_metrics = true")
        con.execute("SELECT cloudfs_metrics_reset()").fetchall()
        mark = p.mark()
        size = con.execute(f"SELECT octet_length(content) FROM read_blob('vfs://127.0.0.1:{p.port}/a.bin')").fetchone()
        metrics = json.loads(con.execute("SELECT cloudfs_metrics_snapshot()").fetchone()[0])["metrics"]

        self.assertEqual(size[0], 100_000)
        counts = p.counts(mark)
        self.assertEqual(counts["injected"], 2)
        self.assertEqual(counts["requests"], metrics["http_attempts_total"])
        self.assertEqual(metrics["http_429_total"], 2)


if __name__ == "__main__":
    unittest.main()
