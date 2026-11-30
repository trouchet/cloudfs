import os
import shutil
import tempfile
import unittest

from benchmarks.datasets import files, manifest

CONFIG = {
    "id": "manifest-test",
    "csv": [{"path": "csv/a.csv", "rows": 20}],
    "binary": [{"path": "bin/b.bin", "size": 4096}, {"path": "bin/c.bin", "size": 10}],
}


class ValidatorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bench-manifest-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.out = os.path.join(self.tmp, "data")
        files.generate(self.out, 1, CONFIG)

    def path(self, rel):
        return os.path.join(self.out, *rel.split("/"))

    def assertInvalid(self, *fragments):
        with self.assertRaises(manifest.ManifestError) as ctx:
            manifest.validate(self.out)
        message = str(ctx.exception)
        for fragment in fragments:
            self.assertIn(fragment, message)
        return ctx.exception

    def test_untouched_dataset_is_valid(self):
        manifest.validate(self.out)

    def test_one_changed_byte_is_detected(self):
        with open(self.path("bin/b.bin"), "r+b") as f:
            f.seek(100)
            byte = f.read(1)
            f.seek(100)
            f.write(bytes([byte[0] ^ 0xFF]))
        err = self.assertInvalid("bin/b.bin", "SHA-256")
        self.assertEqual(len(err.problems), 1)

    def test_size_change_is_detected(self):
        with open(self.path("bin/c.bin"), "ab") as f:
            f.write(b"x")
        self.assertInvalid("bin/c.bin", "size 11", "manifest says 10")

    def test_missing_file_is_detected(self):
        os.remove(self.path("csv/a.csv"))
        self.assertInvalid("csv/a.csv: missing")

    def test_extra_file_is_detected(self):
        with open(self.path("bin/stray.bin"), "wb") as f:
            f.write(b"?")
        self.assertInvalid("bin/stray.bin: not in the manifest")

    def test_every_problem_is_reported(self):
        os.remove(self.path("csv/a.csv"))
        with open(self.path("bin/c.bin"), "ab") as f:
            f.write(b"x")
        err = self.assertInvalid("csv/a.csv", "bin/c.bin")
        self.assertEqual(len(err.problems), 2)

    def test_cli_exit_status(self):
        self.assertEqual(manifest.main([self.out]), 0)
        os.remove(self.path("bin/c.bin"))
        self.assertEqual(manifest.main([self.out]), 1)


if __name__ == "__main__":
    unittest.main()
