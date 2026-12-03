"""Fault rules: which requests the proxy delays or answers itself (BENCH-010A).

A rules file is TOML::

    seed = 42                      # optional, default 0

    [[rules]]
    endpoint = "read"              # /v1/<op> category, a list of them, or "*"
    action = "respond"             # forward | delay | respond
    status = 429                   # respond: 429 or 503, never forwarded
    retry_after = 2                # respond: optional Retry-After, in seconds...
    retry_after_format = "seconds" # ... sent as "2", or "http-date"
    count = 3                      # optional: at most this many requests
    probability = 0.5              # optional: each matching request, seeded

    [[rules]]
    endpoint = ["list", "stat"]
    action = "delay"
    delay_ms = 100                 # then forwarded

    [[rules]]
    endpoint = "upload/finish"
    action = "lose_response"       # forwarded; the agent's answer is replaced by a reset

    [[rules]]
    endpoint = "read"
    action = "reset"               # the connection is reset; the agent never sees it
    probability = 0.3              # intermittent, reproducible from the seed

    [[rules]]
    endpoint = "stat"
    action = "timeout"             # no answer for hold_ms, then the connection is closed
    hold_ms = 5000                 # longer than the client's timeout
    phase = "pre"                  # pre (default): not forwarded; post: forwarded first

The first rule that matches a request and still applies decides; a request no
rule takes is forwarded.  ``count`` is spent only by the requests the rule
acts on.  Each rule draws from its own generator seeded with ``(seed, rule
index)``, in arrival order, so a sequential client sees the same decisions on
every run with the same seed.

``respond`` answers before the agent sees the request: it models a server that
refused the work (RFC 9110 §15.5.30 and §15.6.4).

The network faults (BENCH-010B) tell a failure *before* processing, which the
agent never saw, from one *after* it, whose effect already took place:

``reset`` (pre-processing)
    The connection is reset (RST) as soon as the request line and headers are
    read; nothing is forwarded.
``lose_response`` (post-processing)
    The request is forwarded and the agent's whole answer read, then the
    client's connection is reset instead of passing it on.
``timeout``
    Nothing is answered for ``hold_ms``, then the connection is closed; a
    client whose timeout is shorter gives up first.  With ``phase = "pre"``
    (the default) the request is not forwarded; with ``phase = "post"`` it is
    forwarded and the answer withheld.

Every decision carries its phase (``pre_processing``, ``post_processing``, or
None for a request forwarded and answered normally) and the proxy logs it.
"""

import dataclasses
import random
import threading
import tomllib
import urllib.parse

ACTIONS = ("forward", "delay", "respond", "timeout", "reset", "lose_response")
PHASES = {"pre": "pre_processing", "post": "post_processing"}
STATUSES = (429, 503)
RETRY_AFTER_FORMATS = ("seconds", "http-date")
_RULE_KEYS = {
    "endpoint",
    "action",
    "status",
    "retry_after",
    "retry_after_format",
    "count",
    "probability",
    "delay_ms",
    "hold_ms",
    "phase",
}


def endpoint_category(target):
    """``/v1/read?...`` → ``read``, ``/v1/upload/chunk?...`` → ``upload/chunk``, anything else → ``other``."""
    path = urllib.parse.urlsplit(target).path
    if path.startswith("/v1/") and len(path) > 4:
        return path[4:].strip("/")
    return "other"


@dataclasses.dataclass(frozen=True)
class Decision:
    action: str  # forward | respond | timeout | reset | lose_response
    rule: int = None  # index of the rule that decided, None when no rule did
    delay_ms: int = 0
    status: int = None
    retry_after: int = None
    retry_after_format: str = "seconds"
    hold_ms: int = 0
    phase: str = None  # pre_processing | post_processing | None (no fault)


@dataclasses.dataclass
class Rule:
    endpoints: tuple
    action: str
    status: int = None
    retry_after: int = None
    retry_after_format: str = "seconds"
    count: int = None
    probability: float = None
    delay_ms: int = 0
    hold_ms: int = 0
    phase: str = None  # "pre" or "post", for timeout

    def decision_phase(self):
        if self.action in ("respond", "reset"):
            return PHASES["pre"]
        if self.action == "lose_response":
            return PHASES["post"]
        if self.action == "timeout":
            return PHASES[self.phase]
        return None

    def describe(self):
        out = {"endpoint": list(self.endpoints) if len(self.endpoints) > 1 else self.endpoints[0]}
        out["action"] = self.action
        for key in ("status", "retry_after", "count", "probability"):
            if getattr(self, key) is not None:
                out[key] = getattr(self, key)
        if self.retry_after is not None:
            out["retry_after_format"] = self.retry_after_format
        if self.action == "delay":
            out["delay_ms"] = self.delay_ms
        if self.action == "timeout":
            out["hold_ms"] = self.hold_ms
            out["phase"] = self.phase
        return out


def _int(rule, key, where, minimum):
    value = rule[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{where}.{key}: must be an integer >= {minimum}, got {value!r}")
    return value


def _rule(data, where):
    if not isinstance(data, dict):
        raise ValueError(f"{where}: must be a table")
    unknown = sorted(set(data) - _RULE_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown key(s) {', '.join(unknown)}")
    endpoint = data.get("endpoint", "*")
    endpoints = (endpoint,) if isinstance(endpoint, str) else tuple(endpoint) if isinstance(endpoint, list) else ()
    if not endpoints or not all(isinstance(e, str) and e for e in endpoints):
        raise ValueError(f"{where}.endpoint: must be a category such as \"read\", a list of them, or \"*\"")
    action = data.get("action", "forward")
    if action not in ACTIONS:
        raise ValueError(f"{where}.action: must be one of {', '.join(ACTIONS)}, got {action!r}")
    rule = Rule(endpoints=endpoints, action=action)
    if action == "respond":
        if data.get("status") not in STATUSES:
            raise ValueError(f"{where}.status: must be 429 or 503, got {data.get('status')!r}")
        rule.status = data["status"]
        if "retry_after" in data:
            rule.retry_after = _int(data, "retry_after", where, 0)
        fmt = data.get("retry_after_format", "seconds")
        if fmt not in RETRY_AFTER_FORMATS:
            raise ValueError(f"{where}.retry_after_format: must be seconds or http-date, got {fmt!r}")
        rule.retry_after_format = fmt
    else:
        for key in ("status", "retry_after", "retry_after_format"):
            if key in data:
                raise ValueError(f"{where}.{key}: only applies to action \"respond\"")
    if action == "delay":
        if "delay_ms" not in data:
            raise ValueError(f"{where}.delay_ms: required for action \"delay\"")
        rule.delay_ms = _int(data, "delay_ms", where, 0)
    elif "delay_ms" in data:
        raise ValueError(f"{where}.delay_ms: only applies to action \"delay\"")
    if action == "timeout":
        if "hold_ms" not in data:
            raise ValueError(f"{where}.hold_ms: required for action \"timeout\"")
        rule.hold_ms = _int(data, "hold_ms", where, 0)
        rule.phase = data.get("phase", "pre")
        if rule.phase not in PHASES:
            raise ValueError(f"{where}.phase: must be pre or post, got {rule.phase!r}")
    else:
        for key in ("hold_ms", "phase"):
            if key in data:
                raise ValueError(f"{where}.{key}: only applies to action \"timeout\"")
    if "count" in data:
        rule.count = _int(data, "count", where, 1)
    if "probability" in data:
        p = data["probability"]
        if isinstance(p, bool) or not isinstance(p, (int, float)) or not 0 <= p <= 1:
            raise ValueError(f"{where}.probability: must be a number from 0 to 1, got {p!r}")
        rule.probability = float(p)
    return rule


class RuleSet:
    """Validated rules and their state; ``decide`` is thread-safe."""

    def __init__(self, rules, seed=0, source=None):
        self.rules = list(rules)
        self.seed = seed
        self.source = source
        self._lock = threading.Lock()
        self._used = [0] * len(self.rules)
        self._rng = [random.Random(f"{seed}:{i}") for i in range(len(self.rules))]

    def decide(self, method, target):
        """The decision for one request, spending the deciding rule's count."""
        category = endpoint_category(target)
        with self._lock:
            for i, rule in enumerate(self.rules):
                if "*" not in rule.endpoints and category not in rule.endpoints:
                    continue
                if rule.count is not None and self._used[i] >= rule.count:
                    continue
                if rule.probability is not None and self._rng[i].random() >= rule.probability:
                    continue
                self._used[i] += 1
                if rule.action == "respond":
                    return Decision(
                        "respond",
                        rule=i,
                        status=rule.status,
                        retry_after=rule.retry_after,
                        retry_after_format=rule.retry_after_format,
                        phase=rule.decision_phase(),
                    )
                if rule.action in ("timeout", "reset", "lose_response"):
                    return Decision(rule.action, rule=i, hold_ms=rule.hold_ms, phase=rule.decision_phase())
                return Decision("forward", rule=i, delay_ms=rule.delay_ms)
        return Decision("forward")

    def describe(self):
        """What faults.json records: the seed and the rules as given (normalised)."""
        return {"seed": self.seed, "rules": [r.describe() for r in self.rules]}


def parse(data, source=None):
    """A RuleSet from a decoded rules document; ValueError naming the bad key."""
    if not isinstance(data, dict):
        raise ValueError("faults: must be a table")
    unknown = sorted(set(data) - {"seed", "rules"})
    if unknown:
        raise ValueError(f"faults: unknown key(s) {', '.join(unknown)}")
    seed = data.get("seed", 0)
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError(f"faults.seed: must be an integer, got {seed!r}")
    items = data.get("rules", [])
    if not isinstance(items, list):
        raise ValueError("faults.rules: must be an array of tables")
    return RuleSet([_rule(r, f"rules[{i}]") for i, r in enumerate(items)], seed=seed, source=source)


def load(path):
    """Read and validate a TOML rules file; ValueError (OSError included) when it cannot be used."""
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{path}: invalid TOML: {e}") from e
    except OSError as e:
        raise ValueError(f"{path}: {e.strerror or e}") from e
    try:
        return parse(data, source=path)
    except ValueError as e:
        raise ValueError(f"{path}: {e}") from e
