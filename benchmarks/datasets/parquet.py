"""Deterministic Parquet files for the analytical workloads (BENCH-003B, RFC-BENCH-001 §5 W2 and §6).

The rows are computed by DuckDB itself from ``range(rows)``: every column is an
arithmetic or ``md5`` function of the row number, the dataset seed and the
column's position, so no random generator and no new dependency are involved.
The file is written with ``COPY ... (FORMAT PARQUET, ROW_GROUP_SIZE n,
COMPRESSION c)`` on a single thread, so row groups always split at the same
rows.

Two checksums describe a file:

- the manifest's SHA-256 of the bytes, which is what the dataset validator
  checks.  It is stable for one DuckDB version but may change when DuckDB
  changes its Parquet writer, so the manifest records the DuckDB version that
  wrote the file;
- ``logical_checksum``: the MD5 of the rows read back in ``id`` order.  It
  depends only on the values, so it is the one to compare across DuckDB
  versions.

The row count and the actual size, row group count and compression read back
from ``parquet_metadata()`` are recorded in the manifest entry.
"""

import os

from benchmarks.datasets import manifest

COMPRESSIONS = ("uncompressed", "snappy", "gzip", "zstd", "lz4")

_CATEGORIES = "['alpha', 'beta', 'gamma', 'delta', 'epsilon']"


def _mix(c):
    """A pseudo-random non-negative BIGINT below 2^32 from the row number, the seed and column c."""
    return f"(((i + $seed * 1000003 + {c} * 7919) * 2654435761) % 4294967296)"


# (name, DuckDB type, SQL expression over the row number `i` and `$seed`).
# Every column but `id` uses its own position in _mix, so no two columns are
# copies of each other.  Kept in one list so the manifest schema and the SQL
# can never disagree.
def _columns():
    cols = [("id", "BIGINT", "i")]
    kinds = [
        ("int64", "BIGINT", lambda m: f"{m} - 2147483648"),
        ("int32", "INTEGER", lambda m: f"({m} % 2000000 - 1000000)"),
        ("int16", "SMALLINT", lambda m: f"({m} % 60000 - 30000)"),
        ("int8", "TINYINT", lambda m: f"({m} % 250 - 125)"),
        ("float64", "DOUBLE", lambda m: f"({m} / 4294967296.0 * 1000.0 - 500.0)"),
        ("float32", "FLOAT", lambda m: f"({m} % 100000) / 100.0"),
        ("decimal", "DECIMAL(18,4)", lambda m: f"({m} % 100000000) / 10000.0"),
        ("flag", "BOOLEAN", lambda m: f"({m} % 2 = 1)"),
        ("category", "VARCHAR", lambda m: f"{_CATEGORIES}[{m} % 5 + 1]"),
        ("text", "VARCHAR", lambda m: f"left(md5(concat($seed, ':', i, ':', {m})), CAST(4 + {m} % 29 AS INTEGER))"),
        ("day", "DATE", lambda m: f"(DATE '2020-01-01' + CAST({m} % 3650 AS INTEGER))"),
        ("ts", "TIMESTAMP", lambda m: f"(TIMESTAMP '2020-01-01' + to_microseconds(CAST({m} AS BIGINT) * 7))"),
    ]
    c = 1
    while len(cols) < 36:
        prefix, sql_type, expr = kinds[(c - 1) % len(kinds)]
        cols.append((f"{prefix}_{c:02d}", sql_type, expr(_mix(c))))
        c += 1
    return cols


COLUMNS = _columns()
SCHEMA = [{"name": name, "type": sql_type} for name, sql_type, _ in COLUMNS]


def select_sql(rows, seed):
    """The SELECT that produces the rows (parameters inlined: they are integers we validated)."""
    exprs = ",\n  ".join(f"CAST({expr} AS {sql_type}) AS {name}" for name, sql_type, expr in COLUMNS)
    return f"SELECT\n  {exprs}\nFROM range({int(rows)}) t(i)".replace("$seed", str(int(seed)))


def _connect():
    import duckdb  # imported here so the rest of the package needs only the standard library

    con = duckdb.connect()
    con.execute("SET threads = 1")  # row groups split at the same rows on every run
    return con


def _quote(path):
    return "'" + path.replace("'", "''") + "'"


def write_parquet(root, rel, seed, rows, row_group_size, compression="zstd"):
    """Write one Parquet file and return its manifest entry."""
    if compression not in COMPRESSIONS:
        raise ValueError(f"compression must be one of {', '.join(COMPRESSIONS)}, got {compression!r}")
    if rows < 1 or row_group_size < 1:
        raise ValueError("rows and row_group_size must be >= 1")
    path = os.path.join(root, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = _connect()
    try:
        con.execute(
            f"COPY ({select_sql(rows, seed)}) TO {_quote(path)} "
            f"(FORMAT PARQUET, ROW_GROUP_SIZE {int(row_group_size)}, COMPRESSION {compression})"
        )
        meta = inspect(path, con)
    finally:
        con.close()
    entry = manifest.file_entry(
        root, rel, "parquet", compression=compression, schema=SCHEMA, rows=meta["rows"], columns=meta["columns"]
    )
    entry["parquet"] = {
        "row_group_size": row_group_size,
        "row_groups": meta["row_groups"],
        "compressions": meta["compressions"],
        "logical_checksum": logical_checksum(path, con=None),
    }
    return entry


def inspect(path, con=None):
    """Rows, columns, row groups and compression codecs of a Parquet file, from its metadata."""
    own = con is None
    con = con or _connect()
    src = _quote(path)
    try:
        rows, row_groups = con.execute(
            f"SELECT sum(row_group_num_rows)::BIGINT, count(*) "
            f"FROM (SELECT DISTINCT row_group_id, row_group_num_rows FROM parquet_metadata({src}))"
        ).fetchone()
        columns = con.execute(f"SELECT count(DISTINCT path_in_schema) FROM parquet_metadata({src})").fetchone()[0]
        codecs = [
            r[0]
            for r in con.execute(
                f"SELECT DISTINCT lower(compression) FROM parquet_metadata({src}) ORDER BY 1"
            ).fetchall()
        ]
    finally:
        if own:
            con.close()
    return {"rows": rows, "columns": columns, "row_groups": row_groups, "compressions": codecs}


# The logical checksum over the rows ``t`` of a Parquet file: shared with the
# parquet-full-scan workload, so the value it computes through any access path
# is comparable with the manifest's.
LOGICAL_CHECKSUM_EXPR = "md5(string_agg(md5(CAST(t AS VARCHAR)), '' ORDER BY t.id))"


def logical_checksum(path, con=None):
    """MD5 of the rows of a Parquet file in ``id`` order; independent of how the bytes were encoded."""
    own = con is None
    con = con or _connect()
    try:
        return con.execute(f"SELECT {LOGICAL_CHECKSUM_EXPR} FROM read_parquet({_quote(path)}) t").fetchone()[0]
    finally:
        if own:
            con.close()
