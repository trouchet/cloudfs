"""W5 open loop: a controlled arrival rate, and mixed workloads (BENCH-009B, RFC-BENCH-001 §5 W5).

A closed loop hides queues: a worker that is slow simply sends less, so its
latency never shows the wait a real client would have had (*coordinated
omission*).  In an open loop the operations arrive on a fixed schedule,
whatever the system does:

- each level has a target rate ``r`` (``rates`` of the ``load`` table); its
  ``round(r * duration_s)`` operations are scheduled at ``k / r`` seconds from
  the start of the window (uniform arrivals, the same on every run);
- a pool of ``pool`` worker processes takes the operations in schedule order
  from one shared queue; a worker that takes one early waits for its time,
  one that takes it late starts at once;
- each operation's latency is measured from its **scheduled** time, not from
  when it started: ``latency = start - scheduled + duration``.  Above
  capacity, the queue and the latency grow while the achieved rate stays
  below the target.

A level ends when every scheduled operation is done (or a guardrail or the
level timeout stops it).  Its ``achieved_rate`` is the operations completed
over ``max(duration_s, window)``; the level keeps its rate when that is within
``rate_tolerance`` (default 10%) of the target (``rate_respected``).

A ``mix`` table (``{ "w2-project-1" = 0.7, "w1-ls" = 0.2, "w5-write" = 0.1 }``)
runs several workloads in one level, with the workload ``w5-mix``: each
scheduled operation (open loop), or each next operation of a worker (closed
loop), draws its type from those weights with a seeded generator, so a run is
repeatable.  Every operation records its type, and the summary reports each
type separately (``by_op``), so the effect of one operation on another shows.
"""

import dataclasses
import random

from benchmarks.runner.workload import Correctness, Workload, register


@dataclasses.dataclass(frozen=True)
class Served:
    """When a scheduled operation ran: all times on the scheduler's clock."""

    seq: int
    op: str
    scheduled: int
    start: int
    duration: int
    outcome: object

    @property
    def latency(self):
        """From the scheduled time to the end: the wait in the queue plus the operation."""
        return self.start - self.scheduled + self.duration


def schedule(rate, duration_s, mix, seed, level, limit=None):
    """``[(seq, scheduled_offset_ns, op)]`` of one open-loop level: uniform arrivals, types drawn from ``mix``."""
    n = max(1, round(rate * duration_s))
    if limit is not None:
        n = min(n, limit)
    names = sorted(mix)
    weights = [mix[name] for name in names]
    rng = random.Random(f"{seed}:{level}")
    return [(k, round(k * 1e9 / rate), rng.choices(names, weights)[0]) for k in range(n)]


def picker(mix, seed, level, worker):
    """The closed loop's draw of the next operation type of one worker."""
    names = sorted(mix)
    weights = [mix[name] for name in names]
    rng = random.Random(f"{seed}:{level}:{worker}")
    return lambda: rng.choices(names, weights)[0]


def serve_one(task, run, clock, sleep_until):
    """Run one scheduled task: wait for its time if early, then run it at once.

    ``task`` is ``(seq, scheduled, op)`` with ``scheduled`` on ``clock``;
    ``run()`` performs the operation; ``sleep_until(t)`` waits until ``clock()
    >= t``.  Injected so the scheduling is tested with a controlled clock.
    """
    seq, scheduled, op = task
    if clock() < scheduled:
        sleep_until(scheduled)
    start = clock()
    outcome = run()
    return Served(seq, op, scheduled, start, clock() - start, outcome)


@register
class MixWorkload(Workload):
    """``w5-mix``: the workloads of the scenario's ``load.mix``, in their proportions.

    It never runs itself; the load generator runs the mixed workloads.
    """

    id = "w5-mix"
    mixes = True

    def run_sample(self, ctx):
        raise RuntimeError("w5-mix runs only under a load table with a mix")

    def verify(self, ctx, output):
        return Correctness(False, "w5-mix runs only under a load table with a mix")
