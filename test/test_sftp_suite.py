#!/usr/bin/env python3
"""
cloudfs SFTP integration tests.

Runs the extension end to end against a real OpenSSH server that this script
starts itself, unprivileged, on a free loopback port: a temporary host key, a
temporary client key authorized for the current user, and a temporary data
directory.  Nothing outside that directory is read or written, and no global
SSH configuration is touched.

Run:
    make release
    python3 test/test_sftp_suite.py            # all tests
    python3 test/test_sftp_suite.py -k overwrite

Requirements:
    - the DuckDB Python package, same version as the extension was built for
    - OpenSSH: sshd and ssh-keygen (Debian/Ubuntu: apt-get install openssh-server)
    - ssh-agent / ssh-add, for the agent test (skipped when missing)

Environment:
    CLOUDFS_EXTENSION   path to cloudfs.duckdb_extension
                        (default: build/release/extension/cloudfs/...)
    CLOUDFS_SSHD        path to sshd (default: found on PATH or /usr/sbin/sshd)

Tests of known defects are marked expectedFailure with the issue that tracks
them; an unexpected success fails the run, so the marker is removed with the fix.
"""

import getpass
import hashlib
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import duckdb

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def find_extension():
    candidates = [
        os.environ.get("CLOUDFS_EXTENSION"),
        os.path.join(PROJ, "build", "release", "extension", "cloudfs", "cloudfs.duckdb_extension"),
        os.path.join(PROJ, "build", "debug", "extension", "cloudfs", "cloudfs.duckdb_extension"),
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    sys.exit("cloudfs.duckdb_extension not found: run `make release` or set CLOUDFS_EXTENSION")


def find_sshd():
    for path in (os.environ.get("CLOUDFS_SSHD"), shutil.which("sshd"), "/usr/sbin/sshd"):
        if path and os.path.exists(path):
            return path
    sys.exit("sshd not found: install openssh-server or set CLOUDFS_SSHD")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def keygen(path):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", path], check=True)


def fingerprint(public_key_path):
    """The key's SHA256 fingerprint as OpenSSH prints it: SHA256:<base64>."""
    out = subprocess.run(["ssh-keygen", "-lf", public_key_path], capture_output=True, text=True, check=True).stdout
    return out.split()[1]


def known_hosts_line(port, public_key_path):
    with open(public_key_path) as f:
        algorithm, key = f.read().split()[:2]
    return f"[127.0.0.1]:{port} {algorithm} {key}\n"


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


EXTENSION = find_extension()
SSHD = find_sshd()
WORKDIR = tempfile.mkdtemp(prefix="cloudfs-sftp-test-")
USER = getpass.getuser()


class SSHServer:
    """An unprivileged sshd that only accepts the current user's test key."""

    def __init__(self, workdir, port=None, host_key=None):
        self.workdir = workdir
        self.port = port or free_port()
        self.host_key = host_key or os.path.join(workdir, "host_ed25519")
        if not os.path.exists(self.host_key):
            keygen(self.host_key)
        self.client_key = os.path.join(workdir, "client_ed25519")
        if not os.path.exists(self.client_key):
            keygen(self.client_key)
        # The client trusts this server's key, and only it, through this file:
        # every secret of the suite names it with KNOWN_HOSTS.
        self.known_hosts = os.path.join(workdir, f"known_hosts_{self.port}")
        with open(self.known_hosts, "w") as f:
            f.write(known_hosts_line(self.port, self.host_key + ".pub"))
        authorized = os.path.join(workdir, "authorized_keys")
        shutil.copy(self.client_key + ".pub", authorized)
        os.chmod(authorized, 0o600)
        self.config = os.path.join(workdir, f"sshd_config_{self.port}")
        with open(self.config, "w") as f:
            f.write(
                f"ListenAddress 127.0.0.1\nPort {self.port}\nHostKey {self.host_key}\n"
                f"AuthorizedKeysFile {authorized}\nPidFile {workdir}/sshd_{self.port}.pid\n"
                "PasswordAuthentication no\nKbdInteractiveAuthentication no\nPubkeyAuthentication yes\n"
                "UsePAM no\nStrictModes no\nSubsystem sftp internal-sftp\nLogLevel ERROR\n"
            )
        self.start()

    def start(self):
        self.proc = subprocess.Popen(
            [SSHD, "-D", "-e", "-f", self.config], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return
            except OSError:
                if self.proc.poll() is not None:
                    raise RuntimeError("sshd exited during startup")
                time.sleep(0.05)
        raise RuntimeError("sshd did not start listening")

    def stop(self):
        # sshd -D forks one process per connection; stopping only the listener
        # would leave established sessions alive.  Terminate them too, so a stop
        # really drops every client connection.
        sessions = subprocess.run(["pgrep", "-P", str(self.proc.pid)], capture_output=True, text=True).stdout.split()
        for pid in sessions:
            try:
                os.kill(int(pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
        self.proc.terminate()
        self.proc.wait(timeout=10)

    def restart(self, host_key=None):
        self.stop()
        if host_key:
            with open(self.config) as f:
                cfg = f.read().replace(self.host_key, host_key)
            with open(self.config, "w") as f:
                f.write(cfg)
            self.host_key = host_key
        self.start()

    def url(self, path):
        return f"sftp://{USER}@127.0.0.1:{self.port}{path}"


def connect(threads=None):
    con = duckdb.connect(config={"allow_unsigned_extensions": "true"})
    con.execute(f"LOAD '{EXTENSION}'")
    if threads:
        con.execute(f"SET threads={threads}")
    return con


CHILD = r"""
import duckdb, json, sys
ext, threads, stmts = sys.argv[1], int(sys.argv[2]), json.loads(sys.argv[3])
con = duckdb.connect(config={"allow_unsigned_extensions": "true"})
con.execute(f"LOAD '{ext}'")
if threads:
    con.execute(f"SET threads={threads}")
results = [con.execute(s).fetchall() for s in stmts]
print(json.dumps(results, default=str))
"""


def run_isolated(statements, threads=0, timeout=120, env=None, every=False):
    """Run statements in a child process, so a crash cannot take the suite down.

    Returns the rows of the last statement, or with every=True the rows of each
    statement; raises AssertionError on any failure."""
    p = subprocess.run(
        [sys.executable, "-c", CHILD, EXTENSION, str(threads), json.dumps(statements)],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if p.returncode != 0:
        raise AssertionError(f"exit {p.returncode}: {p.stderr.strip()[-2000:]}")
    results = json.loads(p.stdout.strip().splitlines()[-1])
    return results if every else results[-1]


PAUSING_CHILD = r"""
import duckdb, json, sys
ext, threads, before, after = sys.argv[1], int(sys.argv[2]), json.loads(sys.argv[3]), json.loads(sys.argv[4])
con = duckdb.connect(config={"allow_unsigned_extensions": "true"})
con.execute(f"LOAD '{ext}'")
if threads:
    con.execute(f"SET threads={threads}")
results = [con.execute(s).fetchall() for s in before]
print("PAUSED", flush=True)
sys.stdin.readline()
results += [con.execute(s).fetchall() for s in after]
print(json.dumps(results, default=str))
"""


def run_isolated_around(before, action, after, threads=0, timeout=300):
    """Like run_isolated(every=True), with action() run between the statements
    `before` and `after`, in the same DuckDB session."""
    p = subprocess.Popen(
        [sys.executable, "-c", PAUSING_CHILD, EXTENSION, str(threads), json.dumps(before), json.dumps(after)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        line = p.stdout.readline()
        if line.strip() == "PAUSED":
            action()
            p.stdin.write("\n")
            p.stdin.flush()
        out, err = p.communicate(timeout=timeout)
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
    if p.returncode != 0:
        raise AssertionError(f"exit {p.returncode}: {err.strip()[-2000:]}")
    return json.loads(out.strip().splitlines()[-1])


SPECIAL_NAMES = [
    "with space.csv",
    "quote'single.csv",
    'quote"double.csv',
    "unicode_çãé_日本.csv",
    "pct%41.csv",
    "hash#1.csv",
    "amp&x.csv",
    "q?mark.csv",
    "plus+x.csv",
    "bracket[1].csv",
]


class SFTPTest(unittest.TestCase):
    """Base class: one sshd over a fresh data tree, one connection with a key secret."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(dir=WORKDIR)
        cls.root = os.path.join(cls.dir, "data")
        os.makedirs(cls.root)
        cls.populate(cls.root)
        cls.server = SSHServer(cls.dir)
        cls.trust = f", KNOWN_HOSTS '{cls.server.known_hosts}'"
        cls.secret = (
            f"CREATE SECRET sftp_main (TYPE sftp, PROVIDER keyfile, KEY_PATH '{cls.server.client_key}'{cls.trust})"
        )
        cls.con = connect(threads=1)
        cls.con.execute(cls.secret)

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        cls.server.stop()

    @classmethod
    def populate(cls, root):
        pass

    def url(self, rel):
        return self.server.url(os.path.join(self.root, rel) if rel else self.root)

    def q(self, sql):
        return self.con.execute(sql).fetchall()

    def assertFails(self, sql, *fragments, con=None):
        with self.assertRaises(duckdb.Error) as ctx:
            (con or self.con).execute(sql).fetchall()
        message = str(ctx.exception)
        for fragment in fragments:
            self.assertIn(fragment, message)
        return message


class AuthTest(SFTPTest):
    @classmethod
    def populate(cls, root):
        with open(os.path.join(root, "t.csv"), "w") as f:
            f.write("x\n1\n2\n")

    def test_key_file(self):
        self.assertEqual(self.q(f"SELECT sum(x) FROM read_csv('{self.url('t.csv')}')"), [(3,)])

    def test_unauthorized_key_is_rejected(self):
        wrong = os.path.join(self.dir, "wrong_ed25519")
        keygen(wrong)
        con = connect()
        con.execute(f"CREATE SECRET s (TYPE sftp, PROVIDER keyfile, KEY_PATH '{wrong}'{self.trust})")
        self.assertFails(f"SELECT * FROM read_csv('{self.url('t.csv')}')", "SSH auth failed", con=con)

    def test_missing_secret(self):
        self.assertFails(f"SELECT * FROM read_csv('{self.url('t.csv')}')", "no secret matches", con=connect())

    def test_closed_port(self):
        self.assertFails(f"SELECT * FROM read_csv('sftp://{USER}@127.0.0.1:{free_port()}/x.csv')", "TCP connect failed")

    @unittest.skipUnless(shutil.which("ssh-agent") and shutil.which("ssh-add"), "ssh-agent not installed")
    def test_ssh_agent(self):
        out = subprocess.run(["ssh-agent", "-s"], capture_output=True, text=True, check=True).stdout
        env = dict(os.environ)
        for part in out.split(";"):
            part = part.strip()
            if part.startswith("SSH_") and "=" in part:
                key, value = part.split("=", 1)
                env[key] = value
        try:
            subprocess.run(["ssh-add", "-q", self.server.client_key], env=env, check=True, capture_output=True)
            p = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    CHILD,
                    EXTENSION,
                    "1",
                    json.dumps(
                        [
                            f"CREATE SECRET s (TYPE sftp, PROVIDER agent{self.trust})",
                            f"SELECT sum(x) FROM read_csv('{self.url('t.csv')}')",
                        ]
                    ),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(p.stdout.strip().splitlines()[-1])[-1], [[3]])
        finally:
            subprocess.run(["ssh-agent", "-k"], env=env, capture_output=True)


class ConnectionOptionsTest(SFTPTest):
    """USER and HOST on the secret, the port, key paths and error messages (#103)."""

    @classmethod
    def populate(cls, root):
        with open(os.path.join(root, "t.csv"), "w") as f:
            f.write("x\n1\n2\n")
        with open(os.path.join(root, "locked.csv"), "w") as f:
            f.write("x\n1\n")
        os.chmod(os.path.join(root, "locked.csv"), 0)

    def no_user_url(self, rel):
        return f"sftp://127.0.0.1:{self.server.port}{os.path.join(self.root, rel)}"

    def key_secret(self, key_path, extra=""):
        return f"CREATE SECRET s (TYPE sftp, PROVIDER keyfile, KEY_PATH '{key_path}'{self.trust}{extra})"

    def sum_x(self, con, url):
        return con.execute(f"SELECT sum(x) FROM read_csv('{url}')").fetchall()

    def test_user_from_secret(self):
        con = connect()
        con.execute(self.key_secret(self.server.client_key, f", USER '{USER}'"))
        self.assertEqual(self.sum_x(con, self.no_user_url("t.csv")), [(3,)])

    def test_user_in_url_wins_over_secret(self):
        con = connect()
        con.execute(self.key_secret(self.server.client_key, ", USER 'nobody-like-this'"))
        self.assertEqual(self.sum_x(con, self.url("t.csv")), [(3,)])

    def test_no_user_anywhere(self):
        self.assertFails(f"SELECT * FROM read_csv('{self.no_user_url('t.csv')}')", "USER")

    def test_host_on_secret_matches(self):
        con = connect()
        con.execute(self.key_secret(self.server.client_key, f", USER '{USER}', HOST '127.0.0.1'"))
        self.assertEqual(self.sum_x(con, self.no_user_url("t.csv")), [(3,)])

    def test_host_on_secret_restricts(self):
        con = connect()
        con.execute(self.key_secret(self.server.client_key, ", HOST 'files.example.com'"))
        self.assertFails(f"SELECT * FROM read_csv('{self.url('t.csv')}')", "files.example.com", "127.0.0.1", con=con)

    def test_invalid_port(self):
        self.assertFails(f"SELECT * FROM read_csv('sftp://{USER}@127.0.0.1:abc/x.csv')", "port 'abc'")
        self.assertFails(f"SELECT * FROM read_csv('sftp://{USER}@127.0.0.1:70000/x.csv')", "70000")

    @unittest.skipIf(os.geteuid() == 0, "root reads files whatever their mode")
    def test_permission_denied(self):
        self.assertFails(f"SELECT * FROM read_csv('{self.url('locked.csv')}')", "permission denied")

    def test_key_path_with_colon(self):
        keydir = os.path.join(self.dir, "keys:with:colons")
        os.makedirs(keydir, exist_ok=True)
        for suffix in ("", ".pub"):
            shutil.copy(self.server.client_key + suffix, os.path.join(keydir, "id" + suffix))
        con = connect()
        con.execute(self.key_secret(os.path.join(keydir, "id")))
        self.assertEqual(self.sum_x(con, self.url("t.csv")), [(3,)])

    def test_key_without_public_key_file(self):
        keydir = os.path.join(self.dir, "private-only")
        os.makedirs(keydir, exist_ok=True)
        key = os.path.join(keydir, "id")
        shutil.copy(self.server.client_key, key)
        con = connect()
        con.execute(self.key_secret(key))
        self.assertEqual(self.sum_x(con, self.url("t.csv")), [(3,)])


class HostKeyTest(SFTPTest):
    """The server's host key is verified before any credential is sent (#95)."""

    @classmethod
    def populate(cls, root):
        with open(os.path.join(root, "t.csv"), "w") as f:
            f.write("x\n1\n")

    def key_secret(self, options):
        return f"CREATE SECRET s (TYPE sftp, PROVIDER keyfile, KEY_PATH '{self.server.client_key}'{options})"

    def count(self, secret, env=None):
        return run_isolated([secret, f"SELECT count(*) FROM read_csv('{self.url('t.csv')}')"], env=env)

    def failure(self, secret, env=None):
        with self.assertRaises(AssertionError) as ctx:
            self.count(secret, env=env)
        return str(ctx.exception)

    def home_with(self, known_hosts_content):
        """An environment whose HOME has this ~/.ssh/known_hosts (None: no file)."""
        home = tempfile.mkdtemp(dir=self.dir)
        if known_hosts_content is not None:
            os.makedirs(os.path.join(home, ".ssh"))
            with open(os.path.join(home, ".ssh", "known_hosts"), "w") as f:
                f.write(known_hosts_content)
        return dict(os.environ, HOME=home)

    def other_key_line(self):
        other = os.path.join(self.dir, "other_host_ed25519")
        if not os.path.exists(other):
            keygen(other)
        return known_hosts_line(self.server.port, other + ".pub")

    @property
    def server_fingerprint(self):
        return fingerprint(self.server.host_key + ".pub")

    def test_known_hosts_file(self):
        self.assertEqual(self.count(self.key_secret(self.trust)), [[1]])

    def test_default_known_hosts_file(self):
        env = self.home_with(known_hosts_line(self.server.port, self.server.host_key + ".pub"))
        self.assertEqual(self.count(self.key_secret(""), env=env), [[1]])

    def test_hashed_known_hosts_file(self):
        env = self.home_with(known_hosts_line(self.server.port, self.server.host_key + ".pub"))
        path = os.path.join(env["HOME"], ".ssh", "known_hosts")
        subprocess.run(["ssh-keygen", "-q", "-H", "-f", path], check=True, capture_output=True)
        with open(path) as f:
            self.assertTrue(f.read().startswith("|1|"), "ssh-keygen -H hashes the host name")
        self.assertEqual(self.count(self.key_secret(""), env=env), [[1]])

    def test_unknown_host_is_rejected(self):
        message = self.failure(self.key_secret(""), env=self.home_with(None))
        self.assertIn("is not known", message)
        self.assertIn("ssh-ed25519", message)
        self.assertIn(self.server_fingerprint, message)
        self.assertIn(f"ssh-keyscan -p {self.server.port} 127.0.0.1", message)

    def test_different_key_in_known_hosts_is_rejected(self):
        message = self.failure(self.key_secret(""), env=self.home_with(self.other_key_line()))
        self.assertIn("has CHANGED", message)
        self.assertIn(self.server_fingerprint, message)

    def test_changed_host_key_is_rejected(self):
        original = self.server.host_key
        new_key = os.path.join(self.dir, "host2_ed25519")
        if not os.path.exists(new_key):
            keygen(new_key)
        self.server.restart(host_key=new_key)
        try:
            # A new process has no cached connection: it must notice the different key.
            message = self.failure(self.secret)
            self.assertIn("has CHANGED", message)
            self.assertIn(fingerprint(new_key + ".pub"), message)
        finally:
            self.server.restart(host_key=original)

    def test_pinned_fingerprint(self):
        secret = self.key_secret(f", HOST_KEY_FINGERPRINT '{self.server_fingerprint}'")
        self.assertEqual(self.count(secret, env=self.home_with(None)), [[1]])

    def test_pinned_fingerprint_mismatch_is_rejected(self):
        wrong = fingerprint(os.path.join(self.dir, "client_ed25519.pub"))
        message = self.failure(self.key_secret(f", HOST_KEY_FINGERPRINT '{wrong}'"), env=self.home_with(None))
        self.assertIn("does not match HOST_KEY_FINGERPRINT", message)
        self.assertIn(self.server_fingerprint, message)

    def test_check_off(self):
        secret = self.key_secret(", HOST_KEY_CHECK 'off'")
        self.assertEqual(self.count(secret, env=self.home_with(self.other_key_line())), [[1]])

    def test_password_is_not_sent_to_an_unknown_host(self):
        # The check comes before authentication: the error is the host key's.
        secret = "CREATE SECRET s (TYPE sftp, PROVIDER password, PASSWORD 'hunter2')"  # pragma: allowlist secret
        message = self.failure(secret, env=self.home_with(None))
        self.assertIn("is not known", message)
        self.assertNotIn("auth", message)


class ExploreTest(SFTPTest):
    @classmethod
    def populate(cls, root):
        for d in ("nested", "nested/a", "nested/a/b"):
            os.makedirs(os.path.join(root, d), exist_ok=True)
            with open(os.path.join(root, d, "x.csv"), "w") as f:
                f.write("x\n1\n")
        os.makedirs(os.path.join(root, "empty"))
        os.makedirs(os.path.join(root, "many"))
        for i in range(1500):
            with open(os.path.join(root, "many", f"f{i:05d}.csv"), "w") as f:
                f.write("x\n1\n")

    def test_ls_and_count(self):
        self.assertEqual(self.q(f"SELECT count(*), count(DISTINCT name) FROM ls('{self.url('many')}')"), [(1500, 1500)])

    def test_ls_empty_and_missing(self):
        self.assertEqual(self.q(f"SELECT count(*) FROM ls('{self.url('empty')}')"), [(0,)])
        self.assertFails(f"SELECT * FROM ls('{self.url('nope')}')", "not found")

    def test_ls_recursive(self):
        self.assertEqual(self.q(f"SELECT count(*) FROM ls('{self.url('nested')}', recursive := true)"), [(5,)])

    def test_stat(self):
        size, kind, has_mtime = self.q(
            f"SELECT size, type, modified IS NOT NULL FROM stat('{self.url('nested/x.csv')}')"
        )[0]
        self.assertEqual((size, kind, has_mtime), (4, "file", True))

    def test_du_is_cumulative(self):
        self.assertEqual(
            self.q(f"SELECT file_count FROM du('{self.url('nested')}') WHERE directory = '{self.url('nested')}'"),
            [(3,)],
        )

    def test_glob(self):
        self.assertEqual(self.q(f"SELECT count(*) FROM glob('{self.url('many')}/*.csv')"), [(1500,)])
        self.assertEqual(self.q(f"SELECT count(*) FROM glob('{self.url('nested')}/**/*.csv')"), [(3,)])
        self.assertEqual(self.q(f"SELECT count(*) FROM glob('{self.url('many')}/*.parquet')"), [(0,)])


class ReadTest(SFTPTest):
    MULTI = 12  # files in multi/, of each format

    @classmethod
    def populate(cls, root):
        con = duckdb.connect()
        con.execute(f"COPY (SELECT i AS id, 'n' || i AS name FROM range(1000) t(i)) TO '{root}/t.csv'")
        con.execute(f"COPY (SELECT i AS id FROM range(500) t(i)) TO '{root}/t.json' (FORMAT JSON)")
        con.execute(
            f"COPY (SELECT i AS id, i % 7 AS k, i * 2 AS d FROM range(1000000) t(i)) "
            f"TO '{root}/t.parquet' (FORMAT PARQUET, ROW_GROUP_SIZE 100000)"
        )
        rnd = random.Random(7)
        with open(os.path.join(root, "big.bin"), "wb") as f:
            for _ in range(16):
                f.write(rnd.randbytes(4 << 20))  # 64 MiB
        open(os.path.join(root, "empty.csv"), "w").close()
        os.makedirs(os.path.join(root, "multi"))
        for i in range(cls.MULTI):
            for fmt in ("csv", "parquet"):
                con.execute(
                    f"COPY (SELECT i AS id FROM range(1000) t(i)) TO '{root}/multi/f{i:02d}.{fmt}' (FORMAT {fmt})"
                )
        for name in SPECIAL_NAMES:
            with open(os.path.join(root, name), "w") as f:
                f.write("x\n42\n")

    def test_csv_json_parquet(self):
        self.assertEqual(self.q(f"SELECT count(*), sum(id) FROM read_csv('{self.url('t.csv')}')"), [(1000, 499500)])
        self.assertEqual(self.q(f"SELECT count(*) FROM read_json('{self.url('t.json')}')"), [(500,)])
        self.assertEqual(
            self.q(f"SELECT count(*) FROM read_parquet('{self.url('t.parquet')}') WHERE k = 3"), [(142857,)]
        )

    def test_large_file_checksum(self):
        expected = sha256(os.path.join(self.root, "big.bin"))
        self.assertEqual(self.q(f"SELECT sha256(content) FROM read_blob('{self.url('big.bin')}')"), [(expected,)])

    def test_empty_file(self):
        self.assertEqual(self.q(f"SELECT length(content) FROM read_text('{self.url('empty.csv')}')"), [(0,)])

    def test_special_names(self):
        for name in SPECIAL_NAMES:
            with self.subTest(name=name):
                url = self.url(name).replace("'", "''")
                self.assertEqual(self.q(f"SELECT sum(x) FROM read_csv('{url}')"), [(42,)])

    # DuckDB reads the row groups of one file, and the files of a list, from
    # several threads at once (#94).  Every run is in a fresh process, so the
    # first one also opens its sessions concurrently; DuckDB's own cache of
    # remote reads is off so that each run reads from the server.
    NO_FILE_CACHE = "SET enable_external_file_cache = false"
    RUNS = 10

    def run_parallel(self, query, threads, runs=1):
        """Rows of `query` in each of `runs` runs, in one child process."""
        statements = [self.NO_FILE_CACHE, self.secret] + [query] * runs
        return run_isolated(statements, threads=threads, timeout=300, every=True)[2:]

    def test_parquet_with_parallel_threads(self):
        query = f"SELECT count(*), sum(d) FROM read_parquet('{self.url('t.parquet')}')"
        for threads in (1, 2, 4, 8, 0):  # 0: DuckDB's default, one per CPU
            with self.subTest(threads=threads or "default"):
                rows = self.run_parallel(query, threads, runs=self.RUNS)
                self.assertEqual(rows, [[[1000000, 999999000000]]] * self.RUNS)

    def test_many_files_with_threads(self):
        files = ", ".join(f"'{self.url(f'multi/f{i:02d}.csv')}'" for i in range(self.MULTI))
        expected = [[self.MULTI * 1000, self.MULTI * 499500]]
        self.assertEqual(self.run_parallel(f"SELECT count(*), sum(id) FROM read_csv([{files}])", 8), [expected])
        self.assertEqual(
            self.run_parallel(f"SELECT count(*), sum(id) FROM read_parquet('{self.url('multi')}/*.parquet')", 8),
            [expected],
        )

    def test_large_file_checksum_with_threads(self):
        expected = sha256(os.path.join(self.root, "big.bin"))
        for threads in (8, 0):
            with self.subTest(threads=threads or "default"):
                rows = self.run_parallel(f"SELECT sha256(content) FROM read_blob('{self.url('big.bin')}')", threads)
                self.assertEqual(rows, [[[expected]]])


class WriteTest(SFTPTest):
    @classmethod
    def populate(cls, root):
        os.makedirs(os.path.join(root, "w"))

    def test_copy_and_read_back(self):
        self.q(f"COPY (SELECT i FROM range(100) t(i)) TO '{self.url('w/small.csv')}'")
        self.assertEqual(self.q(f"SELECT sum(i) FROM read_csv('{self.url('w/small.csv')}')"), [(4950,)])

    def test_large_copy_checksum(self):
        query = "SELECT i, md5(i::VARCHAR) AS h FROM range(1000000) t(i) ORDER BY i"
        local = os.path.join(self.dir, "local.csv")
        con = duckdb.connect()
        con.execute("SET threads=1")
        con.execute(f"COPY ({query}) TO '{local}'")
        self.q(f"COPY ({query}) TO '{self.url('w/big.csv')}'")  # > 4 MiB: several chunks
        self.assertEqual(sha256(os.path.join(self.root, "w/big.csv")), sha256(local))

    def test_empty_file(self):
        self.q(f"COPY (SELECT 1 AS x WHERE false) TO '{self.url('w/empty.csv')}' (HEADER false)")
        self.assertEqual(os.path.getsize(os.path.join(self.root, "w/empty.csv")), 0)

    def test_partitioned_write_creates_directories(self):
        self.q(
            f"COPY (SELECT i % 3 AS k, i FROM range(30) t(i)) TO '{self.url('w/part')}' (FORMAT PARQUET, PARTITION_BY (k))"
        )
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "w/part"))), ["k=0", "k=1", "k=2"])

    def test_overwrite_without_tmp_file(self):
        self.q(f"COPY (SELECT 1 AS x) TO '{self.url('w/ow1.csv')}'")
        self.q(f"COPY (SELECT 2 AS x) TO '{self.url('w/ow1.csv')}' (USE_TMP_FILE false)")
        self.assertEqual(self.q(f"SELECT x FROM read_csv('{self.url('w/ow1.csv')}')"), [(2,)])

    def test_overwrite_existing_file(self):
        # DuckDB writes tmp_ow2.csv and renames it over ow2.csv, which OpenSSH's
        # plain SFTP rename refuses (#100).
        os.makedirs(os.path.join(self.root, "w/ow"))
        for x in (1, 2, 3):
            self.q(f"COPY (SELECT {x} AS x) TO '{self.url('w/ow/ow2.csv')}'")
            self.assertEqual(self.q(f"SELECT x FROM read_csv('{self.url('w/ow/ow2.csv')}')"), [(x,)])
        self.assertEqual(os.listdir(os.path.join(self.root, "w/ow")), ["ow2.csv"], "no tmp_ or backup file is left")

    def test_parallel_partitioned_write(self):
        # Eight files written at once, each in several chunks, each chunk on
        # whichever pooled session is free (#94).
        url = self.url("w/ppart")
        query = "SELECT i % 8 AS k, i, md5(i::VARCHAR) AS h FROM range(2000000) t(i)"
        run_isolated([self.secret, f"COPY ({query}) TO '{url}' (FORMAT CSV, PARTITION_BY (k))"], threads=8, timeout=300)
        local = duckdb.connect()
        self.assertEqual(
            local.execute(
                f"SELECT count(*), sum(i), count(DISTINCT h) FROM read_csv('{self.root}/w/ppart/*/*.csv')"
            ).fetchall(),
            [(2000000, 1999999000000, 2000000)],
        )
        rows = run_isolated(
            [self.secret, f"SELECT count(*), sum(i) FROM read_csv('{url}/*/*.csv', hive_partitioning = false)"],
            threads=8,
        )
        self.assertEqual(rows, [[2000000, 1999999000000]])

    FAILING_QUERY = (
        "SELECT CASE WHEN i < 2000000 THEN repeat('z', 50) ELSE error('deliberate failure') END AS c "
        "FROM range(3000000) t(i)"
    )

    def test_failed_copy_keeps_existing_file(self):
        path = os.path.join(self.root, "w/keep.csv")
        with open(path, "w") as f:
            f.write("x\nORIGINAL\n")
        self.assertFails(f"COPY ({self.FAILING_QUERY}) TO '{self.url('w/keep.csv')}'", "deliberate failure")
        with open(path) as f:
            self.assertEqual(f.read(), "x\nORIGINAL\n")

    def assertFailedCopyLeavesNothing(self, query, name):
        # Same as the local filesystem: a failed COPY without a temporary file
        # removes what it wrote, and the file it replaced is gone too (#102).
        path = os.path.join(self.root, "w", name)
        with open(path, "w") as f:
            f.write("x\nORIGINAL\n")
        self.assertFails(f"COPY ({query}) TO '{self.url('w/' + name)}' (USE_TMP_FILE false)", "deliberate failure")
        if os.path.exists(path):
            with open(path, "rb") as f:
                head = f.read(16)
            self.fail(f"{name} left behind: {os.path.getsize(path)} bytes starting {head!r}")

    def test_failed_copy_without_tmp_file_leaves_nothing(self):
        # Fails after ~100 MB, so most of the file was already uploaded.
        self.assertFailedCopyLeavesNothing(self.FAILING_QUERY, "gone.csv")

    def test_failed_small_copy_without_tmp_file_leaves_nothing(self):
        # Fails before a whole chunk was written: nothing was uploaded yet.
        query = "SELECT CASE WHEN i < 1000 THEN 'z' ELSE error('deliberate failure') END AS c FROM range(5000) t(i)"
        self.assertFailedCopyLeavesNothing(query, "gone_small.csv")


class ExternalChangeTest(SFTPTest):
    """A file rewritten on the server between two queries of one session (#105)."""

    def rewrite(self, rel, content):
        with open(os.path.join(self.root, rel), "w") as f:
            f.write(content)

    def total(self, rel):
        return self.q(f"SELECT sum(x) FROM read_csv('{self.url(rel)}')")[0][0]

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


class ClosingServer:
    """Accepts TCP connections on a port and closes each at once, counting them."""

    def __init__(self, port):
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
        self.sock.listen(16)
        # Polled, so that close() really stops listening: a socket closed
        # while another thread waits in accept() keeps accepting.
        self.sock.settimeout(0.1)
        self.accepted = 0
        self.closing = False
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while not self.closing:
            try:
                client, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.accepted += 1
            client.close()

    def close(self):
        self.closing = True
        self.thread.join(timeout=5)
        self.sock.close()


class ReconnectTest(SFTPTest):
    """A session the server dropped is replaced on the next use (#101)."""

    @classmethod
    def populate(cls, root):
        with open(os.path.join(root, "t.csv"), "w") as f:
            f.write("x\n1\n")
        duckdb.connect().execute(
            f"COPY (SELECT i AS d FROM range(1000000) t(i)) TO '{root}/t.parquet' (FORMAT PARQUET, ROW_GROUP_SIZE 100000)"
        )

    def sum_x(self, con=None):
        return (con or self.con).execute(f"SELECT sum(x) FROM read_csv('{self.url('t.csv')}')").fetchall()

    def test_query_after_server_restart(self):
        self.assertEqual(self.sum_x(), [(1,)])
        self.server.restart()
        self.assertEqual(self.sum_x(), [(1,)])

    def test_parallel_query_after_server_restart(self):
        # Several pooled sessions, all dropped by the restart.  In a child
        # process: before #94 was fixed, parallel reads could crash.
        query = f"SELECT count(*), sum(d) FROM read_parquet('{self.url('t.parquet')}')"
        before = ["SET enable_external_file_cache = false", self.secret, query]
        rows = run_isolated_around(before, self.server.restart, [query] * 3, threads=8)
        self.assertEqual(rows[2:], [[[1000000, 499999500000]]] * 4)

    def test_server_down_fails_clearly_and_recovers(self):
        self.assertEqual(self.sum_x(), [(1,)])
        self.server.stop()
        try:
            for _ in range(2):
                start = time.monotonic()
                self.assertFails(f"SELECT sum(x) FROM read_csv('{self.url('t.csv')}')", "TCP connect failed")
                self.assertLess(time.monotonic() - start, 5)
        finally:
            self.server.start()
        self.assertEqual(self.sum_x(), [(1,)])

    def test_persistent_failure_is_not_retried_in_a_loop(self):
        self.assertEqual(self.sum_x(), [(1,)])
        self.server.stop()
        # A server that takes every connection and drops it at once: each
        # attempt shows up as one accepted connection.
        closing = ClosingServer(self.server.port)
        try:
            for _ in range(3):
                before = closing.accepted
                start = time.monotonic()
                message = self.assertFails(f"SELECT sum(x) FROM read_csv('{self.url('t.csv')}')")
                self.assertLess(time.monotonic() - start, 5)
                self.assertIn(f"127.0.0.1:{self.server.port}", message)
                self.assertLessEqual(closing.accepted - before, 1, message)
        finally:
            closing.close()
            self.server.start()
        self.assertEqual(self.sum_x(), [(1,)])


class SilentServer:
    """Accepts TCP connections and never sends a byte, like a hung sshd."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.clients = []
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            self.clients.append(client)

    def close(self):
        self.sock.close()
        for client in self.clients:
            client.close()


def descendants(pid):
    out = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()
    found = [int(p) for p in out]
    for child in list(found):
        found += descendants(child)
    return found


class TimeoutTest(SFTPTest):
    """cloudfs_sftp_timeout bounds a connection to a server that stops answering (#104)."""

    TIMEOUT = 2
    MARGIN = 8  # seconds allowed beyond the timeout: process start, connect, teardown

    @classmethod
    def populate(cls, root):
        with open(os.path.join(root, "t.csv"), "w") as f:
            f.write("x\n1\n")

    def timed_failure(self, con, sql):
        start = time.monotonic()
        message = self.assertFails(sql, con=con)
        return time.monotonic() - start, message

    def test_setting(self):
        con = connect()
        self.assertEqual(con.execute("SELECT current_setting('cloudfs_sftp_timeout')").fetchall(), [(30,)])

    def test_server_that_never_speaks_ssh(self):
        silent = SilentServer()
        try:
            # In a child process: without a timeout the query would hang the suite.
            start = time.monotonic()
            with self.assertRaises(AssertionError) as ctx:
                run_isolated(
                    [
                        f"SET cloudfs_sftp_timeout = {self.TIMEOUT}",
                        self.secret,
                        f"SELECT * FROM read_csv('sftp://{USER}@127.0.0.1:{silent.port}/x.csv')",
                    ],
                    timeout=self.TIMEOUT + 60,
                )
            elapsed = time.monotonic() - start
        finally:
            silent.close()
        message = str(ctx.exception)
        self.assertIn("timed out", message)
        self.assertIn("cloudfs_sftp_timeout", message)
        self.assertLess(elapsed, self.TIMEOUT + self.MARGIN)

    def test_server_that_stops_answering(self):
        con = connect(threads=1)
        con.execute(self.secret)
        con.execute(f"SET cloudfs_sftp_timeout = {self.TIMEOUT}")
        url = self.url("t.csv")
        self.assertEqual(con.execute(f"SELECT sum(x) FROM read_csv('{url}')").fetchall(), [(1,)])
        # Freeze the server side of the established session: it stays connected
        # and never answers again.
        sessions = descendants(self.server.proc.pid)
        self.assertTrue(sessions, "the sshd session process was not found")
        for pid in sessions:
            os.kill(pid, signal.SIGSTOP)
        try:
            # The cache would answer without asking the server.
            con.execute("SELECT cloudfs_clear_cache()")
            elapsed, message = self.timed_failure(con, f"SELECT sum(x) FROM read_csv('{url}')")
        finally:
            for pid in sessions:
                try:
                    os.kill(pid, signal.SIGCONT)
                except ProcessLookupError:
                    pass
        self.assertIn("timed out", message)
        self.assertIn("cloudfs_sftp_timeout", message)
        self.assertLess(elapsed, self.TIMEOUT + self.MARGIN)
        # The timed-out session is dropped; the next query connects afresh.
        self.assertEqual(con.execute(f"SELECT sum(x) FROM read_csv('{url}')").fetchall(), [(1,)])


if __name__ == "__main__":
    print(f"extension: {EXTENSION}\nsshd:      {SSHD}\nduckdb:    {duckdb.__version__}\n")
    try:
        unittest.main(verbosity=2)
    finally:
        shutil.rmtree(WORKDIR, ignore_errors=True)
