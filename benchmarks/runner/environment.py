"""``environment.json``: where a run ran (BENCH-004B, RFC-BENCH-001 §7.1).

Written in the run directory next to ``run.json`` once the topology is up and
before the first iteration.  Every key of ``REQUIRED_KEYS`` is always present;
a value that cannot be read on this platform is ``null`` and ``unavailable``
says why, so a missing value is never silent.  The agent's token is never
written.
"""

import json
import os
import platform
import sys

from benchmarks.datasets import manifest

ENVIRONMENT_FILE = "environment.json"
SCHEMA_VERSION = "1.0"

REQUIRED_KEYS = (
    "schema_version",
    "kind",
    "run_id",
    "topology",
    "os",
    "kernel",
    "arch",
    "cpu",
    "memory_bytes",
    "data_dir",
    "data_filesystem",
    "network_rtt_ms",
    "agent_version",
    "endpoint",
    "dependencies",
    "unavailable",
)

EXTENSION_CANDIDATES = (
    os.path.join("build", "release", "extension", "cloudfs", "cloudfs.duckdb_extension"),
    os.path.join("build", "debug", "extension", "cloudfs", "cloudfs.duckdb_extension"),
    "cloudfs.duckdb_extension",
)


def _read(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def cpu_info(unavailable):
    model = None
    try:
        for line in _read("/proc/cpuinfo").splitlines():
            if line.lower().startswith("model name"):
                model = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    model = model or platform.processor() or None
    if model is None:
        unavailable["cpu.model"] = "no /proc/cpuinfo and platform.processor() is empty"
    return {"model": model, "logical_cores": os.cpu_count()}


def memory_bytes(unavailable):
    try:
        for line in _read("/proc/meminfo").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    unavailable["memory_bytes"] = f"no /proc/meminfo on {sys.platform}"
    return None


def filesystem_of(path, unavailable):
    """The type of the filesystem that holds path, from /proc/mounts (longest matching mount point)."""
    try:
        mounts = [line.split() for line in _read("/proc/mounts").splitlines()]
    except OSError:
        unavailable["data_filesystem"] = f"no /proc/mounts on {sys.platform}"
        return None
    real = os.path.realpath(path)
    best, fstype = "", None
    for fields in mounts:
        if len(fields) < 3:
            continue
        point = fields[1].replace("\\040", " ")
        inside = real == point or real.startswith(point.rstrip("/") + "/")
        if inside and len(point) > len(best):
            best, fstype = point, fields[2]
    if fstype is None:
        unavailable["data_filesystem"] = f"no mount point of {real} in /proc/mounts"
    return fstype


def find_extension(repo_root):
    """``$CLOUDFS_EXTENSION`` or a build output of the checkout, or None."""
    for path in [os.environ.get("CLOUDFS_EXTENSION")] + [os.path.join(repo_root, c) for c in EXTENSION_CANDIDATES]:
        if path and os.path.isfile(path):
            return os.path.abspath(path)
    return None


def dependencies(repo_root, agent_binary=None):
    """Versions and checksums of what the run depends on (RFC §10 step 1)."""
    env = manifest.environment()
    extension = find_extension(repo_root)
    return {
        "python": env["python"],
        "duckdb": env["duckdb"],
        "extension": {"path": extension, "sha256": manifest.sha256_file(extension)} if extension else None,
        "agent_binary": (
            {"path": agent_binary, "sha256": manifest.sha256_file(agent_binary)} if agent_binary else None
        ),
    }


def capture(run_id, topology, data_dir, deps):
    """The environment document of a run whose topology has been started."""
    unavailable = {}
    endpoint = topology.endpoint
    rtt = topology.rtt
    if endpoint is None:
        unavailable["network_rtt_ms"] = "topology 'none' has no agent"
        unavailable["agent_version"] = "topology 'none' has no agent"
        unavailable["endpoint"] = "topology 'none' has no agent"
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "environment",
        "run_id": run_id,
        "topology": topology.name,
        "os": platform.system(),
        "kernel": platform.release(),
        "arch": platform.machine(),
        "cpu": cpu_info(unavailable),
        "memory_bytes": memory_bytes(unavailable),
        "data_dir": data_dir,
        "data_filesystem": filesystem_of(data_dir, unavailable),
        "network_rtt_ms": rtt,
        "agent_version": endpoint.agent_version if endpoint else None,
        "endpoint": endpoint.describe() if endpoint else None,
        "dependencies": deps,
        "unavailable": unavailable,
    }


def write(run_dir, env):
    path = os.path.join(run_dir, ENVIRONMENT_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(env, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)
    return path
