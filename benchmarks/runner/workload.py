"""The workload interface and the registry of workloads by ID.

A workload is a class with a unique ``id`` and four methods, called by the
runner in this order::

    setup(ctx)                       once, before any iteration
    output = run_sample(ctx)         once per iteration; this call is timed
    correctness = verify(ctx, output)  after each iteration, not timed
    teardown(ctx)                    once, always, even after a failure

Two optional hooks bracket ``run_sample``, untimed: ``prepare_sample(ctx)``
before it (and before the access path resets its HTTP metrics), and
``complete_sample(ctx, output, snapshot)`` after it (and after the metrics
snapshot, which it receives, or None), returning the output to record.  A
workload that writes (W4) uses them to set up and read back its file.

``run_sample`` returns whatever ``verify`` needs.  To record numeric metrics
of the iteration (bytes read, requests, ...), return ``Output(value,
metrics={...})`` instead; ``verify`` then receives ``value``.  ``verify``
returns a ``Correctness``; one that did not pass makes the whole run invalid.

A workload that sets ``uses_access_paths = True`` runs on the access paths of
the run (``--path local,cloudfs-vfs``, see ``benchmarks/paths.py``): the
runner calls ``run_sample`` once per path per iteration with ``ctx.path`` set,
and ``run_sample`` returns a ``QueryResult`` (or an ``Output`` whose value is
one).  The runner records its logical result in the sample, derives the
throughput metrics from it and compares the results of every path.
"""

import dataclasses


@dataclasses.dataclass(frozen=True)
class Correctness:
    """The integrity check of one iteration (RFC §7.7)."""

    passed: bool
    detail: str = None


@dataclasses.dataclass(frozen=True)
class Output:
    """What ``run_sample`` may return to attach metrics to its iteration."""

    value: object = None
    metrics: dict = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class QueryResult:
    """What a sample on an access path produced (BENCH-005A).

    ``rows`` and ``checksum`` are the logical result, which must be identical
    on every path; ``source_bytes`` is the size of the files the sample read
    (the bytes transferred on a path without HTTP metrics);
    ``time_to_first_row_ns`` is the time until ``fetchmany(1)`` returned.
    ``written_bytes`` is set by a sample that writes (W4): the size of what it
    wrote, the bytes transferred on a path without HTTP metrics; with HTTP
    metrics the bytes sent are, and the upload counters are recorded.
    """

    rows: int
    checksum: str
    source_bytes: int = None
    time_to_first_row_ns: int = None
    written_bytes: int = None


@dataclasses.dataclass
class Context:
    """What a workload sees of the run.  ``state`` is free for the workload's use."""

    run_id: str
    config: object  # config.RunConfig
    params: dict
    workdir: str
    state: dict = dataclasses.field(default_factory=dict)
    # scenarios.Endpoint of the agent for vfs-* topologies, None otherwise.
    endpoint: object = None
    # The scenario's dataset directory (validated against its manifest), or None.
    dataset: str = None
    # Where the workload should put temporary files (e.g. DuckDB's
    # temp_directory): its peak size is sampled.  The scenario's temp_dir, or a
    # folder of workdir.
    temp_dir: str = None
    # The paths.AccessPath of the current iteration, for workloads that use
    # access paths; None otherwise.
    path: object = None
    # In a W5 load run (BENCH-009A): this worker's number (0-based) and the
    # number of workers of its level; None otherwise.
    worker: int = None
    workers: int = None


class Workload:
    """Base class of workloads.  Subclasses set ``id`` and implement ``run_sample`` and ``verify``."""

    id = None
    # True when the workload loads the CloudFS extension: the run then refuses
    # to start without one ($CLOUDFS_EXTENSION or a build of the checkout).
    needs_extension = False
    # True when the workload runs on access paths (ctx.path) and returns a
    # QueryResult; such a workload needs at least one path, others accept none.
    uses_access_paths = False
    # True when run_sample also runs on a path without SQL (raw-http, L1): it
    # then reads the file with ctx.path.transfer(rel) instead of ctx.path.con.
    supports_raw_http = False

    def setup(self, ctx):
        pass

    def prepare_sample(self, ctx):
        """Before each iteration (warm-up included), untimed, before the path's metrics reset."""

    def run_sample(self, ctx):
        raise NotImplementedError

    def complete_sample(self, ctx, output, snapshot):
        """After each iteration, untimed, after the metrics snapshot: the output to record (default: as is)."""
        return output

    def verify(self, ctx, output):
        # No default: a workload that does not check its result cannot be trusted.
        raise NotImplementedError

    def teardown(self, ctx):
        pass


class UnknownWorkload(KeyError):
    def __str__(self):
        return self.args[0]


class Registry:
    def __init__(self):
        self._by_id = {}

    def register(self, cls):
        """Register a workload class; usable as a class decorator."""
        if not cls.id:
            raise ValueError(f"{cls.__name__} has no id")
        if cls.id in self._by_id:
            raise ValueError(f"workload id {cls.id!r} is already registered")
        self._by_id[cls.id] = cls
        return cls

    def get(self, workload_id):
        try:
            return self._by_id[workload_id]
        except KeyError:
            known = ", ".join(self.ids()) or "none"
            raise UnknownWorkload(f"unknown workload {workload_id!r} (known: {known})") from None

    def ids(self):
        return sorted(self._by_id)


REGISTRY = Registry()
register = REGISTRY.register


@register
class NoopWorkload(Workload):
    """Does nothing.  Measures the runner's own per-iteration overhead."""

    id = "noop"

    def run_sample(self, ctx):
        return None

    def verify(self, ctx, output):
        return Correctness(passed=output is None)
