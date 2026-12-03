"""Tests of the dataset profiles (BENCH-003B).  Generating Smoke needs the duckdb package."""

import contextlib
import io
import os
import shutil
import tempfile
import unittest

from benchmarks.datasets import manifest, profiles
from benchmarks.datasets.__main__ import main as datasets_main
from benchmarks.tests.test_parquet import HAVE_DUCKDB

MiB = 1024 * 1024


def small_file_count(cfg):
    total = 0
    for spec in cfg.get("small_tree", []):
        fanout, depth = spec.get("fanout", 1), spec.get("depth", 0)
        total += spec["files"] * sum(fanout**level for level in range(depth + 1))
    return total


class ProfileCatalogTest(unittest.TestCase):
    def test_the_three_profiles_exist(self):
        found, seed = profiles.load()
        self.assertEqual(sorted(found), ["smoke", "standard", "stress"])
        self.assertEqual(seed, 1)

    def test_profiles_match_the_rfc(self):
        expected = {"smoke": (100, 16 * MiB), "standard": (1000, 256 * MiB), "stress": (10_000, 1024 * MiB)}
        for name, (small, binary) in expected.items():
            cfg = profiles.config(name)
            with self.subTest(profile=name):
                self.assertEqual(small_file_count(cfg), small)
                self.assertEqual(max(b["size"] for b in cfg["binary"]), binary)
                self.assertTrue(cfg["parquet"])
                for spec in cfg["parquet"]:
                    self.assertGreater(spec["rows"], spec["row_group_size"])  # more than one row group

    def test_unknown_profile(self):
        with self.assertRaises(profiles.ProfileError) as ctx:
            profiles.config("huge")
        self.assertIn("smoke", str(ctx.exception))

    def test_unknown_key_in_a_profile(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        path = os.path.join(tmp, "p.toml")
        with open(path, "w", encoding="utf-8") as f:
            f.write('[profiles.x]\nid = "x"\nvideo = []\n')
        with self.assertRaises(profiles.ProfileError) as ctx:
            profiles.load(path)
        self.assertIn("video", str(ctx.exception))


@unittest.skipUnless(HAVE_DUCKDB, "duckdb not installed")
class SmokeProfileTest(unittest.TestCase):
    """Generates the whole Smoke profile (about 50 MiB) once for the class."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="bench-smoke-")
        cls.out = os.path.join(cls.tmp, "smoke")
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            cls.code = datasets_main(["generate", "--profile", "smoke", "--out", cls.out])
        cls.stdout = stdout.getvalue()
        cls.manifest = manifest.load(cls.out)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def test_cli_generates_and_validates(self):
        self.assertEqual(self.code, 0, self.stdout)
        self.assertIn("smoke:", self.stdout)
        manifest.validate(self.out)

    def test_manifest_records_the_parquet_file(self):
        (pq,) = [f for f in self.manifest["files"] if f["format"] == "parquet"]
        self.assertEqual(pq["compression"], "zstd")
        self.assertGreaterEqual(pq["columns"], 32)
        self.assertGreater(pq["parquet"]["row_groups"], 1)
        # About 32 MiB: the size is measured; the row count only aims at it.
        self.assertGreater(pq["size"], 24 * MiB)
        self.assertLess(pq["size"], 40 * MiB)
        self.assertIsNotNone(self.manifest["environment"]["duckdb"])
        self.assertEqual(self.manifest["seed"], 1)

    def test_smoke_contents(self):
        small = [f for f in self.manifest["files"] if f["path"].startswith("small/")]
        self.assertEqual(len(small), 100)
        self.assertIn(16 * MiB, [f["size"] for f in self.manifest["files"]])

    def test_regenerating_gives_the_same_files(self):
        again = os.path.join(self.tmp, "again")
        m = profiles.generate("smoke", again)
        self.assertEqual(
            [(f["path"], f["sha256"]) for f in m["files"]], [(f["path"], f["sha256"]) for f in self.manifest["files"]]
        )

    def test_existing_output_is_refused(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = datasets_main(["generate", "--profile", "smoke", "--out", self.out])
        self.assertEqual(code, 2)
        self.assertIn("not empty", err.getvalue())


if __name__ == "__main__":
    unittest.main()
