"""Tests for ci_result.py: the CI result check over the other jobs' results.

    python -m unittest discover -s .github/scripts -p 'test_*.py'
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ci_result  # noqa: E402


def needs(**results):
    return {job: {"result": result, "outputs": {}} for job, result in results.items()}


class CiResultTest(unittest.TestCase):
    def test_success_and_skipped_pass(self):
        self.assertEqual(ci_result.bad_results(needs(a="success", b="skipped")), {})

    def test_failure_and_cancelled_fail(self):
        self.assertEqual(
            ci_result.bad_results(needs(a="failure", b="cancelled", c="success")),
            {"a": "failure", "b": "cancelled"},
        )

    def test_abandoned_reusable_workflow_fails(self):
        # A reusable workflow whose macOS job was never picked up by a runner
        # reports "abandoned" (run 46967790188); it must not pass.
        self.assertEqual(
            ci_result.bad_results(needs(**{"build-platforms": "abandoned", "build-linux": "success"})),
            {"build-platforms": "abandoned"},
        )

    def test_any_other_result_fails(self):
        self.assertEqual(ci_result.bad_results(needs(a="")), {"a": ""})

    def test_main_reads_json_and_returns_the_exit_code(self):
        self.assertEqual(ci_result.main('{"a": {"result": "success"}}'), 0)
        self.assertEqual(ci_result.main('{"a": {"result": "abandoned"}}'), 1)


if __name__ == "__main__":
    unittest.main()
