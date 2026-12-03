"""Side effects of writes in the agent's directory, after faults and retries (BENCH-010B, RFC-BENCH-001 §9).

A lost response after the agent applied a write is safe only if the client's
retry does not apply it twice.  ``check(root, expected)`` compares the
agent's directory with what the writes should have left, by size and
SHA-256, and names each problem:

``missing``
    An expected file is absent (unless it is ``optional``: a failed COPY's
    output may be removed by DuckDB, but must never be cut).
``duplicated``
    A file holds its expected content two or more times in a row (a chunk or
    a whole upload applied again), or a file that should not exist holds the
    content of an expected one (the same write under a second name).
``corrupted``
    Any other difference in size or content.
``unexpected``
    A file that no write should have left.
"""

import dataclasses
import hashlib
import os

CHUNK = 1024 * 1024


@dataclasses.dataclass(frozen=True)
class Expected:
    """What a write should leave: ``size`` bytes with this SHA-256."""

    size: int
    sha256: str
    optional: bool = False

    @classmethod
    def of(cls, data, optional=False):
        return cls(len(data), hashlib.sha256(data).hexdigest(), optional)

    @classmethod
    def of_file(cls, path, optional=False):
        size, digest = _digest(path)
        return cls(size, digest, optional)


@dataclasses.dataclass(frozen=True)
class Problem:
    kind: str  # missing | duplicated | corrupted | unexpected
    path: str
    detail: str

    def __str__(self):
        return f"{self.kind}: {self.path}: {self.detail}"


def _digest(path):
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
            size += len(chunk)
    return size, h.hexdigest()


def _repeats(path, size, expected):
    """k >= 2 when the file is the expected content k times in a row, else 0."""
    if expected.size == 0 or size % expected.size or size // expected.size < 2:
        return 0
    with open(path, "rb") as f:
        while True:
            h = hashlib.sha256()
            left = expected.size
            while left:
                chunk = f.read(min(CHUNK, left))
                if not chunk:
                    return size // expected.size
                h.update(chunk)
                left -= len(chunk)
            if h.hexdigest() != expected.sha256:
                return 0


def _walk(root):
    for dirpath, _, names in os.walk(root):
        for name in names:
            full = os.path.join(dirpath, name)
            yield os.path.relpath(full, root).replace(os.sep, "/"), full


def check(root, expected, ignore=()):
    """Problems found in ``root`` (an agent's directory) for ``expected`` ``{rel path: Expected}``; [] when none.

    Files in ``ignore`` (relative paths, e.g. the inputs of the test) are not
    looked at.
    """
    problems = []
    by_sha = {e.sha256: rel for rel, e in expected.items()}
    for rel, full in sorted(_walk(root)):
        if rel in ignore:
            continue
        size, digest = _digest(full)
        want = expected.get(rel)
        if want is None:
            if digest in by_sha:
                problems.append(Problem("duplicated", rel, f"a second copy of {by_sha[digest]}"))
            else:
                problems.append(Problem("unexpected", rel, f"{size} bytes that no write should have left"))
            continue
        if (size, digest) == (want.size, want.sha256):
            continue
        k = _repeats(full, size, want)
        if k:
            problems.append(Problem("duplicated", rel, f"the expected {want.size} bytes {k} times"))
        else:
            problems.append(
                Problem("corrupted", rel, f"{size} bytes, sha256 {digest}; expected {want.size} bytes, {want.sha256}")
            )
    for rel, want in sorted(expected.items()):
        if not want.optional and not os.path.exists(os.path.join(root, *rel.split("/"))):
            problems.append(Problem("missing", rel, f"expected {want.size} bytes"))
    return problems
