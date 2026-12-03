"""The ``load`` table of a scenario: levels, limits and guardrails of a W5 run (BENCH-009A, BENCH-009B).

::

    [scenarios.w5-closed.load]
    workers = [1, 2, 4, 8, 16]   # one level per entry, ascending, each <= max_workers
    duration_s = 10              # each level runs this long ...
    ops_per_worker = 1000        # ... or until every worker did this many operations
    max_workers = 16             # refuse levels above it (at most HARD_MAX_WORKERS)
    timeout_s = 70               # hard limit of a level; default duration_s + 60 (or 600)
    start_timeout_s = 60         # for every worker to connect and set up
    stop_grace_s = 10            # after a stop, before the workers are killed
    guard_interval_ms = 250      # how often the guardrails are checked during a level
    worker_params = [{ dir = "small/a" }, { dir = "small/b" }]  # cycled over workers

    [scenarios.w5-closed.load.guardrails]
    max_error_rate = 0.05        # failed operations / operations, once min_ops are done
    max_p95_ms = 5000            # p95 latency, once 30 operations are done
    max_agent_rss_mib = 1024     # resident memory of the agent (vfs-local)
    max_worker_rss_mib = 2048    # resident memory of any worker process
    min_ops = 30

An open loop (``mode = "open"``, ``benchmarks/load/open_loop.py``) has levels of
arrival rates instead, served by a fixed pool of workers::

    [scenarios.w5-open.load]
    mode = "open"
    rates = [10, 20, 40, 80]     # operations per second, one level each, ascending
    pool = 8                     # worker processes serving the arrivals (<= max_workers)
    duration_s = 10              # round(rate * duration_s) operations per level
    rate_tolerance = 0.1         # achieved rate within 10% of the target: the rate was kept
    slo_p95_ms = 250             # for the saturation analysis (default: guardrails.max_p95_ms)
    seed = 1                     # of the mix draws

    [scenarios.w5-open.load.mix]  # optional, in both modes, with --workload w5-mix
    w2-project-1 = 0.7
    w1-ls = 0.2
    w5-write = 0.1

A guardrail that trips stops the level at once and the levels above it are not
run; the run records the reason (``blocked: ...``).  Without ``duration_s`` and
``ops_per_worker`` a level lasts ``DEFAULT_DURATION_S``; with only a duration,
a worker still stops after ``DEFAULT_MAX_OPS_PER_WORKER`` operations, so a
trivial workload cannot fill the disk.
"""

import dataclasses
import numbers

MODES = ("closed", "open")
HARD_MAX_WORKERS = 64
DEFAULT_MAX_WORKERS = 16
DEFAULT_DURATION_S = 10.0
DEFAULT_MAX_OPS_PER_WORKER = 100_000
DEFAULT_START_TIMEOUT_S = 60.0
DEFAULT_STOP_GRACE_S = 10.0
DEFAULT_GUARD_INTERVAL_MS = 250
DEFAULT_POOL = 8
# Documented tolerance of the open loop: a level kept its rate when the achieved
# rate is within this fraction of the target.
DEFAULT_RATE_TOLERANCE = 0.1

# Fixed text of every W5 result: what an observed limit is, and is not.
LIMITATION = (
    "The throughput and latency of each level, and the level where the load stopped, were observed in the "
    "environment and topology recorded with this run (environment.json). They are a limit of that setup "
    "under this workload, not a quota: not a rate limit of CloudFS, of the VFS agent or of any cloud provider, "
    "and not a capacity that holds elsewhere."
)

_KEYS = {
    "mode",
    "workers",
    "duration_s",
    "ops_per_worker",
    "max_workers",
    "timeout_s",
    "start_timeout_s",
    "stop_grace_s",
    "guard_interval_ms",
    "worker_params",
    "guardrails",
    "rates",
    "pool",
    "rate_tolerance",
    "slo_p95_ms",
    "mix",
    "seed",
}
_GUARDRAIL_KEYS = {"max_error_rate", "max_p95_ms", "max_agent_rss_mib", "max_worker_rss_mib", "min_ops"}


@dataclasses.dataclass(frozen=True)
class Guardrails:
    max_error_rate: float = None
    max_p95_ms: float = None
    max_agent_rss_mib: float = None
    max_worker_rss_mib: float = None
    min_ops: int = 30

    def as_dict(self):
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class LoadSettings:
    mode: str = "closed"
    workers: tuple = (1, 2, 4, 8, 16)
    duration_s: float = DEFAULT_DURATION_S
    ops_per_worker: int = None
    max_workers: int = DEFAULT_MAX_WORKERS
    timeout_s: float = None
    start_timeout_s: float = DEFAULT_START_TIMEOUT_S
    stop_grace_s: float = DEFAULT_STOP_GRACE_S
    guard_interval_ms: int = DEFAULT_GUARD_INTERVAL_MS
    worker_params: tuple = ()
    guardrails: Guardrails = Guardrails()
    # Open loop (BENCH-009B): arrival rates (ops/s) of the levels, and the pool serving them.
    rates: tuple = ()
    pool: int = None
    rate_tolerance: float = DEFAULT_RATE_TOLERANCE
    slo_p95_ms: float = None
    # ((workload id, weight), ...) sorted by id; () for a single workload.
    mix: tuple = ()
    seed: int = 1

    @property
    def levels(self):
        """``[(workers, target_rate)]``: the closed loop's worker counts, or the open loop's rates."""
        if self.mode == "open":
            return [(self.pool, rate) for rate in self.rates]
        return [(n, None) for n in self.workers]

    @property
    def mix_weights(self):
        return dict(self.mix)

    @property
    def max_ops_per_worker(self):
        """Operations after which a worker stops: ``ops_per_worker``, or the safety cap."""
        return self.ops_per_worker if self.ops_per_worker is not None else DEFAULT_MAX_OPS_PER_WORKER

    def as_dict(self):
        """For run.json."""
        doc = dataclasses.asdict(self)
        doc["workers"] = list(self.workers)
        doc["rates"] = list(self.rates)
        doc["mix"] = dict(self.mix)
        doc["worker_params"] = [dict(p) for p in self.worker_params]
        doc["max_ops_per_worker"] = self.max_ops_per_worker
        return doc


def _error(key, message):
    from benchmarks.runner.config import ConfigError  # config imports this module

    return ConfigError(key, message)


def _number(table, name, prefix, minimum=0, exclusive=True, maximum=None, integer=False):
    if name not in table:
        return None
    value = table[name]
    key = f"{prefix}.{name}"
    kind = int if integer else numbers.Real
    if isinstance(value, bool) or not isinstance(value, kind):
        raise _error(key, f"must be {'an integer' if integer else 'a number'}, got {value!r}")
    if value < minimum or (exclusive and value == minimum):
        raise _error(key, f"must be {'>' if exclusive else '>='} {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise _error(key, f"must be <= {maximum}, got {value}")
    return value


def check_workers(value, key, max_workers):
    """The worker levels as a tuple; ConfigError unless ascending distinct integers in 1..max_workers."""
    if not isinstance(value, (list, tuple)) or not value:
        raise _error(key, f"must be a non-empty list of worker counts, got {value!r}")
    for n in value:
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            raise _error(key, f"worker counts must be integers >= 1, got {n!r}")
        if n > max_workers:
            raise _error(key, f"{n} workers is above max_workers {max_workers}")
    if list(value) != sorted(set(value)):
        raise _error(key, f"must be ascending without repeats, got {list(value)!r}")
    return tuple(value)


def check_rates(value, key):
    """The arrival rates as a tuple; ConfigError unless ascending distinct positive numbers."""
    if not isinstance(value, (list, tuple)) or not value:
        raise _error(key, f"must be a non-empty list of rates (operations per second), got {value!r}")
    for r in value:
        if isinstance(r, bool) or not isinstance(r, numbers.Real) or r <= 0:
            raise _error(key, f"rates must be numbers > 0, got {r!r}")
    if list(value) != sorted(set(value)):
        raise _error(key, f"must be ascending without repeats, got {list(value)!r}")
    return tuple(value)


def _mix(value, key):
    if not isinstance(value, dict) or not value:
        raise _error(key, f"must be a table of workload = weight, got {value!r}")
    for name, weight in value.items():
        if isinstance(weight, bool) or not isinstance(weight, numbers.Real) or weight <= 0:
            raise _error(f"{key}.{name}", f"must be a weight > 0, got {weight!r}")
    return tuple(sorted(value.items()))


def parse(table, prefix):
    """A ``LoadSettings`` from the decoded ``load`` table; ConfigError naming the key otherwise."""
    if not isinstance(table, dict):
        raise _error(prefix, "must be a table")
    for name in sorted(table):
        if name not in _KEYS:
            raise _error(f"{prefix}.{name}", f"unknown key (allowed: {', '.join(sorted(_KEYS))})")
    mode = table.get("mode", "closed")
    if mode not in MODES:
        raise _error(f"{prefix}.mode", f"must be one of {', '.join(MODES)}, got {mode!r}")
    max_workers = _number(table, "max_workers", prefix, 1, False, HARD_MAX_WORKERS, integer=True)
    max_workers = DEFAULT_MAX_WORKERS if max_workers is None else max_workers
    if mode == "open":
        for name in ("workers", "ops_per_worker"):
            if name in table:
                raise _error(f"{prefix}.{name}", "does not apply to mode 'open' (use rates, pool and duration_s)")
        if "rates" not in table:
            raise _error(f"{prefix}.rates", "is required with mode 'open'")
        rates = check_rates(table["rates"], f"{prefix}.rates")
        pool = _number(table, "pool", prefix, 1, False, max_workers, integer=True)
        pool = min(DEFAULT_POOL, max_workers) if pool is None else pool
        workers = (pool,)
    else:
        for name in ("rates", "pool", "rate_tolerance"):
            if name in table:
                raise _error(f"{prefix}.{name}", "only applies to mode 'open'")
        rates, pool = (), None
        workers = check_workers(table.get("workers", [1, 2, 4, 8, 16]), f"{prefix}.workers", max_workers)
    tolerance = _number(table, "rate_tolerance", prefix, 0, True, 1)
    slo = _number(table, "slo_p95_ms", prefix)
    mix = _mix(table["mix"], f"{prefix}.mix") if "mix" in table else ()
    seed = _number(table, "seed", prefix, 0, False, integer=True)
    duration = _number(table, "duration_s", prefix)
    ops = _number(table, "ops_per_worker", prefix, 1, False, integer=True)
    if duration is None and ops is None:
        duration = DEFAULT_DURATION_S
    timeout = _number(table, "timeout_s", prefix)
    if timeout is None:
        timeout = duration + 60 if duration is not None else 600.0
    elif duration is not None and timeout <= duration:
        raise _error(f"{prefix}.timeout_s", f"must be longer than duration_s ({duration}), got {timeout}")
    worker_params = table.get("worker_params", [])
    if not isinstance(worker_params, list) or not all(isinstance(p, dict) for p in worker_params):
        raise _error(f"{prefix}.worker_params", f"must be a list of tables, got {worker_params!r}")

    g = table.get("guardrails", {})
    gprefix = f"{prefix}.guardrails"
    if not isinstance(g, dict):
        raise _error(gprefix, "must be a table")
    for name in sorted(g):
        if name not in _GUARDRAIL_KEYS:
            raise _error(f"{gprefix}.{name}", f"unknown key (allowed: {', '.join(sorted(_GUARDRAIL_KEYS))})")
    min_ops = _number(g, "min_ops", gprefix, 1, False, integer=True)
    guardrails = Guardrails(
        max_error_rate=_number(g, "max_error_rate", gprefix, 0, False, 1),
        max_p95_ms=_number(g, "max_p95_ms", gprefix),
        max_agent_rss_mib=_number(g, "max_agent_rss_mib", gprefix),
        max_worker_rss_mib=_number(g, "max_worker_rss_mib", gprefix),
        min_ops=30 if min_ops is None else min_ops,
    )
    start_timeout = _number(table, "start_timeout_s", prefix)
    grace = _number(table, "stop_grace_s", prefix)
    interval = _number(table, "guard_interval_ms", prefix, 1, False, integer=True)
    return LoadSettings(
        mode=mode,
        workers=workers,
        duration_s=duration,
        ops_per_worker=ops,
        max_workers=max_workers,
        timeout_s=timeout,
        start_timeout_s=DEFAULT_START_TIMEOUT_S if start_timeout is None else start_timeout,
        stop_grace_s=DEFAULT_STOP_GRACE_S if grace is None else grace,
        guard_interval_ms=DEFAULT_GUARD_INTERVAL_MS if interval is None else interval,
        worker_params=tuple(dict(p) for p in worker_params),
        guardrails=guardrails,
        rates=rates,
        pool=pool,
        rate_tolerance=DEFAULT_RATE_TOLERANCE if tolerance is None else tolerance,
        slo_p95_ms=slo,
        mix=mix,
        seed=1 if seed is None else seed,
    )


def with_overrides(load, workers=None, duration_s=None, rates=None, prefix="--workers"):
    """``load`` (or the defaults when None) with the command line's ``--workers``, ``--duration`` and ``--rates``.

    ``--rates`` makes the run an open loop; there ``--workers`` (one number) is the pool.
    """
    load = load or LoadSettings(timeout_s=DEFAULT_DURATION_S + 60)
    changes = {}
    if rates is not None:
        changes.update(mode="open", rates=check_rates(list(rates), "--rates"))
        changes["pool"] = load.pool or min(DEFAULT_POOL, load.max_workers)
    open_mode = changes.get("mode", load.mode) == "open"
    if workers is not None:
        if open_mode:
            if len(workers) != 1:
                raise _error(prefix, "an open loop has one pool: give one number of workers")
            changes["pool"] = check_workers(list(workers), prefix, load.max_workers)[0]
        else:
            changes["workers"] = check_workers(list(workers), prefix, load.max_workers)
    if open_mode:
        changes["workers"] = (changes.get("pool", load.pool),)
        changes["ops_per_worker"] = None
        if load.duration_s is None and duration_s is None:
            changes["duration_s"] = DEFAULT_DURATION_S
    if duration_s is not None:
        if duration_s <= 0:
            raise _error("--duration", f"must be > 0, got {duration_s}")
        changes["duration_s"] = duration_s
        changes["timeout_s"] = max(load.timeout_s or 0, duration_s + 60)
    return dataclasses.replace(load, **changes)
