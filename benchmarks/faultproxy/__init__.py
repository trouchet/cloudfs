"""Fault injection between CloudFS and a cloudfs-agent, for tests and benchmarks only (BENCH-010A/B).

``rules`` reads the rules file; ``proxy.FaultProxy`` applies it; ``effects``
checks the agent's directory for duplicated or corrupted writes after faults.  The runner
starts a proxy for a ``vfs-local`` scenario with a ``faults`` key (or
``--faults``), see ``benchmarks/runner/scenarios.py``.
"""
