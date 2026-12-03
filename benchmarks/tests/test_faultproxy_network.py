"""Tests of the network faults of the proxy and of the side-effect checker (BENCH-010B).

The proxy tests put it in front of the fake upstream of ``test_faultproxy``,
which records every request that reached it: a fault *before* processing must
leave it untouched, a fault *after* processing must not.  The checker is tested
on synthetic directories.  The integration tests put the proxy between the
CloudFS extension and a real cloudfs-agent (skipped without them).
"""

import hashlib
import http.client
import json
import os
import shutil
import socket
import tempfile
import time
import unittest

from benchmarks.faultproxy import effects
from benchmarks.faultproxy import proxy as faultproxy
from benchmarks.faultproxy import rules
from benchmarks.runner import scenarios
from benchmarks.tests.test_faultproxy import EXTENSION, HAVE_AGENT, FakeUpstream, duckdb, request
from benchmarks.tests.test_runner import TempDirTest


def send(url, path="/v1/stat?path=/a", method="GET", body=None, timeout=5):
    """``("ok", status)`` or ``("error", exception class name)`` of one request through ``url``."""
    host, port = url.split("//")[1].split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
    try:
        conn.request(method, path, body=body)
        resp = conn.getresponse()
        resp.read()
        return "ok", resp.status
    except (OSError, http.client.HTTPException) as e:
        return "error", type(e).__name__
    finally:
        conn.close()


class NetworkRulesTest(unittest.TestCase):
    def test_new_actions_are_validated(self):
        for bad in (
            {"rules": [{"endpoint": "read", "action": "timeout"}]},  # hold_ms required
            {"rules": [{"endpoint": "read", "action": "timeout", "hold_ms": 10, "phase": "during"}]},
            {"rules": [{"endpoint": "read", "action": "reset", "hold_ms": 10}]},
            {"rules": [{"endpoint": "read", "action": "reset", "phase": "post"}]},
            {"rules": [{"endpoint": "read", "action": "lose_response", "phase": "pre"}]},
            {"rules": [{"endpoint": "read", "action": "delay", "delay_ms": 1, "phase": "pre"}]},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                rules.parse(bad)

    def test_each_action_has_its_phase(self):
        rs = rules.parse(
            {
                "rules": [
                    {"endpoint": "read", "action": "reset", "count": 1},
                    {"endpoint": "read", "action": "lose_response", "count": 1},
                    {"endpoint": "read", "action": "timeout", "hold_ms": 50, "count": 1},
                    {"endpoint": "read", "action": "timeout", "hold_ms": 50, "phase": "post", "count": 1},
                    {"endpoint": "read", "action": "respond", "status": 503, "count": 1},
                ]
            }
        )
        got = [rs.decide("GET", "/v1/read?path=/a") for _ in range(6)]
        self.assertEqual(
            [(d.action, d.phase) for d in got],
            [
                ("reset", "pre_processing"),
                ("lose_response", "post_processing"),
                ("timeout", "pre_processing"),
                ("timeout", "post_processing"),
                ("respond", "pre_processing"),
                ("forward", None),
            ],
        )
        self.assertEqual(got[2].hold_ms, 50)
        described = rs.describe()["rules"]
        self.assertEqual(
            described[3], {"endpoint": "read", "action": "timeout", "count": 1, "hold_ms": 50, "phase": "post"}
        )

    def test_intermittent_faults_repeat_with_the_seed(self):
        def sequence(seed):
            rs = rules.parse({"seed": seed, "rules": [{"endpoint": "*", "action": "reset", "probability": 0.3}]})
            return [rs.decide("GET", "/v1/read?path=/a").action for _ in range(200)]

        first = sequence(11)
        self.assertEqual(first, sequence(11))
        self.assertNotEqual(first, sequence(12))
        self.assertTrue(35 < first.count("reset") < 85, first.count("reset"))


class NetworkProxyTest(unittest.TestCase):
    def setUp(self):
        self.upstream = FakeUpstream()
        self.addCleanup(self.upstream.close)

    def start(self, data):
        p = faultproxy.FaultProxy(self.upstream.url, rules.parse(data)).start()
        self.addCleanup(p.stop)
        return p

    def test_reset_before_forwarding_never_reaches_the_agent(self):
        p = self.start({"rules": [{"endpoint": "stat", "action": "reset", "count": 1}]})
        self.assertEqual(send(p.url), ("error", "ConnectionResetError"))
        self.assertEqual(self.upstream.requests, [])
        self.assertEqual(send(p.url), ("ok", 200))
        self.assertEqual(len(self.upstream.requests), 1)
        entry = p.log[0]
        self.assertEqual((entry["action"], entry["fault"], entry["phase"]), ("injected", "reset", "pre_processing"))
        self.assertIsNone(entry["status"])

    def test_lost_response_reached_the_agent(self):
        p = self.start({"rules": [{"endpoint": "upload/chunk", "action": "lose_response", "count": 1}]})
        body = b"payload" * 1000
        self.assertEqual(send(p.url, "/v1/upload/chunk?session=s&offset=0", "PUT", body)[0], "error")
        # The agent received and applied the request; only its answer was lost.
        self.assertEqual(self.upstream.requests, [("PUT", "/v1/upload/chunk?session=s&offset=0", body)])
        entry = p.log[0]
        self.assertEqual(
            (entry["action"], entry["fault"], entry["phase"], entry["status"]),
            ("forwarded", "lose_response", "post_processing", 202),
        )
        self.assertEqual(send(p.url, "/v1/upload/chunk?session=s&offset=0", "PUT", body), ("ok", 202))
        self.assertEqual(len(self.upstream.requests), 2)

    def test_timeout_before_processing_holds_the_request(self):
        p = self.start({"rules": [{"endpoint": "stat", "action": "timeout", "hold_ms": 1500, "count": 1}]})
        start = time.monotonic()
        self.assertEqual(send(p.url, timeout=0.3), ("error", "TimeoutError"))
        self.assertLess(time.monotonic() - start, 1.4)
        self.assertEqual(self.upstream.requests, [])
        self.assertEqual((p.log[0]["fault"], p.log[0]["phase"]), ("timeout", "pre_processing"))

    def test_timeout_after_processing_withholds_the_answer(self):
        p = self.start(
            {"rules": [{"endpoint": "stat", "action": "timeout", "phase": "post", "hold_ms": 1500, "count": 1}]}
        )
        self.assertEqual(send(p.url, timeout=0.3), ("error", "TimeoutError"))
        time.sleep(0.2)
        self.assertEqual(len(self.upstream.requests), 1)
        self.assertEqual((p.log[0]["action"], p.log[0]["phase"]), ("forwarded", "post_processing"))
        self.assertEqual(p.log[0]["status"], 200)

    def test_a_held_connection_is_closed_without_an_answer(self):
        p = self.start({"rules": [{"endpoint": "stat", "action": "timeout", "hold_ms": 100, "count": 1}]})
        self.assertEqual(send(p.url, timeout=5), ("error", "RemoteDisconnected"))

    def test_intermittent_resets_are_the_same_on_two_runs(self):
        def outcomes():
            p = self.start({"seed": 5, "rules": [{"endpoint": "stat", "action": "reset", "probability": 0.3}]})
            got = [send(p.url)[0] for _ in range(30)]
            p.stop()
            return got, [e["fault"] for e in p.log]

        first, log = outcomes()
        second, _ = outcomes()
        self.assertEqual(first, second)
        self.assertIn("error", first)
        self.assertIn("ok", first)
        self.assertEqual([o == "error" for o in first], [f == "reset" for f in log])
        self.assertEqual(len(self.upstream.requests), 2 * first.count("ok"))

    def test_counts_separate_pre_and_post_processing(self):
        p = self.start(
            {
                "rules": [
                    {"endpoint": "stat", "action": "reset", "count": 2},
                    {"endpoint": "stat", "action": "lose_response", "count": 1},
                    {"endpoint": "stat", "action": "respond", "status": 429, "count": 1},
                ]
            }
        )
        for _ in range(5):
            send(p.url)
        self.assertEqual(
            p.counts(),
            {
                "requests": 5,
                "forwarded": 2,
                "injected": 3,
                "delayed": 0,
                "pre_processing": 3,
                "post_processing": 1,
                "resets": 2,
                "lost_responses": 1,
                "timeouts": 0,
            },
        )
        self.assertEqual(len(self.upstream.requests), 2)

    def test_stop_ends_held_connections(self):
        p = self.start({"rules": [{"endpoint": "stat", "action": "timeout", "hold_ms": 60000}]})
        s = socket.create_connection(("127.0.0.1", p.port))
        self.addCleanup(s.close)
        s.sendall(b"GET /v1/stat?path=/a HTTP/1.1\r\nHost: x\r\n\r\n")
        deadline = time.monotonic() + 5
        while not p.log and time.monotonic() < deadline:
            time.sleep(0.01)
        start = time.monotonic()
        p.stop()
        self.assertLess(time.monotonic() - start, 5)


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


class EffectsTest(TempDirTest):
    DATA = b"0123456789abcdef" * 100

    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "root")
        os.makedirs(self.root)
        self.want = {"out/a.csv": effects.Expected.of(self.DATA)}

    def test_a_whole_file_passes(self):
        write(os.path.join(self.root, "out", "a.csv"), self.DATA)
        self.assertEqual(effects.check(self.root, self.want), [])

    def test_content_written_twice_is_a_duplicate(self):
        write(os.path.join(self.root, "out", "a.csv"), self.DATA * 2)
        (problem,) = effects.check(self.root, self.want)
        self.assertEqual((problem.kind, problem.path), ("duplicated", "out/a.csv"))
        self.assertIn("2 times", problem.detail)

    def test_a_second_copy_is_a_duplicate(self):
        write(os.path.join(self.root, "out", "a.csv"), self.DATA)
        write(os.path.join(self.root, "out", "a (1).csv"), self.DATA)
        (problem,) = effects.check(self.root, self.want)
        self.assertEqual((problem.kind, problem.path), ("duplicated", "out/a (1).csv"))
        self.assertIn("out/a.csv", problem.detail)

    def test_a_cut_or_altered_file_is_corrupted(self):
        for data in (self.DATA[:-1], self.DATA[:-1] + b"X"):
            with self.subTest(size=len(data)):
                write(os.path.join(self.root, "out", "a.csv"), data)
                (problem,) = effects.check(self.root, self.want)
                self.assertEqual((problem.kind, problem.path), ("corrupted", "out/a.csv"))

    def test_missing_and_unexpected_files(self):
        write(os.path.join(self.root, "stray.bin"), b"x")
        kinds = sorted((p.kind, p.path) for p in effects.check(self.root, self.want))
        self.assertEqual(kinds, [("missing", "out/a.csv"), ("unexpected", "stray.bin")])

    def test_an_optional_file_may_be_absent_but_not_cut(self):
        want = {"out/a.csv": effects.Expected.of(self.DATA, optional=True)}
        self.assertEqual(effects.check(self.root, want), [])
        write(os.path.join(self.root, "out", "a.csv"), self.DATA[:10])
        self.assertEqual([p.kind for p in effects.check(self.root, want)], ["corrupted"])

    def test_expected_from_a_file_and_ignored_paths(self):
        ref = os.path.join(self.tmp, "ref.csv")
        write(ref, self.DATA)
        expected = effects.Expected.of_file(ref)
        self.assertEqual((expected.size, expected.sha256), (len(self.DATA), hashlib.sha256(self.DATA).hexdigest()))
        write(os.path.join(self.root, "out", "a.csv"), self.DATA)
        write(os.path.join(self.root, "input.bin"), b"input")
        self.assertEqual(effects.check(self.root, self.want, ignore={"input.bin"}), [])


def _quote(s):
    return "'" + s.replace("'", "''") + "'"


@unittest.skipUnless(duckdb is not None, "needs the duckdb package")
@unittest.skipUnless(EXTENSION, "needs the CloudFS extension: set CLOUDFS_EXTENSION or run make release")
@unittest.skipUnless(HAVE_AGENT, "needs $CLOUDFS_AGENT or Go to build agent/")
class NetworkFaultsAgainstTheAgentTest(TempDirTest):
    """The extension through the proxy to a real agent: attempts, phases and side effects."""

    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "root")
        os.makedirs(self.root)
        self.agent = scenarios.AgentProcess(scenarios.find_agent(self.tmp), self.root, self.tmp)
        self.addCleanup(self.agent.stop)
        self.agent.wait_ready()

    def proxy(self, data):
        p = faultproxy.FaultProxy(self.agent.url, rules.parse(data)).start()
        self.addCleanup(p.stop)
        return p

    def connect(self):
        con = duckdb.connect(config={"allow_unsigned_extensions": "true"})
        self.addCleanup(con.close)
        con.execute(f"LOAD {_quote(EXTENSION)}")
        con.execute(f"CREATE SECRET net (TYPE vfs, TOKEN {_quote(self.agent.token)})")
        con.execute("SET cloudfs_metrics = true")
        con.execute("SELECT cloudfs_metrics_reset()").fetchall()
        return con

    def metrics(self, con):
        return json.loads(con.execute("SELECT cloudfs_metrics_snapshot()").fetchone()[0])["metrics"]

    def reference(self, con, query, name, optional=False):
        path = os.path.join(self.tmp, "ref-" + name)
        con.execute(f"COPY ({query}) TO {_quote(path)}")
        return effects.Expected.of_file(path, optional=optional)

    def test_a_reset_read_is_retried_and_every_attempt_is_counted(self):
        data = os.urandom(200_000)
        write(os.path.join(self.root, "a.bin"), data)
        p = self.proxy({"rules": [{"endpoint": "read", "action": "reset", "count": 1}]})
        con = self.connect()
        mark = p.mark()
        (digest,) = con.execute(f"SELECT sha256(content) FROM read_blob('vfs://127.0.0.1:{p.port}/a.bin')").fetchone()
        self.assertEqual(digest, hashlib.sha256(data).hexdigest())
        counts = p.counts(mark)
        self.assertEqual(counts["resets"], 1)
        self.assertEqual(counts["pre_processing"], 1)
        self.assertEqual(counts["requests"], self.metrics(con)["http_attempts_total"])

    def test_a_lost_finish_response_leaves_no_duplicate_or_corrupt_file(self):
        p = self.proxy({"rules": [{"endpoint": "upload/finish", "action": "lose_response", "count": 1}]})
        con = self.connect()
        query = "SELECT range AS i FROM range(1000)"
        want = {"finish.csv": self.reference(con, query, "finish.csv", optional=True)}
        con.execute("SELECT cloudfs_metrics_reset()").fetchall()
        mark = p.mark()
        with self.assertRaises(duckdb.Error):
            con.execute(f"COPY ({query}) TO 'vfs://127.0.0.1:{p.port}/finish.csv'")
        log = p.log[mark:]
        finishes = [e for e in log if e["endpoint"] == "upload/finish"]
        self.assertEqual(len(finishes), 1, "the finish was sent again after it took effect")
        # The agent finished the upload (2xx) before the answer was lost.
        self.assertEqual(finishes[0]["phase"], "post_processing")
        self.assertIn(finishes[0]["status"], (200, 201))
        self.assertEqual(p.counts(mark)["requests"], self.metrics(con)["http_attempts_total"])
        self.assertEqual(effects.check(self.root, want), [])

    def test_a_lost_chunk_response_is_replayed_without_duplicating_data(self):
        p = self.proxy({"rules": [{"endpoint": "upload/chunk", "action": "lose_response", "count": 1}]})
        con = self.connect()
        query = "SELECT range AS i, repeat('x', 100) AS pad FROM range(100000)"
        want = {"chunk.csv": self.reference(con, query, "chunk.csv")}
        con.execute("SELECT cloudfs_metrics_reset()").fetchall()
        mark = p.mark()
        con.execute(f"COPY ({query}) TO 'vfs://127.0.0.1:{p.port}/chunk.csv'")
        chunks = [e for e in p.log[mark:] if e["endpoint"] == "upload/chunk"]
        self.assertEqual([e["phase"] for e in chunks], ["post_processing", None])
        self.assertEqual(p.counts(mark)["requests"], self.metrics(con)["http_attempts_total"])
        self.assertEqual(effects.check(self.root, want), [])


if __name__ == "__main__":
    unittest.main()
