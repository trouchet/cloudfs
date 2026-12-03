"""Deterministic generators for the benchmark files (Parquet: see ``parquet.py``).

Every file draws from its own ``random.Random`` seeded with the dataset seed
and the file's path, so the same seed and configuration always produce
byte-identical files, and adding a file to a configuration does not change
the others.  Output is written with fixed formatting (``\\n`` line endings,
fixed float precision, sorted JSON keys) so it does not depend on the
platform.

Usage::

    python -m benchmarks.datasets.files --seed 1 --out /tmp/bench-data
    python -m benchmarks.datasets.files --seed 1 --out /tmp/bench-data --config my.json

The configuration is JSON; see ``DEFAULT_CONFIG`` for its shape.  A
``parquet`` list (``path``, ``rows``, ``row_group_size``, ``compression``)
adds Parquet files written by ``parquet.py``.  The Smoke/Standard/Stress
profiles are complete configurations in ``profiles.toml``.
"""

import argparse
import csv
import datetime
import json
import os
import random
import sys

from benchmarks.datasets import manifest

MiB = 1024 * 1024

# Columns of the generated CSV and JSON rows.
ROW_SCHEMA = [
    {"name": "id", "type": "BIGINT"},
    {"name": "category", "type": "VARCHAR"},
    {"name": "value", "type": "DOUBLE"},
    {"name": "flag", "type": "BOOLEAN"},
    {"name": "day", "type": "DATE"},
    {"name": "note", "type": "VARCHAR"},
]
CATEGORIES = ["alpha", "beta", "gamma", "delta", "epsilon"]
_EPOCH = datetime.date(2020, 1, 1)

DEFAULT_CONFIG = {
    "id": "files-default",
    # Many small files.  A folder with more than 1000 entries exercises the
    # agent's pagination (W1).
    "small_tree": [
        {"dir": "small/flat", "files": 50, "min_size": 0, "max_size": 4096},
        {"dir": "small/wide", "files": 1200, "min_size": 1, "max_size": 256},
        {"dir": "small/nested", "files": 20, "depth": 3, "fanout": 2, "min_size": 1, "max_size": 1024},
    ],
    "csv": [
        {"path": "csv/rows-10k.csv", "rows": 10_000},
        {"path": "csv/empty.csv", "rows": 0},
    ],
    "json": [
        {"path": "json/rows-5k.ndjson", "rows": 5_000, "layout": "ndjson"},
        {"path": "json/rows-1k.json", "rows": 1_000, "layout": "array"},
    ],
    "binary": [
        {"path": "binary/16MiB.bin", "size": 16 * MiB},
        {"path": "binary/1B.bin", "size": 1},
        {"path": "binary/empty.bin", "size": 0},
    ],
}


def file_rng(seed, rel):
    """The random stream of one file: depends only on the seed and its path."""
    return random.Random(f"{seed}:{rel}")


def _abs(root, rel):
    path = os.path.join(root, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def _row(rng, i):
    return {
        "id": i,
        "category": rng.choice(CATEGORIES),
        "value": round(rng.uniform(-1000, 1000), 6),
        "flag": rng.random() < 0.5,
        "day": (_EPOCH + datetime.timedelta(days=rng.randrange(0, 2000))).isoformat(),
        # Commas, quotes and non-ASCII so readers' quoting is exercised.
        "note": rng.choice(["plain", "with, comma", 'with "quotes"', "acentuação", ""]),
    }


def write_csv(root, rel, seed, rows):
    rng = file_rng(seed, rel)
    with open(_abs(root, rel), "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow([c["name"] for c in ROW_SCHEMA])
        for i in range(rows):
            r = _row(rng, i)
            w.writerow([r["id"], r["category"], f"{r['value']:.6f}", str(r["flag"]).lower(), r["day"], r["note"]])
    return manifest.file_entry(root, rel, "csv", schema=ROW_SCHEMA, rows=rows, columns=len(ROW_SCHEMA))


def write_json(root, rel, seed, rows, layout="ndjson"):
    if layout not in ("ndjson", "array"):
        raise ValueError(f"unknown JSON layout {layout!r}")
    rng = file_rng(seed, rel)
    dump = lambda r: json.dumps(r, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    with open(_abs(root, rel), "w", encoding="utf-8", newline="\n") as f:
        if layout == "ndjson":
            for i in range(rows):
                f.write(dump(_row(rng, i)) + "\n")
        else:
            f.write("[")
            for i in range(rows):
                f.write(("," if i else "") + "\n" + dump(_row(rng, i)))
            f.write("\n]\n")
    fmt = "ndjson" if layout == "ndjson" else "json"
    return manifest.file_entry(root, rel, fmt, schema=ROW_SCHEMA, rows=rows, columns=len(ROW_SCHEMA))


def write_binary(root, rel, seed, size, chunk=MiB):
    """A file of exactly ``size`` pseudo-random bytes."""
    rng = file_rng(seed, rel)
    with open(_abs(root, rel), "wb") as f:
        left = size
        while left > 0:
            n = min(chunk, left)
            f.write(rng.randbytes(n))
            left -= n
    return manifest.file_entry(root, rel, "binary")


def _tree_dirs(base, depth, fanout):
    """base plus every folder of a balanced tree below it, in a fixed order."""
    level = [base]
    out = [base]
    for _ in range(depth):
        level = [f"{d}/d{k}" for d in level for k in range(fanout)]
        out.extend(level)
    return out


def write_small_tree(root, seed, spec):
    """``files`` small files in ``dir`` (or spread over a tree of ``depth`` x ``fanout``)."""
    dirs = _tree_dirs(spec["dir"], spec.get("depth", 0), spec.get("fanout", 1))
    entries = []
    for d in dirs:
        for i in range(spec["files"]):
            rel = f"{d}/f{i:05d}.bin"
            size = file_rng(seed, rel + "#size").randint(spec["min_size"], spec["max_size"])
            entries.append(write_binary(root, rel, seed, size))
    return entries


def generate(out, seed, config=None):
    """Generate the dataset described by config into out and write its manifest.

    out must be empty or not exist yet, so the manifest describes everything
    in it.
    """
    config = config or DEFAULT_CONFIG
    if os.path.exists(out) and os.listdir(out):
        raise FileExistsError(f"{out} is not empty")
    os.makedirs(out, exist_ok=True)

    entries = []
    for spec in config.get("small_tree", []):
        entries.extend(write_small_tree(out, seed, spec))
    # Folders with nothing in them; the manifest records every folder.
    for rel in config.get("empty_dirs", []):
        os.makedirs(_abs(out, rel + "/x").rsplit(os.sep, 1)[0], exist_ok=True)
    for spec in config.get("csv", []):
        entries.append(write_csv(out, spec["path"], seed, spec["rows"]))
    for spec in config.get("json", []):
        entries.append(write_json(out, spec["path"], seed, spec["rows"], spec.get("layout", "ndjson")))
    for spec in config.get("binary", []):
        entries.append(write_binary(out, spec["path"], seed, spec["size"]))
    if config.get("parquet"):
        from benchmarks.datasets import parquet  # needs the duckdb package

        for spec in config["parquet"]:
            entries.append(
                parquet.write_parquet(
                    out,
                    spec["path"],
                    seed,
                    spec["rows"],
                    spec["row_group_size"],
                    spec.get("compression", "zstd"),
                )
            )

    m = manifest.build(out, config.get("id", "files"), seed, config, entries)
    manifest.write(out, m)
    return m


def main(argv=None):
    parser = argparse.ArgumentParser(description="Generate the non-Parquet benchmark files and their manifest.")
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--out", required=True, help="output directory (must be empty or absent)")
    parser.add_argument("--config", help="JSON configuration (default: DEFAULT_CONFIG)")
    args = parser.parse_args(argv)
    config = None
    if args.config:
        with open(args.config, encoding="utf-8") as f:
            config = json.load(f)
    m = generate(args.out, args.seed, config)
    manifest.validate(args.out, m)
    print(f"{m['id']}: {m['file_count']} files, {m['total_bytes']} bytes in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
