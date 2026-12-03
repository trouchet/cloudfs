"""The Smoke, Standard and Stress dataset profiles (BENCH-003B, RFC-BENCH-001 §6).

A profile is a complete generator configuration kept in the versioned
``profiles.toml``, so a dataset is regenerated from its profile name and seed
alone::

    python -m benchmarks.datasets generate --profile smoke --out /tmp/smoke [--seed 1]

Smoke runs in CI; Standard and Stress are meant for manual runs (256 MiB and
1 GiB binaries and Parquet files).
"""

import os
import tomllib

from benchmarks.datasets import files

PROFILES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "profiles.toml")

_GENERATOR_KEYS = {"id", "small_tree", "empty_dirs", "csv", "json", "binary", "parquet"}


class ProfileError(Exception):
    pass


def load(path=None):
    """``(profiles, default_seed)`` from a profiles file (default: the bundled ``profiles.toml``)."""
    path = path or PROFILES_PATH
    with open(path, "rb") as f:
        data = tomllib.load(f)
    profiles = data.get("profiles", {})
    for name, cfg in profiles.items():
        unknown = set(cfg) - _GENERATOR_KEYS
        if unknown:
            raise ProfileError(f"profiles.{name}: unknown key(s) {', '.join(sorted(unknown))}")
        for spec in cfg.get("parquet", []):
            missing = {"path", "rows", "row_group_size"} - set(spec)
            if missing:
                raise ProfileError(f"profiles.{name}.parquet: missing {', '.join(sorted(missing))}")
    return profiles, data.get("defaults", {}).get("seed", 1)


def config(name, path=None):
    """The generator configuration of one profile."""
    profiles, _ = load(path)
    if name not in profiles:
        raise ProfileError(f"unknown profile {name!r} (known: {', '.join(sorted(profiles))})")
    return profiles[name]


def generate(name, out, seed=None, path=None):
    """Generate profile ``name`` into ``out`` (empty or absent) and return its manifest."""
    _, default_seed = load(path)
    return files.generate(out, default_seed if seed is None else seed, config(name, path))
