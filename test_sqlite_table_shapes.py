#!/usr/bin/env python3
"""Shape of the SQLite tables matview creates: WITHOUT ROWID where nothing needs the rowid.

Rule (matview.dialects.base, measured in docs/design-sqlite-strict.md): a table is WITHOUT ROWID
when it has a NOT NULL PRIMARY KEY that is not already the rowid (a single `INTEGER PRIMARY KEY`),
no AUTOINCREMENT, and narrow rows (estimated <= 128 bytes); otherwise it keeps its rowid and the
registration says why. Exactness over every shape is covered by test_sqlite_strict_sources.py
(plain/STRICT sources x default/STRICT backing) and by the fuzzer; this file pins the rule itself.
"""

from __future__ import annotations

import sqlite3
import unittest
import warnings

import sqlglot

from matview import Dialect, generate_materialized_view
from matview.dialects.base import DialectBaseMixin
from matview.engines import EngineSubdialect, EngineVersion
from matview.sql_frontend import parse_table_schema

SCHEMA = """
CREATE TABLE narrow (id INTEGER PRIMARY KEY, g TEXT NOT NULL, v INTEGER);
CREATE TABLE wide (id INT NOT NULL PRIMARY KEY, a TEXT, b TEXT, c TEXT, d TEXT, e TEXT);
CREATE TABLE nopk (a INTEGER, b TEXT);
CREATE TABLE comp (x INTEGER NOT NULL, y INTEGER NOT NULL, a TEXT, b TEXT, c TEXT, d TEXT, e TEXT, PRIMARY KEY (x, y));
"""

# (view select, substring expected in the backing DDL or None, reason substring when the rowid is kept)
CASES = [
    ("SELECT g, COUNT(*) AS n, SUM(v) AS s FROM narrow GROUP BY g", "WITHOUT ROWID", None),  # __mv_pk TEXT / group key
    ("SELECT COUNT(*) AS n FROM narrow", None, "already is the rowid"),  # __mv_global_id INTEGER PRIMARY KEY
    ("SELECT id, g FROM narrow", "WITHOUT ROWID", None),  # projection keyed by the (non-alias) copy of the PK
    ("SELECT id, a, b, c, d, e FROM wide", None, "wide"),  # 8 + 5 * 32 bytes estimated > 128
    ("SELECT id, a FROM wide", "WITHOUT ROWID", None),
    ("SELECT a, b FROM nopk", None, "no PRIMARY KEY"),
    ("SELECT x, y, a, b, c, d, e FROM comp", None, "wide"),  # a composite key no longer forces WITHOUT ROWID on wide rows
    ("SELECT x, y, COUNT(*) AS n FROM comp GROUP BY x, y", "WITHOUT ROWID", None),
]


class SqliteTableShapeTests(unittest.TestCase):
    def test_without_rowid_rule(self) -> None:
        schemas = parse_table_schema(SCHEMA, dialect=Dialect.SQLITE)
        for i, (select, expect_wor, reason) in enumerate(CASES):
            # SUM(v) over a non-STRICT column is refused by default (asserted in test_sqlite_strict_sources.py);
            # this test pins the table shape, so it opts in explicitly (a no-op for the other cases)
            plan = generate_materialized_view(
                schemas, f"CREATE VIEW sh{i} AS {select};", dialect=Dialect.SQLITE,
                accept_limitations=["FLOAT_REASSOCIATION_ALLOWED"],
            )
            ddl = plan.backing_table_ddl
            notes = [n for n in plan.diagnostics.details["performance_notes"] if n.startswith("sqlite_table_shape")]
            if expect_wor:
                self.assertIn("WITHOUT ROWID", ddl, select)
                self.assertEqual([n for n in notes if "keeps its rowid" in n], [], select)
            else:
                self.assertNotIn("WITHOUT ROWID", ddl, select)
                self.assertTrue(any("keeps its rowid" in n and reason in n for n in notes), (select, notes))

    def test_strict_backing_is_opt_in_and_per_table_provable(self) -> None:
        schemas = parse_table_schema(SCHEMA, dialect=Dialect.SQLITE)
        agg = "CREATE VIEW sa AS SELECT g, COUNT(*) AS n, MIN(v) AS m FROM narrow GROUP BY g;"
        proj = "CREATE VIEW sp AS SELECT id, g FROM narrow;"
        default = generate_materialized_view(schemas, agg, dialect=Dialect.SQLITE)
        self.assertNotIn("STRICT", default.backing_table_ddl)
        opted = generate_materialized_view(schemas, agg, dialect=Dialect.SQLITE, sqlite_strict_backing=True)
        self.assertTrue(opted.backing_table_ddl.rstrip(";").endswith("STRICT"), opted.backing_table_ddl)
        self.assertIn(" ANY", opted.backing_table_ddl)  # BLOB (no affinity) <-> ANY
        # a column copied from a base table keeps the base column's affinity: not provable, stays plain, announced
        copied = generate_materialized_view(schemas, proj, dialect=Dialect.SQLITE, sqlite_strict_backing=True)
        self.assertNotIn("STRICT", copied.backing_table_ddl)
        self.assertTrue(
            any("not STRICT although strict backing tables were requested" in n
                for n in copied.diagnostics.details["performance_notes"])
        )

    def test_opt_out_and_version_gate_and_unbounded_note(self) -> None:
        schemas = parse_table_schema(SCHEMA, dialect=Dialect.SQLITE)
        agg = "CREATE VIEW oa AS SELECT g, COUNT(*) AS n FROM narrow GROUP BY g;"
        default = generate_materialized_view(schemas, agg, dialect=Dialect.SQLITE)
        self.assertIn("WITHOUT ROWID", default.backing_table_ddl)
        # the width estimate cannot see value sizes: the note says so and names the opt-out
        notes = default.diagnostics.details["performance_notes"]
        self.assertTrue(any("estimated row width" in n and "sqlite_without_rowid=False" in n for n in notes), notes)
        off = generate_materialized_view(schemas, agg, dialect=Dialect.SQLITE, sqlite_without_rowid=False)
        self.assertNotIn("WITHOUT ROWID", off.backing_table_ddl)
        self.assertTrue(any("keeps its rowid: WITHOUT ROWID was disabled" in n for n in off.diagnostics.details["performance_notes"]))
        # STRICT needs SQLite 3.37: an older target falls back, announced, instead of emitting invalid DDL
        old = generate_materialized_view(
            schemas, agg, dialect=Dialect.SQLITE, engine_version="sqlite:3.30.0", sqlite_strict_backing=True
        )
        self.assertNotIn("STRICT", old.backing_table_ddl)
        self.assertTrue(any("STRICT tables need SQLite 3.37" in n for n in old.diagnostics.details["performance_notes"]))
        new = generate_materialized_view(
            schemas, agg, dialect=Dialect.SQLITE, engine_version="sqlite:3.45.1", sqlite_strict_backing=True
        )
        self.assertIn("STRICT", new.backing_table_ddl)

    def test_strict_backing_multiword_declared_type_and_dotted_group_col(self) -> None:
        import sqlite3
        from matview import MaterializedViewManager

        # Multi-word declared type (DOUBLE PRECISION) must not be dropped from STRICT checks.
        dp_schemas = parse_table_schema(
            "CREATE TABLE t_dp (id INTEGER PRIMARY KEY, x DOUBLE PRECISION);",
            dialect=Dialect.SQLITE,
        )
        dp_plan = generate_materialized_view(
            dp_schemas,
            "CREATE VIEW v_dp AS SELECT id, x FROM t_dp;",
            dialect=Dialect.SQLITE,
            sqlite_strict_backing=True,
        )
        self.assertNotIn("STRICT", dp_plan.backing_table_ddl)
        self.assertTrue(
            any(
                "not STRICT although strict backing tables were requested" in n
                for n in dp_plan.diagnostics.details["performance_notes"]
            )
        )

        c = sqlite3.connect(":memory:")
        c.execute('CREATE TABLE t (id INTEGER PRIMARY KEY, "a.b" TEXT, b TEXT)')
        c.execute("INSERT INTO t VALUES (1, 'x', 'y'), (2, 'x', 'y'), (3, 'z', 'y')")
        c.commit()
        mgr = MaterializedViewManager(c)
        mgr.register_view('CREATE VIEW v_dot AS SELECT b, COUNT(*) AS n FROM t GROUP BY "a.b", b')
        self.assertEqual(sorted(c.execute("SELECT b, n FROM v_dot").fetchall()), [("y", 1), ("y", 2)])
        c.execute("INSERT INTO t VALUES (4, 'z', 'y')")
        c.commit()
        self.assertEqual(sorted(c.execute("SELECT b, n FROM v_dot").fetchall()), [("y", 2), ("y", 2)])


    def test_strict_backing_identifier_type_names_stay_non_strict_and_exact_via_cli(self) -> None:
        import sqlite3
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        repo = Path(__file__).resolve().parent
        for decl in ("UUID4", "my_type"):
            with self.subTest(decl=decl), tempfile.TemporaryDirectory() as d:
                db = Path(d) / "t.db"
                view = Path(d) / "v.sql"
                c = sqlite3.connect(db)
                c.execute(f"CREATE TABLE t (k TEXT PRIMARY KEY, x {decl})")
                c.execute("INSERT INTO t VALUES ('a', 1), ('b', 'two')")
                c.execute("CREATE VIEW live AS SELECT x FROM t")
                c.commit()
                c.close()
                view.write_text("CREATE VIEW v AS SELECT x FROM t;")
                res = subprocess.run(
                    [sys.executable, str(repo / "matview_sync.py"), "--db", str(db), "--view", str(view),
                     "--apply", "--sqlite-strict-backing", "--yes"],
                    capture_output=True, text=True, cwd=repo,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                c = sqlite3.connect(db)
                c.execute("PRAGMA recursive_triggers = ON")
                try:
                    ddl = c.execute(
                        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name LIKE '%store%v'"
                    ).fetchone()[0]
                    self.assertNotIn("STRICT", ddl.upper())
                    live = "SELECT x, typeof(x) FROM live ORDER BY typeof(x), x"
                    mv = "SELECT x, typeof(x) FROM v ORDER BY typeof(x), x"
                    self.assertEqual(c.execute(mv).fetchall(), c.execute(live).fetchall())
                    c.execute("INSERT INTO t VALUES ('c', x'00')")
                    c.execute("UPDATE t SET x = 3.5 WHERE k = 'a'")
                    c.execute("DELETE FROM t WHERE k = 'b'")
                    c.commit()
                    self.assertEqual(c.execute(mv).fetchall(), c.execute(live).fetchall())
                finally:
                    c.close()


class _SqliteDdlHost(DialectBaseMixin):
    """The state `_create_table_ddl` reads, with none of a compiler's planning."""

    def __init__(self, *, without_rowid: bool = True, strict: bool = False, version: EngineVersion | None = None) -> None:
        self.dialect = Dialect.SQLITE
        self.pg_fillfactor = None
        self.sqlite_without_rowid = without_rowid
        self.sqlite_strict_backing = strict
        self.engine_version = version
        self._sqlite_table_shape_notes: dict[str, str] = {}
        self._sqlite_provable_int_cols = frozenset()


def _wide(n: int, kind: str = "INTEGER") -> list[str]:
    return [f"c{i} {kind}" for i in range(n)]


# (backing-table column lines, expected primary key, expected WITHOUT ROWID). The expectations are the rule of this
# file's header, worked out by hand; SQLite itself then confirms the primary key and the table options of the DDL.
SHAPES: list[tuple[str, list[str], list[str], bool]] = [
    ("group key as TEXT primary key", ["__mv_pk TEXT NOT NULL", "n INTEGER NOT NULL", "PRIMARY KEY (__mv_pk)"], ["__mv_pk"], True),
    ("inline TEXT primary key", ["k TEXT NOT NULL PRIMARY KEY", "v INTEGER"], ["k"], True),
    ("inline INTEGER primary key is the rowid", ["id INTEGER NOT NULL PRIMARY KEY", "v TEXT"], ["id"], False),
    ("inline INT primary key is not the rowid alias", ["id INT NOT NULL PRIMARY KEY", "v TEXT"], ["id"], True),
    ("nullable primary key column", ["k TEXT PRIMARY KEY", "v INTEGER"], ["k"], False),
    ("no primary key", ["a INTEGER NOT NULL", "b TEXT"], [], False),
    ("AUTOINCREMENT", ["id INTEGER PRIMARY KEY AUTOINCREMENT", "v TEXT"], ["id"], False),
    (
        "composite key with a quoted name and a column named like the clause",
        ['"a b" INTEGER NOT NULL', '"primary" INTEGER NOT NULL', "v TEXT", 'PRIMARY KEY ("a b", "primary")'],
        ["a b", "primary"],
        True,
    ),
    ("primary key given in lower case", ["k text not null", "primary key (k)"], ["k"], True),
    ("composite key listed in key order, not column order", ["a INTEGER NOT NULL", "b INTEGER NOT NULL", "PRIMARY KEY (b, a)"], ["b", "a"], True),
    ("one nullable column of a composite key", ["a INTEGER NOT NULL", "b INTEGER", "PRIMARY KEY (a, b)"], ["a", "b"], False),
    (
        "table constraints are not columns",
        ["k TEXT NOT NULL", "v INTEGER", "CONSTRAINT positive CHECK (v > 0)", "UNIQUE (v)", "PRIMARY KEY (k)"],
        ["k"],
        True,
    ),
    ("a key column named PRIMARY or KEY", ['"primary" TEXT NOT NULL', '"key" INTEGER', 'PRIMARY KEY ("primary")'], ["primary"], True),
    ("multi-word declared type", ["k TEXT NOT NULL", "a UNSIGNED BIG INT", "d DOUBLE PRECISION", "PRIMARY KEY (k)"], ["k"], True),
    # the width estimate: 8 bytes per fixed type, 32 per TEXT/BLOB/unknown, n for VARCHAR(n)/CHAR(n) up to 4 * 32
    ("16 fixed columns are 128 bytes", ["k INTEGER NOT NULL", "j INTEGER NOT NULL", *_wide(14), "PRIMARY KEY (k, j)"], ["k", "j"], True),
    ("17 fixed columns are 136 bytes", ["k INTEGER NOT NULL", "j INTEGER NOT NULL", *_wide(15), "PRIMARY KEY (k, j)"], ["k", "j"], False),
    ("a TEXT key and 3 TEXT columns are 128 bytes", ["k TEXT NOT NULL", *_wide(3, "TEXT"), "PRIMARY KEY (k)"], ["k"], True),
    ("a TEXT key and 4 TEXT columns are 160 bytes", ["k TEXT NOT NULL", *_wide(4, "TEXT"), "PRIMARY KEY (k)"], ["k"], False),
    ("VARCHAR(64) is 64 bytes", ["k TEXT NOT NULL", "a VARCHAR(64)", "b VARCHAR(32)", "PRIMARY KEY (k)"], ["k"], True),
    ("VARCHAR(65) is 65 bytes", ["k TEXT NOT NULL", "a VARCHAR(65)", "b VARCHAR(32)", "PRIMARY KEY (k)"], ["k"], False),
    ("CHAR(n) counts as n bytes: 8 + 96 + 24 = 128", ["k INTEGER NOT NULL", "a CHAR(96) NOT NULL", "b CHAR(24)", "PRIMARY KEY (k, a)"], ["k", "a"], True),
    ("VARCHAR(500) is capped at 128 bytes", ["k INTEGER NOT NULL", "a VARCHAR(500) NOT NULL", "PRIMARY KEY (k, a)"], ["k", "a"], False),
    ("a VARCHAR(500) alone is capped at exactly 128 bytes", ["k VARCHAR(500) NOT NULL PRIMARY KEY"], ["k"], True),
    ("a VARCHAR(128) alone is 128 bytes", ["k VARCHAR(128) NOT NULL PRIMARY KEY"], ["k"], True),
    ("VARCHAR with a negative length is unbounded", ["k TEXT NOT NULL", "a VARCHAR(-5)", "b TEXT", "c TEXT", "d TEXT", "PRIMARY KEY (k)"], ["k"], False),
]


class SqliteColumnDefinitionTests(unittest.TestCase):
    """`_create_table_ddl` on SQLite reads the column lines the compiler produced (a primary key as a
    column constraint or a table constraint, quoted names, multi-word types) to decide WITHOUT ROWID and STRICT.
    SQLite is the independent oracle: it runs the DDL and reports the primary key and the table options."""

    @staticmethod
    def _run(ddl: str, name: str = "t") -> tuple[list[str], list[str], bool, bool]:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(ddl)
            info = conn.execute(f'PRAGMA table_info("{name}")').fetchall()
            key = [r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5])]
            table = conn.execute("SELECT wr, strict FROM pragma_table_list WHERE name = ?", (name,)).fetchone()
            return [r[1] for r in info], key, bool(table[0]), bool(table[1])
        finally:
            conn.close()

    def test_without_rowid_follows_the_key_and_the_row_width_in_every_shape(self) -> None:
        for label, lines, key, without_rowid in SHAPES:
            with self.subTest(label):
                ddl = _SqliteDdlHost()._create_table_ddl("t", list(lines), is_backing_store=True)
                names, got_key, wr, strict = self._run(ddl)
                self.assertEqual(got_key, key, ddl)
                self.assertEqual(wr, without_rowid, ddl)
                self.assertFalse(strict, ddl)
                self.assertEqual(len(names), len([ln for ln in lines if not ln.upper().startswith(("PRIMARY", "CONSTRAINT", "UNIQUE"))]))

    def test_without_rowid_can_be_turned_off_and_says_so(self) -> None:
        host = _SqliteDdlHost(without_rowid=False)
        ddl = host._create_table_ddl("t", ["k TEXT NOT NULL", "PRIMARY KEY (k)"], is_backing_store=True)
        self.assertEqual(self._run(ddl)[2:], (False, False))
        self.assertIn("WITHOUT ROWID was disabled", host._sqlite_table_shape_notes["t"])

    def test_strict_only_where_every_column_value_type_is_fixed(self) -> None:
        provable = ["__mv_pk TEXT NOT NULL", "__mv_row_count INTEGER NOT NULL", "__mv_cnt_x BIGINT NOT NULL", "b BLOB", "PRIMARY KEY (__mv_pk)"]
        cases = [
            ("counters, __mv_pk and BLOB", provable, True),
            ("a counter prefixed __mv_acnt_ / __mv_tcnt_", ["__mv_pk TEXT NOT NULL", "__mv_acnt_x INT NOT NULL", "__mv_tcnt_y INTEGER", "PRIMARY KEY (__mv_pk)"], True),
            ("an accumulator is not provable", ["__mv_pk TEXT NOT NULL", "__mv_sum_x REAL NOT NULL", "PRIMARY KEY (__mv_pk)"], False),
            ("a copied INTEGER column is not provable", ["__mv_pk TEXT NOT NULL", "v INTEGER", "PRIMARY KEY (__mv_pk)"], False),
            ("a text column other than __mv_pk", ["__mv_pk TEXT NOT NULL", "g TEXT", "PRIMARY KEY (__mv_pk)"], False),
            ("BLOB with arguments", ["__mv_pk TEXT NOT NULL", "b BLOB(10)", "PRIMARY KEY (__mv_pk)"], False),
            ("a type that is not a word", ["__mv_pk TEXT NOT NULL", "x (broken)", "PRIMARY KEY (__mv_pk)"], False),
        ]
        for label, lines, strict in cases:
            with self.subTest(label):
                host = _SqliteDdlHost(strict=True)
                ddl = host._create_table_ddl("t", list(lines), is_backing_store=True)
                if not strict:
                    self.assertNotIn("STRICT", ddl)
                    self.assertIn("is not STRICT", host._sqlite_table_shape_notes["t#strict"])
                    continue
                self.assertTrue(self._run(ddl)[3], ddl)
                self.assertNotIn("is not STRICT", " ".join(host._sqlite_table_shape_notes.values()))
        # the declared types become the STRICT ones: BLOB -> ANY, integers -> INTEGER, the key -> TEXT
        ddl = _SqliteDdlHost(strict=True)._create_table_ddl("t", list(provable), is_backing_store=True)
        for want in ("__mv_row_count INTEGER NOT NULL", "__mv_cnt_x INTEGER NOT NULL", "b ANY", "__mv_pk TEXT NOT NULL"):
            self.assertIn(want, ddl)
        self.assertTrue(ddl.rstrip().endswith("WITHOUT ROWID, STRICT;"), ddl)

    def test_the_reason_a_column_is_not_provable_names_the_column_and_its_type(self) -> None:
        host = _SqliteDdlHost(strict=True)
        host._create_table_ddl("t", ["__mv_pk TEXT NOT NULL", "g TEXT", "v INTEGER", "PRIMARY KEY (__mv_pk)"], is_backing_store=True)
        self.assertIn("g TEXT, v INTEGER", host._sqlite_table_shape_notes["t#strict"])

    def test_columns_proved_integer_by_the_plan_are_strict_integers(self) -> None:
        host = _SqliteDdlHost(strict=True)
        host._sqlite_provable_int_cols = frozenset({"Count_Out"})  # create_table_ddl resets it: set by the planner per table
        ddl = host._create_table_ddl("t", ["__mv_pk TEXT NOT NULL", "Count_Out BIGINT NOT NULL", "PRIMARY KEY (__mv_pk)"], is_backing_store=True)
        self.assertIn("Count_Out INTEGER NOT NULL", ddl)
        self.assertTrue(self._run(ddl)[3])

    def test_strict_needs_sqlite_3_37(self) -> None:
        lines = ["__mv_pk TEXT NOT NULL", "__mv_cnt_x INTEGER NOT NULL", "PRIMARY KEY (__mv_pk)"]
        for version, strict in (((3, 36, 0), False), ((3, 37, 0), True), ((3, 46, 1), True)):
            with self.subTest(version):
                host = _SqliteDdlHost(strict=True, version=EngineVersion(Dialect.SQLITE, EngineSubdialect.SQLITE, version))
                ddl = host._create_table_ddl("t", list(lines), is_backing_store=True)
                self.assertEqual("STRICT" in ddl, strict, ddl)
                self.assertEqual("t#strict" in host._sqlite_table_shape_notes, not strict)


class SqliteColumnLineParsingTests(unittest.TestCase):
    """The reader of one column-definition line of a backing table: the name, the declared type, whether the type
    has arguments, and the constraint words after it. Whatever else is on a line is a table constraint or is not
    understood (and then never declared STRICT)."""

    PARSE = staticmethod(_SqliteDdlHost._sqlite_parse_col_def_line)

    def _parsed(self, line: str):
        got = self.PARSE(line)
        if got is None:
            return None
        raw_ident, name, base, has_args, rest, tail = got
        return raw_ident, name, base, has_args, rest, [t.text for t in tail]

    def test_a_column_line_is_split_into_name_type_arguments_and_constraints(self) -> None:
        cases = {
            "a INTEGER NOT NULL": ("a", "a", "INTEGER", False, " NOT NULL", ["NOT", "NULL"]),
            "`a b` TEXT": ("`a b`", "a b", "TEXT", False, "", []),
            '"primary" INT': ('"primary"', "primary", "INT", False, "", []),
            "a VARCHAR(10) NOT NULL": ("a", "a", "VARCHAR", True, "(10) NOT NULL", ["NOT", "NULL"]),
            "a VARCHAR (7) X": ("a", "a", "VARCHAR", True, " (7) X", ["X"]),
            "a DOUBLE PRECISION": ("a", "a", "DOUBLE PRECISION", False, "", []),
            "a DECIMAL(10, 2) DEFAULT (1)": ("a", "a", "DECIMAL", True, "(10, 2) DEFAULT (1)", ["DEFAULT", "(", "1", ")"]),
            "a NUMERIC(5,(2)) NOT NULL": ("a", "a", "NUMERIC", True, "(5,(2)) NOT NULL", ["NOT", "NULL"]),
            "a TEXT DEFAULT (1)": ("a", "a", "TEXT", False, " DEFAULT (1)", ["DEFAULT", "(", "1", ")"]),
            "a my_type(3)": ("a", "a", "MY_TYPE", True, "(3)", []),
            "a UUID4": ("a", "a", "UUID4", False, "", []),
            "a TEXT (5": ("a", "a", "TEXT", False, " (5", ["(", "5"]),
        }
        for line, want in cases.items():
            with self.subTest(line):
                self.assertEqual(self._parsed(line), want)

    def test_a_line_that_is_a_table_constraint_or_not_a_column_is_not_a_column(self) -> None:
        for line in (
            "x",
            "PRIMARY KEY (a)",
            "primary key (a)",
            "UNIQUE (a)",
            "unique (a)",
            "CHECK (a > 0)",
            "check (a>0)",
            "CONSTRAINT c CHECK (a)",
            "FOREIGN KEY (a) REFERENCES u(id)",
            "a 123",
            "a (x)",
        ):
            with self.subTest(line):
                self.assertIsNone(self.PARSE(line))

    def test_the_arguments_of_a_type_end_at_its_matching_parenthesis(self) -> None:
        # "(5,(2))": the first ")" closes the inner pair only; the constraint words start after the outer one.
        self.assertEqual(self._parsed("a NUMERIC(5,(2)) PRIMARY KEY")[5], ["PRIMARY KEY"])
        self.assertEqual(self._parsed("a NUMERIC(5,(2)")[3:], (False, "(5,(2)", ["(", "5", ",", "(", "2", ")"]))


class SqliteKeyDefinitionParsingTests(unittest.TestCase):
    """Where the PRIMARY KEY of a backing table is declared: a table constraint ``PRIMARY KEY (a, b)`` or the words
    ``PRIMARY KEY`` after a column's type; a column is never a key because of a quoted word."""

    PK_COLS = staticmethod(_SqliteDdlHost._extract_table_pk_cols)
    CONTAINS = staticmethod(_SqliteDdlHost._tokens_contain_primary_key)
    PARSE_DEFS = staticmethod(_SqliteDdlHost._sqlite_parse_col_defs)

    def _tokens(self, text: str):
        from matview.sql_frontend import _tokenize_column_def

        return _tokenize_column_def(text, read="sqlite")

    def test_a_table_level_primary_key_names_its_columns(self) -> None:
        cases = {
            "PRIMARY KEY (a, b)": ["a", "b"],
            "primary key (a)": ["a"],
            "primary key(a)": ["a"],
            'PRIMARY KEY ("a b", `c`)': ["a b", "c"],
            "PRIMARY KEY ()": [],
            "PRIMARY KEY (a, (b))": ["a", "(b)"],
        }
        for line, want in cases.items():
            with self.subTest(line):
                self.assertEqual(self.PK_COLS(line, dialect=Dialect.SQLITE), want)

    def test_anything_else_is_not_a_table_level_primary_key(self) -> None:
        for line in (
            "",
            "a INT PRIMARY KEY",
            "PRIMARY KEY a",
            "PRIMARY KEY",
            "PRIMARY KEY (a",
            "PRIMARY (a)",
            "KEY (a)",
            "`PRIMARY` KEY (a)",
            "PRIMARY `KEY` (a)",
            "UNIQUE (a)",
        ):
            with self.subTest(line):
                self.assertIsNone(self.PK_COLS(line, dialect=Dialect.SQLITE))

    def test_the_words_primary_key_after_a_column_type_make_it_the_key(self) -> None:
        for text, want in {
            "PRIMARY KEY": True,
            "primary key AUTOINCREMENT": True,
            "NOT NULL PRIMARY KEY": True,
            "NOT NULL PRIMARY KEY DESC": True,
            "PRIMARY": False,
            "PRIMARY `KEY`": False,
            "`PRIMARY` KEY": False,
            "PRIMARY NOT KEY": False,
            "NOT NULL": False,
            "": False,
        }.items():
            with self.subTest(text):
                self.assertEqual(self.CONTAINS(self._tokens(text)), want)

    def test_the_words_primary_and_key_are_read_from_tokens_that_are_not_merged(self) -> None:
        # sqlglot merges the two words into one token; the reading does not depend on it
        from types import SimpleNamespace as Tok

        from sqlglot.tokens import TokenType

        word = lambda text: Tok(token_type=TokenType.VAR, text=text)  # noqa: E731
        quoted = lambda text: Tok(token_type=TokenType.IDENTIFIER, text=text)  # noqa: E731
        merged = Tok(token_type=TokenType.PRIMARY_KEY, text="PRIMARY KEY")
        for tokens, want in (
            ([word("NOT"), word("primary"), word("Key")], True),
            ([word("PRIMARY"), word("KEY"), word("DESC")], True),
            ([merged], True),
            ([word("PRIMARY")], False),
            ([word("KEY"), word("PRIMARY")], False),
            ([word("PRIMARY"), quoted("KEY")], False),
            ([quoted("PRIMARY"), word("KEY")], False),
            ([word("PRIMARY"), word("NOT"), word("KEY")], False),
            ([], False),
        ):
            with self.subTest([t.text for t in tokens]):
                self.assertIs(self.CONTAINS(tokens), want)

    def test_the_columns_the_key_and_autoincrement_of_a_definition_list(self) -> None:
        parse = self.PARSE_DEFS
        cols, pks, auto = parse(["a INTEGER PRIMARY KEY AUTOINCREMENT", "b TEXT"])
        self.assertEqual(([c[0] for c in cols], pks, auto), (["a", "b"], ["a"], True))
        # the first column-level key wins over a later one; a table-level key wins over both, wherever it is
        cols, pks, auto = parse(["a INT PRIMARY KEY", "b INT PRIMARY KEY", "c INT"])
        self.assertEqual((pks, auto), (["a"], False))
        for lines in (
            ["a INT PRIMARY KEY", "b INT", "PRIMARY KEY (b, c)"],
            ["PRIMARY KEY (b, c)", "a INT PRIMARY KEY", "b INT"],
        ):
            with self.subTest(lines):
                self.assertEqual(parse(lines)[1], ["b", "c"])
        # blank lines and other table constraints are not columns; a column named like the keyword is not one
        cols, pks, auto = parse(["", "a INT", "UNIQUE (a)", 'CHECK (a > 0)', '"autoincrement" INT', "  "])
        self.assertEqual(([c[0] for c in cols], pks, auto), (["a", "autoincrement"], [], False))
        _, _, auto = parse(["a INTEGER PRIMARY KEY autoincrement"])
        self.assertTrue(auto)

    def test_a_key_column_compares_under_the_collation_of_the_key_expression(self) -> None:
        schema = (
            "CREATE TABLE t (id INTEGER PRIMARY KEY, g INT, a TEXT COLLATE NOCASE, b TEXT COLLATE RTRIM,"
            " c TEXT, d TEXT COLLATE BINARY, n INT);"
        )
        want = {
            "a": " COLLATE NOCASE",
            "b": " COLLATE RTRIM",
            "c": "",
            "d": "",
            "n": "",
            "upper(a)": "",
            "a COLLATE RTRIM": " COLLATE RTRIM",
            "c COLLATE NOCASE": " COLLATE NOCASE",
            "c COLLATE binary": "",
            "'x'": "",
        }
        for key, suffix in want.items():
            with self.subTest(key), warnings.catch_warnings():
                warnings.simplefilter("ignore")
                plan = generate_materialized_view(
                    schema,
                    f"CREATE VIEW v AS SELECT {key} AS k, COUNT(*) AS cnt FROM t GROUP BY {key};",
                    dialect="sqlite",
                    ignore_limitations=True,
                )
                lines = [ln.strip() for ln in plan.backing_table_ddl.splitlines() if ln.strip().startswith("k ")]
                self.assertEqual(lines, [f"k BLOB{suffix},"])

    def test_the_key_text_of_an_explicit_collation_folds_the_key_and_not_the_collate_clause(self) -> None:
        schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, a TEXT COLLATE NOCASE, c TEXT);"
        for key, fold in (
            ("c COLLATE NOCASE", "lower((c))"),
            ("a COLLATE RTRIM", "rtrim((a), ' ')"),
            ("a", "lower((a))"),
        ):
            with self.subTest(key), warnings.catch_warnings():
                warnings.simplefilter("ignore")
                plan = generate_materialized_view(
                    schema,
                    f"CREATE VIEW v AS SELECT {key} AS k, COUNT(*) AS n FROM t GROUP BY {key};",
                    dialect="sqlite",
                    ignore_limitations=True,
                )
                insert = sqlglot.parse_one(plan.initial_populate_sqls[0], read="sqlite")
                key_text = insert.expression.expressions[0]  # the stored group key (__mv_pk)
                self.assertIn(fold.lower(), key_text.sql("sqlite").lower())
                self.assertIsNone(key_text.find(sqlglot.exp.Collate), key_text.sql("sqlite"))
        # a COLLATE inside the expression is part of the expression, not a trailing clause
        plan = generate_materialized_view(
            schema, "CREATE VIEW v AS SELECT upper(c COLLATE NOCASE) AS k, COUNT(*) AS n FROM t GROUP BY upper(c COLLATE NOCASE)",
            dialect="sqlite", ignore_limitations=True,
        )
        self.assertIn("upper(c COLLATE NOCASE)", plan.initial_populate_sqls[0])

    def test_strict_columns_keep_the_lines_that_are_not_columns_of_the_table(self) -> None:
        host = _SqliteDdlHost(strict=True)
        cols = [("a", "BLOB", "")]
        # a line of a column the table does not list is left as it is, and is no reason against STRICT
        self.assertEqual(host._sqlite_strict_columns(["a BLOB", "b BLOB"], cols), (["a ANY", "b BLOB"], []))
        self.assertEqual(host._sqlite_strict_columns(["a BLOB", "PRIMARY KEY (a)"], cols), (["a ANY", "PRIMARY KEY (a)"], []))
        self.assertEqual(host._sqlite_strict_columns(["a BLOB", "weird 123"], cols), (None, ["weird 123"]))
        # a line that starts with a word of a table constraint is one (CHECK is a plain word to the tokenizer) unless
        # the word is quoted, which makes it a column name
        for constraint in ("CHECK (a > 0)", "check (a > 0)", "UNIQUE (a)", "CONSTRAINT c CHECK (a > 0)", "FOREIGN KEY (a) REFERENCES u(id)"):
            with self.subTest(constraint):
                self.assertEqual(host._sqlite_strict_columns(["a BLOB", constraint], cols), (["a ANY", constraint], []))
        self.assertEqual(host._sqlite_strict_columns(["a BLOB", '"check" 123'], cols), (None, ['"check" 123']))

    def test_the_canonical_key_text_of_a_string_literal_is_quoted_once(self) -> None:
        term = _SqliteDdlHost._sqlite_canonical_pk_term
        self.assertEqual(term("'a b'"), "quote('a b')")
        self.assertEqual(term("  'x'  "), "quote('x')")
        for expr in ("'a' || b", "1", "b", "'a' COLLATE NOCASE", "'a', 'b'"):
            with self.subTest(expr):
                got = term(expr)
                self.assertTrue(got.startswith("quote(CASE WHEN typeof(("), got)
                self.assertIn(f"CAST(({expr}) AS INTEGER)", got)



if __name__ == "__main__":
    unittest.main()
