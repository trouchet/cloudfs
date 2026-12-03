"""Runner configuration: a TOML file of profiles and scenarios, validated.

A *profile* says how many iterations to run (``warmup`` discarded, ``samples``
measured).  A *scenario* says under which conditions (``concurrency``,
``threads``, ``cache_state``), through which ``topology`` (``none``,
``vfs-local`` or ``vfs-remote``, see ``scenarios.py``), on which ``dataset``
and with which workload parameters (``[scenarios.<name>.params]``, passed to
the workload as they are).  A ``vfs-local`` scenario may name a ``faults`` rules
file (relative to the configuration file), which puts the fault-injection proxy
of ``benchmarks/faultproxy`` between CloudFS and the agent.  A run
selects one of each; ``[defaults]`` names the ones used when the command line
does not.  See ``default.toml`` next to this module.

Every error is a ``ConfigError`` whose ``key`` is the dotted path of the
offending key, e.g. ``profiles.smoke.samples``.
"""

import dataclasses
import os
import tomllib

from benchmarks.load import settings as load_settings

DEFAULT_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "default.toml")

CACHE_STATES = ("cold", "warm")

_TOP_LEVEL = {"defaults", "profiles", "scenarios"}
_DEFAULTS_KEYS = {"scenario", "profile"}
_PROFILE_KEYS = {"warmup", "samples"}
_SCENARIO_KEYS = {
    "concurrency",
    "threads",
    "cache_state",
    "params",
    "topology",
    "dataset",
    "endpoint",
    "token_env",
    "rtt_pings",
    "resource_interval_ms",
    "temp_dir",
    "paths",
    "faults",
    "load",
}
TOPOLOGIES = ("none", "vfs-local", "vfs-remote")
# Access paths of benchmarks/paths.py; listed here so the configuration can be
# checked without importing duckdb.  test_baseline checks the two agree.
ACCESS_PATHS = ("cloudfs-vfs", "download-then-local", "local", "raw-http")
DEFAULT_TOKEN_ENV = "CLOUDFS_VFS_TOKEN"


class ConfigError(Exception):
    """The configuration is invalid.  ``key`` is the dotted path of the invalid key."""

    def __init__(self, key, message):
        self.key = key
        super().__init__(f"{key}: {message}" if key else message)


@dataclasses.dataclass(frozen=True)
class RunConfig:
    """The resolved configuration of one run."""

    scenario: str
    profile: str
    warmup: int
    samples: int
    concurrency: int
    threads: int
    cache_state: str
    params: dict
    source: str
    topology: str = "none"
    dataset: str = None
    endpoint: str = None
    token_env: str = DEFAULT_TOKEN_ENV
    rtt_pings: int = 10
    resource_interval_ms: int = 50
    temp_dir: str = None
    # Access path IDs (BENCH-005A), in the order they alternate; () for none.
    paths: tuple = ()
    # Fault rules file for the proxy in front of a vfs-local agent (BENCH-010A),
    # absolute; None for no proxy.
    faults: str = None
    # W5 load settings (BENCH-009A, benchmarks/load/settings.py); None for a
    # run of sequential samples.
    load: object = None


def _table(value, key):
    if not isinstance(value, dict):
        raise ConfigError(key, "must be a table")
    return value


def _check_keys(table, allowed, prefix):
    for name in sorted(table):
        if name not in allowed:
            dotted = f"{prefix}.{name}" if prefix else name
            raise ConfigError(dotted, f"unknown key (allowed: {', '.join(sorted(allowed))})")


def _int(table, name, prefix, minimum, default=None):
    key = f"{prefix}.{name}"
    if name not in table:
        if default is None:
            raise ConfigError(key, "is required")
        return default
    value = table[name]
    # bool is a subclass of int; ``samples = true`` is a mistake, not 1.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(key, f"must be an integer, got {value!r}")
    if value < minimum:
        raise ConfigError(key, f"must be >= {minimum}, got {value}")
    return value


def _select(data, section, chosen, default_key):
    if chosen is None:
        chosen = data.get("defaults", {}).get(default_key)
        if chosen is None:
            raise ConfigError(f"defaults.{default_key}", f"no {default_key} given and no default configured")
    if not isinstance(chosen, str):
        raise ConfigError(f"defaults.{default_key}", f"must be a string, got {chosen!r}")
    tables = data.get(section, {})
    if chosen not in tables:
        known = ", ".join(sorted(tables)) or "none"
        raise ConfigError(f"{section}.{chosen}", f"not defined (defined: {known})")
    return chosen, _table(tables[chosen], f"{section}.{chosen}")


def check_paths(value, key):
    """Raise ConfigError unless value is a list of distinct known access path IDs; return it as a tuple."""
    if not isinstance(value, (list, tuple)):
        raise ConfigError(key, f"must be a list of access paths, got {value!r}")
    for name in value:
        if name not in ACCESS_PATHS:
            raise ConfigError(key, f"unknown access path {name!r} (known: {', '.join(ACCESS_PATHS)})")
    for name in value:
        if list(value).count(name) > 1:
            raise ConfigError(key, f"access path {name!r} is listed twice")
    return tuple(value)


def parse(data, scenario=None, profile=None, source="<memory>"):
    """Validate a decoded TOML document and resolve the selected scenario and profile."""
    _check_keys(data, _TOP_LEVEL, "")
    _check_keys(_table(data.get("defaults", {}), "defaults"), _DEFAULTS_KEYS, "defaults")
    # Validate every profile and scenario, not only the selected ones, so a
    # typo is caught the first time the file is used.
    for name, table in _table(data.get("profiles", {}), "profiles").items():
        prefix = f"profiles.{name}"
        _check_keys(_table(table, prefix), _PROFILE_KEYS, prefix)
        _int(table, "warmup", prefix, 0)
        _int(table, "samples", prefix, 1)
    for name, table in _table(data.get("scenarios", {}), "scenarios").items():
        prefix = f"scenarios.{name}"
        _check_keys(_table(table, prefix), _SCENARIO_KEYS, prefix)
        concurrency = _int(table, "concurrency", prefix, 1, default=1)
        if concurrency != 1:
            # Concurrent workers are W5's [load] table (BENCH-009A), not this key.
            raise ConfigError(
                f"{prefix}.concurrency", "only 1 is supported; set concurrent workers in the scenario's load table"
            )
        _int(table, "threads", prefix, 1, default=1)
        cache_state = table.get("cache_state", "cold")
        if cache_state not in CACHE_STATES:
            raise ConfigError(f"{prefix}.cache_state", f"must be one of {', '.join(CACHE_STATES)}, got {cache_state!r}")
        _table(table.get("params", {}), f"{prefix}.params")
        topology = table.get("topology", "none")
        if topology not in TOPOLOGIES:
            raise ConfigError(f"{prefix}.topology", f"must be one of {', '.join(TOPOLOGIES)}, got {topology!r}")
        for key in ("dataset", "endpoint", "token_env", "temp_dir", "faults"):
            if key in table and not (isinstance(table[key], str) and table[key]):
                raise ConfigError(f"{prefix}.{key}", f"must be a non-empty string, got {table[key]!r}")
        endpoint = table.get("endpoint")
        if topology == "vfs-remote":
            if endpoint is not None and not endpoint.startswith(("http://", "https://")):
                raise ConfigError(f"{prefix}.endpoint", f"must start with http:// or https://, got {endpoint!r}")
        elif endpoint is not None:
            raise ConfigError(f"{prefix}.endpoint", f"only applies to topology 'vfs-remote', not {topology!r}")
        if "faults" in table and topology != "vfs-local":
            raise ConfigError(f"{prefix}.faults", f"only applies to topology 'vfs-local', not {topology!r}")
        check_paths(table.get("paths", []), f"{prefix}.paths")
        _int(table, "rtt_pings", prefix, 1, default=10)
        _int(table, "resource_interval_ms", prefix, 1, default=50)
        if "load" in table:
            load_settings.parse(table["load"], f"{prefix}.load")

    profile, p = _select(data, "profiles", profile, "profile")
    scenario, s = _select(data, "scenarios", scenario, "scenario")
    return RunConfig(
        scenario=scenario,
        profile=profile,
        warmup=p["warmup"],
        samples=p["samples"],
        concurrency=s.get("concurrency", 1),
        threads=s.get("threads", 1),
        cache_state=s.get("cache_state", "cold"),
        params=dict(s.get("params", {})),
        source=source,
        topology=s.get("topology", "none"),
        dataset=s.get("dataset"),
        endpoint=s.get("endpoint"),
        token_env=s.get("token_env", DEFAULT_TOKEN_ENV),
        rtt_pings=s.get("rtt_pings", 10),
        resource_interval_ms=s.get("resource_interval_ms", 50),
        temp_dir=s.get("temp_dir"),
        paths=tuple(s.get("paths", ())),
        faults=_relative_to(s.get("faults"), source),
        load=load_settings.parse(s["load"], f"scenarios.{scenario}.load") if "load" in s else None,
    )


def _relative_to(path, source):
    """``path`` made absolute against the directory of the configuration file ``source``."""
    if path is None:
        return None
    base = os.path.dirname(os.path.abspath(source)) if os.path.isfile(source) else os.getcwd()
    return os.path.normpath(os.path.join(base, path))


def load(path=None, scenario=None, profile=None):
    """Read, validate and resolve a TOML configuration file (default: ``default.toml``)."""
    path = path or DEFAULT_CONFIG_PATH
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(None, f"{path}: invalid TOML: {e}") from e
    except OSError as e:
        raise ConfigError(None, f"{path}: {e.strerror}") from e
    return parse(data, scenario=scenario, profile=profile, source=path)
