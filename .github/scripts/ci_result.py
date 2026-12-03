"""The CI result check (#165): fail unless every job it needs passed or was skipped.

Reads `toJSON(needs)` from stdin.  Only "success" and "skipped" pass: a job can
also end "failure" or "cancelled", and a reusable workflow whose inner job was
never picked up by a runner ends "abandoned".  Any result not known to pass
fails the check.

    echo '{"a": {"result": "success"}}' | python .github/scripts/ci_result.py
"""

import json
import sys

PASSING = ("success", "skipped")


def bad_results(needs):
    """{job: result} for every needed job whose result is not a pass."""
    return {job: n.get("result", "") for job, n in needs.items() if n.get("result") not in PASSING}


def main(text):
    needs = json.loads(text)
    bad = bad_results(needs)
    for job in sorted(needs):
        print(f"{job}: {needs[job].get('result', '')}")
    if bad:
        print("not passed: " + ", ".join(sorted(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.stdin.read()))
