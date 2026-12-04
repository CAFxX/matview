"""Offline tests of matview.mysql_index_keys: InnoDB key widths, unique keys
that cannot hold exact values, and the prefix rewrite of non-unique indexes.

The expected widths come from the MySQL reference manual (InnoDB: 3072-byte
index key limit; a character column's key width is its length times the
character set's maximum bytes per character; TEXT/BLOB/JSON/spatial columns
cannot be indexed whole), not from the module's tables. The native behaviour
(registration on a TEXT key, prefix indexes accepted by the server) is covered
by test_native_expression_result_types.py.
"""

from __future__ import annotations

import unittest
from typing import List, Optional, Tuple

import sqlglot
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlglot import exp

from matview.mysql_index_keys import (
    INNODB_MAX_KEY_BYTES,
    column_key_width,
    prefix_unindexable_index_ddls,
    table_key_columns,
    unrepresentable_unique_key,
)


class ColumnKeyWidthTest(unittest.TestCase):
    def test_widths(self) -> None:
        cases: List[Tuple[str, Optional[str], Optional[int]]] = [
            ("INT", None, 8),
            ("BIGINT", None, 8),
            ("DECIMAL(65,30)", None, 32),
            ("VARCHAR(10)", None, 40),  # default utf8mb4: 4 bytes/char
            ("VARCHAR(10)", "latin1_swedish_ci", 10),
            ("VARCHAR(10)", "utf8mb3_general_ci", 30),
            ("VARCHAR(10)", "utf8mb4_bin", 40),
            ("VARCHAR(10)", "nosuchcharset_ci", 40),  # unknown: widest
            ("VARCHAR(10) CHARACTER SET latin1", "utf8mb4_bin", 10),  # declared wins
            ("CHAR(3) COLLATE latin1_bin", None, 3),
            ("CHAR", None, 4),
            ("VARBINARY(9)", None, 9),
            ("BINARY(4)", None, 4),
            ("BINARY", None, 1),
            ("VARCHAR(768)", None, 3072),
            ("VARCHAR(769)", None, 3076),
        ]
        for t in ("TEXT", "TINYTEXT", "MEDIUMTEXT", "LONGTEXT", "BLOB", "TINYBLOB", "MEDIUMBLOB",
                  "LONGBLOB", "JSON", "GEOMETRY", "POINT", "LINESTRING", "POLYGON"):
            cases.append((t, None, None))
            cases.append((t, "latin1_bin", None))
        for data_type, collation, expected in cases:
            with self.subTest(data_type=data_type, collation=collation):
                self.assertEqual(column_key_width(data_type, collation), expected)

    def test_unparsable_type_fails_closed(self) -> None:
        self.assertIsNone(column_key_width("VARCHAR((("))
        self.assertIsNone(column_key_width(""))


class UniqueKeyTest(unittest.TestCase):
    def test_representable_and_unrepresentable_keys(self) -> None:
        cases = [
            # (table DDL, extra index DDLs, fragment of the reason or None)
            ("CREATE TABLE t (a INT PRIMARY KEY, b TEXT)", [], None),
            ("CREATE TABLE t (a TEXT PRIMARY KEY)", [], "includes a"),
            ("CREATE TABLE t (a TEXT UNIQUE, b INT)", [], "includes a"),
            ("CREATE TABLE t (a INT, b JSON, PRIMARY KEY (a, b))", [], "includes b"),
            ("CREATE TABLE t (a VARCHAR(500), b VARCHAR(500), UNIQUE (a, b))", [], "4000 bytes"),
            ("CREATE TABLE t (a VARCHAR(500) CHARACTER SET latin1, b VARCHAR(500), UNIQUE (a, b))", [], None),
            ("CREATE TABLE t (a INT, b TEXT)", ["CREATE UNIQUE INDEX u ON t (a, b)"], "includes b"),
            ("CREATE TABLE t (a INT, b TEXT)", ["CREATE INDEX i ON t (a, b)"], None),  # non-unique
            ("CREATE TABLE t (a INT, b VARCHAR(768))", ["CREATE UNIQUE INDEX u ON t (b)"], None),
            ("CREATE TABLE t (a INT, b VARCHAR(768))", ["CREATE UNIQUE INDEX u ON t (a, b)"], "3080 bytes"),
            ("CREATE TABLE t (a INT, b TEXT)", ["CREATE UNIQUE INDEX u ON other (b)"], None),
        ]
        for table, indexes, reason in cases:
            with self.subTest(table=table, indexes=indexes):
                got = unrepresentable_unique_key([table], indexes)
                if reason is None:
                    self.assertIsNone(got)
                else:
                    self.assertIsNotNone(got)
                    self.assertIn(reason, got or "")

    def test_malformed_and_unusual_inputs(self) -> None:
        self.assertIsNone(unrepresentable_unique_key(["SELECT 1", "((("], ["CREATE TABLE x (a INT)", "(((",
                                                                          "CREATE INDEX i ON t ((a + 1))"]))
        # Ordered key parts and a column without a declared type.
        self.assertIn("includes b", unrepresentable_unique_key(["CREATE TABLE t (a INT, b TEXT)"], ["CREATE UNIQUE INDEX u ON t (a, b DESC)"]) or "")
        self.assertIsNone(unrepresentable_unique_key(["CREATE TABLE t (a, b INT, PRIMARY KEY (a))"]))
        # A length that is not an integer literal counts as the type's default.
        self.assertEqual(column_key_width("VARCHAR(MAX)"), 4)

    def test_table_key_columns_ignores_non_tables(self) -> None:
        self.assertEqual(table_key_columns(["SELECT 1", "not sql (((", "CREATE VIEW v AS SELECT 1"]), {})
        cols = table_key_columns(["CREATE TABLE T (A TEXT, b INT)"])
        self.assertEqual(set(cols), {"t"})
        self.assertEqual(set(cols["t"]), {"a", "b"})


def _index_columns(ddl: str) -> List[Tuple[str, Optional[int], bool]]:
    """(column, prefix length or None, descending) of a CREATE INDEX, parsed."""
    node = sqlglot.parse_one(ddl.rstrip(";"), read="mysql")
    assert isinstance(node, exp.Create), ddl
    index = node.this
    assert isinstance(index, exp.Index), ddl
    out: List[Tuple[str, Optional[int], bool]] = []
    for col in index.args["params"].args["columns"]:
        desc = bool(isinstance(col, exp.Ordered) and col.args.get("desc"))
        inner = col.this if isinstance(col, exp.Ordered) else col
        if isinstance(inner, exp.Anonymous):  # name(N): a prefix
            out.append((inner.name, int(inner.expressions[0].name), desc))
        else:
            out.append((inner.name, None, desc))
    return out


class PrefixRewriteTest(unittest.TestCase):
    TABLE = (
        "CREATE TABLE t (a INT, b TEXT, c VARCHAR(10), d JSON, e BLOB, "
        "f VARCHAR(1000) CHARACTER SET latin1, g VARCHAR(3000))"
    )

    def _rewrite(self, *indexes: str) -> Tuple[List[str], List[str]]:
        return prefix_unindexable_index_ddls([self.TABLE], list(indexes))

    def test_indexable_and_unique_indexes_are_kept_verbatim(self) -> None:
        kept = [
            "CREATE INDEX i1 ON t (a, c)",
            "CREATE UNIQUE INDEX u1 ON t (b)",  # unique: decided by unrepresentable_unique_key
            "CREATE INDEX i2 ON other (b)",  # unknown table
            "CREATE INDEX i3 ON t (zz)",  # unknown column
            "CREATE INDEX i4 ON t ((LOWER(c)))",  # functional key part
            "CREATE INDEX i5 ON t (f)",  # 1000 latin1 bytes fit
        ]
        out, dropped = self._rewrite(*kept)
        self.assertEqual(out, kept)
        self.assertEqual(dropped, [])

    def test_text_and_blob_get_prefixes(self) -> None:
        out, dropped = self._rewrite("CREATE INDEX i ON t (a, b, e)")
        self.assertEqual(dropped, [])
        # (3072 - 8) / 2 = 1532 bytes each: TEXT utf8mb4 383 chars, BLOB 1532 bytes.
        self.assertEqual(_index_columns(out[0]), [("a", None, False), ("b", 383, False), ("e", 1532, False)])

    def test_over_wide_varchar_gets_a_prefix_and_desc_is_kept(self) -> None:
        out, _ = self._rewrite("CREATE INDEX i ON t (a, g DESC)")
        self.assertEqual(_index_columns(out[0]), [("a", None, False), ("g", 766, True)])

    def test_index_whose_fixed_part_exceeds_the_limit_is_left_as_written(self) -> None:
        cols = [f"x{i} DECIMAL(65,0)" for i in range(97)]
        table = "CREATE TABLE w (" + ", ".join(cols) + ", b TEXT)"
        index = "CREATE INDEX i ON w (" + ", ".join(f"x{i}" for i in range(97)) + ", b)"
        self.assertEqual(prefix_unindexable_index_ddls([table], [index]), ([index], []))

    def test_json_is_left_out_and_an_all_json_index_is_dropped(self) -> None:
        out, dropped = self._rewrite("CREATE INDEX i ON t (a, d)", "CREATE INDEX only_json ON t (d)")
        self.assertEqual(dropped, ["only_json"])
        self.assertEqual(len(out), 1)
        self.assertEqual(_index_columns(out[0]), [("a", None, False)])

    @settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    @given(
        st.lists(
            st.sampled_from(
                ["INT", "BIGINT", "DECIMAL(30,2)", "VARCHAR(20)", "VARCHAR(900)", "VARCHAR(2000) CHARACTER SET latin1",
                 "CHAR(255)", "VARBINARY(3000)", "TEXT", "MEDIUMTEXT", "TEXT CHARACTER SET latin1", "BLOB", "JSON"]
            ),
            min_size=1,
            max_size=6,
        ),
        st.lists(st.booleans(), min_size=6, max_size=6),
    )
    def test_rewritten_indexes_fit_innodb(self, types: List[str], descs: List[bool]) -> None:
        """Property: every index that comes out fits the InnoDB key limit, keeps
        the column order and directions, never keys a TEXT/BLOB/JSON column
        whole, and drops an index only when no column can be keyed at all."""
        cols = [f"c{i}" for i in range(len(types))]
        table = "CREATE TABLE t (" + ", ".join(f"{c} {ty}" for c, ty in zip(cols, types)) + ")"
        index = "CREATE INDEX ix ON t (" + ", ".join(
            c + (" DESC" if d else "") for c, d in zip(cols, descs)
        ) + ")"
        out, dropped = prefix_unindexable_index_ddls([table], [index])
        widths = {c: column_key_width(ty) for c, ty in zip(cols, types)}
        keyable = [c for c, ty in zip(cols, types) if ty != "JSON"]
        if not keyable:
            self.assertEqual((out, dropped), ([], ["ix"]))
            return
        self.assertEqual(dropped, [])
        self.assertEqual(len(out), 1)
        parts = _index_columns(out[0])
        self.assertEqual([p[0] for p in parts], keyable)
        self.assertEqual([p[2] for p in parts], [descs[cols.index(c)] for c in keyable])
        fixed = sum(widths[c] or 0 for c, ty in zip(cols, types) if c in keyable and "TEXT" not in ty
                    and "BLOB" not in ty and "VARCHAR" not in ty and "CHAR(" not in ty and "VARBINARY" not in ty)
        if fixed >= INNODB_MAX_KEY_BYTES:
            return  # cannot be fixed by prefixes: left as written
        total = 0
        for name, prefix, _ in parts:
            ty = types[cols.index(name)]
            per_char = 1 if ("latin1" in ty or "BINARY" in ty or "BLOB" in ty or ty in ("INT", "BIGINT")
                             or ty.startswith("DECIMAL")) else 4
            if prefix is None:
                self.assertIsNotNone(widths[name], f"{name} {ty} keyed whole")
                total += widths[name] or 0
            else:
                total += prefix * per_char
        self.assertLessEqual(total, INNODB_MAX_KEY_BYTES, out[0])


if __name__ == "__main__":
    unittest.main()
