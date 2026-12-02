import csv
import json
import os
import shutil
import tempfile
import unittest

from benchmarks.datasets import files, manifest

SMALL = {
    "id": "files-test",
    "small_tree": [
        {"dir": "small/flat", "files": 5, "min_size": 0, "max_size": 64},
        {"dir": "small/nested", "files": 2, "depth": 2, "fanout": 2, "min_size": 1, "max_size": 32},
    ],
    "csv": [{"path": "csv/a.csv", "rows": 100}, {"path": "csv/empty.csv", "rows": 0}],
    "json": [
        {"path": "json/a.ndjson", "rows": 50, "layout": "ndjson"},
        {"path": "json/a.json", "rows": 20, "layout": "array"},
    ],
    "binary": [{"path": "bin/b.bin", "size": 1000}, {"path": "bin/empty.bin", "size": 0}],
}


class GeneratorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bench-files-")
        self.addCleanup(shutil.rmtree, self.tmp)

    def gen(self, name, seed, config=SMALL):
        return files.generate(os.path.join(self.tmp, name), seed, config)

    @staticmethod
    def digests(m):
        return {f["path"]: f["sha256"] for f in m["files"]}

    def test_same_seed_same_bytes(self):
        a = self.gen("a", 7)
        b = self.gen("b", 7)
        self.assertEqual(self.digests(a), self.digests(b))

    def test_different_seed_different_bytes(self):
        a = self.digests(self.gen("a", 7))
        b = self.digests(self.gen("b", 8))
        non_empty = [p for p in a if not p.endswith(("empty.bin", "empty.csv"))]
        changed = [p for p in non_empty if a[p] != b[p]]
        # Only files of 0 bytes, or whose random content happens to coincide
        # (tiny files), may match; the substantial ones must all differ.
        for p in ("csv/a.csv", "json/a.ndjson", "json/a.json", "bin/b.bin"):
            self.assertIn(p, changed)

    def test_adding_a_file_does_not_change_the_others(self):
        a = self.digests(self.gen("a", 3))
        bigger = dict(SMALL, binary=SMALL["binary"] + [{"path": "bin/extra.bin", "size": 10}])
        b = self.digests(self.gen("b", 3, bigger))
        self.assertEqual({p: d for p, d in b.items() if p != "bin/extra.bin"}, a)

    def test_manifest_lists_every_file(self):
        out = os.path.join(self.tmp, "a")
        m = files.generate(out, 1, SMALL)
        on_disk = set()
        for dirpath, _, names in os.walk(out):
            for n in names:
                on_disk.add(os.path.relpath(os.path.join(dirpath, n), out).replace(os.sep, "/"))
        on_disk.discard(manifest.MANIFEST_NAME)
        self.assertEqual({f["path"] for f in m["files"]}, on_disk)
        self.assertEqual(m["file_count"], len(on_disk))
        for f in m["files"]:
            self.assertEqual(f["size"], os.path.getsize(os.path.join(out, f["path"])))
            self.assertEqual(len(f["sha256"]), 64)
        self.assertEqual(manifest.load(out), json.loads(json.dumps(m)))
        manifest.validate(out)

    def test_manifest_records_provenance(self):
        m = self.gen("a", 42)
        self.assertEqual(m["id"], "files-test")
        self.assertEqual(m["seed"], 42)
        self.assertEqual(m["generator_version"], manifest.GENERATOR_VERSION)
        self.assertEqual(m["parameters"], SMALL)
        self.assertIn("python", m["environment"])
        self.assertIn("duckdb", m["environment"])
        self.assertIn("small/nested/d1/d0", m["directories"])

    def test_csv_and_json_contents(self):
        out = os.path.join(self.tmp, "a")
        m = files.generate(out, 5, SMALL)
        by_path = {f["path"]: f for f in m["files"]}

        with open(os.path.join(out, "csv/a.csv"), encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[0], [c["name"] for c in files.ROW_SCHEMA])
        self.assertEqual(len(rows) - 1, 100)
        self.assertEqual(by_path["csv/a.csv"]["rows"], 100)
        self.assertEqual(by_path["csv/a.csv"]["schema"], files.ROW_SCHEMA)
        with open(os.path.join(out, "csv/empty.csv"), encoding="utf-8") as f:
            self.assertEqual(f.read().count("\n"), 1)  # header only

        with open(os.path.join(out, "json/a.ndjson"), encoding="utf-8") as f:
            lines = [json.loads(line) for line in f]
        self.assertEqual(len(lines), 50)
        self.assertEqual(sorted(lines[0]), sorted(c["name"] for c in files.ROW_SCHEMA))
        with open(os.path.join(out, "json/a.json"), encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)), 20)

        with open(os.path.join(out, "csv/a.csv"), "rb") as f:
            self.assertNotIn(b"\r\n", f.read())

    def test_binary_has_the_exact_size(self):
        out = os.path.join(self.tmp, "a")
        config = {"id": "bin", "binary": [{"path": "16MiB.bin", "size": 16 * files.MiB}]}
        m = files.generate(out, 1, config)
        self.assertEqual(os.path.getsize(os.path.join(out, "16MiB.bin")), 16 * files.MiB)
        self.assertEqual(m["files"][0]["size"], 16 * files.MiB)

    def test_folder_with_more_than_1000_entries(self):
        out = os.path.join(self.tmp, "a")
        config = {"id": "wide", "small_tree": [{"dir": "wide", "files": 1200, "min_size": 0, "max_size": 8}]}
        files.generate(out, 1, config)
        self.assertEqual(len(os.listdir(os.path.join(out, "wide"))), 1200)

    def test_refuses_a_non_empty_output(self):
        out = os.path.join(self.tmp, "a")
        os.makedirs(out)
        open(os.path.join(out, "stray"), "w").close()
        with self.assertRaises(FileExistsError):
            files.generate(out, 1, SMALL)

    def test_cli(self):
        out = os.path.join(self.tmp, "cli")
        cfg = os.path.join(self.tmp, "cfg.json")
        with open(cfg, "w") as f:
            json.dump(SMALL, f)
        self.assertEqual(files.main(["--seed", "1", "--out", out, "--config", cfg]), 0)
        self.assertEqual(manifest.main([out]), 0)


if __name__ == "__main__":
    unittest.main()
