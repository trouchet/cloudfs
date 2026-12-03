"""Topologies a run measures through, and the lifecycle of their processes (BENCH-004B, RFC §4.2 and §10).

A scenario's ``topology`` key selects one:

``none``
    No agent (the default): the workload works on its own.
``vfs-local``
    The runner starts a ``cloudfs-agent`` on a free loopback port, serving the
    scenario's ``dataset`` directory (or an empty folder of the run's working
    directory), checks it with ``/v1/ping`` and stops it when the run ends,
    whatever happens.  The agent binary is ``$CLOUDFS_AGENT`` or is built from
    ``agent/`` with ``go build``, as the integration suite does.
``vfs-remote``
    An agent someone else runs: ``endpoint`` (``http://host:port`` or
    ``https://...``) from the scenario or, when the scenario has none, from
    ``$CLOUDFS_VFS_ENDPOINT``; the token from the environment variable named by
    ``token_env`` (default ``CLOUDFS_VFS_TOKEN``), never from a file.  No
    process is started.

Either way the workload receives an ``Endpoint`` as ``ctx.endpoint``, and the
network round-trip time to the agent is measured with ``rtt_pings`` pings.

A ``vfs-local`` scenario with a ``faults`` rules file (the bundled
``vfs-local-proxy``, or ``--faults``) also starts the fault-injection proxy of
``benchmarks/faultproxy`` in front of the agent: the endpoint is the proxy's
URL, the RTT is still measured to the agent itself, and the run directory gets
``faults.json`` (rules, seed, counts) and ``faults.jsonl`` (one line per
request with the action applied).  Never use it outside tests and benchmarks.
"""

import dataclasses
import hashlib
import json
import os
import secrets
import socket
import ssl
import statistics
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from benchmarks.datasets import manifest
from benchmarks.faultproxy import proxy as fault_proxy
from benchmarks.faultproxy import rules as fault_rules

TOPOLOGIES = ("none", "vfs-local", "vfs-remote")
DEFAULT_TOKEN_ENV = "CLOUDFS_VFS_TOKEN"
ENDPOINT_ENV = "CLOUDFS_VFS_ENDPOINT"

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_SOURCE = os.path.join(REPO_ROOT, "agent")

STARTUP_TIMEOUT_S = 15
STOP_TIMEOUT_S = 10
PING_TIMEOUT_S = 10


class PreparationError(Exception):
    """The run cannot start: the reason is recorded in run.json as it is."""


@dataclasses.dataclass(frozen=True)
class Endpoint:
    """How a workload reaches the agent.  ``token`` is a secret: never write it to results."""

    topology: str
    url: str  # http(s)://host:port
    token: str
    agent_version: str
    root: str = None  # the served directory, vfs-local only

    @property
    def vfs_base(self):
        """``vfs://host:port`` (``vfs+tls://`` over HTTPS), to which a path is appended."""
        parsed = urllib.parse.urlsplit(self.url)
        scheme = "vfs+tls" if parsed.scheme == "https" else "vfs"
        return f"{scheme}://{parsed.netloc}"

    def describe(self):
        """What may be recorded about the endpoint: everything but the token."""
        return {"topology": self.topology, "url": self.url, "agent_version": self.agent_version}


# ---------------------------------------------------------------------------
# HTTP to the agent
# ---------------------------------------------------------------------------


def ping(url, token, timeout=PING_TIMEOUT_S, context=None):
    """``GET /v1/ping``; return the agent version or raise PreparationError."""
    req = urllib.request.Request(url.rstrip("/") + "/v1/ping", headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise PreparationError(f"agent at {url} answered /v1/ping with HTTP {e.code}") from e
    except (OSError, ValueError) as e:
        raise PreparationError(f"agent at {url} is not reachable: {e}") from e
    if body.get("status") != "ok" or not body.get("version"):
        raise PreparationError(f"agent at {url} answered /v1/ping with {body!r}")
    return body["version"]


def measure_rtt(url, token, n, context=None):
    """``{"median": ms, "n": n, "samples": [ms, ...]}`` over n pings."""
    samples = []
    for _ in range(n):
        start = time.perf_counter()
        ping(url, token, context=context)
        samples.append((time.perf_counter() - start) * 1000)
    return {"median": statistics.median(samples), "n": n, "samples": samples}


# ---------------------------------------------------------------------------
# Agent process
# ---------------------------------------------------------------------------


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def find_agent(workdir):
    """``$CLOUDFS_AGENT``, or an agent built from ``agent/`` into workdir."""
    agent = os.environ.get("CLOUDFS_AGENT")
    if agent:
        if not os.path.isfile(agent):
            raise PreparationError(f"CLOUDFS_AGENT does not exist: {agent}")
        return os.path.abspath(agent)
    out = os.path.join(workdir, "cloudfs-agent" + (".exe" if os.name == "nt" else ""))
    try:
        subprocess.run(
            ["go", "build", "-o", out, "."], cwd=AGENT_SOURCE, check=True, capture_output=True, text=True, timeout=600
        )
    except FileNotFoundError as e:
        raise PreparationError("cloudfs-agent not found: set CLOUDFS_AGENT or install Go to build agent/") from e
    except subprocess.CalledProcessError as e:
        raise PreparationError(f"could not build cloudfs-agent: {e.stderr.strip()[-500:]}") from e
    return out


class AgentProcess:
    """A cloudfs-agent serving ``root`` on 127.0.0.1; ``stop()`` always leaves no process behind."""

    def __init__(self, binary, root, workdir):
        self.binary = binary
        self.root = root
        self.port = free_port()
        self.token = secrets.token_hex(16)
        self.url = f"http://127.0.0.1:{self.port}"
        self.log_path = os.path.join(workdir, "agent.log")
        self._log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(
            [binary, "--token", self.token, "--bind", "127.0.0.1", "--port", str(self.port), "--root", root],
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )

    def _log_tail(self):
        self._log.flush()
        try:
            with open(self.log_path, "rb") as f:
                return f.read()[-800:].decode("utf-8", "replace").strip()
        except OSError:
            return ""

    def wait_ready(self, timeout=STARTUP_TIMEOUT_S):
        """The agent version, once /v1/ping answers; PreparationError if it exits or never answers."""
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise PreparationError(f"cloudfs-agent exited with status {self.proc.returncode}: {self._log_tail()}")
            try:
                return ping(self.url, self.token, timeout=1)
            except PreparationError as e:
                last = e
                time.sleep(0.05)
        raise PreparationError(f"cloudfs-agent did not answer /v1/ping within {timeout}s ({last})")

    def stop(self):
        """Terminate, then kill if needed; return the exit status."""
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=STOP_TIMEOUT_S)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=STOP_TIMEOUT_S)
            return self.proc.returncode
        finally:
            self._log.close()


# ---------------------------------------------------------------------------
# Topologies
# ---------------------------------------------------------------------------


class NoTopology:
    name = "none"
    endpoint = None
    rtt = None
    agent = None

    def start(self):
        return None

    def stop(self):
        pass


class VfsLocal:
    name = "vfs-local"

    def __init__(self, cfg, workdir):
        self.cfg = cfg
        self.workdir = workdir
        self.agent = None
        self.agent_binary = None
        self.endpoint = None
        self.rtt = None
        self.exit_status = None
        self.fault_proxy = None

    def start(self):
        ruleset = None
        if self.cfg.faults is not None:
            try:
                ruleset = fault_rules.load(self.cfg.faults)
            except ValueError as e:
                raise PreparationError(f"fault rules: {e}") from e
        self.agent_binary = find_agent(self.workdir)
        root = self.cfg.dataset
        if root is None:
            root = os.path.join(self.workdir, "root")
            os.makedirs(root, exist_ok=True)
        self.agent = AgentProcess(self.agent_binary, os.path.abspath(root), self.workdir)
        version = self.agent.wait_ready()
        url = self.agent.url
        if ruleset is not None:
            self.fault_proxy = fault_proxy.FaultProxy(self.agent.url, ruleset).start()
            url = self.fault_proxy.url
        self.endpoint = Endpoint(self.name, url, self.agent.token, version, root=self.agent.root)
        self.rtt = measure_rtt(self.agent.url, self.agent.token, self.cfg.rtt_pings)
        return self.endpoint

    def stop(self):
        try:
            if self.fault_proxy is not None:
                self.fault_proxy.stop()
        finally:
            if self.agent is not None:
                self.exit_status = self.agent.stop()


class VfsRemote:
    name = "vfs-remote"
    agent = None
    agent_binary = None

    def __init__(self, cfg, workdir):
        self.cfg = cfg
        self.endpoint = None
        self.rtt = None

    def start(self):
        url = self.cfg.endpoint or os.environ.get(ENDPOINT_ENV)
        if not url:
            raise PreparationError(f"vfs-remote needs an endpoint in the scenario or in ${ENDPOINT_ENV}")
        if not url.startswith(("http://", "https://")):
            raise PreparationError(f"vfs-remote endpoint must start with http:// or https://, got {url!r}")
        token = os.environ.get(self.cfg.token_env)
        if not token:
            raise PreparationError(f"vfs-remote needs the agent token in ${self.cfg.token_env}")
        context = ssl.create_default_context() if url.startswith("https://") else None
        version = ping(url, token, context=context)
        self.endpoint = Endpoint(self.name, url.rstrip("/"), token, version)
        self.rtt = measure_rtt(self.endpoint.url, token, self.cfg.rtt_pings, context=context)
        return self.endpoint

    def stop(self):
        pass


FAULTS_FILE = "faults.json"
FAULTS_LOG = "faults.jsonl"


def write_fault_files(run_dir, topology):
    """``faults.json`` and ``faults.jsonl`` of a run through the fault proxy; nothing without one."""
    proxy = getattr(topology, "fault_proxy", None)
    if proxy is None:
        return
    with open(proxy.ruleset.source, "rb") as f:
        sha = hashlib.sha256(f.read()).hexdigest()
    doc = {
        "source": proxy.ruleset.source,
        "sha256": sha,
        **proxy.ruleset.describe(),
        "upstream": proxy.upstream,
        "proxy_url": proxy.url,
        "counts": proxy.counts(),
        "log": FAULTS_LOG,
    }
    with open(os.path.join(run_dir, FAULTS_FILE), "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2)
        f.write("\n")
    with open(os.path.join(run_dir, FAULTS_LOG), "w", encoding="utf-8") as f:
        for entry in proxy.log:
            f.write(json.dumps(entry) + "\n")


def open_topology(cfg, workdir):
    return {"none": NoTopology, "vfs-local": VfsLocal, "vfs-remote": VfsRemote}[cfg.topology](
        *(() if cfg.topology == "none" else (cfg, workdir))
    )


def validate_dataset(path):
    """Raise PreparationError, naming every problem, unless path matches its manifest (RFC §10 step 2)."""
    try:
        manifest.validate(path)
    except (OSError, ValueError) as e:
        raise PreparationError(f"dataset {path} failed its integrity check: no readable manifest ({e})") from e
    except manifest.ManifestError as e:
        raise PreparationError(f"dataset {path} failed its integrity check: " + "; ".join(e.problems)) from e
