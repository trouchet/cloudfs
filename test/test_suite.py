#!/usr/bin/env python3
"""
cloudfs integration tests.

Exercises the extension end to end through the VFS backend, the only provider
that can be tested without cloud credentials: a real cloudfs-agent serves a
temporary directory and DuckDB reads, lists and writes through vfs:// URLs.

Run:
    make release
    python3 test/test_suite.py            # all tests
    python3 test/test_suite.py -k upload  # a subset (unittest options apply)

Requirements:
    - the DuckDB Python package, same version as the extension was built for
    - Go, unless CLOUDFS_AGENT points at a prebuilt cloudfs-agent

Environment:
    CLOUDFS_EXTENSION   path to cloudfs.duckdb_extension
                        (default: build/release/extension/cloudfs/...)
    CLOUDFS_AGENT       path to a cloudfs-agent binary
                        (default: built from agent/ into a temporary directory)
"""

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import duckdb

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN = "integration-test-token"  # pragma: allowlist secret


def find_extension():
    candidates = [
        os.environ.get("CLOUDFS_EXTENSION"),
        os.path.join(PROJ, "build", "release", "extension", "cloudfs", "cloudfs.duckdb_extension"),
        os.path.join(PROJ, "build", "debug", "extension", "cloudfs", "cloudfs.duckdb_extension"),
        os.path.join(PROJ, "cloudfs.duckdb_extension"),
    ]
    for path in candidates:
        if path and os.path.exists(path):
            # Absolute: tests that run a query in a child process start it in
            # another directory, where a relative CLOUDFS_EXTENSION (as CI
            # sets it) would not load.
            return os.path.abspath(path)
    sys.exit("cloudfs.duckdb_extension not found: run `make release` or set CLOUDFS_EXTENSION")


def find_agent(workdir):
    agent = os.environ.get("CLOUDFS_AGENT")
    if agent:
        if not os.path.exists(agent):
            sys.exit(f"CLOUDFS_AGENT does not exist: {agent}")
        return agent
    agent = os.path.join(workdir, "cloudfs-agent")
    try:
        subprocess.run(["go", "build", "-o", agent, "."], cwd=os.path.join(PROJ, "agent"), check=True)
    except (OSError, subprocess.CalledProcessError) as e:
        sys.exit(f"could not build cloudfs-agent ({e}); install Go or set CLOUDFS_AGENT")
    return agent


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Agent:
    """A cloudfs-agent process serving `root` on a free local port."""

    def __init__(self, binary, root, token=TOKEN, extra_args=(), port=None):
        self.root = root
        self.port = port or free_port()
        self.base = f"vfs://127.0.0.1:{self.port}"
        self.proc = subprocess.Popen(
            [binary, "--token", token, "--port", str(self.port), "--root", root, *extra_args],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return
            except OSError:
                if self.proc.poll() is not None:
                    raise RuntimeError("cloudfs-agent exited during startup")
                time.sleep(0.05)
        raise RuntimeError("cloudfs-agent did not start listening")

    def stop(self):
        self.proc.terminate()
        self.proc.wait(timeout=10)


def connect(config=None):
    cfg = {"allow_unsigned_extensions": "true"}
    cfg.update(config or {})
    con = duckdb.connect(config=cfg)
    con.execute(f"LOAD '{EXTENSION}'")
    return con


def write_file(root, rel, content):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    mode = "wb" if isinstance(content, bytes) else "w"
    with open(path, mode) as f:
        f.write(content)


WORKDIR = tempfile.mkdtemp(prefix="cloudfs-test-")
EXTENSION = find_extension()
AGENT_BIN = find_agent(WORKDIR)


class CloudfsTest(unittest.TestCase):
    """Base class: one agent over a fresh tree, one connection with a secret."""

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(dir=WORKDIR)
        cls.populate(cls.root)
        cls.agent = Agent(AGENT_BIN, cls.root)
        cls.base = cls.agent.base
        cls.con = connect()
        cls.con.execute(f"CREATE SECRET vfs_main (TYPE vfs, TOKEN '{TOKEN}')")

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        cls.agent.stop()

    @classmethod
    def populate(cls, root):
        pass

    def q(self, sql):
        return self.con.execute(sql).fetchall()

    def assertFails(self, sql, *fragments, con=None):
        """The statement must fail and its message contain every fragment."""
        with self.assertRaises(duckdb.Error) as ctx:
            (con or self.con).execute(sql).fetchall()
        message = str(ctx.exception)
        for fragment in fragments:
            self.assertIn(fragment, message)
        return message


class BasicsTest(unittest.TestCase):
    def setUp(self):
        self.con = connect()

    def tearDown(self):
        self.con.close()

    def test_version_and_providers(self):
        self.assertIn("cloudfs", self.con.execute("SELECT cloudfs_version()").fetchone()[0])
        providers = self.con.execute("SELECT cloudfs_providers()").fetchone()[0]
        for scheme in ["spfs", "odfs", "gdfs", "dbxfs", "sftp", "vfs"]:
            self.assertIn(scheme, providers)

    def test_clear_cache(self):
        self.assertIn("OK", self.con.execute("SELECT cloudfs_clear_cache()").fetchone()[0])
        self.assertIn("OK", self.con.execute("SELECT cloudfs_clear_cache('vfs')").fetchone()[0])

    def test_every_secret_provider_can_be_created(self):
        cases = [
            ("sharepoint", "oauth", ""),
            ("sharepoint", "token", "TOKEN 'x'"),
            ("sharepoint", "client_credentials", "TENANT_ID 't', CLIENT_ID 'c', CLIENT_SECRET 's'"),
            ("onedrive", "oauth", ""),
            ("onedrive", "token", "TOKEN 'x'"),
            ("onedrive", "client_credentials", "TENANT_ID 't', CLIENT_ID 'c', CLIENT_SECRET 's'"),
            ("gdrive", "oauth", "CLIENT_ID 'c', CLIENT_SECRET 's'"),
            ("gdrive", "service_account", "KEY_JSON '{\"client_email\":\"a@b\"}'"),
            ("gdrive", "token", "TOKEN 'x'"),
            ("dropbox", "oauth", "APP_KEY 'k', APP_SECRET 's'"),
            ("dropbox", "token", "TOKEN 'x'"),
            ("sftp", "keyfile", "KEY_PATH '/nonexistent/id_rsa'"),
            ("sftp", "agent", ""),
            ("sftp", "password", "PASSWORD 'p'"),
            ("vfs", "token", "TOKEN 'x'"),
        ]
        for type_, provider, options in cases:
            with self.subTest(type=type_, provider=provider):
                opts = f", {options}" if options else ""
                self.con.execute(f"CREATE OR REPLACE SECRET s (TYPE {type_}, PROVIDER {provider}{opts})")
                row = self.con.execute("SELECT type, provider FROM duckdb_secrets() WHERE name = 's'").fetchone()
                self.assertEqual(row, (type_, provider))

    def test_secret_validation_and_redaction(self):
        with self.assertRaises(duckdb.Error) as ctx:
            self.con.execute("CREATE SECRET bad (TYPE vfs, TOKEN '')")
        self.assertIn("TOKEN required", str(ctx.exception))
        self.con.execute("CREATE SECRET red (TYPE vfs, TOKEN 'do-not-show-this')")
        shown = self.con.execute("SELECT secret_string FROM duckdb_secrets() WHERE name = 'red'").fetchone()[0]
        self.assertNotIn("do-not-show-this", shown)


class ReadTest(CloudfsTest):
    @classmethod
    def populate(cls, root):
        write_file(root, "data/hello.txt", "hello cloudfs\n")
        write_file(root, "data/a.csv", "n\n1\n2\n")
        write_file(root, "data/sub/b.csv", "n\n10\n")
        write_file(root, "data/sub/deep/c.csv", "n\n100\n")
        write_file(root, "data/sub/notes.txt", "x")
        os.makedirs(os.path.join(root, "data", "empty"))
        local = duckdb.connect()
        for name, rows in [("rows.parquet", 50), ("rows2.parquet", 30)]:
            path = os.path.join(root, "data", name)
            local.execute(f"COPY (SELECT i FROM range({rows}) t(i)) TO '{path}' (FORMAT parquet)")
        # A folder larger than one agent page (1000 entries).
        for i in range(1205):
            write_file(root, f"many/f{i:04d}.csv", f"n\n{i}\n")
        local.close()

    def test_read_text(self):
        self.assertEqual(self.q(f"SELECT content FROM read_text('{self.base}/data/hello.txt')"), [("hello cloudfs\n",)])

    def test_read_csv_and_parquet(self):
        self.assertEqual(self.q(f"SELECT sum(n) FROM read_csv('{self.base}/data/a.csv')"), [(3,)])
        self.assertEqual(self.q(f"SELECT count(*) FROM '{self.base}/data/rows.parquet'"), [(50,)])

    def test_glob(self):
        self.assertEqual(self.q(f"SELECT count(*) FROM read_parquet('{self.base}/data/*.parquet')"), [(80,)])

    def test_glob_recursive_reaches_nested_folders(self):
        self.assertEqual(self.q(f"SELECT sum(n) FROM read_csv('{self.base}/data/**/*.csv')"), [(113,)])
        files = self.q(f"SELECT file FROM glob('{self.base}/data/**/*.csv') ORDER BY 1")
        self.assertEqual(
            [f[0].replace(self.base, "") for f in files],
            ["/data/a.csv", "/data/sub/b.csv", "/data/sub/deep/c.csv"],
        )

    def test_glob_paginated_folder(self):
        rows = self.q(f"SELECT count(*), sum(n) FROM read_csv('{self.base}/many/*.csv')")
        self.assertEqual(rows, [(1205, sum(range(1205)))])

    def test_glob_without_match_is_not_an_access_error(self):
        self.assertFails(f"SELECT * FROM read_csv('{self.base}/data/*.nope')", "No files found")
        self.assertFails(f"SELECT * FROM read_csv('{self.base}/missing/*.csv')", "No files found")

    def test_ls(self):
        rows = dict(self.q(f"SELECT name, type FROM ls('{self.base}/data/')"))
        self.assertEqual(
            rows,
            {
                "hello.txt": "file",
                "a.csv": "file",
                "rows.parquet": "file",
                "rows2.parquet": "file",
                "sub": "directory",
                "empty": "directory",
            },
        )
        sizes = self.q(f"SELECT size, size_pretty FROM ls('{self.base}/data/') WHERE name = 'hello.txt'")
        self.assertEqual(sizes[0][0], len("hello cloudfs\n"))
        self.assertTrue(sizes[0][1])

    def test_ls_recursive_lists_everything_once(self):
        rows = self.q(f"SELECT url, type FROM ls('{self.base}/data/', recursive := true)")
        urls = [r[0].replace(self.base, "") for r in rows]
        self.assertEqual(len(urls), len(set(urls)), "duplicate rows")
        self.assertEqual(
            sorted(urls),
            sorted(
                [
                    "/data/hello.txt",
                    "/data/a.csv",
                    "/data/rows.parquet",
                    "/data/rows2.parquet",
                    "/data/empty",
                    "/data/sub",
                    "/data/sub/b.csv",
                    "/data/sub/notes.txt",
                    "/data/sub/deep",
                    "/data/sub/deep/c.csv",
                ]
            ),
        )

    def test_ls_pattern(self):
        names = {
            r[0]
            for r in self.q(f"SELECT name FROM ls('{self.base}/data/', pattern := '*.parquet') WHERE type = 'file'")
        }
        self.assertEqual(names, {"rows.parquet", "rows2.parquet"})

    def test_ls_paginated_and_empty_folders(self):
        self.assertEqual(self.q(f"SELECT count(*) FROM ls('{self.base}/many/')"), [(1205,)])
        self.assertEqual(self.q(f"SELECT count(*) FROM ls('{self.base}/data/empty/')"), [(0,)])

    def test_stat(self):
        self.assertEqual(
            self.q(f"SELECT name, type, size FROM stat('{self.base}/data/hello.txt')"),
            [("hello.txt", "file", len("hello cloudfs\n"))],
        )
        self.assertEqual(self.q(f"SELECT type FROM stat('{self.base}/data/sub')"), [("directory",)])
        self.assertFails(f"SELECT * FROM stat('{self.base}/data/nope.txt')", "not found")

    def test_du_rolls_up_subdirectories(self):
        rows = self.q(f"SELECT directory, file_count, total_size FROM du('{self.base}/data/')")
        by_dir = {r[0].replace(self.base, ""): (r[1], r[2]) for r in rows}
        self.assertEqual(set(by_dir), {"/data", "/data/empty", "/data/sub", "/data/sub/deep"})
        self.assertEqual(by_dir["/data/empty"], (0, 0))
        self.assertEqual(by_dir["/data/sub/deep"], (1, len("n\n100\n")))
        self.assertEqual(by_dir["/data/sub"], (3, len("n\n100\n") + len("n\n10\n") + 1))
        expected_files, expected_bytes = 0, 0
        for dirpath, _, filenames in os.walk(os.path.join(self.root, "data")):
            for name in filenames:
                expected_files += 1
                expected_bytes += os.path.getsize(os.path.join(dirpath, name))
        self.assertEqual(by_dir["/data"], (expected_files, expected_bytes))


class GlobPatternTest(CloudfsTest):
    """Wildcards outside the last segment and character classes (#49)."""

    @classmethod
    def populate(cls, root):
        write_file(root, "g/a/x.csv", "n\n1\n")
        write_file(root, "g/b/x.csv", "n\n2\n")
        write_file(root, "g/b/y.csv", "n\n4\n")
        write_file(root, "g/a/sub/z.csv", "n\n8\n")
        write_file(root, "g/ab1.csv", "n\n16\n")
        write_file(root, "g/c1.csv", "n\n32\n")
        write_file(root, "g/br[1].csv", "n\n64\n")
        local = duckdb.connect()
        for rel, rows in [("ano=2023/mes=01/p.parquet", 3), ("ano=2024/mes=02/p.parquet", 5)]:
            path = os.path.join(root, "hive", rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            local.execute(f"COPY (SELECT i FROM range({rows}) t(i)) TO '{path}' (FORMAT parquet)")
        local.close()

    def files(self, pattern):
        rows = self.q(f"SELECT file FROM glob('{self.base}/{pattern}') ORDER BY 1")
        return [r[0].replace(self.base + "/", "") for r in rows]

    def test_wildcard_folder_segment(self):
        self.assertEqual(self.files("g/*/x.csv"), ["g/a/x.csv", "g/b/x.csv"])
        self.assertEqual(self.q(f"SELECT sum(n) FROM read_csv('{self.base}/g/*/x.csv')"), [(3,)])

    def test_hive_partitions(self):
        rows = self.q(
            f"SELECT ano, mes, count(*) FROM read_parquet('{self.base}/hive/*/*/*.parquet', "
            "hive_partitioning := true) GROUP BY ALL ORDER BY ALL"
        )
        # DuckDB keeps a zero-padded partition value ("01") as text.
        self.assertEqual(rows, [(2023, "01", 3), (2024, "02", 5)])
        self.assertEqual(
            self.files("hive/ano=*/mes=*/*.parquet"),
            ["hive/ano=2023/mes=01/p.parquet", "hive/ano=2024/mes=02/p.parquet"],
        )

    def test_double_star_then_folder(self):
        self.assertEqual(self.files("g/**/sub/*.csv"), ["g/a/sub/z.csv"])

    def test_character_class(self):
        self.assertEqual(self.files("g/[ab]*.csv"), ["g/ab1.csv", "g/br[1].csv"])
        self.assertEqual(self.files("g/[!ab]*.csv"), ["g/c1.csv"])

    def test_name_with_brackets_is_read_by_its_own_name(self):
        self.assertEqual(self.q(f"SELECT n FROM read_csv('{self.base}/g/br[1].csv')"), [(64,)])

    def test_ls_pattern_character_class(self):
        names = sorted(
            r[0] for r in self.q(f"SELECT name FROM ls('{self.base}/g/', pattern := '[ab]*.csv') WHERE type = 'file'")
        )
        self.assertEqual(names, ["ab1.csv", "br[1].csv"])


class NamesTest(CloudfsTest):
    """File names with characters that need escaping in URLs and JSON."""

    NAMES = ["it's 50%#&.csv", 'q"uote.csv', "ação ñ.csv", "a}b]{.csv", "plus+equals=.csv"]

    @classmethod
    def populate(cls, root):
        for i, name in enumerate(cls.NAMES):
            write_file(root, f"my dir/{name}", f"n\n{i + 1}\n")

    def test_list_and_read(self):
        names = {r[0] for r in self.q(f"SELECT name FROM ls('{self.base}/my dir/')")}
        self.assertEqual(names, set(self.NAMES))
        total = self.q(f"SELECT sum(n) FROM read_csv('{self.base}/my dir/*.csv')")
        self.assertEqual(total, [(sum(range(1, len(self.NAMES) + 1)),)])
        for i, name in enumerate(self.NAMES):
            with self.subTest(name=name):
                url = f"{self.base}/my dir/{name}".replace("'", "''")
                self.assertEqual(self.q(f"SELECT n FROM read_csv('{url}')"), [(i + 1,)])

    def test_write(self):
        name = 'new {"file"} & ñ].csv'
        url = f"{self.base}/my dir/{name}"
        self.q(f"COPY (SELECT 7 AS n) TO '{url}'")
        self.assertEqual(self.q(f"SELECT n FROM read_csv('{url}')"), [(7,)])
        self.assertTrue(os.path.exists(os.path.join(self.root, "my dir", name)))


class WriteTest(CloudfsTest):
    @classmethod
    def populate(cls, root):
        os.makedirs(os.path.join(root, "out"))

    def test_csv_and_parquet_round_trip(self):
        self.q(f"COPY (SELECT 'a' AS c UNION ALL SELECT 'b') TO '{self.base}/out/small.parquet' (FORMAT parquet)")
        self.assertEqual(self.q(f"SELECT count(*) FROM '{self.base}/out/small.parquet'"), [(2,)])
        self.q(f"COPY (SELECT 42 AS n) TO '{self.base}/out/small.csv'")
        self.assertEqual(self.q(f"SELECT n FROM read_csv('{self.base}/out/small.csv')"), [(42,)])
        names = {r[0] for r in self.q(f"SELECT name FROM ls('{self.base}/out/')")}
        self.assertLessEqual({"small.parquet", "small.csv"}, names)

    def test_upload_spanning_many_chunks(self):
        # ~39 MB of CSV: several 8 MiB chunks, so the streaming path is used.
        rows = 300_000
        self.q(f"COPY (SELECT i AS id, repeat('x', 100) AS pad FROM range({rows}) t(i)) TO '{self.base}/out/big.csv'")
        size = os.path.getsize(os.path.join(self.root, "out", "big.csv"))
        self.assertGreater(size, 3 * 8 * 1024 * 1024)
        self.assertEqual(self.q(f"SELECT size FROM stat('{self.base}/out/big.csv')"), [(size,)])
        self.assertEqual(
            self.q(f"SELECT count(*), sum(id) FROM read_csv('{self.base}/out/big.csv')"),
            [(rows, rows * (rows - 1) // 2)],
        )

    def test_empty_file(self):
        self.q(f"COPY (SELECT 1 AS n WHERE false) TO '{self.base}/out/empty.csv' (HEADER false)")
        self.assertEqual(os.path.getsize(os.path.join(self.root, "out", "empty.csv")), 0)

    def test_overwrite_is_visible(self):
        url = f"{self.base}/out/over.csv"
        self.q(f"COPY (SELECT 1 AS n) TO '{url}'")
        self.assertEqual(self.q(f"SELECT n FROM read_csv('{url}')"), [(1,)])
        self.q(f"COPY (SELECT 2 AS n UNION ALL SELECT 3) TO '{url}'")
        self.assertEqual(self.q(f"SELECT sum(n) FROM read_csv('{url}')"), [(5,)])

    def test_missing_parent_folder(self):
        self.assertFails(
            f"COPY (SELECT 1 AS n) TO '{self.base}/no/such/dir/x.csv'",
            "parent folder does not exist",
            "/no/such/dir",
        )

    def test_write_failure_is_not_reported_as_a_missing_folder(self):
        """The parent folder is there; the token is wrong. Say so."""
        con = connect()
        try:
            con.execute("CREATE SECRET wrong (TYPE vfs, TOKEN 'not-the-token')")
            message = self.assertFails(f"COPY (SELECT 1 AS n) TO '{self.base}/out/denied.csv'", "403", con=con)
            self.assertNotIn("does not exist", message)
        finally:
            con.close()


class AgentStartupTest(unittest.TestCase):
    """The agent's safe defaults: loopback, a required root, no root in ping (#98)."""

    def start_and_fail(self, *args):
        proc = subprocess.run([AGENT_BIN, *args], capture_output=True, text=True, timeout=10)
        self.assertNotEqual(proc.returncode, 0, proc.stderr)
        return proc.stderr

    def test_root_is_required(self):
        self.assertIn("--root is required", self.start_and_fail("--token", TOKEN, "--port", str(free_port())))

    def test_plain_http_off_host_needs_an_opt_in(self):
        root = tempfile.mkdtemp(dir=WORKDIR)
        err = self.start_and_fail("--token", TOKEN, "--bind", "0.0.0.0", "--port", str(free_port()), "--root", root)
        self.assertIn("--allow-plaintext", err)

    def test_listens_on_loopback_only_and_ping_hides_the_root(self):
        root = tempfile.mkdtemp(dir=WORKDIR)
        agent = Agent(AGENT_BIN, root)
        try:
            with socket.create_connection(("127.0.0.1", agent.port), timeout=5) as s:
                auth = f"Authorization: Bearer {TOKEN}"  # pragma: allowlist secret
                s.sendall(f"GET /v1/ping HTTP/1.0\r\n{auth}\r\n\r\n".encode())
                reply = b""
                while chunk := s.recv(4096):
                    reply += chunk
            status, _, body = reply.decode().partition("\r\n\r\n")
            self.assertIn(" 200 ", status.splitlines()[0])
            self.assertEqual(sorted(json.loads(body)), ["status", "version"])
            self.assertNotIn(root, body)

            # Reaching it through another address of this host must fail.
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                probe.connect(("192.0.2.1", 9))  # no packet is sent
                own = probe.getsockname()[0]
            except OSError:
                own = None
            finally:
                probe.close()
            if own and not own.startswith("127."):
                with self.assertRaises(OSError):
                    socket.create_connection((own, agent.port), timeout=2).close()
        finally:
            agent.stop()


class UploadLimitTest(unittest.TestCase):
    def test_rejected_upload_leaves_no_partial_file(self):
        root = tempfile.mkdtemp(dir=WORKDIR)
        os.makedirs(os.path.join(root, "out"))
        agent = Agent(AGENT_BIN, root, extra_args=["--max-upload-mb", "10"])
        con = connect()
        try:
            con.execute(f"CREATE SECRET v (TYPE vfs, TOKEN '{TOKEN}')")
            with self.assertRaises(duckdb.Error) as ctx:
                con.execute(
                    f"COPY (SELECT i AS id, repeat('x', 100) AS pad FROM range(300000) t(i)) "
                    f"TO '{agent.base}/out/toobig.csv'"
                )
            self.assertIn("413", str(ctx.exception))
            self.assertEqual(os.listdir(os.path.join(root, "out")), [])
            con.execute(f"COPY (SELECT 1 AS n) TO '{agent.base}/out/ok.csv'")
            self.assertEqual(os.listdir(os.path.join(root, "out")), ["ok.csv"])
        finally:
            con.close()
            agent.stop()


class ExternalChangeTest(CloudfsTest):
    """A file rewritten on the server between two queries of one session (#105)."""

    def rewrite(self, rel, content):
        write_file(self.root, rel, content)

    def total(self, rel):
        return self.q(f"SELECT sum(x) FROM read_csv('{self.base}/{rel}')")[0][0]

    def test_file_that_grows_is_read_in_full(self):
        self.rewrite("grow.csv", "x\n1\n")
        self.assertEqual(self.total("grow.csv"), 1)
        self.rewrite("grow.csv", "x\n" + "".join(f"{i}\n" for i in range(1, 11)))
        self.assertEqual(self.total("grow.csv"), 55)

    def test_file_that_shrinks_is_read_in_full(self):
        self.rewrite("shrink.csv", "x\n" + "".join(f"{i}\n" for i in range(1, 11)))
        self.assertEqual(self.total("shrink.csv"), 55)
        self.rewrite("shrink.csv", "x\n7\n")
        self.assertEqual(self.total("shrink.csv"), 7)

    def test_replaced_parquet_is_read_in_full(self):
        path = os.path.join(self.root, "p.parquet")
        local = duckdb.connect()
        local.execute(f"COPY (SELECT i AS x FROM range(3) t(i)) TO '{path}' (FORMAT parquet)")
        self.assertEqual(self.q(f"SELECT count(*) FROM '{self.base}/p.parquet'"), [(3,)])
        local.execute(f"COPY (SELECT i AS x FROM range(1000) t(i)) TO '{path}' (FORMAT parquet)")
        local.close()
        self.assertEqual(self.q(f"SELECT count(*) FROM '{self.base}/p.parquet'"), [(1000,)])


class MetricsBase(CloudfsTest):
    """A tree to read, and the snapshot as a dict; metrics off and zeroed before each test."""

    @classmethod
    def populate(cls, root):
        local = duckdb.connect()
        local.execute(
            f"COPY (SELECT i FROM range(5000) t(i)) TO '{os.path.join(root, 'rows.parquet')}' (FORMAT parquet)"
        )
        local.close()

    def setUp(self):
        self.con.execute("SET cloudfs_metrics = false")
        self.q("SELECT cloudfs_metrics_reset()")
        self.q("SELECT cloudfs_clear_cache()")

    def snapshot(self):
        doc = json.loads(self.q("SELECT cloudfs_metrics_snapshot()")[0][0])
        self.assertEqual(doc["schema_version"], "1.0")
        self.assertEqual(sorted(doc), ["metrics", "schema_version"])
        for key, value in doc["metrics"].items():
            self.assertIs(type(value), int, key)
        return doc["metrics"]

    def read(self):
        self.assertEqual(self.q(f"SELECT sum(i) FROM '{self.base}/rows.parquet'"), [(12497500,)])


class MetricsTest(MetricsBase):
    """cloudfs_metrics, cloudfs_metrics_reset() and cloudfs_metrics_snapshot() (#68)."""

    def test_a_query_shows_its_requests(self):
        self.con.execute("SET cloudfs_metrics = true")
        self.read()
        m = self.snapshot()
        self.assertGreater(m["http_requests_total"], 0)
        self.assertGreaterEqual(m["http_attempts_total"], m["http_requests_total"])
        self.assertEqual(m["http_status_total"], m["http_attempts_total"])
        self.assertEqual(m["http_transport_errors_total"], 0)
        self.assertGreater(m["endpoint_stat_requests_total"], 0)
        self.assertGreater(m["endpoint_read_requests_total"], 0)
        self.assertGreater(m["range_requests_total"], 0)
        self.assertGreater(m["range_bytes_received"], 0)
        self.assertEqual(m["range_bytes_received"], m["range_bytes_requested"])
        self.assertGreater(m["response_bytes_received"], 0)
        self.assertGreater(m["request_duration_us_total"], 0)
        self.assertEqual(
            m["http_requests_total"],
            sum(v for k, v in m.items() if k.startswith("endpoint_") and k.endswith("_requests_total")),
        )
        self.assertNotIn(str(self.agent.port), json.dumps(m))
        self.assertNotIn(TOKEN, json.dumps(m))

    def test_reset_zeroes_every_counter(self):
        self.con.execute("SET cloudfs_metrics = true")
        self.read()
        self.assertGreater(self.snapshot()["http_requests_total"], 0)
        self.assertEqual(self.q("SELECT cloudfs_metrics_reset()"), [("OK: metrics reset",)])
        m = self.snapshot()
        self.assertTrue(all(v == 0 for v in m.values()), m)
        self.assertFalse(any(k.startswith(("endpoint_", "http_status_2")) for k in m), m)

    def test_off_counts_nothing(self):
        self.read()
        m = self.snapshot()
        self.assertTrue(all(v == 0 for v in m.values()), m)
        self.con.execute("SET cloudfs_metrics = true")
        self.q("SELECT cloudfs_clear_cache()")
        self.read()
        counted = self.snapshot()
        self.con.execute("SET cloudfs_metrics = false")
        self.q("SELECT cloudfs_clear_cache()")
        self.read()
        self.assertEqual(self.snapshot(), counted)

    def test_one_collector_for_every_connection(self):
        self.con.execute("SET cloudfs_metrics = true")
        other = self.con.cursor()
        other.execute(f"SELECT count(*) FROM '{self.base}/rows.parquet'").fetchall()
        self.assertGreater(self.snapshot()["http_requests_total"], 0)
        other.close()


class FsMetricsTest(MetricsBase):
    """The CloudFileSystem operations in the metrics snapshot: the fs_ keys (#69)."""

    BLOB = bytes(range(256)) * 41 + b"tail"  # 10500 bytes

    @classmethod
    def populate(cls, root):
        super().populate(root)
        write_file(root, "blob.bin", cls.BLOB)
        os.makedirs(os.path.join(root, "out"))

    def test_read_blob_counts_one_open_and_its_bytes(self):
        self.con.execute("SET cloudfs_metrics = true")
        self.assertEqual(self.q(f"SELECT content FROM read_blob('{self.base}/blob.bin')"), [(self.BLOB,)])
        m = self.snapshot()
        self.assertEqual(m["fs_open_total"], 1)
        self.assertGreaterEqual(m["fs_read_total"], 1)
        self.assertEqual(m["fs_read_bytes"], len(self.BLOB))
        self.assertGreater(m["fs_open_duration_us_total"], 0)
        # What DuckDB got, not what came over the wire (headers, JSON included).
        self.assertGreater(m["response_bytes_received"], m["fs_read_bytes"])
        self.assertEqual(m["fs_upload_finish_total"], 0)

    def test_copy_of_three_chunks(self):
        self.con.execute("SET cloudfs_metrics = true")
        # ~20 MB: two full 8 MiB chunks and the rest as the final one.
        self.q(f"COPY (SELECT i AS id, repeat('x', 100) AS pad FROM range(190000) t(i)) TO '{self.base}/out/three.csv'")
        size = os.path.getsize(os.path.join(self.root, "out", "three.csv"))
        self.assertGreater(size, 2 * 8 * 1024 * 1024)
        self.assertLessEqual(size, 3 * 8 * 1024 * 1024)
        m = self.snapshot()
        self.assertEqual(m["fs_upload_chunks_total"], 3)
        self.assertEqual(m["fs_upload_finish_total"], 1)
        self.assertEqual(m["fs_upload_abort_total"], 0)
        self.assertEqual(m["fs_open_total"], 1)
        self.assertGreater(m["fs_write_total"], 0)
        # The agent takes the final chunk with the finish request.
        self.assertEqual(m["endpoint_upload_chunk_requests_total"], 2)
        self.assertEqual(m["endpoint_upload_finish_requests_total"], 1)

    def test_rejected_upload_counts_an_abort(self):
        root = tempfile.mkdtemp(dir=WORKDIR)
        os.makedirs(os.path.join(root, "out"))
        agent = Agent(AGENT_BIN, root, extra_args=["--max-upload-mb", "10"])
        try:
            self.con.execute("SET cloudfs_metrics = true")
            self.assertFails(
                f"COPY (SELECT i AS id, repeat('x', 100) AS pad FROM range(300000) t(i)) TO '{agent.base}/out/big.csv'",
                "413",
            )
            m = self.snapshot()
            self.assertEqual(m["fs_upload_abort_total"], 1)
            self.assertEqual(m["fs_upload_finish_total"], 0)
        finally:
            agent.stop()

    def test_no_path_or_url_in_the_keys(self):
        self.con.execute("SET cloudfs_metrics = true")
        self.q(f"SELECT content FROM read_blob('{self.base}/blob.bin')")
        self.q(f"SELECT * FROM glob('{self.base}/*.parquet')")
        self.q(f"COPY (SELECT 1 AS n) TO '{self.base}/out/one.csv'")
        m = self.snapshot()
        self.assertGreater(m["fs_glob_total"], 0)
        for key in m:
            self.assertRegex(key, r"^[a-z0-9_]+$")
            for fragment in ("blob", "parquet", "127", str(self.agent.port)):
                self.assertNotIn(fragment, key)


class CacheMetricsTest(MetricsBase):
    """The CloudCache in the metrics snapshot: the cache_ keys, cold and warm runs (#70)."""

    def cache(self):
        return {k: v for k, v in self.snapshot().items() if k.startswith("cache_")}

    def cold(self):
        self.q("SELECT cloudfs_clear_cache()")
        self.q("SELECT cloudfs_metrics_reset()")

    def test_cold_then_warm(self):
        self.con.execute("SET cloudfs_metrics = true")
        self.cold()
        self.assertTrue(all(v == 0 for v in self.cache().values()))
        self.read()
        cold = self.cache()
        self.assertGreater(cold["cache_metadata_misses_total"], 0)
        self.assertGreater(cold["cache_root_misses_total"], 0)
        self.assertEqual(cold["cache_metadata_hits_total"], 0)
        self.q("SELECT cloudfs_metrics_reset()")
        self.read()
        warm = self.cache()
        self.assertGreater(warm["cache_metadata_hits_total"], 0)
        self.assertGreater(warm["cache_root_hits_total"], 0)
        self.assertEqual(warm["cache_metadata_misses_total"], 0)
        self.assertEqual(warm["cache_root_misses_total"], 0)

    def test_cold_runs_count_the_same(self):
        self.con.execute("SET cloudfs_metrics = true")
        runs = []
        for _ in range(2):
            self.cold()
            self.read()
            runs.append(self.cache())
        self.assertEqual(len(runs[0]), 16, runs[0])
        self.assertGreater(runs[0]["cache_metadata_misses_total"], 0)
        self.assertEqual(runs[0], runs[1])

    def test_clear_cache_counts_as_an_invalidation(self):
        self.con.execute("SET cloudfs_metrics = true")
        self.q("SELECT cloudfs_clear_cache()")
        self.q("SELECT cloudfs_clear_cache('vfs')")
        m = self.cache()
        self.assertEqual(m["cache_clear_all_total"], 1)
        self.assertEqual(m["cache_clear_scheme_total"], 1)

    def test_a_write_invalidates_its_path(self):
        self.con.execute("SET cloudfs_metrics = true")
        self.q(f"COPY (SELECT 1 AS n) TO '{self.base}/written.csv'")
        self.assertGreater(self.cache()["cache_invalidate_item_total"], 0)


class ListingCacheTest(MetricsBase):
    """Listings feed the metadata cache: no stat per listed entry (#203)."""

    WIDE = 1500  # two pages of the agent's listing

    @classmethod
    def populate(cls, root):
        super().populate(root)
        for i in range(cls.WIDE):
            write_file(root, f"wide/f{i:04d}.csv", "n\n1\n")
        os.makedirs(os.path.join(root, "moves"))

    def requests(self):
        m = self.snapshot()
        return {op: m.get(f"endpoint_{op}_requests_total", 0) for op in ("stat", "list", "delete", "move")}

    def test_ls_then_stat_of_every_file_asks_no_stat(self):
        self.con.execute("SET cloudfs_metrics = true")
        urls = [r[0] for r in self.q(f"SELECT url FROM ls('{self.base}/wide')")]
        self.assertEqual(len(urls), self.WIDE)
        for url in urls:
            self.assertEqual(self.q(f"SELECT size FROM stat('{url}')"), [(4,)])
        r = self.requests()
        self.assertEqual(r["list"], 2)  # ceil(1500 / 1000)
        self.assertEqual(r["stat"], 1)  # the folder ls() lists, none per file

    def test_overwrite_of_partitions_lists_and_deletes_without_a_stat_per_file(self):
        for k in range(16):
            write_file(self.root, f"parts/p={k}/data_0.csv", f"i\n{k}\n")
        self.con.execute("SET cloudfs_metrics = true")
        self.q(
            f"COPY (SELECT 0 AS p, 0 AS i WHERE false) TO '{self.base}/parts' (FORMAT csv, PARTITION_BY (p), OVERWRITE true)"
        )
        left = [f for _, _, fs in os.walk(os.path.join(self.root, "parts")) for f in fs]
        self.assertEqual(left, [])
        r = self.requests()
        self.assertEqual(r["delete"], 16)
        self.assertLessEqual(r["stat"], 2)  # was 33: one per folder and one per file

    def test_copy_through_a_temporary_file_moves_without_a_stat(self):
        self.con.execute("SET cloudfs_metrics = true")
        self.q(f"COPY (SELECT 1 AS n) TO '{self.base}/moves/m.csv' (FORMAT csv, USE_TMP_FILE true)")
        with open(os.path.join(self.root, "moves", "m.csv")) as f:
            self.assertEqual(f.read(), "n\n1\n")
        r = self.requests()
        self.assertEqual(r["move"], 1)
        # Was 4: the destination's existence, the parent folder, and the source
        # and destination folder of the move.  The move asks none now.
        self.assertLessEqual(r["stat"], 2)

    def test_a_write_after_a_listing_is_seen(self):
        write_file(self.root, "seen/a.csv", "n\n1\n")
        self.q(f"SELECT * FROM ls('{self.base}/seen')")
        self.q(f"COPY (SELECT 1 AS n UNION ALL SELECT 2) TO '{self.base}/seen/a.csv'")
        size = os.path.getsize(os.path.join(self.root, "seen", "a.csv"))
        self.assertEqual(self.q(f"SELECT size FROM stat('{self.base}/seen/a.csv')"), [(size,)])
        self.q(f"COPY (SELECT 1 AS n) TO '{self.base}/seen/b.csv'")
        names = {r[0] for r in self.q(f"SELECT name FROM ls('{self.base}/seen')")}
        self.assertEqual(names, {"a.csv", "b.csv"})

    def test_clear_cache_shows_a_change_made_elsewhere(self):
        write_file(self.root, "elsewhere/a.csv", "n\n1\n")
        self.q(f"SELECT * FROM ls('{self.base}/elsewhere')")
        write_file(self.root, "elsewhere/a.csv", "n\n1\n2\n")
        self.q("SELECT cloudfs_clear_cache()")
        self.assertEqual(self.q(f"SELECT size FROM stat('{self.base}/elsewhere/a.csv')"), [(6,)])


class MockAgent:
    """A stand-in for cloudfs-agent that misbehaves on /v1/read in a scripted way.

    /v1/stat reports `size` (default: the length of `data`); /v1/read answers
    according to `mode`:
      honest      206 with the requested bytes, like the real agent
      chunked     206 with at most 1000 of the requested bytes (allowed by HTTP)
      half        206 with half of the requested bytes, every time
      empty       206 with no body
      wrong-start 206 whose Content-Range starts 10 bytes after the request
      416 / 404   that status
      401         401 with the body "Unauthorized"
      403         403 with the body "Forbidden", like the agent for a wrong token
    In every mode the requested range is clipped to `data`, and a range that
    starts past its end gets 416, as from a file that shrank after its stat.
    """

    def __init__(self, data, mode, size=None):
        self.data = data
        self.mode = mode
        self.size = len(data) if size is None else size
        self.reads = 0
        agent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body=b"", headers=()):
                self.send_response(status)
                for key, value in headers:
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                url = urlparse(self.path)
                if url.path == "/v1/stat":
                    path = parse_qs(url.query)["path"][0]
                    item = {"path": path, "name": path.rsplit("/", 1)[-1], "size": agent.size, "is_dir": False}
                    return self.reply(200, json.dumps(item).encode())
                if url.path != "/v1/read":
                    return self.reply(404)
                agent.reads += 1
                if agent.mode in ("416", "404"):
                    return self.reply(int(agent.mode))
                if agent.mode == "401":
                    return self.reply(401, b"Unauthorized\n")
                if agent.mode == "403":
                    return self.reply(403, b"Forbidden\n")
                m = re.match(r"bytes=(\d+)-(\d+)", self.headers.get("Range", ""))
                start, end = int(m.group(1)), min(int(m.group(2)), len(agent.data) - 1)
                if start >= len(agent.data):
                    return self.reply(416, headers=[("Content-Range", f"bytes */{len(agent.data)}")])
                if agent.mode == "empty":
                    return self.reply(206)
                if agent.mode == "chunked":
                    end = min(end, start + 999)
                if agent.mode == "half":
                    end = start + (end - start + 1) // 2 - 1
                shown = start + 10 if agent.mode == "wrong-start" else start
                body = agent.data[shown : end + 1]
                if not body:  # no valid Content-Range for zero bytes
                    return self.reply(206)
                content_range = f"bytes {shown}-{shown + len(body) - 1}/{len(agent.data)}"
                return self.reply(206, body, [("Content-Range", content_range)])

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"vfs://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class ShortReadTest(unittest.TestCase):
    """A read that gets fewer bytes than asked for is an error, never data (#58)."""

    DATA = ("a,b\n" + "".join(f"{i},{i % 7}\n" for i in range(2000))).encode()
    CSV = "read_csv('{url}', header=true, columns={{'a': 'BIGINT', 'b': 'BIGINT'}})"

    def setUp(self):
        self.agents = []

    def tearDown(self):
        for agent in self.agents:
            agent.stop()

    def agent(self, mode, size=None):
        agent = MockAgent(self.DATA, mode, size)
        self.agents.append(agent)
        return agent

    def run_query(self, sql, timeout=30):
        """Runs `sql` in a child process, so a read that never ends fails the test instead of hanging it.

        Returns {"rows": repr of the rows} or {"error": message}.
        """
        code = (
            "import duckdb, json, sys\n"
            "con = duckdb.connect(config={'allow_unsigned_extensions': 'true'})\n"
            f"con.execute({'LOAD ' + repr(os.path.abspath(EXTENSION))!r})\n"
            "con.execute(\"CREATE SECRET v (TYPE vfs, TOKEN 't')\")\n"
            "try:\n"
            "    print(json.dumps({'rows': repr(con.execute(sys.argv[1]).fetchall())}))\n"
            "except duckdb.Error as e:\n"
            "    print(json.dumps({'error': str(e)}))\n"
        )
        try:
            proc = subprocess.run([sys.executable, "-c", code, sql], capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            self.fail(f"query still running after {timeout} s: {sql}")
        self.assertEqual(proc.returncode, 0, proc.stderr[-600:])
        return json.loads(proc.stdout)

    def assertReadFails(self, agent, *fragments):
        for query in ("SELECT md5(content) FROM read_text('{url}')", "SELECT sum(a) FROM " + self.CSV):
            with self.subTest(query=query):
                result = self.run_query(query.format(url=f"{agent.base}/f.csv"))
                self.assertNotIn("rows", result, "a short read returned data")
                for fragment in fragments:
                    self.assertIn(fragment, result["error"])

    def test_partial_responses_are_completed(self):
        agent = self.agent("chunked")
        url = f"{agent.base}/f.csv"
        self.assertEqual(
            self.run_query(f"SELECT sum(a), sum(b) FROM {self.CSV.format(url=url)}")["rows"], "[(1999000, 5995)]"
        )
        rows = self.run_query(f"SELECT md5(content) FROM read_text('{url}')")["rows"]
        self.assertEqual(rows, repr([(hashlib.md5(self.DATA).hexdigest(),)]))

    def test_half_response_is_an_error(self):
        self.assertReadFails(self.agent("half"), "/f.csv", "changed while being read")

    def test_empty_response_fails_fast(self):
        agent = self.agent("empty")
        self.assertReadFails(agent, "returned 0 of", "changed while being read")
        self.assertLess(agent.reads, 20)

    def test_file_shorter_than_its_stat(self):
        agent = self.agent("honest", size=len(self.DATA) + 500)
        self.assertReadFails(agent, "/f.csv", "changed while being read")
        self.assertLess(agent.reads, 20)

    def test_content_range_must_match_the_request(self):
        self.assertReadFails(self.agent("wrong-start"), "/f.csv", "Content-Range")

    def test_416_means_the_file_changed(self):
        self.assertReadFails(self.agent("416"), "/f.csv", "changed while being read", "416")

    def test_404_means_the_file_was_removed(self):
        self.assertReadFails(self.agent("404"), "/f.csv", "was removed while being read", "404")

    def test_404_is_not_retried(self):
        # #58: the file is gone; asking again cannot bring it back.
        agent = self.agent("404")
        result = self.run_query(f"SELECT md5(content) FROM read_text('{agent.base}/f.csv')")
        self.assertIn("was removed while being read", result["error"])
        self.assertEqual(agent.reads, 1)

    def test_401_with_a_fixed_token_is_not_retried(self):
        # #58: a 401 renews the token; a vfs TOKEN cannot be renewed, so the
        # same request is not sent again.
        agent = self.agent("401")
        result = self.run_query(f"SELECT md5(content) FROM read_text('{agent.base}/f.csv')")
        self.assertIn("401", result["error"])
        self.assertEqual(agent.reads, 1)

    def test_403_on_read_says_what_to_do(self):
        # #64: the agent's message, and the hint the other requests give.
        self.assertReadFails(
            self.agent("403"), "/f.csv", "ReadRange HTTP 403: Forbidden", "--token", "docs/CREDENTIALS.md#vfs-agent"
        )


class ErrorsTest(CloudfsTest):
    @classmethod
    def populate(cls, root):
        write_file(root, "data/a.csv", "n\n1\n")

    def test_missing_secret_is_reported(self):
        con = connect()
        try:
            for sql in [
                f"SELECT * FROM read_csv('{self.base}/data/a.csv')",
                f"SELECT * FROM read_csv('{self.base}/data/*.csv')",
                f"SELECT * FROM ls('{self.base}/data/')",
            ]:
                with self.subTest(sql=sql):
                    self.assertFails(sql, "no secret matches", "TYPE vfs", con=con)
        finally:
            con.close()

    def test_wrong_token_is_reported(self):
        con = connect()
        try:
            con.execute("CREATE SECRET wrong (TYPE vfs, TOKEN 'not-the-token')")
            self.assertFails(f"SELECT * FROM read_csv('{self.base}/data/*.csv')", "403", con=con)
            self.assertFails(f"SELECT * FROM ls('{self.base}/data/')", "403", con=con)
            # #64: the status, the agent's own message, what to do and where to read about it.
            for sql in (
                f"SELECT * FROM read_csv('{self.base}/data/a.csv')",
                f"COPY (SELECT 1 AS n) TO '{self.base}/data/b.csv'",
            ):
                with self.subTest(sql=sql):
                    self.assertFails(
                        sql,
                        "vfs stat failed (HTTP 403): Forbidden",
                        "--token",
                        "docs/CREDENTIALS.md#vfs-agent",
                        con=con,
                    )
        finally:
            con.close()

    def test_unreachable_agent_is_reported(self):
        dead = f"vfs://127.0.0.1:{free_port()}"
        message = self.assertFails(f"SELECT * FROM read_csv('{dead}/data/*.csv')", "cannot expand")
        self.assertNotIn("No files found", message)


class TableFunctionsTest(CloudfsTest):
    """ls(), stat() and du(): pattern semantics, argument checks, error types (#62)."""

    @classmethod
    def populate(cls, root):
        write_file(root, "t/a.csv", "n\n1\n")
        write_file(root, "t/b.txt", "hi")
        write_file(root, "t/sub/c.csv", "n\n2\n")
        os.makedirs(os.path.join(root, "t", "sub", "deep"))

    def rel(self, rows):
        return sorted(tuple([r[0].replace(self.base, ""), *r[1:]]) for r in rows)

    def test_pattern_applies_to_folders(self):
        rows = self.q(f"SELECT name, type FROM ls('{self.base}/t/', pattern := '*.csv')")
        self.assertEqual(rows, [("a.csv", "file")])
        rows = self.q(f"SELECT name, type FROM ls('{self.base}/t/', pattern := 's*')")
        self.assertEqual(rows, [("sub", "directory")])

    def test_recursive_pattern_descends_into_non_matching_folders(self):
        rows = self.q(f"SELECT url, type FROM ls('{self.base}/t/', recursive := true, pattern := '*.csv')")
        self.assertEqual(self.rel(rows), [("/t/a.csv", "file"), ("/t/sub/c.csv", "file")])

    def test_du_on_a_file_is_rejected(self):
        with self.assertRaises(duckdb.InvalidInputException) as ctx:
            self.q(f"SELECT * FROM du('{self.base}/t/a.csv')")
        self.assertIn("is a file, not a directory", str(ctx.exception))

    def test_null_url_is_rejected(self):
        for fn in ["ls", "stat", "du"]:
            with self.subTest(fn=fn):
                with self.assertRaises(duckdb.InvalidInputException) as ctx:
                    self.q(f"SELECT * FROM {fn}(NULL)")
                self.assertIn(f"{fn}: URL must not be NULL", str(ctx.exception))

    def test_unknown_scheme_is_invalid_input(self):
        with self.assertRaises(duckdb.InvalidInputException) as ctx:
            self.q("SELECT * FROM stat('nope://x/y')")
        self.assertIn("No backend registered", str(ctx.exception))

    def test_missing_path_is_an_io_error(self):
        for fn in ["ls", "stat", "du"]:
            with self.subTest(fn=fn):
                with self.assertRaises(duckdb.IOException) as ctx:
                    self.q(f"SELECT * FROM {fn}('{self.base}/t/nope')")
                message = str(ctx.exception)
                self.assertIn(f"cloudfs: cannot access '{self.base}/t/nope'", message)
                self.assertIn("not found", message)

    def test_unreachable_agent_is_an_io_error(self):
        dead = f"vfs://127.0.0.1:{free_port()}"
        for fn in ["ls", "stat", "du"]:
            with self.subTest(fn=fn):
                with self.assertRaises(duckdb.IOException) as ctx:
                    self.q(f"SELECT * FROM {fn}('{dead}/t/')")
                self.assertIn("cloudfs: cannot access", str(ctx.exception))

    def test_clear_cache_validates_the_scheme(self):
        self.assertEqual(self.q("SELECT cloudfs_clear_cache('vfs')"), [("OK: cache cleared for 'vfs'",)])
        self.assertEqual(self.q("SELECT cloudfs_clear_cache('all')"), [("OK: all caches cleared",)])
        with self.assertRaises(duckdb.InvalidInputException) as ctx:
            self.q("SELECT cloudfs_clear_cache('xyz')")
        self.assertIn("unknown scheme 'xyz'", str(ctx.exception))
        self.assertIn("vfs", str(ctx.exception))
        with self.assertRaises(duckdb.InvalidInputException):
            self.q("SELECT cloudfs_clear_cache(NULL)")


class TokenRotationTest(unittest.TestCase):
    """ls() and du() fetch the token when they run, not when they are bound (#62)."""

    def test_prepared_listing_uses_the_current_token(self):
        root = tempfile.mkdtemp(dir=WORKDIR)
        write_file(root, "r/a.csv", "n\n1\n")
        write_file(root, "r/sub/b.csv", "n\n22\n")
        agent = Agent(AGENT_BIN, root, token="first-token")
        con = connect()
        try:
            con.execute("CREATE SECRET rot (TYPE vfs, TOKEN 'first-token')")
            con.execute(f"PREPARE ls_all AS SELECT count(*) FROM ls('{agent.base}/r/', recursive := true)")
            con.execute(f"PREPARE du_all AS SELECT sum(file_count) FROM du('{agent.base}/r/')")
            self.assertEqual(con.execute("EXECUTE ls_all").fetchall(), [(3,)])
            self.assertEqual(con.execute("EXECUTE du_all").fetchall(), [(3,)])

            # Rotate the token: same address, new credential on both sides.
            agent.stop()
            agent = Agent(AGENT_BIN, root, token="second-token", port=agent.port)
            con.execute("DROP SECRET rot")
            con.execute("CREATE SECRET rot (TYPE vfs, TOKEN 'second-token')")

            self.assertEqual(con.execute("EXECUTE ls_all").fetchall(), [(3,)])
            self.assertEqual(con.execute("EXECUTE du_all").fetchall(), [(3,)])
        finally:
            con.close()
            agent.stop()


class RootProtectionTest(CloudfsTest):
    """The export root can never be deleted, created over or overwritten (#96)."""

    @classmethod
    def populate(cls, root):
        write_file(root, "data/a.csv", "n\n1\n")
        write_file(root, "canary.txt", "still here")

    def assertRootIntact(self):
        self.assertTrue(os.path.exists(os.path.join(self.root, "canary.txt")))
        self.assertTrue(os.path.exists(os.path.join(self.root, "data/a.csv")))

    def test_copy_onto_the_root_fails_clearly(self):
        for url in (f"{self.base}/", self.base):
            with self.subTest(url=url):
                message = self.assertFails(f"COPY (SELECT 1 AS x) TO '{url}' (FORMAT CSV)", "upload start failed")
                self.assertIn("400", message)
                self.assertIn("root", message)
                self.assertRootIntact()

    def test_delete_without_a_path_is_rejected(self):
        import http.client

        for query in ("", "?path=", "?path=/"):
            with self.subTest(query=query):
                conn = http.client.HTTPConnection("127.0.0.1", self.agent.port, timeout=10)
                conn.request("DELETE", "/v1/delete" + query, headers={"Authorization": f"Bearer {TOKEN}"})
                status = conn.getresponse().status
                conn.close()
                self.assertEqual(status, 400)
                self.assertRootIntact()


class SymlinkTest(CloudfsTest):
    """Links inside the export root never lead out of it (#97)."""

    @classmethod
    def populate(cls, root):
        cls.outside = tempfile.mkdtemp(dir=WORKDIR)
        write_file(cls.outside, "secret.txt", "top secret")
        write_file(root, "real.txt", "hello world")
        os.symlink(os.path.join(root, "real.txt"), os.path.join(root, "link_in"))
        os.symlink(os.path.join(cls.outside, "secret.txt"), os.path.join(root, "link_out"))
        os.symlink(cls.outside, os.path.join(root, "dirlink_out"))

    def assertOutsideIntact(self):
        self.assertEqual(os.listdir(self.outside), ["secret.txt"])
        with open(os.path.join(self.outside, "secret.txt")) as f:
            self.assertEqual(f.read(), "top secret")

    def test_links_to_outside_cannot_be_read(self):
        for rel in ("link_out", "dirlink_out/secret.txt"):
            with self.subTest(rel=rel):
                message = self.assertFails(f"SELECT content FROM read_text('{self.base}/{rel}')", "403")
                self.assertNotIn("top secret", message)
                self.assertFails(f"SELECT * FROM stat('{self.base}/{rel}')", "403")

    def test_link_inside_reports_the_size_it_serves(self):
        content = self.q(f"SELECT content FROM read_text('{self.base}/link_in')")[0][0]
        self.assertEqual(content, "hello world")
        size = self.q(f"SELECT size FROM stat('{self.base}/link_in')")[0][0]
        self.assertEqual(size, len(content))

    def test_listings_leave_out_links_to_outside(self):
        names = {row[0] for row in self.q(f"SELECT name FROM ls('{self.base}/')")}
        self.assertIn("link_in", names)
        self.assertNotIn("link_out", names)
        self.assertNotIn("dirlink_out", names)

    def test_writes_through_a_link_to_outside_fail(self):
        self.assertFails(f"COPY (SELECT 1 AS x) TO '{self.base}/dirlink_out/planted.csv' (FORMAT CSV)", "403")
        self.assertFails(f"COPY (SELECT 1 AS x) TO '{self.base}/link_out' (FORMAT CSV)", "403")
        self.assertOutsideIntact()


@unittest.skipIf(os.geteuid() == 0, "root reads folders regardless of their permissions")
class UnreadableFolderTest(CloudfsTest):
    """A folder the agent cannot read fails the listing instead of being skipped (#106)."""

    @classmethod
    def populate(cls, root):
        write_file(root, "partial/ok/a.csv", "n\n1\n")
        write_file(root, "partial/secret/b.csv", "n\n2\n")
        cls.secret = os.path.join(root, "partial", "secret")
        os.chmod(cls.secret, 0)

    @classmethod
    def tearDownClass(cls):
        os.chmod(cls.secret, 0o755)
        super().tearDownClass()

    def test_recursive_glob_fails_and_names_the_folder(self):
        message = self.assertFails(f"SELECT * FROM glob('{self.base}/partial/**/*.csv')", "403")
        self.assertIn("/partial/secret", message)
        self.assertNotIn(self.root, message)

    def test_recursive_ls_fails_like_glob(self):
        message = self.assertFails(f"SELECT * FROM ls('{self.base}/partial/', recursive := true)", "403")
        self.assertIn("/partial/secret", message)

    def test_readable_folders_still_list(self):
        rows = self.q(f"SELECT count(*) FROM glob('{self.base}/partial/ok/*.csv')")
        self.assertEqual(rows, [(1,)])


def make_self_signed_cert(directory):
    """A self-signed certificate for 127.0.0.1, or None when openssl is missing."""
    if not shutil.which("openssl"):
        return None
    cert, key = os.path.join(directory, "agent.pem"), os.path.join(directory, "agent.key")
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=cloudfs-test",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            key,
            "-out",
            cert,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return cert, key


class SystemTrustStoreTest(unittest.TestCase):
    """HTTPS requests verify against the trust store of the machine they run on.

    The released Linux binary is built on a RHEL-family image; the CA path
    compiled into its curl does not exist on Debian or Ubuntu, where every
    HTTPS request failed.  SSL_CERT_FILE names the bundle explicitly, so a
    self-signed agent stands in for a cloud provider here.
    """

    def test_ssl_cert_file_is_the_trust_store(self):
        directory = tempfile.mkdtemp(dir=WORKDIR)
        pair = make_self_signed_cert(directory)
        if pair is None:
            self.skipTest("openssl not found")
        cert, key = pair
        root = tempfile.mkdtemp(dir=WORKDIR)
        write_file(root, "v.csv", "n\n1\n")
        agent = Agent(AGENT_BIN, root, extra_args=("--tls", "--cert", cert, "--key", key))
        try:
            url = agent.base.replace("vfs://", "vfs+tls://") + "/v.csv"
            code = (
                "import duckdb\n"
                "con = duckdb.connect(config={'allow_unsigned_extensions': 'true'})\n"
                f"con.execute({'LOAD ' + repr(os.path.abspath(EXTENSION))!r})\n"
                f"con.execute(\"CREATE SECRET v (TYPE vfs, TOKEN '{TOKEN}')\")\n"
                f"print(con.execute(\"SELECT n FROM read_csv('{url}')\").fetchall())\n"
            )
            env = dict(os.environ, SSL_CERT_FILE=cert)
            env.pop("CURL_CA_BUNDLE", None)
            proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr[-600:])
            self.assertEqual(proc.stdout.strip(), "[(1,)]")
        finally:
            agent.stop()


class TLSTest(unittest.TestCase):
    """vfs+tls:// against an agent with a self-signed certificate (#148)."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(dir=WORKDIR)
        pair = make_self_signed_cert(cls.dir)
        if pair is None:
            raise unittest.SkipTest("openssl not found")
        cls.cert, key = pair
        cls.agents = []
        for value in (1, 2):
            root = tempfile.mkdtemp(dir=WORKDIR)
            write_file(root, "data/v.csv", f"n\n{value}\n")
            agent = Agent(AGENT_BIN, root, extra_args=("--tls", "--cert", cls.cert, "--key", key))
            agent.base = agent.base.replace("vfs://", "vfs+tls://")
            cls.agents.append(agent)

    @classmethod
    def tearDownClass(cls):
        for agent in cls.agents:
            agent.stop()

    def setUp(self):
        self.con = connect()

    def tearDown(self):
        self.con.close()

    def read(self, agent, rel="data/v.csv"):
        return self.con.execute(f"SELECT n FROM read_csv('{agent.base}/{rel}')").fetchall()

    def assertTLSFailure(self, sql):
        with self.assertRaises(duckdb.Error) as ctx:
            self.con.execute(sql).fetchall()
        message = str(ctx.exception)
        self.assertIn("certificate", message.lower())
        self.assertIn("CA_CERT", message)  # says how to fix it
        self.assertNotIn("No files found", message)

    def test_ca_cert_trusts_the_agent(self):
        a, _ = self.agents
        self.con.execute(f"CREATE SECRET s (TYPE vfs, TOKEN '{TOKEN}', CA_CERT '{self.cert}')")
        self.assertEqual(self.read(a), [(1,)])
        self.assertEqual(self.read(a, "data/*.csv"), [(1,)])

    def test_without_ca_cert_the_error_is_about_the_certificate(self):
        a, _ = self.agents
        self.con.execute(f"CREATE SECRET s (TYPE vfs, TOKEN '{TOKEN}')")
        self.assertTLSFailure(f"SELECT * FROM read_csv('{a.base}/data/v.csv')")
        self.assertTLSFailure(f"SELECT * FROM read_csv('{a.base}/data/*.csv')")

    def test_ca_cert_applies_only_to_its_secret(self):
        a, b = self.agents
        self.con.execute(f"CREATE SECRET sa (TYPE vfs, TOKEN '{TOKEN}', CA_CERT '{self.cert}', SCOPE '{a.base}')")
        self.con.execute(f"CREATE SECRET sb (TYPE vfs, TOKEN '{TOKEN}', SCOPE '{b.base}')")
        self.assertEqual(self.read(a), [(1,)])
        self.assertTLSFailure(f"SELECT * FROM read_csv('{b.base}/data/v.csv')")

    def test_missing_ca_cert_file_is_rejected_when_the_secret_is_created(self):
        missing = os.path.join(self.dir, "missing.pem")
        with self.assertRaises(duckdb.Error) as ctx:
            self.con.execute(f"CREATE SECRET s (TYPE vfs, TOKEN '{TOKEN}', CA_CERT '{missing}')")
        self.assertIn(missing, str(ctx.exception))


class SecretLifecycleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agents = []
        for token, value in [("token-a", 1), ("token-b", 2)]:
            root = tempfile.mkdtemp(dir=WORKDIR)
            write_file(root, "data/v.csv", f"n\n{value}\n")
            cls.agents.append(Agent(AGENT_BIN, root, token=token))

    @classmethod
    def tearDownClass(cls):
        for agent in cls.agents:
            agent.stop()

    def read(self, con, agent):
        return con.execute(f"SELECT n FROM read_csv('{agent.base}/data/v.csv')").fetchall()

    def test_scope_selects_the_secret(self):
        a, b = self.agents
        con = connect()
        try:
            con.execute(f"CREATE SECRET sa (TYPE vfs, TOKEN 'token-a', SCOPE '{a.base}')")
            con.execute(f"CREATE SECRET sb (TYPE vfs, TOKEN 'token-b', SCOPE '{b.base}')")
            self.assertEqual(self.read(con, a), [(1,)])
            self.assertEqual(self.read(con, b), [(2,)])
        finally:
            con.close()

    def test_drop_and_replace(self):
        a, _ = self.agents
        con = connect()
        try:
            con.execute("CREATE SECRET s (TYPE vfs, TOKEN 'wrong')")
            with self.assertRaises(duckdb.Error):
                self.read(con, a)
            con.execute("CREATE OR REPLACE SECRET s (TYPE vfs, TOKEN 'token-a')")
            self.assertEqual(self.read(con, a), [(1,)])
            con.execute("DROP SECRET s")
            with self.assertRaises(duckdb.Error) as ctx:
                self.read(con, a)
            self.assertIn("no secret matches", str(ctx.exception))
        finally:
            con.close()

    def test_cached_metadata_does_not_outlive_its_secret(self):
        # glob() without a wildcard is an existence check answered by the
        # metadata cache; it must not answer for a secret that is gone or for
        # other credentials (issue #59).
        a, _ = self.agents
        con = connect()
        url = f"{a.base}/data/v.csv"
        exists = f"SELECT count(*) FROM glob('{url}')"
        try:
            con.execute("CREATE SECRET s (TYPE vfs, TOKEN 'token-a')")
            self.assertEqual(self.read(con, a), [(1,)])
            self.assertEqual(con.execute(exists).fetchall(), [(1,)])
            con.execute("DROP SECRET s")
            for sql in (exists, f"SELECT n FROM read_csv('{url}')"):
                with self.assertRaises(duckdb.Error) as ctx:
                    con.execute(sql).fetchall()
                self.assertIn("no secret matches", str(ctx.exception))
            con.execute("CREATE SECRET s (TYPE vfs, TOKEN 'wrong')")
            with self.assertRaises(duckdb.Error) as ctx:
                con.execute(exists).fetchall()
            self.assertIn("403", str(ctx.exception))
        finally:
            con.close()

    def test_persistent_secret_survives_a_new_database(self):
        a, _ = self.agents
        secret_dir = tempfile.mkdtemp(dir=WORKDIR)
        config = {"secret_directory": secret_dir}
        con = connect(config)
        con.execute("CREATE PERSISTENT SECRET p (TYPE vfs, TOKEN 'token-a')")
        con.close()
        con = connect(config)
        try:
            self.assertEqual(self.read(con, a), [(1,)])
        finally:
            con.execute("DROP PERSISTENT SECRET p")
            con.close()

    def test_databases_in_one_process_are_independent(self):
        a, b = self.agents
        con_a, con_b = connect(), connect()
        try:
            con_a.execute("CREATE SECRET s (TYPE vfs, TOKEN 'token-a')")
            with self.assertRaises(duckdb.Error) as ctx:
                self.read(con_b, a)
            self.assertIn("no secret matches", str(ctx.exception))
            con_b.execute("CREATE SECRET s (TYPE vfs, TOKEN 'token-b')")
            self.assertEqual(self.read(con_a, a), [(1,)])
            self.assertEqual(self.read(con_b, b), [(2,)])
        finally:
            con_a.close()
            con_b.close()


class SilentServerTest(unittest.TestCase):
    """A server that accepts the connection and never answers (#104).

    Before the fix each request waited 120 s, and a query makes several, so a
    hung server or a firewall that drops packets froze the query for minutes.
    Now a request with no data for cloudfs_http_timeout seconds fails, and
    says so.
    """

    def setUp(self):
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(16)
        self.port = self.listener.getsockname()[1]
        self.held = []
        self.accepting = threading.Thread(target=self.accept, daemon=True)
        self.accepting.start()

    def accept(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            self.held.append(conn)

    def tearDown(self):
        self.listener.close()
        for conn in self.held:
            conn.close()

    def test_silent_server_fails_with_a_timeout(self):
        url = f"vfs://127.0.0.1:{self.port}/x.csv"
        code = (
            "import duckdb\n"
            "con = duckdb.connect(config={'allow_unsigned_extensions': 'true'})\n"
            f"con.execute({'LOAD ' + repr(os.path.abspath(EXTENSION))!r})\n"
            "con.execute('SET cloudfs_http_timeout = 3')\n"
            f"con.execute(\"CREATE SECRET v (TYPE vfs, TOKEN '{TOKEN}')\")\n"
            "try:\n"
            f"    con.execute(\"SELECT * FROM read_csv('{url}')\").fetchall()\n"
            "except duckdb.Error as e:\n"
            "    print(e)\n"
            "else:\n"
            "    print('no error')\n"
        )
        start = time.monotonic()
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
        took = time.monotonic() - start
        self.assertEqual(proc.returncode, 0, proc.stderr[-600:])
        message = proc.stdout
        self.assertIn("timed out: no data from the server for 3 s", message)
        self.assertIn(url, message)
        # 3 s of silence, plus loading DuckDB and the extension in the child.
        self.assertLess(took, 15, message)


# ─── Scenarios from the VFS/SFTP functional validation (#109) ─────────────────
# Each class covers one group of the validation report.  Scenarios that fail
# today because of an open defect are expectedFailure and name the issue;
# remove the marker together with the fix.  Symbolic links (#97) and
# unreadable folders (#106) are covered next to their fixes.


def agent_request(agent, method, path, body=None, token=TOKEN):
    """One raw HTTP request to the agent; returns (status, body)."""
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", agent.port, timeout=10)
    try:
        headers = {"Authorization": f"Bearer {token}"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


class AgentInputTest(CloudfsTest):
    """Path confinement and input validation at the agent's HTTP boundary."""

    @classmethod
    def populate(cls, root):
        write_file(root, "data/a.csv", "n\n1\n")
        # A file next to the root, which no request may reach.
        cls.neighbour = os.path.join(os.path.dirname(root), "neighbour-secret.txt")
        write_file(os.path.dirname(root), "neighbour-secret.txt", "do not serve")

    def test_traversal_stays_inside_the_root(self):
        target = os.path.basename(self.neighbour)
        for path in (f"../{target}", f"/../{target}", f"%2e%2e/{target}", f"/%2e%2e/%2e%2e/{target}", f"//{target}"):
            for endpoint in ("read", "stat"):
                with self.subTest(endpoint=endpoint, path=path):
                    status, body = agent_request(self.agent, "GET", f"/v1/{endpoint}?path={path}")
                    self.assertEqual(status, 404)
                    self.assertNotIn(b"do not serve", body)
        status, _ = agent_request(self.agent, "GET", "/v1/list?path=/../..")
        self.assertEqual(status, 200)  # the root itself, never its parent

    def test_traversal_through_sql_stays_inside_the_root(self):
        target = os.path.basename(self.neighbour)
        for url in (f"{self.base}/../{target}", f"{self.base}/data/../../{target}"):
            with self.subTest(url=url):
                try:
                    rows = self.q(f"SELECT content FROM read_text('{url}')")
                except duckdb.Error as e:
                    rows = [(str(e),)]
                self.assertFalse(any("do not serve" in str(r) for r in rows), rows)

    def test_invalid_cursor_is_rejected(self):
        for cursor in ("-1", "abc", "1.5"):
            with self.subTest(cursor=cursor):
                status, _ = agent_request(self.agent, "GET", f"/v1/list?path=/data&cursor={cursor}")
                self.assertEqual(status, 400)

    def test_malformed_json_is_rejected(self):
        for endpoint in ("mkdir", "upload/start", "move"):
            with self.subTest(endpoint=endpoint):
                status, _ = agent_request(self.agent, "POST", f"/v1/{endpoint}", body="{not json")
                self.assertEqual(status, 400)

    def test_the_root_cannot_be_moved(self):
        for body in ('{"from":"/","to":"/elsewhere"}', '{"from":"/data","to":"/"}'):
            with self.subTest(body=body):
                status, _ = agent_request(self.agent, "POST", "/v1/move", body=body)
                self.assertEqual(status, 400)
        self.assertTrue(os.path.exists(os.path.join(self.root, "data", "a.csv")))

    def test_requests_without_the_token_are_refused(self):
        self.assertEqual(agent_request(self.agent, "GET", "/v1/stat?path=/data/a.csv", token="")[0], 401)
        self.assertEqual(agent_request(self.agent, "GET", "/v1/stat?path=/data/a.csv", token="wrong")[0], 403)


class MoreNamesTest(CloudfsTest):
    """Names the URL parser could mistake for a query string or a glob class."""

    NAMES = ["what?.csv", "[draft].csv", "two  spaces.csv"]

    @classmethod
    def populate(cls, root):
        for i, name in enumerate(cls.NAMES):
            write_file(root, f"names/{name}", f"n\n{i + 1}\n")

    def test_listed(self):
        names = {r[0] for r in self.q(f"SELECT name FROM ls('{self.base}/names/')")}
        self.assertEqual(names, set(self.NAMES))

    def test_read_two_spaces(self):
        self.assertEqual(self.q(f"SELECT n FROM read_csv('{self.base}/names/two  spaces.csv')"), [(3,)])

    def test_read_question_mark(self):
        self.assertEqual(self.q(f"SELECT n FROM read_csv('{self.base}/names/what?.csv')"), [(1,)])

    def test_read_brackets(self):
        self.assertEqual(self.q(f"SELECT n FROM read_csv('{self.base}/names/[draft].csv')"), [(2,)])


class ConcurrentReadTest(CloudfsTest):
    @classmethod
    def populate(cls, root):
        local = duckdb.connect()
        local.execute(
            f"COPY (SELECT i, i * 2 AS j, repeat('x', 50) AS pad FROM range(500000) t(i)) "
            f"TO '{os.path.join(root, 'big.parquet')}' (FORMAT parquet, ROW_GROUP_SIZE 50000)"
        )
        local.close()

    def test_parquet_with_eight_threads(self):
        self.con.execute("SET threads = 8")
        try:
            rows = self.q(f"SELECT count(*), sum(i), sum(j) FROM read_parquet('{self.base}/big.parquet')")
        finally:
            self.con.execute("RESET threads")
        n = 500000
        self.assertEqual(rows, [(n, n * (n - 1) // 2, n * (n - 1))])


class CachedMetadataChangeTest(CloudfsTest):
    """A file changed outside CloudFS while its metadata is cached."""

    @classmethod
    def populate(cls, root):
        write_file(root, "data/grow.csv", "n\n1\n")

    def test_grown_file_is_read_in_full(self):
        url = f"{self.base}/data/grow.csv"
        self.assertEqual(self.q(f"SELECT sum(n) FROM read_csv('{url}')"), [(1,)])
        write_file(self.root, "data/grow.csv", "n\n1\n2\n3\n")
        self.assertEqual(self.q(f"SELECT sum(n) FROM read_csv('{url}')"), [(6,)])


class FailingWriteTest(CloudfsTest):
    """What a failed COPY leaves at the destination."""

    # ~16 MB before the error, so at least one chunk has been uploaded.
    FAILING = (
        "SELECT CASE WHEN i < 150000 THEN i ELSE error('boom') END AS n, repeat('x', 100) AS pad "
        "FROM range(200000) t(i)"
    )

    @classmethod
    def populate(cls, root):
        os.makedirs(os.path.join(root, "out"))

    def setUp(self):
        write_file(self.root, "out/keep.csv", "n\n42\n")

    def test_failed_overwrite_keeps_the_original_with_a_temporary_file(self):
        self.assertFails(f"COPY ({self.FAILING}) TO '{self.base}/out/keep.csv'", "boom")
        with open(os.path.join(self.root, "out", "keep.csv")) as f:
            self.assertEqual(f.read(), "n\n42\n")
        self.assertEqual(os.listdir(os.path.join(self.root, "out")), ["keep.csv"])

    def test_failed_overwrite_without_temporary_file_leaves_no_partial_file(self):
        self.assertFails(f"COPY ({self.FAILING}) TO '{self.base}/out/keep.csv' (USE_TMP_FILE false)", "boom")
        # The original is gone (it was truncated when the upload started), but
        # the aborted upload must not leave a partial file in its place.
        self.assertEqual(os.listdir(os.path.join(self.root, "out")), [])


class UploadVisibilityTest(CloudfsTest):
    """Characterises when an upload becomes visible; see #107 for the documentation."""

    @classmethod
    def populate(cls, root):
        os.makedirs(os.path.join(root, "out"))

    def test_partial_upload_is_visible_under_its_final_name(self):
        status, body = agent_request(self.agent, "POST", "/v1/upload/start", body='{"path":"/out/v.bin","size":"-1"}')
        self.assertEqual(status, 200)
        import json

        session = json.loads(body)["session_id"]
        status, _ = agent_request(self.agent, "PUT", f"/v1/upload/chunk?session={session}&offset=0", body="abc")
        self.assertEqual(status, 202)
        # The agent writes in place: the destination exists, with the bytes
        # received so far, before the upload finishes.
        self.assertEqual(self.q(f"SELECT size FROM stat('{self.base}/out/v.bin')"), [(3,)])
        status, _ = agent_request(self.agent, "POST", f"/v1/upload/finish?session={session}", body="de")
        self.assertEqual(status, 201)
        with open(os.path.join(self.root, "out", "v.bin"), "rb") as f:
            self.assertEqual(f.read(), b"abcde")


class AgentFailureTest(unittest.TestCase):
    """The agent stops, or stops answering, while a client is using it."""

    def run_query(self, sql, timeout):
        """Run sql in a child process; returns (finished, exit code, output)."""
        code = (
            "import duckdb, sys\n"
            "con = duckdb.connect(config={'allow_unsigned_extensions': 'true'})\n"
            f"con.execute({repr('LOAD ' + repr(EXTENSION))})\n"
            f"con.execute(\"CREATE SECRET v (TYPE vfs, TOKEN '{TOKEN}')\")\n"
            f"con.execute({sql!r}).fetchall()\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=WORKDIR
        )
        try:
            out, _ = proc.communicate(timeout=timeout)
            return True, proc.returncode, out.decode(errors="replace")
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return False, None, ""

    def test_agent_stopped_between_queries(self):
        root = tempfile.mkdtemp(dir=WORKDIR)
        write_file(root, "a.csv", "n\n1\n")
        agent = Agent(AGENT_BIN, root)
        con = connect()
        try:
            con.execute(f"CREATE SECRET v (TYPE vfs, TOKEN '{TOKEN}')")
            self.assertEqual(con.execute(f"SELECT n FROM read_csv('{agent.base}/a.csv')").fetchall(), [(1,)])
            agent.stop()
            with self.assertRaises(duckdb.Error) as ctx:
                con.execute(f"SELECT n FROM read_csv('{agent.base}/data/b.csv')").fetchall()
            self.assertNotIn("No files found", str(ctx.exception))
        finally:
            con.close()
            if agent.proc.poll() is None:
                agent.stop()

    def test_silent_agent_fails_after_the_default_timeout(self):
        # Accepts connections and never answers.  With the default
        # cloudfs_http_timeout of 30 s the query must fail soon after it; the
        # margin covers starting DuckDB in the child.
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(8)
            port = listener.getsockname()[1]
            url = f"vfs://127.0.0.1:{port}/a.csv"
            finished, code, out = self.run_query(f"SELECT * FROM read_csv('{url}')", timeout=45)
        self.assertTrue(finished, "the query was still waiting after 45 s")
        self.assertIn("timed out", out)
        # It must fail because of the agent, not before reaching it (a child
        # that cannot load the extension also finishes quickly).
        self.assertNotEqual(code, 0)
        self.assertIn(url, out)


if __name__ == "__main__":
    print(f"extension: {EXTENSION}\nagent:     {AGENT_BIN}\nduckdb:    {duckdb.__version__}\n")
    try:
        unittest.main(verbosity=2)
    finally:
        shutil.rmtree(WORKDIR, ignore_errors=True)
