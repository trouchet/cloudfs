"""Tests of the Parquet generator (BENCH-003B).  They need the duckdb package and are skipped without it."""

import importlib.util
import os
import shutil
import tempfile
import unittest


def _have_duckdb():
    # The repository's duckdb/ submodule folder can shadow the package as an
    # empty namespace package, so check for the real module, not the name.
    if importlib.util.find_spec("duckdb") is None:
        return False
    import duckdb

    return hasattr(duckdb, "connect")


HAVE_DUCKDB = _have_duckdb()

if HAVE_DUCKDB:
    from benchmarks.datasets import manifest, parquet


@unittest.skipUnless(HAVE_DUCKDB, "duckdb not installed")
class ParquetTest(unittest.TestCase):
    ROWS = 50_000
    ROW_GROUP = 16_384

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bench-parquet-")
        self.addCleanup(shutil.rmtree, self.tmp)

    def write(self, rel="a.parquet", seed=1, rows=ROWS, row_group=ROW_GROUP, compression="zstd"):
        return parquet.write_parquet(self.tmp, rel, seed, rows, row_group, compression)

    def test_at_least_32_columns_of_varied_types(self):
        entry = self.write()
        self.assertGreaterEqual(entry["columns"], 32)
        self.assertEqual(entry["columns"], len(parquet.SCHEMA))
        types = {c["type"] for c in parquet.SCHEMA}
        for t in ("BIGINT", "INTEGER", "DOUBLE", "DECIMAL(18,4)", "BOOLEAN", "VARCHAR", "DATE", "TIMESTAMP"):
            self.assertIn(t, types)

    def test_more_than_one_row_group_and_the_requested_compression(self):
        entry = self.write(compression="snappy")
        self.assertEqual(entry["rows"], self.ROWS)
        self.assertEqual(entry["parquet"]["row_groups"], 4)  # ceil(50000 / 16384)
        self.assertEqual(entry["compression"], "snappy")
        self.assertEqual(entry["parquet"]["compressions"], ["snappy"])

    def test_metadata_is_read_back_from_the_file(self):
        entry = self.write()
        meta = parquet.inspect(os.path.join(self.tmp, "a.parquet"))
        self.assertEqual(meta["rows"], entry["rows"])
        self.assertEqual(meta["row_groups"], entry["parquet"]["row_groups"])
        self.assertEqual(entry["size"], os.path.getsize(os.path.join(self.tmp, "a.parquet")))

    def test_same_seed_same_rows_and_bytes(self):
        a = self.write("a.parquet")
        b = self.write("b.parquet")
        self.assertEqual(a["parquet"]["logical_checksum"], b["parquet"]["logical_checksum"])
        self.assertEqual(a["sha256"], b["sha256"])

    def test_different_seed_different_rows(self):
        a = self.write("a.parquet", seed=1)
        b = self.write("b.parquet", seed=2)
        self.assertNotEqual(a["parquet"]["logical_checksum"], b["parquet"]["logical_checksum"])

    def test_logical_checksum_ignores_the_encoding(self):
        a = self.write("a.parquet", compression="zstd", row_group=10_000)
        b = self.write("b.parquet", compression="uncompressed", row_group=30_000)
        self.assertNotEqual(a["sha256"], b["sha256"])
        self.assertEqual(a["parquet"]["logical_checksum"], b["parquet"]["logical_checksum"])

    def test_columns_are_not_copies_of_each_other(self):
        import duckdb

        path = os.path.join(self.tmp, "a.parquet")
        self.write(rows=1000)
        con = duckdb.connect()
        distinct = con.execute(f"SELECT count(DISTINCT int64_01) FROM '{path}'").fetchone()[0]
        self.assertGreater(distinct, 900)
        same = con.execute(f"SELECT count(*) FROM '{path}' WHERE int64_01 = int64_13").fetchone()[0]
        self.assertLess(same, 10)

    def test_invalid_arguments(self):
        with self.assertRaises(ValueError):
            self.write(compression="brotli")
        with self.assertRaises(ValueError):
            self.write(rows=0)

    def test_manifest_validates_the_parquet_file(self):
        entry = self.write()
        m = manifest.build(self.tmp, "p", 1, {}, [entry])
        manifest.validate(self.tmp, m)
        with open(os.path.join(self.tmp, "a.parquet"), "r+b") as f:
            f.seek(100)
            byte = f.read(1)
            f.seek(100)
            f.write(bytes([byte[0] ^ 1]))
        with self.assertRaises(manifest.ManifestError):
            manifest.validate(self.tmp, m)


if __name__ == "__main__":
    unittest.main()
