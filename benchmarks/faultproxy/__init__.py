"""Fault injection between CloudFS and a cloudfs-agent, for tests and benchmarks only (BENCH-010A).

``rules`` reads the rules file; ``proxy.FaultProxy`` applies it.  The runner
starts a proxy for a ``vfs-local`` scenario with a ``faults`` key (or
``--faults``), see ``benchmarks/runner/scenarios.py``.
"""
