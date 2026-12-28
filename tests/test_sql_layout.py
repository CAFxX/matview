#!/usr/bin/env python3
"""``matview.layout_sql`` changes whitespace and nothing else.

The formatter is checked against ``sqlglot`` directly (the tokenizer and parser
the package is built on), through helpers that do not use ``matview.sql_layout``:

* every token of the laid-out SQL has the text and order of the original's
  (``token_signature``); keyword tokens such as ``ORDER  BY`` may only differ in
  the whitespace inside the keyword;
* where the statement has an AST (everything except ``CREATE TRIGGER``, whose
  header ``sqlglot`` keeps as an opaque command), the parsed AST of the laid-out
  SQL equals the parsed AST of the original; trigger bodies are compared
  statement by statement (``statement_asts``);
* laying out is idempotent and respects the width;
* the layout of the main constructs is pinned by hand-written expectations.
"""

from __future__ import annotations

import contextlib
import io
import random
import sys
import unittest
import warnings
from pathlib import Path
from typing import List, Sequence, Tuple

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect as SqlglotDialect
from sqlglot.tokens import TokenType

from matview import SqlLayoutError, generate_materialized_view, layout_sql

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import sql_showcase  # noqa: E402

_OPAQUE_TOKENS = {t for t in TokenType if t.name.endswith("STRING")} | {TokenType.IDENTIFIER}


def token_signature(sql: str, dialect: str) -> List[str]:
    """Token texts of ``sql`` straight from sqlglot's tokenizer, with every
    comment (the non-whitespace text between two tokens) as its own entry."""
    out: List[str] = []
    prev_end = -1
    for t in SqlglotDialect.get_or_raise(dialect).tokenize(sql):
        gap = sql[prev_end + 1 : t.start].strip()
        if gap:
            out.append(f"/*{gap}*/")
        raw = sql[t.start : t.end + 1]
        out.append(raw if t.token_type in _OPAQUE_TOKENS else " ".join(raw.split()))
        prev_end = t.end
    tail = sql[prev_end + 1 :].strip()
    if tail:
        out.append(f"/*{tail}*/")
    return out


def token_types(sql: str, dialect: str) -> List[str]:
    """Token types, so a re-tokenization that agrees on text but not on meaning shows."""
    return [t.token_type.name for t in SqlglotDialect.get_or_raise(dialect).tokenize(sql)]


def statement_asts(sql: str, dialect: str) -> List[exp.Expression]:
    """ASTs of every statement; the body statements of ``CREATE TRIGGER``.

    Raises if a statement does not parse into a real AST (an opaque command), so
    a comparison can never pass vacuously."""
    reader = SqlglotDialect.get_or_raise(dialect)
    toks = reader.tokenize(sql)
    begin = next((k for k, t in enumerate(toks) if t.token_type == TokenType.BEGIN), None)
    if toks and toks[0].token_type == TokenType.CREATE and begin is not None:
        body = sql[toks[begin].end + 1 : toks[-1].start if toks[-1].token_type == TokenType.SEMICOLON else len(sql)]
        body = body.rstrip().removesuffix(";").rstrip()
        body = body[: body.upper().rfind("END")]  # drop the trigger's own END
        texts = [x for x in sqlglot.parse(body, read=dialect) if x is not None]
    else:
        texts = [x for x in sqlglot.parse(sql, read=dialect) if x is not None]
    for node in texts:
        if isinstance(node, (exp.Command, exp.Block)) or node.find(exp.Command):
            raise AssertionError(f"not parsed into an AST: {node!r}")
    return texts


def assert_same_meaning(case: unittest.TestCase, original: str, laid_out: str, dialect: str) -> None:
    case.assertEqual(token_signature(laid_out, dialect), token_signature(original, dialect))
    case.assertEqual(statement_asts(laid_out, dialect), statement_asts(original, dialect))


class LayoutExpectations(unittest.TestCase):
    """The layout of each construct, pinned by hand."""

    def check(self, sql: str, expected: str, width: int = 60) -> None:
        got = layout_sql(sql, "sqlite", width=width)
        self.assertEqual(got, expected.strip("\n"))
        self.assertEqual(layout_sql(got, "sqlite", width=width), got, "not idempotent")
        self.assertEqual(token_signature(got, "sqlite"), token_signature(sql, "sqlite"))

    def test_short_clauses_one_per_line(self) -> None:
        self.check(
            "select a,b from t where x=1 group by a having count(*)>1 order by a limit 3",
            """
select a, b
from t
where x=1
group by a
having count(*)>1
order by a
limit 3
""",
        )

    def test_select_list_breaks_one_item_per_line(self) -> None:
        self.check(
            "SELECT customer_identifier, customer_display_name, customer_region_code FROM c",
            """
SELECT
    customer_identifier,
    customer_display_name,
    customer_region_code
FROM c
""",
        )

    def test_boolean_chain_breaks_before_and_or_with_or_looser(self) -> None:
        self.check(
            "SELECT 1 WHERE aaaaaaaaaaaa = 1 AND bbbbbbbbbbbb = 2 OR cccccccccccc = 3 AND dddddddddddd = 4",
            """
SELECT 1
WHERE
    aaaaaaaaaaaa = 1 AND bbbbbbbbbbbb = 2
    OR cccccccccccc = 3 AND dddddddddddd = 4
""",
        )

    def test_between_and_is_not_a_boolean_and(self) -> None:
        self.check(
            "SELECT 1 WHERE aaaaaaaaaaaaaaaa BETWEEN 100000000 AND 200000000 AND bbbbbbbbbbbbbbbb = 1",
            """
SELECT 1
WHERE
    aaaaaaaaaaaaaaaa BETWEEN 100000000 AND 200000000
    AND bbbbbbbbbbbbbbbb = 1
""",
        )

    def test_case_and_function_arguments(self) -> None:
        self.check(
            "SELECT CASE WHEN a = 1 THEN 'one' WHEN a = 2 THEN 'two' ELSE 'many' END AS n,"
            " COALESCE(b, c, 'unknown') FROM t",
            """
SELECT
    CASE
        WHEN a = 1 THEN 'one'
        WHEN a = 2 THEN 'two'
        ELSE 'many'
    END AS n,
    COALESCE(b, c, 'unknown')
FROM t
""",
        )

    def test_subquery_and_cte(self) -> None:
        self.check(
            "WITH x AS (SELECT id FROM t WHERE id > 100000), y AS (SELECT 1) "
            "SELECT * FROM x WHERE id IN (SELECT id FROM u WHERE u.flag = 1 AND u.kind = 'long-kind')",
            """
WITH
    x AS (SELECT id FROM t WHERE id > 100000),
    y AS (SELECT 1)
SELECT *
FROM x
WHERE
    id IN (
        SELECT id
        FROM u
        WHERE u.flag = 1 AND u.kind = 'long-kind'
    )
""",
        )

    def test_join_and_set_operations(self) -> None:
        self.check(
            "SELECT a FROM t LEFT JOIN u ON u.id = t.id UNION ALL SELECT b FROM v",
            """
SELECT a
FROM t
LEFT JOIN u ON u.id = t.id
UNION ALL
SELECT b
FROM v
""",
        )

    def test_insert_upsert_and_update(self) -> None:
        self.check(
            "INSERT INTO s (a, b) VALUES (1, 2) ON CONFLICT (a) DO UPDATE SET b = excluded.b, c = 3;"
            "UPDATE s SET a = 1 WHERE b = 2; DELETE FROM s WHERE a = 1",
            """
INSERT INTO s (a, b)
VALUES (1, 2)
ON CONFLICT (a) DO UPDATE SET b = excluded.b, c = 3;

UPDATE s
SET a = 1
WHERE b = 2;

DELETE FROM s
WHERE a = 1
""",
        )

    def test_create_table_has_one_column_per_line(self) -> None:
        self.check(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT, UNIQUE (id, name)) STRICT",
            """
CREATE TABLE t (
    id INTEGER PRIMARY KEY,
    name TEXT,
    UNIQUE (id, name)
) STRICT
""",
        )

    def test_trigger(self) -> None:
        self.check(
            "CREATE TRIGGER trg AFTER UPDATE OF a, b ON t FOR EACH ROW WHEN NEW.a IS NOT OLD.a "
            "BEGIN DELETE FROM s WHERE s.a = OLD.a; INSERT INTO s (a) VALUES (NEW.a); END;",
            """
CREATE TRIGGER trg
AFTER UPDATE OF a, b ON t
FOR EACH ROW
WHEN NEW.a IS NOT OLD.a
BEGIN
    DELETE FROM s
    WHERE s.a = OLD.a;
    INSERT INTO s (a)
    VALUES (NEW.a);
END;
""",
        )

    def test_keywords_keep_their_case_and_quoted_text_is_untouched(self) -> None:
        sql = "select  'a  b',\n \"Q  x\" from   t"
        got = layout_sql(sql, "sqlite")
        self.assertEqual(got, "select 'a  b', \"Q  x\"\nfrom t")

    def test_comments_are_kept_in_order(self) -> None:
        got = layout_sql("-- lead\nselect a -- tail\n, b /* mid */ from t; -- end", "sqlite")
        self.assertEqual(token_signature(got, "sqlite"), token_signature("-- lead\nselect a -- tail\n, b /* mid */ from t; -- end", "sqlite"))
        self.assertIn("-- lead", got.splitlines()[0])
        for line in got.splitlines():
            self.assertEqual(line, line.rstrip())

    def test_multiline_string_literal_is_not_reflowed(self) -> None:
        sql = "SELECT 'a\n\n  b' AS x FROM t"
        self.assertEqual(layout_sql(sql, "sqlite").count("\n\n  b"), 1)

    def test_empty_statement_in_a_trigger_body_keeps_its_semicolon(self) -> None:
        for dialect in ("sqlite", "postgres"):
            for body in ("select 1;; end", "; end"):
                sql = f"create trigger x after insert on t for each row begin {body}"
                with self.subTest(dialect=dialect, sql=sql):
                    out = layout_sql(sql, dialect)
                    self.assertEqual(token_signature(out, dialect), token_signature(sql, dialect))

    def test_glued_tokens_are_never_separated(self) -> None:
        """MySQL reads ``--and`` as ``-``, ``-``, ``and`` (a comment needs a blank
        after the dashes); a layout must not move ``and`` to a new line."""
        sql = "select 1 from t where a=1--and b=2"
        with self.assertRaises(SqlLayoutError):  # refused up front, not by the self-check
            layout_sql(sql, "mysql")
        self.assertEqual(layout_sql("select 1 from t where a = 1 - -1 and b = 2", "mysql").count("- -1"), 1)
        out = layout_sql("insert into t(a) values (1) on duplicate key update a = values(a), b = values(b) + 1", "mysql")
        self.assertIn("a = values(a), b = values(b) + 1", out)

    def test_client_commands_and_copy_data_are_refused(self) -> None:
        for dialect, sql in (
            ("postgres", "\\set x 1\nselect :x"),
            ("postgres", "copy t from stdin;\n1\t2\n\\.\nselect 1"),
            ("mysql", "DELIMITER //\nselect 1//"),
        ):
            with self.subTest(sql=sql), self.assertRaises(SqlLayoutError):
                layout_sql(sql, dialect)

    def test_pathologically_deep_nesting_is_a_layout_error(self) -> None:
        with self.assertRaises(SqlLayoutError):
            layout_sql("select " + "(" * 3000 + "1" + ")" * 3000, "sqlite")

    def test_trailing_comment_is_kept_verbatim_without_trailing_blanks(self) -> None:
        sql = "select 1 -- a  b\n   -- c"
        out = layout_sql(sql, "sqlite")
        self.assertIn("-- a  b\n   -- c", out)
        self.assertEqual(out, out.rstrip())

    def test_self_check_rejects_a_layout_that_changes_tokens(self) -> None:
        """The runtime guard fires when the printer corrupts the text."""
        from unittest import mock

        import matview.sql_layout as layout_module

        real = layout_module._render
        with mock.patch.object(layout_module, "_render", lambda doc, width: real(doc, width).replace("FROM", "FORM")):
            with self.assertRaises(SqlLayoutError):
                layout_sql("SELECT a FROM t", "sqlite")

    def test_unbalanced_or_untokenizable_sql_is_rejected(self) -> None:
        for bad in ("SELECT (1", "SELECT 1)", "SELECT 'unterminated"):
            with self.subTest(sql=bad), self.assertRaises(SqlLayoutError):
                layout_sql(bad, "sqlite")


def _generated_ddl(dialect: str) -> List[Tuple[str, str]]:
    """Every DDL statement ``generate_materialized_view`` emits for a few shapes."""
    schema = (
        "CREATE TABLE o (id INTEGER PRIMARY KEY, c INTEGER, status TEXT, amount INTEGER, d TEXT);"
        "CREATE TABLE c (id INTEGER PRIMARY KEY, name TEXT);"
    )
    views = [
        "CREATE VIEW v1 AS SELECT c, COUNT(*) AS n, SUM(amount) AS s, MIN(d) AS lo FROM o"
        " WHERE status = 'paid' GROUP BY c HAVING COUNT(*) >= 1",
        "CREATE VIEW v2 AS SELECT o.id, UPPER(c.name) AS cn, COALESCE(o.status, 'x') AS st"
        " FROM o JOIN c ON c.id = o.c WHERE o.amount > 0",
        "CREATE VIEW v3 AS SELECT c, COUNT(DISTINCT status) AS k FROM o GROUP BY c",
    ]
    out: List[Tuple[str, str]] = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for view in views:
            plan = generate_materialized_view(schema, view, dialect=dialect, ignore_limitations=True)
            for i, ddl in enumerate([plan.reader_view_ddl, *plan.trigger_ddls]):
                if ddl:
                    out.append((f"{dialect}:{view[12:14]}#{i}", ddl))
    return out


class LayoutPreservesGeneratedSql(unittest.TestCase):
    def test_showcase_plans_are_unchanged_in_meaning(self) -> None:
        """Every DDL statement of every showcase plan (SQLite): same tokens, same
        AST (trigger bodies statement by statement), idempotent, within width."""
        statements = 0
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            for example in sql_showcase.EXAMPLES:
                plan = sql_showcase.compile_example(example, sql_showcase.SQLITE).plan
                assert plan is not None
                ddls = [example.schema_sql(sql_showcase.SQLITE), example.view_sql, plan.reader_view_ddl, *plan.trigger_ddls]
                for ddl in ddls:
                    with self.subTest(example=example.name, ddl=ddl[:50]):
                        out = layout_sql(ddl, "sqlite", width=sql_showcase.SQL_WIDTH)
                        assert_same_meaning(self, ddl, out, "sqlite")
                        self.assertEqual(layout_sql(out, "sqlite", width=sql_showcase.SQL_WIDTH), out)
                        too_long = [ln for ln in out.splitlines() if len(ln) > 100]
                        self.assertEqual(too_long, [])
                        statements += 1
        self.assertGreater(statements, 60)

    def test_other_dialects_keep_their_tokens(self) -> None:
        """PostgreSQL and MySQL output (procedural bodies, DELIMITER-free forms):
        token-for-token identical, idempotent; no AST claim is made for them."""
        n = 0
        for dialect in ("postgres", "mysql"):
            for label, ddl in _generated_ddl(dialect):
                with self.subTest(case=label):
                    out = layout_sql(ddl, dialect)
                    self.assertEqual(token_signature(out, dialect), token_signature(ddl, dialect))
                    self.assertEqual(layout_sql(out, dialect), out)
                    n += 1
        self.assertGreater(n, 10)


class LayoutPreservesTokensOnArbitraryInput(unittest.TestCase):
    """Property test over random token sequences (not meant to be valid SQL):
    whatever the input, the token stream survives and the layout is a fixed point."""

    VOCAB: Sequence[str] = (
        "SELECT", "FROM", "WHERE", "AND", "OR", "NOT", "CASE", "WHEN", "THEN", "ELSE", "END", "BETWEEN",
        "ON", "CONFLICT", "DO", "UPDATE", "SET", "VALUES", "INSERT", "INTO", "JOIN", "LEFT", "UNION",
        "ALL", "GROUP BY", "ORDER BY", "WITH", "AS", "IS", "NULL", "IN", "BEGIN", "CREATE", "TRIGGER",
        "AFTER", "FOR", "EACH", "ROW", "DELETE", "t", "u", "a", "b", "NEW.a", "OLD.b", "1", "2.5", "'s'",
        "'it''s'", '"q"', "=", "<>", "<", ">", "+", "-", "*", "||", ",", ";", ".", "x'00'",
        "--x", "#x", "/*!1*/", "::", "->>", "@>", ":=", "-1", "f(a)",
    )

    def _random_sql(self, rng: random.Random, depth: int = 0) -> str:
        parts: List[str] = []
        for _ in range(rng.randint(1, 14)):
            r = rng.random()
            if r < 0.12 and depth < 4:
                parts.append("(" + self._random_sql(rng, depth + 1) + ")")
            elif r < 0.16:
                parts.append("-- note\n")
            elif r < 0.18:
                parts.append("/* blk */")
            else:
                parts.append(rng.choice(self.VOCAB))
        sep = rng.choice((" ", "  ", "\n", " \n ", "", ""))  # "" glues tokens together
        return sep.join(parts)

    def test_random_token_soup(self) -> None:
        rng = random.Random(20260402)
        refused = 0
        for n in range(450):
            sql = self._random_sql(rng)
            dialect = rng.choice(("sqlite", "sqlite", "postgres", "mysql"))
            with self.subTest(case=n, dialect=dialect, sql=sql):
                width = rng.choice((20, 40, 88))
                try:
                    out = layout_sql(sql, dialect, width=width)
                except SqlLayoutError as exc:
                    # Gluing tokens can make the input itself invalid (a comment
                    # that swallows a bracket, a malformed number); that is a
                    # clean refusal. The self-check firing is a defect.
                    self.assertNotIn("this is a bug", str(exc))
                    refused += 1
                    continue
                self.assertEqual(token_signature(out, dialect), token_signature(sql, dialect))
                self.assertEqual(token_types(out, dialect), token_types(sql, dialect))
                self.assertEqual(layout_sql(out, dialect, width=width), out)
        self.assertLess(refused, 450 // 3, "most random inputs must be laid out")


class FormatSqlFlag(unittest.TestCase):
    """``--format-sql`` lays the install script out; the default is unchanged."""

    SCHEMA = "CREATE TABLE o (id INTEGER PRIMARY KEY, c INTEGER, status TEXT, amount INTEGER);"
    VIEW = "CREATE VIEW v AS SELECT c, COUNT(*) AS n, SUM(amount) AS s FROM o WHERE status = 'paid' GROUP BY c"
    # SUM over a non-STRICT SQLite column may see floats, which the default refuses (plan-dependent result);
    # this test is about the script layout, so it opts in to the incremental script explicitly.
    ACCEPT = ("--accept-limitation", "FLOAT_REASSOCIATION_ALLOWED")

    def run_cli(self, dialect: str, *extra: str) -> str:
        from matview import main

        out = io.StringIO()
        with warnings.catch_warnings(), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            warnings.simplefilter("ignore")
            code = main(["--schema", self.SCHEMA, "--view", self.VIEW, "--dialect", dialect, *self.ACCEPT, *extra])
        self.assertEqual(code, 0)
        return out.getvalue()

    def test_default_output_is_raw_and_flag_only_changes_whitespace(self) -> None:
        for dialect in ("sqlite", "postgres"):
            with self.subTest(dialect=dialect):
                raw = self.run_cli(dialect)
                pretty = self.run_cli(dialect, "--format-sql")
                self.assertEqual(token_signature(pretty, dialect), token_signature(raw, dialect))
                self.assertNotEqual(pretty, raw)
                if dialect == "sqlite":
                    self.assertGreater(max(len(ln) for ln in raw.splitlines()), 500)
                    code = [ln for ln in pretty.splitlines() if not ln.startswith("--")]
                    self.assertLessEqual(max(len(ln) for ln in code), 100)
                    self.assertIn("\nBEGIN\n    ", pretty)

    def test_flag_falls_back_to_the_raw_script_with_a_note(self) -> None:
        from unittest import mock

        import matview.cli as cli_module

        raw = self.run_cli("sqlite")
        err = io.StringIO()
        out = io.StringIO()

        def refuse(*_a: object, **_k: object) -> str:
            raise SqlLayoutError("refused for the test")

        with warnings.catch_warnings(), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            warnings.simplefilter("ignore")
            with mock.patch.object(cli_module, "layout_sql", refuse):
                code = cli_module.main(
                    ["--schema", self.SCHEMA, "--view", self.VIEW, "--dialect", "sqlite", *self.ACCEPT, "--format-sql"]
                )
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), raw)
        self.assertIn("NOTE: --format-sql could not lay the script out (refused for the test)", err.getvalue())

    def test_default_output_is_not_laid_out(self) -> None:
        raw = self.run_cli("sqlite")
        self.assertIn("CREATE TRIGGER __matview_trg_v__o_ai\nAFTER INSERT ON o\n", raw)


class LayoutBounds(unittest.TestCase):
    def test_width_is_respected_when_tokens_allow(self) -> None:
        """Every line of every showcase block fits the width unless a single
        unbreakable run (an identifier chain) is longer than what is left."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            for example in sql_showcase.EXAMPLES:
                plan = sql_showcase.compile_example(example, sql_showcase.SQLITE).plan
                assert plan is not None
                for ddl in plan.trigger_ddls:
                    for width in (120,):
                        out = layout_sql(ddl, "sqlite", width=width)
                        longest_atom = max(len(w) for w in ddl.replace("(", " ").replace(")", " ").split())
                        for line in out.splitlines():
                            indent = len(line) - len(line.lstrip())
                            self.assertLessEqual(
                                len(line), max(width, indent + longest_atom + 4), (example.name, width, line)
                            )


if __name__ == "__main__":
    unittest.main()
