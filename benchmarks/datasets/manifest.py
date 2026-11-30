"""Dataset manifests: what a generated dataset contains, and a validator.

A manifest is a JSON file at the root of a dataset (``manifest.json``).  It
records how the dataset was produced (ID, seed, generator version,
parameters, environment) and every file in it (path, format, compression,
schema, rows, columns, size, SHA-256).  ``validate`` recomputes the sizes and
checksums so a benchmark never runs on data that changed since it was made.

Usage::

    python -m benchmarks.datasets.manifest <dataset-dir>
"""

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import sys

MANIFEST_NAME = "manifest.json"
MANIFEST_VERSION = 1
GENERATOR_VERSION = "0.1.0"


class ManifestError(Exception):
    """The dataset does not match its manifest.  ``problems`` lists each mismatch."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("dataset does not match its manifest:\n" + "\n".join(f"  - {p}" for p in self.problems))


def sha256_file(path, chunk_size=1 << 20):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def environment():
    """Versions of what produced the dataset.  DuckDB is optional here."""
    # Read the installed distribution rather than importing ``duckdb``: from
    # the repository root, the duckdb/ submodule folder shadows the package.
    try:
        duckdb_version = importlib.metadata.version("duckdb")
    except importlib.metadata.PackageNotFoundError:
        duckdb_version = None
    return {
        "python": platform.python_version(),
        "duckdb": duckdb_version,
        "platform": sys.platform,
    }


def file_entry(root, rel, fmt, compression=None, schema=None, rows=None, columns=None):
    """Describe one generated file.  ``rel`` uses forward slashes."""
    path = os.path.join(root, *rel.split("/"))
    return {
        "path": rel,
        "format": fmt,
        "compression": compression,
        "schema": schema,
        "rows": rows,
        "columns": columns,
        "size": os.path.getsize(path),
        "sha256": sha256_file(path),
    }


def _walk_files(root):
    """Every file under root as a forward-slash relative path, except the manifest."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in filenames:
            rel = os.path.relpath(os.path.join(dirpath, name), root).replace(os.sep, "/")
            if rel != MANIFEST_NAME:
                found.append(rel)
    return sorted(found)


def _directories(root):
    dirs = []
    for dirpath, dirnames, _ in os.walk(root):
        for name in dirnames:
            dirs.append(os.path.relpath(os.path.join(dirpath, name), root).replace(os.sep, "/"))
    return sorted(dirs)


def build(root, dataset_id, seed, parameters, files):
    """The manifest of a dataset whose files were all described with ``file_entry``."""
    files = sorted(files, key=lambda f: f["path"])
    return {
        "manifest_version": MANIFEST_VERSION,
        "id": dataset_id,
        "seed": seed,
        "generator_version": GENERATOR_VERSION,
        "parameters": parameters,
        "environment": environment(),
        "directories": _directories(root),
        "file_count": len(files),
        "total_bytes": sum(f["size"] for f in files),
        "files": files,
    }


def write(root, manifest):
    path = os.path.join(root, MANIFEST_NAME)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(manifest, f, indent=2, sort_keys=True)
        f.write("\n")
    return path


def load(root):
    with open(os.path.join(root, MANIFEST_NAME), encoding="utf-8") as f:
        return json.load(f)


def validate(root, manifest=None):
    """Raise ManifestError unless root holds exactly the files of its manifest, unchanged."""
    if manifest is None:
        manifest = load(root)
    problems = []
    expected = {f["path"]: f for f in manifest["files"]}
    present = set(_walk_files(root))

    for rel in sorted(expected.keys() - present):
        problems.append(f"{rel}: missing")
    for rel in sorted(present - expected.keys()):
        problems.append(f"{rel}: not in the manifest")
    for rel in sorted(expected.keys() & present):
        entry = expected[rel]
        path = os.path.join(root, *rel.split("/"))
        size = os.path.getsize(path)
        if size != entry["size"]:
            problems.append(f"{rel}: size {size}, manifest says {entry['size']}")
            continue
        digest = sha256_file(path)
        if digest != entry["sha256"]:
            problems.append(f"{rel}: SHA-256 {digest}, manifest says {entry['sha256']}")
    if manifest.get("file_count") != len(expected):
        problems.append(f"manifest file_count {manifest.get('file_count')} but it lists {len(expected)} files")
    if problems:
        raise ManifestError(problems)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Validate a benchmark dataset against its manifest.")
    parser.add_argument("dataset", help="dataset directory (holds manifest.json)")
    args = parser.parse_args(argv)
    try:
        validate(args.dataset)
    except ManifestError as e:
        print(e, file=sys.stderr)
        return 1
    manifest = load(args.dataset)
    print(f"{manifest['id']}: {manifest['file_count']} files, {manifest['total_bytes']} bytes, OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
